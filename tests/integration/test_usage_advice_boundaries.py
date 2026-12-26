"""「给我的建议」：内容只送到公用且有余量的运行时，只分析本人自己说的话；没生成出来、没有通知
渠道时怎么收尾，通知用本人的语言。"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core import usage_advice
from coreman.core.assistants.kinds import BOT_HELP_KIND
from coreman.core.db.models import (
    Bot,
    ChatLog,
    InboundEvent,
    OutboxItem,
    PlatformApp,
    RelayServer,
    Task,
    UsageAdvice,
    User,
    UserIdentity,
)
from coreman.core.kb import rounds
from tests.fakes.runtime_node import add_node_relay
from tests.integration.assistant_helpers import into_assistant
from tests.integration.test_usage_advice import (  # noqa: F401  fixture
    REPORT,
    model,
    run,
    seed,
)

LINK = "https://example.com/my-advice"


async def ask_for_advice(session: AsyncSession, **values: Any) -> User:
    user = await seed(session, **values)
    session.add(UsageAdvice(user_id=user.id))
    await session.commit()
    return user


async def result(session: AsyncSession) -> UsageAdvice:
    row = await session.scalar(select(UsageAdvice).execution_options(populate_existing=True))
    assert row is not None
    return row


async def notices(session: AsyncSession) -> list[str]:
    return [item.payload["content"] for item in await session.scalars(select(OutboxItem))]


@pytest.mark.parametrize(
    "why",
    [
        {"visibility": "private"},
        {"visibility": "admins"},
        {"assistant_pool": True},
        {"health_status": "down"},
        {"health_status": "unknown"},
        {"is_active": False},
        # 额度：7 天或 5 小时任一个快用完都不用。
        {"rate_limit_7d_used_pct": 99},
        {"rate_limit_5h_used_pct": 99},
    ],
    ids=lambda why: "-".join(map(str, *why.items())),
)
async def test_content_is_only_sent_to_a_shared_runtime_with_quota_left(
    db_session,
    db_engine,
    model,  # noqa: F811
    why,
) -> None:
    await ask_for_advice(db_session)
    # 唯一的 Claude 运行时不合适：宁可不生成，也不把对话内容送过去。
    await db_session.execute(update(RelayServer).values(**why))
    await db_session.commit()
    assert await run(db_engine) == "failed"
    assert (await result(db_session)).error == "no_runtime" and model["calls"] == []

    # 有合适的就用合适的，哪怕它排在后面（Codex 排在 Claude 后面，用得也更多）。
    shared = await add_node_relay(
        db_session,
        name="shared",
        provider="codex",
        health_status="healthy",
        rate_limit_7d_used_pct=60,
    )
    await db_session.commit()
    backend = await usage_advice.pick(db_session, datetime.now(UTC))
    assert backend is not None and backend.relay.id == shared.id


async def test_a_quota_window_that_already_reset_does_not_count(db_session, model) -> None:  # noqa: F811
    now = datetime.now(UTC)
    relay = await add_node_relay(
        db_session,
        health_status="healthy",
        rate_limit_7d_used_pct=99,
        rate_limit_7d_resets_at=now - timedelta(minutes=1),
    )
    backend = await usage_advice.pick(db_session, now)
    assert backend is not None and backend.relay.id == relay.id


async def _platform_turns(session: AsyncSession, user: User) -> None:
    """记在本人名下、但不是他对普通员工说的话：平台代发的几种，以及他和个人助理的对话。"""
    demo = await session.scalar(select(Bot).where(Bot.bot_key == "demo"))
    assert demo is not None
    helper = Bot(
        bot_key="helper",
        name="助理",
        platform="feishu",
        credentials_enc="x",
        working_dir="/srv/helper",
        created_by=user.id,
        model="claude-opus-5-6",
    )
    session.add(helper)
    await session.flush()

    async def said(text: str, *, msg_id: str | None = None, **values: Any) -> None:
        task_id = None
        if msg_id is not None:
            event = InboundEvent(
                bot_id=demo.id,
                platform="feishu",
                platform_msg_id=msg_id,
                kind="message",
                chat_type="single",
                chat_id="c",
                payload={},
                reply_context={},
            )
            session.add(event)
            await session.flush()
            task = Task(bot_id=demo.id, kind="chat", inbound_event_id=event.id, payload={})
            session.add(task)
            await session.flush()
            task_id = task.id
        session.add(
            ChatLog(
                **{
                    "bot_id": demo.id,
                    "bot_key": "demo",
                    "platform": "feishu",
                    "user_id": user.id,
                    "chat_type": "single",
                    "chat_id": "c",
                    "message_type": "text",
                    "message_content": text,
                    "response_content": "回复",
                    "status": "success",
                    "latency_ms": 1000,
                    "request_at": datetime.now(UTC) - timedelta(minutes=5),
                    "task_id": task_id,
                    **values,
                }
            )
        )

    await said("和助理说的", bot_id=helper.id, bot_key="helper")
    await said("助理代为求助", message_type=BOT_HELP_KIND)
    await said("业务系统发起的", msg_id=f"api:{uuid.uuid4()}")
    await said("任务平台发起的", msg_id="work:7:1:start")
    await said("还在执行的", status="running")
    # 有入站消息的普通一轮照常算。
    await said("亲口说的", msg_id="om_1")
    await session.commit()
    # 写完再改成助理：之后写的会封存成密文，内容里就认不出这一句了。
    await into_assistant(session, helper, user)


async def test_only_what_the_member_said_to_regular_bots_is_analysed(
    db_session,
    db_engine,
    model,  # noqa: F811
) -> None:
    user = await ask_for_advice(db_session)
    await _platform_turns(db_session, user)
    assert await run(db_engine) == "done"
    (call,) = model["calls"]
    assert "亲口说的" in call["content"]
    for hidden in (
        "和助理说的",
        "助理代为求助",
        "业务系统发起的",
        "任务平台发起的",
        "还在执行的",
    ):
        assert hidden not in call["content"]
    assert (await result(db_session)).stats["messages"] == 13


async def test_platform_turns_do_not_count_towards_the_minimum(
    db_session,
    db_engine,
    model,  # noqa: F811
) -> None:
    """自己只说了 9 句（差一句够数），平台代发的再多也不生成。"""
    user = await ask_for_advice(db_session, count=8)
    await _platform_turns(db_session, user)
    assert not await usage_advice.enough(db_session, user.id, datetime.now(UTC))
    assert await run(db_engine) == "failed"
    assert (await result(db_session)).error == "not_enough" and model["calls"] == []


FAILED = {
    "zh": "【给我的建议】这次没有生成出来，可以重试：",
    "ja": "【私へのアドバイス】生成できませんでした。再試行：",
    "en": "[My advice]It could not be generated. Retry:",
}
DONE = {
    "zh": ("【给我的建议】", "可以先改这几点：", "完整建议："),
    "ja": ("【私へのアドバイス】", "まず改善したい点：", "全文："),
    "en": ("[My advice]", "Start with:", "Full advice:"),
}
LANGUAGE = {"zh": "简体中文", "ja": "日本語", "en": "English"}


@pytest.mark.parametrize("locale", ["zh", "ja", "en"])
async def test_two_bad_outputs_fail_and_the_member_is_told(
    db_session,
    db_engine,
    model,  # noqa: F811
    locale,
) -> None:
    user = await ask_for_advice(db_session)
    user.locale = locale
    await db_session.commit()
    model["outputs"] = ["不是 JSON", "{}"]
    assert await run(db_engine) == "failed"
    row = await result(db_session)
    assert (row.status, row.error, row.report) == ("failed", "failed", None)
    assert row.finished_at is not None and len(model["calls"]) == 2
    assert await notices(db_session) == [f"{FAILED[locale]}{LINK}"]


@pytest.mark.parametrize("error", [rounds.RoundError("节点不可达"), RuntimeError("没料到的错误")])
async def test_a_crashed_round_ends_as_failed_and_the_member_is_told(
    db_session,
    db_engine,
    model,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    error,
) -> None:
    await ask_for_advice(db_session)

    async def broken(backend: Any, **kwargs: Any) -> str:
        raise error

    monkeypatch.setattr(rounds, "run_round", broken)
    assert await run(db_engine) == "failed"
    row = await result(db_session)
    assert (row.status, row.error, row.report) == ("failed", "failed", None)
    assert await notices(db_session) == [f"{FAILED['zh']}{LINK}"]


async def test_a_node_error_is_retried_once_before_giving_up(
    db_session,
    db_engine,
    model,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await ask_for_advice(db_session)
    answer, failures = rounds.run_round, [rounds.RoundError("节点不可达")]

    async def flaky(backend: Any, **kwargs: Any) -> str:
        if failures:
            raise failures.pop()
        return await answer(backend, **kwargs)

    monkeypatch.setattr(rounds, "run_round", flaky)
    assert await run(db_engine) == "done"
    assert (await result(db_session)).report == REPORT


@pytest.mark.parametrize("locale", ["zh", "ja", "en"])
async def test_finished_advice_is_written_and_announced_in_the_members_language(
    db_session,
    db_engine,
    model,  # noqa: F811
    locale,
) -> None:
    user = await ask_for_advice(db_session)
    user.locale = locale
    await db_session.commit()
    many = {
        **REPORT,
        "improvements": [{**REPORT["improvements"][0], "title": f"第{n}点"} for n in range(1, 5)],
    }
    model["outputs"] = [json.dumps(many, ensure_ascii=False)]
    assert await run(db_engine) == "done"
    assert f"全部内容用{LANGUAGE[locale]}写" in model["calls"][0]["system_prompt"]
    title, first, full = DONE[locale]
    # 只列最值得改的三点，其余点进去看。
    assert await notices(db_session) == [
        f"{title}{REPORT['summary']}\n\n{first}\n1. 第1点\n2. 第2点\n3. 第3点\n\n{full}{LINK}"
    ]


async def _no_app(session: AsyncSession) -> None:
    await session.delete(await session.scalar(select(PlatformApp)))


async def _no_identity(session: AsyncSession) -> None:
    await session.delete(await session.scalar(select(UserIdentity)))


async def _only_someone_elses_identity(session: AsyncSession) -> None:
    """平台上只认得另一位同事：本人的建议不能发到他那里去。"""
    other = await session.scalar(select(User).where(User.login_name == "zhou"))
    assert other is not None
    await session.execute(update(UserIdentity).values(user_id=other.id))


async def _app_disabled(session: AsyncSession) -> None:
    await session.execute(update(PlatformApp).values(enabled=False))


async def _app_cannot_notify(session: AsyncSession) -> None:
    await session.execute(update(PlatformApp).values(capabilities=["login"]))


@pytest.mark.parametrize(
    "change",
    [_no_app, _no_identity, _only_someone_elses_identity, _app_disabled, _app_cannot_notify],
)
async def test_advice_is_saved_when_the_member_cannot_be_notified(
    db_session,
    db_engine: AsyncEngine,
    model,  # noqa: F811
    change,
) -> None:
    """没配通知应用、用本地账号登录的成员：收不到消息，但建议照样存下来，页面上看得到。"""
    await ask_for_advice(db_session)
    await change(db_session)
    await db_session.commit()
    assert await run(db_engine) == "done"
    row = await result(db_session)
    assert row.status == "done" and row.report == REPORT and row.error is None
    assert await notices(db_session) == []
    assert await run(db_engine) is None and len(model["calls"]) == 1
