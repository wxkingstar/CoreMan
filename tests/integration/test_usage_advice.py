"""「给我的建议」：取数、生成、通知本人，以及只有本人能看的接口；模型和节点都用假的。"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select

from coreman.core import usage_advice
from coreman.core.db.models import (
    Bot,
    ChatLog,
    OutboxItem,
    PlatformApp,
    UsageAdvice,
    User,
    UserIdentity,
)
from coreman.core.db.session import make_session_factory
from coreman.core.kb import rounds
from coreman.core.relay.models import default_model, load_catalog
from coreman.core.usage_advice import Turn
from tests.fakes.runtime_node import add_node_relay

NOW = datetime(2026, 12, 23, 8, 0, tzinfo=UTC)
REPORT = {
    "headline": "目标一次说清，少来回几轮",
    "summary": "常用来查数据。",
    "strengths": [{"title": "范围清楚", "detail": "说了全部页面"}],
    "improvements": [
        {
            "title": "一次说清",
            "detail": "改了很多轮",
            "said": ["改短点", "再改"],
            "try_this": "目标：……",
        }
    ],
    "opportunities": [],
}


def turn(minute: float, ask: str, session: str = "a", seconds: float = 10) -> Turn:
    at = NOW + timedelta(minutes=minute)
    return Turn(at, f"员工{session}", "single", session, ask, "好了", seconds)


def test_card_continuations_are_not_counted_as_instructions() -> None:
    rows = [turn(0, "改价格"), turn(1, "改价格"), turn(2, "改价格", "b"), turn(3, "完成了吗")]
    asks = [(row.session, row.ask) for row in usage_advice.human_turns(rows)]
    assert asks == [("a", "改价格"), ("b", "改价格"), ("a", "完成了吗")]


def test_segments_split_by_session_and_gap() -> None:
    rows = [turn(0, "1"), turn(1, "x", "b"), turn(5, "2"), turn(20, "3")]
    assert [[t.ask for t in part] for part in usage_advice.segments(rows)] == [
        ["1", "2"],
        ["x"],
        ["3"],
    ]


def test_stats() -> None:
    rows = [turn(n, str(n)) for n in range(12)] + [turn(100, "长活", seconds=400)]
    stats = usage_advice.stats_of(rows, tasks=2, schedules=1)
    assert (stats["messages"], stats["longest_segment"], stats["long_runs"]) == (13, 12, 1)
    assert stats["long_segment_share"] == round(12 / 13, 3)


def test_daily_covers_the_whole_window() -> None:
    rows = [turn(-60 * 24 * 3, "1"), turn(-60 * 24 * 3 + 5, "2"), turn(-300, "3"), turn(0, "4")]
    days = usage_advice.daily(rows, NOW)
    assert (len(days), days[0]["day"], days[-1]["day"]) == (15, "2026-12-09", "2026-12-23")
    assert {d["day"]: d["segments"] for d in days if d["segments"]} == {
        "2026-12-20": [2],
        "2026-12-23": [1, 1],
    }


@pytest.mark.parametrize("count", [1, 2, 7, 77, 400])
def test_material_stays_within_limit_and_keeps_whole_segments(count: int) -> None:
    rows = [turn(n * 30, f"第{n}件 " + "字" * 200) for n in range(count)]
    stats = usage_advice.stats_of(rows, tasks=0, schedules=0)
    text = usage_advice.material(rows, stats, limit=5000)
    assert 0 < text.count("\n## ") <= count
    assert text.count("\n## ") == text.count("AI 回复结尾")
    assert len(text) < 6500


def test_material_removes_secrets() -> None:
    rows = [turn(0, "用 ghp_" + "a" * 36 + " 登录")]
    text = usage_advice.material(rows, usage_advice.stats_of(rows, tasks=0, schedules=0))
    assert "ghp_" not in text and "[REDACTED]" in text


def test_parse() -> None:
    body = json.dumps(REPORT, ensure_ascii=False)
    assert usage_advice.parse(f"```json\n{body}\n```").summary == "常用来查数据。"
    for bad in ("没有", "{}", body.replace("一次说清", "")):
        with pytest.raises(ValueError):
            usage_advice.parse(bad)


async def seed(session: Any, *, count: int = 12) -> User:
    user = User(login_name="lin", display_name="小林", source="manual", status="active")
    other = User(login_name="zhou", display_name="小周", source="manual", status="active")
    session.add_all([user, other])
    await session.flush()
    relay = await add_node_relay(session, health_status="healthy")
    bot = Bot(
        bot_key="demo",
        name="演示员工",
        platform="feishu",
        credentials_enc="x",
        working_dir="/srv/demo",
        created_by=other.id,
        relay_server_id=relay.id,
        model="claude-opus-5-6",
    )
    app = PlatformApp(
        platform="feishu", name="通知", secret_enc="x", capabilities=["notify"], enabled=True
    )
    session.add_all([bot, app])
    session.add(UserIdentity(user_id=user.id, platform="feishu", platform_user_id="ou_lin"))
    await session.flush()

    def log(n: int, text: str, **values: Any) -> ChatLog:
        return ChatLog(
            **{
                "bot_id": bot.id,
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
                "request_at": datetime.now(UTC) - timedelta(hours=1, minutes=-n),
                **values,
            }
        )

    session.add_all([log(n, f"第 {n} 件") for n in range(count)])
    session.add_all(
        [
            log(20, "私密内容", private=True),
            log(21, "别人说的", user_id=other.id),
            log(22, "开始处理任务 T-1：标题"),
            log(23, "定时内容", chat_type="cron"),
            log(24, "很久以前", request_at=datetime.now(UTC) - timedelta(days=20)),
            log(25, "已删除的员工", bot_id=uuid.uuid4()),
        ]
    )
    await session.commit()
    return user


@pytest.fixture
def model(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    state: dict[str, Any] = {"outputs": [json.dumps(REPORT, ensure_ascii=False)], "calls": []}

    async def run_round(backend: Any, **kwargs: Any) -> str:
        state["calls"].append(kwargs)
        return state["outputs"].pop(0)

    async def can_purge(relay: Any) -> bool:
        return state.get("purge", True)

    monkeypatch.setattr(rounds, "run_round", run_round)
    monkeypatch.setattr(rounds, "can_purge", can_purge)
    return state


async def run(engine: Any) -> str | None:
    return await usage_advice.run_one(
        make_session_factory(engine), "https://example.com/", datetime.now(UTC)
    )


async def test_generates_from_own_conversations_and_notifies(db_session, db_engine, model) -> None:
    user = await seed(db_session)
    db_session.add(UsageAdvice(user_id=user.id))
    await db_session.commit()
    model["outputs"].insert(0, "不是 JSON")

    assert await run(db_engine) == "done"
    assert await run(db_engine) is None

    row = await db_session.scalar(select(UsageAdvice))
    assert row.report == REPORT and row.stats["messages"] == 12
    assert sum(sum(day["segments"]) for day in row.stats["daily"]) == 12
    assert len(model["calls"]) == 2 and model["calls"][0]["purge"] is True
    content = model["calls"][0]["content"]
    assert "第 11 件" in content
    for hidden in ("私密内容", "别人说的", "开始处理任务", "定时内容", "很久以前", "已删除"):
        assert hidden not in content
    item = await db_session.scalar(select(OutboxItem))
    assert item.target["platform_user_id"] == "ou_lin"
    assert "一次说清" in item.payload["content"]
    assert item.payload["content"].endswith("https://example.com/my-advice")


async def test_no_runtime_that_can_purge_fails_without_sending_content(
    db_session, db_engine, model
) -> None:
    user = await seed(db_session)
    db_session.add(UsageAdvice(user_id=user.id))
    await db_session.commit()
    model["purge"] = False
    assert await run(db_engine) == "failed"
    row = await db_session.scalar(select(UsageAdvice))
    assert (row.error, row.report, model["calls"]) == ("no_runtime", None, [])


async def test_interrupted_run_is_retried_then_failed(db_session, db_engine, model) -> None:
    user = await seed(db_session)
    old = datetime.now(UTC) - timedelta(hours=1)
    row = UsageAdvice(user_id=user.id, status="running", attempts=1, started_at=old)
    db_session.add(row)
    await db_session.commit()
    assert await run(db_engine) == "done"

    db_session.add(UsageAdvice(user_id=user.id, status="running", attempts=2, started_at=old))
    await db_session.commit()
    assert await run(db_engine) is None
    statuses = await db_session.scalars(select(UsageAdvice.status).order_by(UsageAdvice.id))
    assert list(statuses) == ["done", "failed"]


async def test_prefers_a_claude_runtime_that_has_the_default_model(db_session, model) -> None:
    now = datetime.now(UTC)
    catalog = await load_catalog(db_session)
    default = default_model("claude", catalog)
    other = next(
        r.model for r in catalog if r.provider == "claude" and not r.retired and r.model != default
    )

    async def relay(name: str, used: int, **values: Any) -> Any:
        return await add_node_relay(
            db_session, name=name, health_status="healthy", rate_limit_7d_used_pct=used, **values
        )

    await relay("codex", 0, provider="codex")
    limited = await relay("a", 1, supported_models_mode="restricted", supported_models=[other])
    backend = await usage_advice.pick(db_session, now)
    assert backend is not None and (backend.relay.id, backend.model) == (limited.id, other)

    # 用得多一些，但能用默认模型的那台优先。
    full = await relay("b", 40)
    backend = await usage_advice.pick(db_session, now)
    assert backend is not None and (backend.relay.id, backend.model) == (full.id, default)


async def test_selects_an_opencode_runtime_when_claude_and_codex_are_absent(
    db_session, model
) -> None:
    opencode = await add_node_relay(
        db_session, name="oc", provider="opencode", health_status="healthy"
    )
    backend = await usage_advice.pick(db_session, datetime.now(UTC))
    catalog = await load_catalog(db_session)
    assert backend is not None
    assert (backend.relay.id, backend.provider, backend.model) == (
        opencode.id,
        "opencode",
        default_model("opencode", catalog),
    )


async def test_opencode_ranks_after_claude_and_codex(db_session, model) -> None:
    now = datetime.now(UTC)
    opencode = await add_node_relay(
        db_session,
        name="oc",
        provider="opencode",
        health_status="healthy",
        rate_limit_7d_used_pct=0,
    )
    codex = await add_node_relay(
        db_session,
        name="cx",
        provider="codex",
        health_status="healthy",
        rate_limit_7d_used_pct=50,
    )
    claude = await add_node_relay(
        db_session,
        name="cl",
        provider="claude",
        health_status="healthy",
        rate_limit_7d_used_pct=60,
    )
    backend = await usage_advice.pick(db_session, now)
    assert backend is not None and backend.relay.id == claude.id
    claude.health_status = "down"
    await db_session.commit()
    backend = await usage_advice.pick(db_session, now)
    assert backend is not None and backend.relay.id == codex.id
    codex.health_status = "down"
    await db_session.commit()
    backend = await usage_advice.pick(db_session, now)
    assert backend is not None and backend.relay.id == opencode.id


async def test_opencode_that_cannot_purge_is_not_selected(db_session, model) -> None:
    await add_node_relay(db_session, name="oc", provider="opencode", health_status="healthy")
    model["purge"] = False
    assert await usage_advice.pick(db_session, datetime.now(UTC)) is None
