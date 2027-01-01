"""后台阶段续出的内容：发出去和写下来之前抹掉凭据；最后一段不丢、过长截断；节点没了就收尾。"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.chat import background_runs
from coreman.core.crypto import Cipher
from coreman.core.db.models import BackgroundRun, ChatLog, OutboxItem, RuntimeNode, Task
from coreman.core.runtime_nodes.transport import ONLINE_SECONDS
from coreman.runtime.worker.background_watch import REPLY_CHARS, BackgroundWatchHandler
from tests.fakes.fake_relay import DONE, _text
from tests.integration.test_background_runs import (
    LiveRelay,
    bg_task,
    feishu_bot,
    make_run,
    outbox_items,
    runtime,
    system_task,
)
from tests.integration.worker_helpers import MASTER, build_ctx

# 不像任何常见令牌的格式：只有取回本轮凭据清单才认得出来。
CREDENTIAL = "plain-demo-value-20391"


async def running(session: AsyncSession, **values: Any) -> tuple[BackgroundRun, Task]:
    """一段正在跑的后台阶段（开工那一轮用过 `CREDENTIAL`），观察任务已认领。"""
    bot, relay_row = await feishu_bot(session)
    run = await make_run(session, bot, relay_row)
    run.secrets_enc = background_runs.seal_secrets(Cipher(MASTER), run, {CREDENTIAL})
    for name, value in values.items():
        setattr(run, name, value)
    await session.commit()
    task = await system_task(session, bot, background_runs.WATCH_KIND, {"run_id": run.id})
    return run, task


async def watch(engine: AsyncEngine, session: AsyncSession, task: Task, relay: LiveRelay) -> None:
    ctx = build_ctx(engine, task, relay_client_factory=relay.client)
    await BackgroundWatchHandler(reconnect=(0.01,)).run(ctx)


async def replies(session: AsyncSession) -> list[str]:
    return [i.payload["markdown"] for i in await outbox_items(session) if "markdown" in i.payload]


def ended(state: str = "finished", *items: dict[str, Any]) -> str:
    return runtime({"background_end": {"state": state, "tasks": list(items)}})


# ---- 凭据 ------------------------------------------------------------------------


@pytest.mark.parametrize("silent", [False, True])
async def test_credentials_in_background_output_are_hidden_everywhere(
    db_engine: AsyncEngine, db_session: AsyncSession, silent: bool
) -> None:
    run, task = await running(db_session, silent=silent)
    leaky = {"description": f"用 {CREDENTIAL} 登录"}
    relay = LiveRelay(
        attaches=[
            [
                runtime({"background_tasks": [bg_task("a", "completed", **leaky), bg_task("b")]}),
                # 凭据恰好断在两段增量之间。
                _text("登录成功，用的是 plain-demo-"),
                _text("value-20391，已处理 3 单"),
                runtime({"turn_end": {"merged": False}}),
                ended("finished", bg_task("b", "completed", **leaky)),
                DONE,
            ]
        ]
    )
    await watch(db_engine, db_session, task, relay)
    await db_session.refresh(run)
    assert run.state == "finished"
    # 群里的回复、开工那一轮的卡片。
    sent = json.dumps([i.payload for i in await outbox_items(db_session)], ensure_ascii=False)
    assert CREDENTIAL not in sent
    # 留在库里的：任务进展、交回任务的结果、会话记录。
    log = await db_session.scalar(select(ChatLog).where(ChatLog.task_id == task.id))
    assert log is not None and log.response_content is not None
    kept = json.dumps([run.tasks, run.result_text, log.response_content], ensure_ascii=False)
    assert CREDENTIAL not in kept
    # 只抹掉凭据，其余内容照给。
    body = (run.result_text or "") if silent else (await replies(db_session))[0]
    assert "登录成功，用的是 " in body and "，已处理 3 单" in body
    assert [item["description"].startswith("用 ") for item in run.tasks] == [True, True]


@pytest.mark.parametrize("private", [False, True])
async def test_background_output_is_as_private_as_the_turn_that_started_it(
    db_engine: AsyncEngine, db_session: AsyncSession, private: bool
) -> None:
    run, task = await running(db_session)
    origin = Task(
        bot_id=run.bot_id,
        kind="chat",
        session_key="oc_chat",
        status="succeeded",
        payload={"solo_group": True} if private else {},
    )
    db_session.add(origin)
    await db_session.flush()
    run.origin_task_id = origin.id
    await db_session.commit()
    relay = LiveRelay(
        attaches=[[_text("已处理 3 单"), runtime({"turn_end": {"merged": False}}), ended(), DONE]]
    )
    await watch(db_engine, db_session, task, relay)
    log = await db_session.scalar(select(ChatLog).where(ChatLog.task_id == task.id))
    assert log is not None and "已处理 3 单" in (log.response_content or "")
    assert log.private is private


# ---- 最后一段、过长 ----------------------------------------------------------------


async def test_text_still_open_when_the_phase_ends_is_delivered_once(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """进程中途没了：节点直接发结束帧，前面没有回合结束，已经写出来的正文不能丢。

    之前那个回合已经发过，不再跟着这一段重发。
    """
    run, task = await running(db_session)
    relay = LiveRelay(
        attaches=[
            [
                _text("先看完了需求"),
                runtime({"turn_end": {}}),
                _text("已经改完 2 个文件，还差测试"),
                ended("failed", bg_task("a")),
                DONE,
            ]
        ]
    )
    await watch(db_engine, db_session, task, relay)
    await db_session.refresh(run)
    assert run.state == "lost" and run.turns == 2
    said = await replies(db_session)
    assert [text for text in said if "先看完了需求" in text] == said[:1]
    assert [text for text in said if "已经改完 2 个文件，还差测试" in text] == said[1:2]
    log = await db_session.scalar(select(ChatLog).where(ChatLog.task_id == task.id))
    assert log is not None and "还差测试" in (log.response_content or "")


@pytest.mark.parametrize("extra", [0, 1])
async def test_a_reply_that_is_too_long_is_cut_and_says_so(
    db_engine: AsyncEngine, db_session: AsyncSession, extra: int
) -> None:
    _, task = await running(db_session)
    written = "长" * (REPLY_CHARS - 1 + extra) + "尾"
    relay = LiveRelay(attaches=[[_text(written), runtime({"turn_end": {}}), ended(), DONE]])
    await watch(db_engine, db_session, task, relay)
    [text] = await replies(db_session)
    assert ("内容较长已截断" in text) == bool(extra) and ("尾" in text) == (not extra)
    assert text.count("长" * 100) == REPLY_CHARS // 100 - (0 if extra else 1)


# ---- 节点没了 --------------------------------------------------------------------


@pytest.mark.parametrize("gone", ["disabled", "offline_too_long"])
async def test_a_background_phase_is_lost_as_soon_as_its_node_is_gone(
    db_engine: AsyncEngine, db_session: AsyncSession, gone: str
) -> None:
    run, task = await running(db_session)
    node = await db_session.get(RuntimeNode, run.node_id)
    assert node is not None
    if gone == "disabled":
        # 刚停用：心跳还是新的，不能等它过期。
        node.is_active = False
    else:
        node.heartbeat_at = datetime.now(UTC) - timedelta(
            seconds=background_runs.LOST_GRACE_SECONDS + 5
        )
    await db_session.commit()
    relay = LiveRelay(attaches=[(503, "unavailable")] * 3)
    await watch(db_engine, db_session, task, relay)
    # 第一次连不上就收尾，不接着重连。
    assert len(relay.bodies("/live/attach")) == 1
    await db_session.refresh(run)
    assert run.state == "lost"
    [notice] = await db_session.scalars(
        select(OutboxItem).where(OutboxItem.dedupe_key == f"bg-end:{run.id}")
    )
    assert notice.payload["markdown"].startswith("❌ 后台任务因运行节点中断而停止")


@pytest.mark.parametrize("seconds_ago", [0, ONLINE_SECONDS + 15])
async def test_a_short_outage_of_the_node_is_waited_out(
    db_engine: AsyncEngine, db_session: AsyncSession, seconds_ago: int
) -> None:
    run, task = await running(db_session)
    node = await db_session.get(RuntimeNode, run.node_id)
    assert node is not None
    node.heartbeat_at = datetime.now(UTC) - timedelta(seconds=seconds_ago)
    await db_session.commit()
    relay = LiveRelay(
        attaches=[
            (503, "unavailable"),
            [_text("都做完了"), runtime({"turn_end": {}}), ended(), DONE],
        ]
    )
    await watch(db_engine, db_session, task, relay)
    await db_session.refresh(run)
    assert run.state == "finished"
    [text] = await replies(db_session)
    assert "都做完了" in text
