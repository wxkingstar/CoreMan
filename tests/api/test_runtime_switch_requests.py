"""换运行时的请求落到实处：作业只归自己的员工看和取消、暂停席位真的把人换走、等额度的任务接着做。"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.bots import auto_switch_act, switch_relay
from coreman.core.bots.auto_switch_act import Act
from coreman.core.bus import tasks
from coreman.core.db.models import Bot, RelayServer, RuntimeNode, Task, User, WorkTask
from coreman.core.relay import accounts
from coreman.runtime.worker.relay_switch import RelaySwitchHandler
from tests.api.conftest import login_as, login_existing
from tests.api.test_assistant_switch_jobs import _finished_job
from tests.api.test_bots_extra import _setup
from tests.api.test_runtime_seats import SEAT, base, fake_node
from tests.api.test_runtime_seats import prepare as seat_node
from tests.integration import test_auto_switch_act as exhausted
from tests.integration import test_seat_pause as pausing
from tests.integration.assistant_helpers import SECRET, seed_assistant, seed_standard
from tests.integration.auto_switch_helpers import account_quota, mirror_ready, other_relay, seat
from tests.integration.worker_helpers import build_ctx, seed_bot


@pytest.fixture(autouse=True)
def no_workspace(monkeypatch: pytest.MonkeyPatch) -> None:
    """搬文件、搬记忆另有用例覆盖，这里不连节点。"""

    async def not_configured(*_args: object, **_kwargs: object) -> tuple[str, bool, set]:
        return "not_configured", False, set()

    monkeypatch.setattr(switch_relay, "prepare_switch", not_configured)


# ---- 切换作业只归地址里的那位员工 ----


@pytest.mark.usefixtures("assistant_master")
async def test_a_job_is_only_reachable_through_its_own_employee(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    mine, _, _ = await seed_bot(db_session)
    assistant, _ = await seed_assistant(db_session)
    colleague = await seed_standard(db_session)
    private = await _finished_job(db_session, assistant)
    waiting = await tasks.enqueue(
        db_session,
        tasks.NewTask(bot_id=colleague.id, kind="relay_switch", payload={"origin": "admin"}),
    )
    # 自己员工的别的任务也不能当切换作业看或取消。
    chat = await tasks.enqueue(db_session, tasks.NewTask(bot_id=mine.id, kind="chat", payload={}))
    assert waiting is not None and chat is not None
    await db_session.commit()
    creator = await db_session.get(User, mine.created_by)
    assert creator is not None

    async def ask(job: Task) -> list[httpx.Response]:
        url = f"/api/admin/bots/{mine.id}/switch-jobs/{job.id}"
        return [await client.get(url), await client.post(f"{url}/cancel")]

    for login in ("creator", "platform_admin"):
        if login == "creator":
            await login_existing(client, db_session, creator)
        else:
            await login_as(client, db_session, role=login)
        for job in (private, waiting, chat):
            for response in await ask(job):
                assert response.status_code == 404, (login, job.kind)
                assert "切换作业不存在" in response.text and SECRET not in response.text
    for job in (waiting, chat):
        await db_session.refresh(job)
        assert job.status == "queued" and job.cancel_requested_at is None


# ---- 暂停席位 ----


async def test_pausing_the_current_seat_really_moves_the_employees_away(
    client: httpx.AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, relay, node, agent = await pausing.scene(
        db_session, monkeypatch, seat(pausing.S1, "b@example.com")
    )
    await account_quota(db_session, "claude", "b@example.com", used=(20, 30))
    relay.paused_seats = []
    await db_session.commit()
    await login_as(client, db_session, role="platform_admin")

    response = await client.post(f"/api/admin/runtime-nodes/{node.id}/claude/seats/default/pause")

    assert response.status_code == 200, response.text
    assert response.json()["data"]["moving"] is True
    # 请求不等人换完：后台那一趟做完之后再看结果。
    await asyncio.wait_for(asyncio.gather(*auto_switch_act._PAUSE_MOVES), 10)
    assert agent.calls == [("seat-activate", {"seat_id": pausing.S1})]
    current = await db_session.get(RuntimeNode, node.id, populate_existing=True)
    assert accounts.active_seat(current, "claude") == pausing.S1
    (event,) = await pausing.events(db_session)
    assert (event.trigger, event.outcome, event.from_relay_id) == (
        "seat_paused",
        "switched",
        relay.id,
    )


# ---- 等额度的任务 ----


async def held(session: AsyncSession, bot: Bot) -> WorkTask:
    """这位员工手上停在「等额度」的一件任务：三小时后才接着做。"""
    row = WorkTask(
        title="整理周报",
        status="waiting",
        assignee_bot_id=bot.id,
        waiting_on={
            "kind": "retry",
            "reason": "quota",
            "resume_at": (datetime.now(UTC) + timedelta(hours=3)).isoformat(),
            "human_text": "额度用完，等重置",
        },
    )
    session.add(row)
    await session.commit()
    return row


async def resumes_now(session: AsyncSession, row: WorkTask) -> bool:
    await session.refresh(row)
    waiting = row.waiting_on or {}
    now = datetime.fromisoformat(waiting["resume_at"]) <= datetime.now(UTC) + timedelta(seconds=1)
    # 任务页上的说明跟着变：不再写着等重置。
    assert ("已自动换了运行时账号" in waiting["human_text"]) is now
    return now


@pytest.mark.parametrize("background", [False, True])
async def test_moving_an_employee_resumes_its_task_that_waits_for_quota(
    client: httpx.AsyncClient, db_engine: AsyncEngine, db_session: AsyncSession, background: bool
) -> None:
    created, ids, _ = await _setup(client, db_session)
    bot = await db_session.get(Bot, uuid.UUID(str(created["id"])))
    assert bot is not None
    mine = await held(db_session, bot)
    others = await held(db_session, await seed_standard(db_session))

    response = await client.post(
        f"/api/admin/bots/{bot.id}/switch-relay",
        params={"background": "true"} if background else {},
        json={"relay_server_id": ids["codex01"]},
        headers={"If-Match": f'"{created["version"]}"'},
    )

    if background:
        assert response.status_code == 202, response.text
        # 只是排上了作业，员工还在原来的账号上：不提前。
        assert not await resumes_now(db_session, mine)
        job = await db_session.get(Task, response.json()["data"]["task_id"])
        assert job is not None
        job.status = "claimed"
        await db_session.commit()
        await RelaySwitchHandler().run(build_ctx(db_engine, job))
        await db_session.refresh(job)
        assert job.result["ok"] is True
    else:
        assert response.status_code == 200, response.text
    assert await resumes_now(db_session, mine)
    assert not await resumes_now(db_session, others)


async def test_a_switch_that_did_not_happen_leaves_the_waiting_task_alone(
    client: httpx.AsyncClient, db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    created, ids, _ = await _setup(client, db_session)
    bot = await db_session.get(Bot, uuid.UUID(str(created["id"])))
    assert bot is not None
    mine = await held(db_session, bot)
    response = await client.post(
        f"/api/admin/bots/{bot.id}/switch-relay",
        params={"background": "true"},
        json={"relay_server_id": ids["codex01"]},
        headers={"If-Match": f'"{created["version"]}"'},
    )
    assert response.status_code == 202, response.text
    # 排着的时候目标停用了：作业开始时换不过去。
    target = await db_session.get(RelayServer, uuid.UUID(ids["codex01"]))
    job = await db_session.get(Task, response.json()["data"]["task_id"])
    assert target is not None and job is not None
    target.is_active = False
    job.status = "claimed"
    await db_session.commit()

    await RelaySwitchHandler().run(build_ctx(db_engine, job))

    await db_session.refresh(job)
    assert job.result["ok"] is False
    # 还在原来用完额度的账号上：提前叫起来只会再撞一次。
    assert not await resumes_now(db_session, mine)


async def test_changing_the_seat_resumes_tasks_that_wait_for_quota(
    client: httpx.AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    node, relay = await seat_node(client, db_session)
    fake_node(monkeypatch)
    bot = await db_session.scalar(select(Bot).where(Bot.relay_server_id == relay.id))
    assert bot is not None
    mine = await held(db_session, bot)
    others = await held(db_session, await seed_standard(db_session))

    # 换到本来就在用的席位：账号没变。
    assert (await client.post(f"{base(node)}/default/activate")).status_code == 200
    assert not await resumes_now(db_session, mine)
    assert (await client.post(f"{base(node)}/{SEAT}/activate")).status_code == 200
    assert await resumes_now(db_session, mine)
    assert not await resumes_now(db_session, others)


async def test_rebinding_on_the_spot_resumes_the_task_that_waits_for_quota(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, relay, _, _ = await exhausted.scene(db_session, monkeypatch)
    spare = await other_relay(db_session, "node-2")
    bot.model = await exhausted.served_model(db_session)
    await db_session.commit()
    await mirror_ready(db_session, monkeypatch, relay, spare)
    mine = await held(db_session, bot)
    others = await held(db_session, await seed_standard(db_session))

    assert await exhausted.act(db_engine, bot, trigger="limit_hit") == Act("rebound")

    assert await resumes_now(db_session, mine)
    assert not await resumes_now(db_session, others)
