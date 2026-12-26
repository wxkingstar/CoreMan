"""任务停下来等凭证、等额度、等别的事发生：等到了就接着做，没等到的不当成等到了，交不回去的写明原因。"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta
from typing import Any

import pytest

from coreman.core.bots import switch_relay
from coreman.core.bots.auto_switch_act import Act
from coreman.core.bus import tasks
from coreman.core.crypto import Cipher
from coreman.core.db.models import Bot, ChatSession, Task, WorkTask
from coreman.core.db.session import make_session_factory
from coreman.core.personal_credentials import policy
from coreman.core.personal_credentials import service as credentials
from coreman.core.timeutils import utcnow
from coreman.core.work_tasks import github_hooks, service, waits
from tests.integration.auto_switch_helpers import mirror_ready, other_relay
from tests.integration.credential_helpers import (
    BODY,
    DEMO_RELAY_SESSION,
    VALUES,
    cap_for,
    owner,
    seed_chat_session,
)
from tests.integration.evacuate_helpers import crew, manager, run
from tests.integration.test_auto_switch_act import act, scene, served_model
from tests.integration.test_evacuate_jobs import run_job
from tests.integration.test_work_task_awaits import (
    LIVE_SHA,
    MINUTE,
    OPEN,
    WAIT_PR,
    WEB,
    WEB_MERGED,
    WEB_PR,
    WEB_SHA,
    GitHub,
    _gate,
    _note,
    _stopped,
    _wait,
    _waiting,
    _web_pr,
)
from tests.integration.test_work_task_github_hooks import _turns
from tests.integration.test_work_task_stuck import _fresh, _queued, _started
from tests.integration.test_work_task_waits import (
    _employee_in_a_turn,
    _ends,
    _tick,
    _webhook,
)
from tests.integration.test_work_task_wakeups import _settle, _turn
from tests.integration.worker_helpers import MASTER

BASE_URL = "https://coreman.example.com"


# ---- 等凭证 ------------------------------------------------------------------------------


async def test_filling_the_form_in_a_chat_resumes_the_task_waiting_for_the_same_key(db_session):
    """他在和员工的私聊里填了表单：停着等他这个变量的任务也接着做，不用人再去叫。"""
    bot, user, turn, cipher = await owner(db_session)
    await seed_chat_session(db_session, bot, turn)
    row = await service.create(
        db_session, user, title="查订单", assignee=service.Assignee("bot", bot.id)
    )
    row.status = "waiting"
    row.waiting_on = {
        "kind": "human",
        "user_id": str(user.id),
        "human_text": "等本人填写 DEMO_PIN",
        "credential": {"user_id": str(user.id), "keys": ["DEMO_PIN"]},
    }
    await db_session.commit()
    form = await credentials.open_request(
        db_session, cipher, cap_for(bot, user, turn), BODY, base_url=BASE_URL
    )
    await db_session.commit()

    saved = await credentials.submit(
        db_session, cipher, form.request_id, actor_id=user.id, values=VALUES
    )
    await db_session.commit()

    assert saved.status == "saved"
    (queued,) = await _queued(db_session, row)
    assert (queued.user_id, queued.payload["work_trigger"]) == (user.id, "credential")
    assert "本人已保存凭证 DEMO_PIN、DEMO_USERNAME" in queued.payload["work_note"]
    assert (await _fresh(db_session, row)).waiting_on["kind"] == "queue"


async def test_a_form_opened_by_the_task_itself_continues_it_only_once(db_session):
    """表单是任务自己那一轮发的：提交后在原会话续接，不另外再排一轮把同一件事做两遍。"""
    bot, row, _, alice, _, _ = await _started(db_session)
    cipher = Cipher(MASTER)
    turn = await _turn(db_session, row)
    turn.status = "running"
    db_session.add(
        ChatSession(
            bot_id=bot.id,
            session_key=turn.session_key,
            relay_session_id=DEMO_RELAY_SESSION,
            backend="claude",
        )
    )
    cap = policy.Capability(
        task_id=turn.id,
        bot_id=bot.id,
        user_id=alice.id,
        origin_kind="chat",
        chat_id=f"work:{row.code}",
        chat_type="single",
        session_key=turn.session_key,
        relay_session_id=DEMO_RELAY_SESSION,
        event_id=turn.inbound_event_id,
        cron_job_id=None,
    )
    form = await credentials.open_request(db_session, cipher, cap, BODY, base_url=BASE_URL)
    turn.status = "succeeded"
    await _settle(db_session, row, bot, turn, "发了表单，等你填", status="success")
    assert (await _fresh(db_session, row)).waiting_on["credential"]["user_id"] == str(alice.id)

    await credentials.submit(db_session, cipher, form.request_id, actor_id=alice.id, values=VALUES)
    await db_session.commit()

    (queued,) = await _queued(db_session, row)
    assert queued.kind == credentials.RESUME_KIND


# ---- 等额度：换了账号就不用等到恢复时间 --------------------------------------------------


async def quota_waiter(session, bot: Bot) -> WorkTask:
    """这位员工手上一件额度用完停下的任务，五小时后才到恢复时间。"""
    row = WorkTask(
        title="整理退货口径",
        status="waiting",
        requester_user_id=bot.created_by,
        principal_user_id=bot.created_by,
        assignee_bot_id=bot.id,
        waiting_on={
            "kind": "retry",
            "reason": "quota",
            "resume_at": (utcnow() + timedelta(hours=5)).isoformat(),
            "human_text": "额度用完了，到恢复时间自动接着做",
        },
    )
    session.add(row)
    await session.commit()
    return row


async def colleague_on(session, bot: Bot, relay_id: uuid.UUID) -> WorkTask:
    """本来就在另一个实例上的同事，手上也有一件等额度的：换的不是他的账号，不该跟着提前。"""
    other = Bot(
        bot_key="demo_colleague",
        platform=bot.platform,
        name="同事",
        created_by=bot.created_by,
        credentials_enc=bot.credentials_enc,
        relay_server_id=relay_id,
        model=bot.model,
        working_dir="/data/skills/demo_colleague",
        system_prompt="你是演示",
        merged_system_prompt="你是演示",
    )
    session.add(other)
    await session.flush()
    return await quota_waiter(session, other)


async def _resume_at(session, row: WorkTask) -> datetime:
    await session.refresh(row)
    assert row.waiting_on["reason"] == "quota"
    return datetime.fromisoformat(row.waiting_on["resume_at"])


async def resumes_now(session, row: WorkTask) -> bool:
    """这件任务是不是已经到了接着做的时间。"""
    return await _resume_at(session, row) <= utcnow()


async def still_waits(session, row: WorkTask) -> bool:
    """照旧等到原来的恢复时间：一件接一件错开提前几秒、几分钟的也不算。"""
    return await _resume_at(session, row) > utcnow() + timedelta(hours=4)


@pytest.fixture
def _no_transfer(monkeypatch: pytest.MonkeyPatch) -> None:
    """搬文件、搬记忆另有用例，这里不连节点。"""

    async def not_configured(*_args: object, **_kwargs: object) -> tuple[str, bool, set]:
        return "not_configured", False, set()

    monkeypatch.setattr(switch_relay, "prepare_switch", not_configured)


@pytest.mark.usefixtures("_no_transfer")
async def test_a_finished_switch_job_brings_tasks_waiting_for_quota_forward(db_engine, db_session):
    (bot,), _, node = await crew(db_session)
    target = await other_relay(db_session, "node-2")
    row, others = (
        await quota_waiter(db_session, bot),
        await colleague_on(db_session, bot, target.id),
    )
    await run(db_engine, node, await manager(db_session))
    # 作业只是排上了，员工还在原来的账号上：照旧等。
    assert await still_waits(db_session, row)

    done = await run_job(db_engine, db_session)
    assert done.result["ok"] is True
    assert await resumes_now(db_session, row)
    assert await still_waits(db_session, others)


async def test_a_switch_job_that_failed_leaves_them_waiting(db_engine, db_session, monkeypatch):
    """没换成：员工还在用完的账号上，提前叫起来只会再撞一次额度。"""

    async def broken(*_args: object, **_kwargs: object) -> None:
        raise switch_relay.SwitchError(502, "目标节点没有响应")

    monkeypatch.setattr(switch_relay, "prepare_switch", broken)
    (bot,), _, node = await crew(db_session)
    await other_relay(db_session, "node-2")
    row = await quota_waiter(db_session, bot)
    await run(db_engine, node, await manager(db_session))
    done = await run_job(db_engine, db_session)
    assert done.result["ok"] is False
    assert await still_waits(db_session, row)


@pytest.mark.usefixtures("_no_transfer")
async def test_an_automatic_rebind_brings_tasks_waiting_for_quota_forward(
    db_engine, db_session, monkeypatch
):
    bot, relay, _, _ = await scene(db_session, monkeypatch)
    spare = await other_relay(db_session, "node-2")
    bot.model = await served_model(db_session)
    await db_session.commit()
    await mirror_ready(db_session, monkeypatch, relay, spare)
    row = await quota_waiter(db_session, bot)
    others = await colleague_on(db_session, bot, spare.id)

    assert await act(db_engine, bot, trigger="limit_hit") == Act("rebound")
    assert await resumes_now(db_session, row)
    assert await still_waits(db_session, others)


# ---- 等发布、等 PR 合并 --------------------------------------------------------------------


# 不为它单独叫醒、跟着下一轮一起说的。
QUIET = "sand 环境发布成功：版本 1.2.3"


@pytest.fixture
def _webhook_on(monkeypatch: pytest.MonkeyPatch) -> None:
    _webhook(monkeypatch)


@pytest.mark.usefixtures("_webhook_on")
async def test_a_live_release_without_the_change_is_not_taken_for_it(db_session, monkeypatch):
    """登记时环境上最新一次成功的发布不包含它的改动（更早的一次倒是包含，后来被退回了；别的环境
    上的也包含）：接着等，等到包含它的那次上线才说。"""
    s = await _stopped(db_session, monkeypatch)
    await _gate(s, ("sand", "sand.yml"), ("prod", "prod.yml"))
    contains = github_hooks._contains
    hub = GitHub(monkeypatch)
    # 包不包含按 GitHub 的比较结果来判断。
    monkeypatch.setattr(github_hooks, "_contains", contains)
    hub.pr(12, WEB_MERGED)

    def released(number: int, sha: str, env: str = "sand") -> dict[str, Any]:
        return {
            "id": number,
            "name": f"Release {env}",
            "path": f".github/workflows/{env}.yml@main",
            "conclusion": "success",
            "head_sha": sha,
            "html_url": f"https://example.com/{number}",
            "updated_at": (utcnow() - timedelta(hours=1)).isoformat(),
        }

    runs = hub.pages[f"/repos/{WEB}/actions/runs"] = {
        "workflow_runs": [
            released(34, WEB_SHA, "prod"),
            released(32, LIVE_SHA),
            released(31, WEB_SHA),
        ]
    }
    compare = f"/repos/{WEB}/compare/{WEB_SHA}...{LIVE_SHA}"
    hub.pages[compare] = {"status": "behind"}
    asked = {"deployed": {"repo": WEB, "environment": "sand", "contains_pr": WEB_PR}}
    out = await _wait(s, asked)
    assert out["ok"] and "happened" not in out
    assert _waiting(s) == [f"deploy:{WEB}:sand:#12"]

    assert await _tick(s, 31 * MINUTE, hub.cfg) == 0
    newer = "e" * 40
    runs["workflow_runs"].insert(0, released(33, newer))
    hub.pages[f"/repos/{WEB}/compare/{WEB_SHA}...{newer}"] = {"status": "ahead"}
    assert await _tick(s, 62 * MINUTE, hub.cfg) == 1
    assert "sand 环境已经跑上了包含 PR #12 的版本（版本 eeeeeeeeeeee" in await _note(s)


@pytest.mark.usefixtures("_webhook_on")
async def test_news_that_arrives_just_as_a_turn_starts_is_told_afterwards(
    db_session, db_engine, monkeypatch
):
    """问 GitHub 的那几秒里有人直接找它、开了一轮：先不打断，等的事和攒着要顺带说的都照旧留着，
    那一轮完了再告诉它。"""
    s = await _stopped(db_session, monkeypatch)
    hub = GitHub(monkeypatch)
    hub.pr(12, OPEN)
    assert (await _wait(s, WAIT_PR))["ok"]
    hub.pr(12, WEB_MERGED)
    github_hooks._queue(s.row, utcnow(), QUIET, quiet=True)
    await s.db.commit()
    before = dict(s.row.waiting_on)
    started: list[int] = []
    read = github_hooks._get

    async def meanwhile(client, token, path: str) -> Any:
        if not started:
            async with make_session_factory(db_engine)() as other:
                turn = await tasks.enqueue(
                    other,
                    tasks.NewTask(
                        bot_id=s.lead.id, kind="chat", session_key=f"work:{s.row.code}", payload={}
                    ),
                )
                assert turn is not None
                turn.status = "running"
                await other.commit()
                started.append(turn.id)
        return await read(client, token, path)

    monkeypatch.setattr(github_hooks, "_get", meanwhile)
    assert await _tick(s, 31 * MINUTE, hub.cfg) == 0
    assert started and (s.row.status, s.row.waiting_on) == ("waiting", before)
    assert await _turns(s.db, s.row) == []

    turn = await s.db.get(Task, started[0], populate_existing=True)
    turn.status = "succeeded"
    await s.db.commit()
    assert await _tick(s, 62 * MINUTE, hub.cfg) == 1
    note = await _note(s)
    assert "合并了（提交 aaaaaaa）" in note and QUIET in note


@pytest.mark.usefixtures("_webhook_on")
@pytest.mark.parametrize("gone", ["employee", "principal", "employee_without_a_lead"])
async def test_news_an_ordinary_employee_cannot_be_told_waits_for_a_person(
    db_session, monkeypatch, gone: str
):
    """派给普通员工的事，等到了却叫不起它：写明在等谁、为什么；能叫起来了再把这句话交给它。"""
    s = await _stopped(db_session, monkeypatch)
    turn = await _employee_in_a_turn(s)
    assert (await _wait(s, WAIT_PR, drop_ci=True))["ok"]
    await _ends(s, turn, "等那个 PR 合并。")
    github_hooks._queue(s.row, utcnow(), QUIET, quiet=True)
    owner_id = s.row.requester_user_id or s.row.principal_user_id
    if gone == "employee_without_a_lead":
        # 直接派给他的，上面没有调度员牵头。
        s.row.parent_id = s.row.root_id = None
    if gone != "principal":
        s.lead.enabled = False
    else:
        s.row.requester_user_id, s.row.principal_user_id = s.alice.id, s.bob.id
        owner_id, s.bob.status = s.alice.id, "disabled"
    await _web_pr(s, "closed", WEB_MERGED)
    assert await _tick(s) == 0
    why = f"{s.row.code} 的代表人已停用" if gone == "principal" else "执行员工已停用"
    assert s.row.status == "waiting"
    assert s.row.waiting_on == {
        "kind": "human",
        "user_id": str(owner_id),
        "human_text": f"等的事有结果了，没能交回：{why}",
    }

    s.lead.enabled, s.bob.status = True, "active"
    await s.db.commit()
    assert await _tick(s, 5 * MINUTE) == 1
    note = await _note(s)
    assert "合并了（提交 aaaaaaa）" in note and QUIET in note


@pytest.mark.usefixtures("_webhook_on")
async def test_what_else_it_waits_for_is_kept_when_news_cannot_be_told(db_session, monkeypatch):
    """两样里等到一样、又交不回去：另一样照旧等着，不改成等人处理。"""
    s = await _stopped(db_session, monkeypatch)
    turn = await _employee_in_a_turn(s)
    other = {"pr_merged": f"https://github.com/{WEB}/pull/13"}
    assert (await _wait(s, WAIT_PR, other, drop_ci=True))["ok"]
    await _ends(s, turn, "等那两个 PR 合并。")
    s.lead.enabled = False
    await _web_pr(s, "closed", WEB_MERGED)
    assert await _tick(s) == 0
    assert (s.row.status, s.row.waiting_on["kind"]) == ("waiting", "task")
    assert _waiting(s) == [f"pr:{WEB}#13"] and waits.current(s.row)["events"]
