"""知识库的一次运行遇到不顺：一轮没跑完、答非所问、额度或时间用尽、后端不能用；以及每周汇总。"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncEngine

from coreman.core.bots import rules_backup
from coreman.core.db.models import Bot, KnowledgeItem, KnowledgeRun, RelayServer
from coreman.core.db.session import make_session_factory
from coreman.core.kb import extract, notify, rounds, runner, wiki
from coreman.core.relay import probe
from coreman.core.relay.client import RelayError
from coreman.core.relay.sse import FinishEvent, RateLimitEvent, RelayErrorEvent, TextDelta
from tests.fakes.runtime_node import add_node_relay
from tests.integration.test_kb_runner import (
    ALPHA_DIR,
    LEAD_DIR,
    NOW,
    Model,
    items,
    model,  # noqa: F401 假的模型
    node,  # noqa: F401 假的节点
    notices,
    over_quota,
    seed,
    seed_admins,
)

DAY = timedelta(days=1)


async def change_relays(engine: AsyncEngine, provider: str, **values: Any) -> None:
    async with make_session_factory(engine)() as session:
        await session.execute(
            update(RelayServer).where(RelayServer.model_provider == provider).values(**values)
        )
        await session.commit()


async def quota_back(engine: AsyncEngine) -> None:
    for provider in rounds.PROVIDERS:
        await change_relays(engine, provider, rate_limit_7d_used_pct=Decimal(10))


async def last_run(engine: AsyncEngine) -> KnowledgeRun:
    async with make_session_factory(engine)() as session:
        return (
            await session.execute(select(KnowledgeRun).order_by(KnowledgeRun.id.desc()).limit(1))
        ).scalar_one()


# ---------------------------------------------------------------- 一轮模型调用


class Stream:
    """假的运行时客户端：依次吐出事件；遇到异常就抛，遇到函数就等它（连上了但再没动静）。"""

    def __init__(self, *script: Any) -> None:
        self.script = script
        self.closed = False

    async def chat_stream(self, request: Any, *, total_timeout: float) -> Any:
        for step in self.script:
            if isinstance(step, Exception):
                raise step
            if callable(step):
                await step()
                continue
            yield step

    async def aclose(self) -> None:
        self.closed = True


async def silence() -> None:
    await asyncio.Event().wait()


# 整轮的时限是 limit_seconds 再加 30 秒余量；取负数让它立刻到点，不用真的等。
AT_ONCE = -29.98


@pytest.mark.parametrize(
    ("script", "reason", "limit_seconds"),
    [
        ([RelayErrorEvent("额度用完"), FinishEvent("stop")], "运行时报错：额度用完", 5.0),
        ([RelayError("node_offline")], "node_offline", 5.0),
        ([silence], "运行超时", AT_ONCE),
        # 流断了，没有收到结束事件。
        ([], "这一轮没有正常结束", 5.0),
        # 收到了结束事件，但不是正常结束。
        ([FinishEvent("length")], "这一轮没有正常结束", 5.0),
        (
            [TextDelta("长" * rounds.OUTPUT_LIMIT), FinishEvent("stop")],
            "输出超过上限",
            5.0,
        ),
    ],
    ids=["error-event", "disconnected", "timeout", "cut-off", "length", "too-long"],
)
async def test_a_round_that_did_not_finish_is_never_taken_as_a_result(
    db_engine: AsyncEngine,
    node,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    script: list[Any],
    reason: str,
    limit_seconds: float,
) -> None:
    factory = make_session_factory(db_engine)
    async with factory() as session:
        relay = await add_node_relay(session, health_status="healthy")
        await session.commit()
        relay_id = relay.id
    resets = (datetime.now(UTC) + timedelta(days=2)).isoformat()
    limits = {"seven_day": {"used_percentage": 96, "resets_at": resets}}
    # 出错之前已经说了半截话，也带回了额度。
    stream = Stream(RateLimitEvent(limits), TextDelta("半截"), *script)
    monkeypatch.setattr(probe, "make_client", lambda relay: stream)

    with pytest.raises(rounds.RoundError) as failed:
        await asyncio.wait_for(
            rounds.run_round(
                rounds.Backend(relay=relay, provider="claude", model="m"),
                system_prompt="s",
                content="c",
                working_dir="w",
                max_turns=1,
                limit_seconds=limit_seconds,
                factory=factory,
                purge=True,
            ),
            timeout=5,
        )

    assert str(failed.value) == reason
    # 没跑完也一样收尾：连接关掉、用掉的额度记上、节点上的会话记录删掉。
    assert stream.closed and len(node.purged) == 1
    async with factory() as session:
        saved = await session.get(RelayServer, relay_id)
        assert saved is not None and saved.rate_limit_7d_used_pct == Decimal(96)


async def test_a_round_that_fails_once_is_tried_again(
    db_engine: AsyncEngine,
    model,  # noqa: F811
) -> None:
    store = await seed(db_engine)

    async def hiccup(call: int) -> None:
        model.fail_with = rounds.RoundError("运行时报错：节点重启") if call == 1 else None

    model.before_call = hiccup

    report = await runner.run(make_session_factory(db_engine), store, NOW)

    # 节点偶尔抖一下不该让整晚白跑：同一批再来一次，结果和没出过事一样。
    assert report["status"] == "ok" and report["error"] is None
    assert report["batches"] == 4 and report["compiled"] == 6
    first, second = model.calls[:2]
    assert (first["prompt"], first["content"]) == (second["prompt"], second["content"])
    assert len(model.of(extract.SYSTEM_PROMPT)) == 5


# ---------------------------------------------------------------- 抽取不成格式


class Rambling(Model):
    """材料里带某个词的那一批，头几次不按格式回答。"""

    word, times = "", 0

    async def run_round(self, backend, *, system_prompt, content, **kwargs):
        output = await super().run_round(
            backend, system_prompt=system_prompt, content=content, **kwargs
        )
        if system_prompt == extract.SYSTEM_PROMPT and self.word in content and self.times:
            self.times -= 1
            return "这批材料主要讲了团队的分工，没有别的要补充。"
        return output

    def asked(self) -> int:
        return sum(self.word in call["content"] for call in self.of(extract.SYSTEM_PROMPT))


@pytest.fixture
def rambling(monkeypatch: pytest.MonkeyPatch, node) -> Rambling:  # noqa: F811
    fake = Rambling(node)
    fake.word = "# 团队与成员"
    monkeypatch.setattr(rounds, "run_round", fake.run_round)
    return fake


async def test_a_batch_answered_off_format_twice_is_counted_and_skipped(
    db_engine: AsyncEngine, rambling: Rambling
) -> None:
    store = await seed(db_engine)
    factory = make_session_factory(db_engine)
    rambling.times = 2

    report = await runner.run(factory, store, NOW)

    assert rambling.asked() == 2
    assert report["status"] == "ok" and report["failed_batches"] == 1
    # 只少了这一批，别的照常入库、编译；页面上看得到失败了几批。
    kept = {item.source_ref for item in await items(db_engine)}
    assert kept == {"rules:alpha", "catalog:orders", "T-1", "T-2", "T-7"}
    assert report["compiled"] == 5
    assert (await last_run(db_engine)).failed_batches == 1
    # 不会每晚卡在同一批上。
    again = await runner.run(factory, store, NOW + DAY)
    assert again["batches"] == 0 and rambling.asked() == 2


async def test_a_batch_answered_off_format_once_is_asked_again(
    db_engine: AsyncEngine, rambling: Rambling
) -> None:
    store = await seed(db_engine)
    rambling.times = 1

    report = await runner.run(make_session_factory(db_engine), store, NOW)

    assert rambling.asked() == 2 and report["failed_batches"] == 0
    assert "roster" in {item.source_ref for item in await items(db_engine)}
    assert report["compiled"] == 6


# ---------------------------------------------------------------- 选后端


@pytest.mark.parametrize(
    "claude",
    [
        {"health_status": "down"},
        {"health_status": "auth_fail"},
        {"is_active": False},
        # 只允许用一个目录里没有的模型，等于没有能用的。
        {"supported_models_mode": "restricted", "supported_models": ["retired-model"]},
    ],
    ids=["down", "auth-fail", "disabled", "no-model"],
)
async def test_an_instance_that_cannot_serve_gives_way_to_the_other_backend(
    db_engine: AsyncEngine,
    model,  # noqa: F811
    claude: dict[str, Any],
) -> None:
    store = await seed(db_engine)
    await change_relays(db_engine, "claude", **claude)

    report = await runner.run(make_session_factory(db_engine), store, NOW)

    assert report["status"] == "ok" and report["provider"] == "codex"
    assert {call["provider"] for call in model.calls} == {"codex"}


async def test_an_instance_not_checked_yet_is_used_with_a_model_it_has(
    db_engine: AsyncEngine,
    model,  # noqa: F811
) -> None:
    store = await seed(db_engine)
    # 刚接入、还没做过健康检查，也没装默认模型：能用，换成它自己有的模型。
    await change_relays(
        db_engine,
        "claude",
        health_status="unknown",
        supported_models_mode="restricted",
        supported_models=["claude-haiku-5-5"],
    )

    report = await runner.run(make_session_factory(db_engine), store, NOW)

    assert report["status"] == "ok"
    assert (report["provider"], report["model"]) == ("claude", "claude-haiku-5-5")


async def test_an_instance_on_another_node_is_never_used(
    db_engine: AsyncEngine,
    model,  # noqa: F811
) -> None:
    store = await seed(db_engine)
    factory = make_session_factory(db_engine)
    await change_relays(db_engine, "claude", health_status="down")
    async with factory() as session:
        # 别的节点上有一台好的 Claude，但 Wiki 只在承接员工自己的节点上。
        await add_node_relay(session, name="other-node", health_status="healthy")
        await session.commit()

    report = await runner.run(factory, store, NOW)

    assert report["status"] == "ok" and report["provider"] == "codex"


async def test_an_instance_kept_for_personal_assistants_is_not_borrowed(
    db_engine: AsyncEngine,
    model,  # noqa: F811
) -> None:
    store = await seed(db_engine)
    factory = make_session_factory(db_engine)
    await over_quota(db_engine, "claude")
    async with factory() as session:
        shared = (
            await session.execute(select(RelayServer).where(RelayServer.model_provider == "claude"))
        ).scalar_one()
        # 同一个节点上给个人助理留的席位：额度还空着，也不占。
        session.add(
            RelayServer(
                runtime_node_id=shared.runtime_node_id,
                name="node/claude-assistants",
                model_provider="claude",
                health_status="healthy",
                assistant_pool=True,
            )
        )
        await session.commit()

    report = await runner.run(factory, store, NOW)

    assert report["status"] == "ok" and report["provider"] == "codex"


async def test_skipping_says_what_is_wrong_with_each_instance(
    db_engine: AsyncEngine,
    model,  # noqa: F811
) -> None:
    store = await seed(db_engine)
    await change_relays(db_engine, "claude", name="node/claude", health_status="down")
    await change_relays(db_engine, "codex", supported_models_mode="restricted", supported_models=[])

    report = await runner.run(make_session_factory(db_engine), store, NOW)

    assert report["status"] == "skipped" and model.calls == []
    assert report["error"] == "node/claude 不健康；node/codex 没有可用模型"
    assert (await last_run(db_engine)).error == report["error"]


# ---------------------------------------------------------------- 中途额度或时间用尽


def run_out(
    engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch, what: str, when: Callable[[], bool]
) -> Callable[[int], Awaitable[None]]:
    """到了某一轮，两个后端（或只有 Claude）的额度过线，或者整次运行的时间用完。"""

    async def before(_: int) -> None:
        if not when():
            return
        if what == "quota":
            await over_quota(engine, "claude", "codex")
        elif what == "claude":
            await over_quota(engine, "claude")
        else:
            monkeypatch.setattr(runner, "MAX_RUN_SECONDS", -1.0)

    return before


def assert_stopped_midway(report: dict[str, Any], what: str) -> None:
    """正常结束但没做完；是额度用尽的话把原因写明。"""
    assert report["status"] == "ok" and report["more"] is True
    if what == "quota":
        assert "中途停下" in report["error"] and "额度超过阈值" in report["error"]
    else:
        assert report["error"] is None


async def leave_two_batches(engine: AsyncEngine) -> None:
    """上次抽出来还没编的：正好比一轮能编的多一条。"""
    async with make_session_factory(engine)() as session:
        lead = (await session.execute(select(Bot).where(Bot.bot_key == "lead"))).scalar_one()
        session.add_all(
            [
                KnowledgeItem(
                    bot_id=lead.id,
                    kind="process",
                    topic="遗留",
                    text=f"第 {index} 条遗留的做法。",
                    source_kind="task",
                    source_ref="T-1",
                )
                for index in range(wiki.CHUNK + 1)
            ]
        )
        await session.commit()


@pytest.mark.parametrize("what", ["quota", "time"])
async def test_compiling_stops_between_batches_and_goes_on_next_time(
    db_engine: AsyncEngine,
    model,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    what: str,
) -> None:
    store = await seed(db_engine)
    factory = make_session_factory(db_engine)
    await leave_two_batches(db_engine)
    with monkeypatch.context() as patch:
        model.before_call = run_out(db_engine, patch, what, lambda: len(model.calls) == 1)
        report = await runner.run(factory, store, NOW)

    assert_stopped_midway(report, what)
    assert [call["prompt"] for call in model.calls] == [wiki.SYSTEM_PROMPT]
    assert report["compiled"] == wiki.CHUNK
    left = [item.id for item in await items(db_engine) if item.status == "pending"]
    assert left == [wiki.CHUNK + 1]

    # 缓过来之后先把剩下的那条编进去，再读新材料。
    model.before_call = None
    await quota_back(db_engine)
    rest = await runner.run(factory, store, NOW + timedelta(hours=1))
    assert rest["status"] == "ok" and rest["more"] is False
    assert {item.status for item in await items(db_engine)} == {"compiled"}


@pytest.mark.parametrize("what", ["quota", "time"])
async def test_a_purge_that_stops_midway_stays_pending(
    db_engine: AsyncEngine,
    model,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    what: str,
) -> None:
    store = await seed(db_engine)
    factory = make_session_factory(db_engine)
    await runner.run(factory, store, NOW)
    target = next(item for item in await items(db_engine) if item.source_ref == "T-1")
    await runner.purge_items(factory, store, [target.id])
    model.calls.clear()
    # 第一轮没清干净，本来要再补一轮。
    model.purge_works = False
    with monkeypatch.context() as patch:
        model.before_call = run_out(db_engine, patch, what, lambda: True)
        report = await runner.run(factory, store, NOW + DAY)

    assert_stopped_midway(report, what)
    assert [call["prompt"] for call in model.calls] == [wiki.PURGE_PROMPT]
    assert (await runner.status(factory, store))["purge_pending"] is True

    # 不是「清不掉」，只是没清完：几分钟后的检查就接着清，不用等到第二天夜里。
    model.before_call, model.purge_works = None, True
    await quota_back(db_engine)
    rest = await runner.cleanup(factory, store, NOW + DAY + timedelta(minutes=10))
    assert rest is not None and rest["status"] == "ok" and rest["purged"] == 1
    assert f"K-{target.id}）" not in model.node.files[LEAD_DIR]["docs/roles.md"]
    assert (await runner.status(factory, store))["purge_pending"] is False


async def test_compiling_moves_to_the_other_backend_when_one_runs_out(
    db_engine: AsyncEngine,
    model,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = await seed(db_engine)
    await leave_two_batches(db_engine)
    model.before_call = run_out(db_engine, monkeypatch, "claude", lambda: len(model.calls) == 1)

    report = await runner.run(make_session_factory(db_engine), store, NOW)

    first, *others = [call["provider"] for call in model.calls]
    assert first == "claude" and others and set(others) == {"codex"}
    assert report["more"] is False and report["error"] is None and report["provider"] == "codex"
    assert {item.status for item in await items(db_engine)} == {"compiled"}


async def test_a_purge_moves_to_the_other_backend_when_one_runs_out(
    db_engine: AsyncEngine,
    model,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = await seed(db_engine)
    factory = make_session_factory(db_engine)
    await runner.run(factory, store, NOW)
    target = next(item for item in await items(db_engine) if item.source_ref == "T-1")
    await runner.purge_items(factory, store, [target.id])
    model.calls.clear()
    out = run_out(db_engine, monkeypatch, "claude", lambda: True)

    async def first_try_fails(call: int) -> None:
        # 第一轮没清干净，补的那轮才清掉。
        model.purge_works = call > 1
        await out(call)

    model.before_call = first_try_fails

    report = await runner.run(factory, store, NOW + DAY)

    assert [call["provider"] for call in model.of(wiki.PURGE_PROMPT)] == ["claude", "codex"]
    assert report["purged"] == 1 and report["more"] is False
    assert (await runner.status(factory, store))["purge_pending"] is False


@pytest.mark.parametrize("what", ["claude", "time"])
async def test_the_recheck_after_compiling_looks_again_at_quota_and_time(
    db_engine: AsyncEngine,
    model,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    what: str,
) -> None:
    store = await seed(db_engine)
    factory = make_session_factory(db_engine)
    model.node.files[ALPHA_DIR][rules_backup.ARCH_DRAFT] = "# 架构现状\n订单同步走推送加拉取。\n"
    with monkeypatch.context() as patch:
        model.before_call = run_out(
            db_engine, patch, what, lambda: model.calls[-1]["prompt"] == wiki.SYSTEM_PROMPT
        )
        report = await runner.run(factory, store, NOW)
    assert report["status"] == "ok" and report["compiled"] == 6
    done = [call["provider"] for call in model.of(wiki.RECHECK_PROMPT)]
    if what == "claude":
        # 一个后端用完了就换另一个接着复核。
        assert done == ["codex"] and report["rechecked"] == ["alpha"]
        return
    assert done == [] and report["rechecked"] == []
    model.before_call = None
    rest = await runner.run(factory, store, NOW + timedelta(hours=1))
    assert rest["rechecked"] == ["alpha"]


async def test_the_recheck_waits_when_compiling_used_up_the_quota(
    db_engine: AsyncEngine,
    model,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = await seed(db_engine)
    factory = make_session_factory(db_engine)
    model.node.files[ALPHA_DIR][rules_backup.ARCH_DRAFT] = "# 架构现状\n订单同步走推送加拉取。\n"
    model.before_call = run_out(
        db_engine, monkeypatch, "quota", lambda: model.calls[-1]["prompt"] == wiki.SYSTEM_PROMPT
    )

    report = await runner.run(factory, store, NOW)

    # 材料都编进去了，只剩复核没做：也要看得出这次没做完。
    assert_stopped_midway(report, "quota")
    assert report["compiled"] == 6 and report["rechecked"] == []
    assert model.of(wiki.RECHECK_PROMPT) == []

    model.before_call = None
    await quota_back(db_engine)
    rest = await runner.run(factory, store, NOW + timedelta(hours=1))
    assert rest["rechecked"] == ["alpha"] and rest["more"] is False


# ---------------------------------------------------------------- 心跳


async def test_a_long_run_keeps_its_heartbeat_moving(
    db_engine: AsyncEngine,
    model,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = await seed(db_engine)
    factory = make_session_factory(db_engine)
    # 正常的间隔要短到漏记一两次也不会被当成中断。
    assert timedelta(seconds=runner.HEARTBEAT_SECONDS) * 3 < runner.STALE_RUNNING
    monkeypatch.setattr(runner, "HEARTBEAT_SECONDS", 0.005)
    broken, refused = False, 0

    def connect() -> Any:
        nonlocal refused
        if broken:
            refused += 1
            raise ConnectionError("database is restarting")
        return factory()

    async def beat() -> datetime:
        async with factory() as session:
            at = await session.scalar(
                select(KnowledgeRun.heartbeat_at).where(KnowledgeRun.status == "running")
            )
        assert at is not None
        return at

    async def until(check: Callable[[], Awaitable[bool]]) -> None:
        async with asyncio.timeout(5):
            while True:
                if await check():
                    return
                await asyncio.sleep(0.005)

    async def moved() -> None:
        before = await beat()

        async def later() -> bool:
            return await beat() > before

        await until(later)

    async def tried_again() -> bool:
        return refused >= 2

    async def during(call: int) -> None:
        nonlocal broken
        if call != 1:
            return
        await moved()
        # 数据库断一会儿：记不上就下次再记，不打断运行；恢复之后接着往前走。
        broken = True
        await until(tried_again)
        broken = False
        await moved()

    model.before_call = during

    report = await runner.run(connect, store, NOW)  # type: ignore[arg-type]

    assert report["status"] == "ok" and report["compiled"] == 6 and refused >= 2


# ---------------------------------------------------------------- 长期没更新的页


async def test_pages_nobody_updated_for_long_are_reported_but_left_alone(
    db_engine: AsyncEngine,
    model,  # noqa: F811
) -> None:
    store = await seed(db_engine)
    factory = make_session_factory(db_engine)
    assert (await runner.run(factory, store, NOW))["lint"] == []
    # 体检按真实的今天算日子。
    old = datetime.now(UTC) - timedelta(days=wiki.STALE_DAYS + 5)
    first, *others = [item.id for item in await items(db_engine)]

    async def age(ids: list[int], at: datetime | None) -> None:
        async with factory() as session:
            await session.execute(
                update(KnowledgeItem).where(KnowledgeItem.id.in_(ids)).values(compiled_at=at)
            )
            await session.commit()

    # 页里还有一条是新的，就不算没更新。
    await age(others, old - 30 * DAY)
    model.calls.clear()
    assert (await runner.run(factory, store, NOW + DAY))["lint"] == []

    await age([first], old)
    # 引用的条目里有一条没有编入时间：不参与判断，也不让运行出错。
    await age(others[-1:], None)
    report = await runner.run(factory, store, NOW + 2 * DAY)

    assert report["lint"] == [
        {
            "kind": "stale",
            "path": "docs/roles.md",
            "detail": f"引用的条目最近一次编入是 {old:%Y-%m-%d}",
        }
    ]
    # 只提醒人看：不起整理回合，也不算这次运行有问题。
    assert report["status"] == "ok" and model.calls == []


# ---------------------------------------------------------------- 每周汇总


async def test_the_first_weekly_digest_covers_the_last_seven_days(
    db_engine: AsyncEngine,
    model,  # noqa: F811
) -> None:
    store = await seed(db_engine)
    await seed_admins(db_engine)
    factory = make_session_factory(db_engine)
    await runner.configure(factory, store, review="weekly")
    # 这次运行的开始时刻由数据库按真实时钟记，所以用真实的现在。
    now = datetime.now(UTC)
    async with factory() as session:
        bots = {bot.bot_key: bot.id for bot in (await session.execute(select(Bot))).scalars()}
        session.add_all(
            [
                KnowledgeRun(
                    bot_id=bots[key],
                    mode="daily",
                    status="ok",
                    compiled=compiled,
                    extracted=compiled,
                    started_at=now - days * DAY,
                    finished_at=now - days * DAY,
                )
                # 八天前的、换人之前由别的员工跑的，都不算。
                for key, days, compiled in (("lead", 8, 50), ("lead", 6, 3), ("alpha", 5, 70))
            ]
        )
        await session.commit()

    # 刚改成每周、从没发过：不用先等一周。
    assert (await runner.run(factory, store, now))["compiled"] == 6

    (digest,) = await notices(db_engine)
    assert "运行 2 次，成功 2 次。" in digest and "并入 Wiki 9 条，新抽取 9 条" in digest


async def test_the_weekly_digest_sums_up_the_week_and_comes_once(
    db_engine: AsyncEngine,
    model,  # noqa: F811
) -> None:
    store = await seed(db_engine)
    await seed_admins(db_engine)
    factory = make_session_factory(db_engine)
    await runner.configure(factory, store, review="weekly")
    # 上一次汇总在三天前；它之前的运行不再算进来。
    await store.set(notify.STATE_KEY, {"weekly": (NOW - 3 * DAY).isoformat()})
    async with factory() as session:
        lead = (await session.execute(select(Bot).where(Bot.bot_key == "lead"))).scalar_one()
        session.add(
            KnowledgeRun(
                bot_id=lead.id,
                mode="daily",
                status="ok",
                compiled=50,
                extracted=50,
                started_at=NOW - 4 * DAY,
                finished_at=NOW - 4 * DAY,
            )
        )
        await session.commit()

    async def night(day: int) -> dict[str, Any]:
        """第 `day` 天的运行；开始时刻由数据库按真实时钟记，跑完改到那一天。"""
        at = NOW + day * DAY
        report = await runner.run(factory, store, at)
        async with factory() as session:
            newest = select(func.max(KnowledgeRun.id)).scalar_subquery()
            await session.execute(
                update(KnowledgeRun).where(KnowledgeRun.id == newest).values(started_at=at)
            )
            await session.commit()
        return report

    # 平常的运行不发，哪怕并入了内容。
    assert (await night(0))["compiled"] == 6
    model.node.files[ALPHA_DIR]["docs/refund.md"] = "# 退款\n原路退回。\n\n## 时限\n七天内。\n"
    model.fail_with = rounds.RoundError("运行时报错：节点离线")
    assert (await night(1))["status"] == "failed"
    model.fail_with = None
    assert await notices(db_engine) == []
    # 需要人看的那次当场发，不等汇总。
    model.leak, model.fix_works = "- 联系 13800138000", False
    model.extract_extra = [
        {"kind": "role", "topic": "联系人", "text": "找 a@example.com。", "confidence": "stated"}
    ]
    assert (await night(2))["status"] == "needs_review"
    assert len(await notices(db_engine)) == 1

    model.leak = ""
    assert (await night(4))["status"] == "ok"

    _, digest = await notices(db_engine)
    assert "截至 2026-12-03 的一周：运行 4 次，成功 3 次。" in digest
    assert "并入 Wiki 7 条，新抽取 8 条，规则过滤丢弃 1 条。" in digest
    assert "其中有运行留下了需要处理的问题。" in digest

    # 满七天才有下一次。
    await night(5)
    await night(10)
    assert len(await notices(db_engine)) == 2
    await night(11)
    *_, following = await notices(db_engine)
    assert len(await notices(db_engine)) == 3 and "截至 2026-12-10 的一周" in following
    assert "需要处理的问题" not in following
