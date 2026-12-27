"""后台换运行时的作业：谁能看、能取消，取消执行中的，提交的选择照着执行，目录在忙时不排。"""

from __future__ import annotations

import tempfile
import uuid
from collections.abc import Iterator
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.bots import workspace_transfer
from coreman.core.bus import tasks
from coreman.core.bus.tasks import Heartbeat
from coreman.core.db.models import AuditLog, Bot, BotMember, RelayServer, Task, Team, User, WorkTask
from coreman.core.knowledge import memory_transfer
from coreman.core.timeutils import utcnow
from coreman.core.work_tasks import service
from coreman.runtime.worker.relay_switch import RelaySwitchHandler
from tests.api.conftest import login_as, login_existing
from tests.api.test_workspace_migration import _claim, _real_agents
from tests.fakes.runtime_node import add_node_relay
from tests.integration.worker_helpers import build_ctx, seed_bot


@pytest.fixture
def disk() -> Iterator[Path]:
    """放节点目录的短路径：节点按工作目录的完整路径给会话目录起名，太长就搬不过去。"""
    with tempfile.TemporaryDirectory(prefix="cm-") as raw:
        yield Path(raw).resolve()


async def _creator(session: AsyncSession, bot: Bot) -> User:
    user = await session.get(User, bot.created_by)
    assert user is not None
    return user


async def _start(client: httpx.AsyncClient, bot: Bot, **body: Any) -> httpx.Response:
    return await client.post(
        f"/api/admin/bots/{bot.id}/switch-relay?background=true",
        json=body,
        headers={"If-Match": str(bot.version)},
    )


async def _queued_switch(
    client: httpx.AsyncClient, session: AsyncSession
) -> tuple[Bot, Task, RelayServer]:
    """创建者登录着，排好了一个换到 target 的作业。"""
    bot, _, _ = await seed_bot(session, model="claude-sonnet-5-6")
    target = await add_node_relay(session, name="target")
    await session.commit()
    await login_existing(client, session, await _creator(session, bot))
    started = await _start(client, bot, relay_server_id=str(target.id))
    assert started.status_code == 202, started.text
    job = await session.get(Task, started.json()["data"]["task_id"])
    assert job is not None
    return bot, job, target


async def _untouched(session: AsyncSession, task: Task, status: str) -> None:
    await session.refresh(task)
    assert (task.status, task.cancel_requested_at, task.cancel_reason) == (status, None, None)


@pytest.mark.parametrize("status", ["claimed", "running"])
async def test_cancelling_a_job_a_worker_already_took_asks_that_worker_to_stop(
    client: httpx.AsyncClient, db_session: AsyncSession, status: str
) -> None:
    """已经在等员工手上那一轮的作业：只记下取消请求，收尾由拿着它的 worker 做。"""
    bot, job, _ = await _queued_switch(client, db_session)
    job.status = status
    await db_session.commit()
    url = f"/api/admin/bots/{bot.id}/switch-jobs/{job.id}"
    cancelled = await client.post(url + "/cancel")
    assert cancelled.status_code == 200, cancelled.text
    await db_session.refresh(job)
    assert job.status == status and job.finished_at is None
    assert job.cancel_requested_at is not None and job.cancel_reason == "已取消"
    # worker 下一次心跳就看得到，据此放弃切换。
    assert await tasks.heartbeat(db_session, job.id) == (Heartbeat.CANCELLED, "已取消")
    shown = (await client.get(url)).json()["data"]
    assert (shown["status"], shown["error"]) == (status, "已取消")


async def test_only_people_who_may_switch_see_or_cancel_the_job(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    bot, job, _ = await _queued_switch(client, db_session)
    team = Team(slug="sales", name_zh="销售")
    db_session.add(team)
    await db_session.flush()
    bot.team_id = team.id
    await db_session.commit()
    url = f"/api/admin/bots/{bot.id}/switch-jobs/{job.id}"
    # 别处的成员、同团队的成员、本团队的组长都没有切换权限。
    for role, team_id in (("member", None), ("member", team.id), ("team_lead", team.id)):
        await login_as(client, db_session, role=role, team_id=team_id)
        for refused in (await client.get(url), await client.post(url + "/cancel")):
            assert refused.status_code == 403, refused.text
            assert "data" not in refused.json()
        await _untouched(db_session, job, "queued")
    # 协作者有切换权限，看得到也取消得了。
    helper = User(login_name="helper", display_name="协作者")
    db_session.add(helper)
    await db_session.flush()
    db_session.add(BotMember(bot_id=bot.id, user_id=helper.id))
    await db_session.commit()
    await login_existing(client, db_session, helper)
    assert (await client.get(url)).json()["data"]["status"] == "queued"
    assert (await client.post(url + "/cancel")).status_code == 200
    await db_session.refresh(job)
    assert job.status == "cancelled"


async def test_job_numbers_of_other_employees_or_other_kinds_are_not_found(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    """编号是连续整数：换个编号不能看到、取消别的员工的作业，也碰不到自己员工的对话任务。"""
    mine, _, _ = await seed_bot(db_session)
    other_owner = User(login_name="other", display_name="另一位创建者")
    db_session.add(other_owner)
    await db_session.flush()
    others = Bot(
        bot_key="other_bot",
        platform="wecom",
        name="别人的员工",
        created_by=other_owner.id,
        relay_server_id=mine.relay_server_id,
        model=mine.model,
        working_dir="/data/skills/other_bot",
        credentials_enc=mine.credentials_enc,
    )
    db_session.add(others)
    await db_session.flush()
    rows = [
        Task(bot_id=others.id, kind="relay_switch", status="queued", payload={"origin": "admin"}),
        Task(bot_id=others.id, kind="chat", status="running", payload={}, error_message="报错一"),
        Task(bot_id=mine.id, kind="chat", status="running", payload={}, error_message="报错二"),
    ]
    db_session.add_all(rows)
    await db_session.commit()
    await login_existing(client, db_session, await _creator(db_session, mine))
    for row in rows:
        url = f"/api/admin/bots/{mine.id}/switch-jobs/{row.id}"
        before = row.status
        for missing in (await client.get(url), await client.post(url + "/cancel")):
            assert missing.status_code == 404, missing.text
            assert missing.json()["message"] == "切换作业不存在" and "报错" not in missing.text
        await _untouched(db_session, row, before)


async def test_the_job_carries_out_what_was_chosen_in_the_dialog(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    db_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
    disk: Path,
) -> None:
    """原节点离线，选了别的模型、使用目标上一份已有目录、用上次的记忆快照：四项都要带进作业。

    少带任何一项结果都不同：模型沿用原来的，或去复制、去默认目录、非要回收最新记忆而换不成。
    点切换的是平台管理者，目标只有管理者能选：作业按点的人算，按创建者算就换不成。
    """
    bot, old, target, _, _ = await _real_agents(db_session, disk, monkeypatch)
    bot.memory_snapshot_at = utcnow()
    target.visibility = "admins"
    chosen = disk / "destination" / "handpicked"
    chosen.mkdir()
    (chosen / "report.txt").write_text("目标上原有的文件")
    await db_session.commit()
    reachable = workspace_transfer.call_agent

    async def source_is_down(
        relay: RelayServer, cipher: Any, operation: str, payload: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        if relay.id == old.id:
            raise workspace_transfer.AgentError("Agent 连接失败（ConnectTimeout）")
        return await reachable(relay, cipher, operation, payload)

    monkeypatch.setattr(workspace_transfer, "call_agent", source_is_down)
    monkeypatch.setattr(memory_transfer, "call_agent", source_is_down)
    manager = await login_as(client, db_session, role="ai_committee")
    picked = {
        "model": "claude-opus-5-6",
        "workspace_mode": "existing",
        "target_directory": str(chosen),
        "allow_stored_memory": True,
    }
    started = await _start(client, bot, relay_server_id=str(target.id), **picked)
    assert started.status_code == 202, started.text
    job = await _claim(db_session)
    assert job is not None and job.id == started.json()["data"]["task_id"]
    assert {key: job.payload[key] for key in picked} == picked

    await RelaySwitchHandler().run(build_ctx(db_engine, job))

    shown = (await client.get(f"/api/admin/bots/{bot.id}/switch-jobs/{job.id}")).json()["data"]
    assert shown["result"]["ok"] is True, shown
    assert shown["result"]["memory_status"] == "deployed_stored"
    assert shown["bot"]["model"] == "claude-opus-5-6"
    await db_session.refresh(bot)
    assert (bot.relay_server_id, bot.working_dir) == (target.id, str(chosen))
    assert (chosen / "report.txt").read_text() == "目标上原有的文件"
    actors = select(AuditLog.actor_id).where(AuditLog.action == "bot.switch_relay")
    assert (await db_session.scalars(actors)).all() == [manager.id]


@pytest.mark.parametrize("state", ["migrating", "initializing", "busy"])
async def test_no_job_is_queued_while_the_workspace_is_being_worked_on(
    client: httpx.AsyncClient, db_session: AsyncSession, state: str
) -> None:
    bot, _, _ = await seed_bot(db_session, model="claude-sonnet-5-6")
    target = await add_node_relay(db_session, name="target")
    await db_session.commit()
    await login_existing(client, db_session, await _creator(db_session, bot))

    async def attempt(deadline: datetime | None) -> httpx.Response:
        bot.workspace_state, bot.workspace_deadline = state, deadline
        await db_session.commit()
        await db_session.refresh(bot)
        return await _start(client, bot, relay_server_id=str(target.id))

    jobs = select(Task.id).where(Task.kind == "relay_switch")
    # 没写时限、时限没到都算还在进行。
    for deadline in (None, utcnow() + timedelta(minutes=20)):
        refused = await attempt(deadline)
        assert refused.status_code == 409, refused.text
        assert refused.json()["message"] == "工作目录操作正在进行，请等待完成"
        assert (await db_session.scalars(jobs)).all() == []
    # 过了时限就是上一次没收尾：要能靠再换一次离开这个状态。
    accepted = await attempt(utcnow() - timedelta(minutes=1))
    assert accepted.status_code == 202, accepted.text
    assert (await db_session.scalars(jobs)).all() == [accepted.json()["data"]["task_id"]]


async def test_moving_to_another_runtime_resumes_tasks_parked_for_quota(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    disk: Path,
) -> None:
    """等额度的任务：只换模型账号没变，照旧等；换到别的实例，马上接着做。

    目标实例上原有的员工账号没变，他等额度的任务不跟着提前。
    """
    bot, old, target, _, _ = await _real_agents(db_session, disk, monkeypatch)
    creator = await _creator(db_session, bot)
    bot.platform = "feishu"  # 目前只有飞书员工能接任务
    resident = Bot(
        bot_key="resident",
        platform="feishu",
        name="目标上原有的员工",
        created_by=creator.id,
        relay_server_id=target.id,
        model=bot.model,
        working_dir="/data/skills/resident",
        credentials_enc=bot.credentials_enc,
    )
    db_session.add(resident)
    await db_session.flush()
    later = (utcnow() + timedelta(hours=3)).isoformat()
    parked, others = [
        await service.create(
            db_session, creator, title="整理报表", assignee=service.Assignee("bot", who.id)
        )
        for who in (bot, resident)
    ]
    for row in (parked, others):
        row.status = "waiting"
        row.waiting_on = {"kind": "retry", "reason": "quota", "resume_at": later}
    await db_session.commit()
    await login_existing(client, db_session, creator)

    async def switch(relay_id: uuid.UUID, version: int, **body: Any) -> int:
        done = await client.post(
            f"/api/admin/bots/{bot.id}/switch-relay",
            json={"relay_server_id": str(relay_id), **body},
            headers={"If-Match": str(version)},
        )
        assert done.status_code == 200, done.text
        return int(done.json()["data"]["bot"]["version"])

    async def waiting(task: WorkTask) -> dict[str, Any]:
        row = await db_session.get(WorkTask, task.id, populate_existing=True)
        assert row is not None and row.status == "waiting"
        return dict(row.waiting_on or {})

    version = await switch(old.id, bot.version, model="claude-opus-5-6")
    assert (await waiting(parked))["resume_at"] == later

    before = utcnow()
    await switch(target.id, version)
    moved = await waiting(parked)
    assert before <= datetime.fromisoformat(moved["resume_at"]) <= utcnow()
    assert (moved["kind"], moved["reason"]) == ("retry", "quota")
    assert (await waiting(others))["resume_at"] == later
