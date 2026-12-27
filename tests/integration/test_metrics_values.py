"""监控指标的数值：外部监控的告警规则直接拿这些数判断，错了就是误报或该报不报。"""

from prometheus_client.parser import text_string_to_metric_families

from coreman.core.db.models import Bot, BotLease, OutboxItem, Task, User
from coreman.core.db.session import make_session_factory
from coreman.core.observability.metrics import render
from tests.fakes.runtime_node import add_node, add_node_relay


async def scrape(db_engine, name: str) -> dict[str, float]:
    """抓一次指标，返回这一项各标签值的数；没有标签的记在空串下。"""
    body = (await render(make_session_factory(db_engine))).decode()
    return {
        ",".join(sample.labels.values()): sample.value
        for family in text_string_to_metric_families(body)
        for sample in family.samples
        if sample.name == name
    }


async def add_bots(session, *keys: str) -> list[Bot]:
    creator = User(login_name="c", display_name="c")
    session.add(creator)
    await session.flush()
    bots = [
        Bot(
            bot_key=key,
            platform="wecom",
            name=key,
            created_by=creator.id,
            model="m",
            working_dir=f"/d/{key}",
            credentials_enc="enc:v1:x",
        )
        for key in keys
    ]
    session.add_all(bots)
    await session.flush()
    return bots


async def test_relay_health_tells_healthy_broken_and_unknown_apart(db_session, db_engine):
    expected = {}
    for status, value in {
        "healthy": 1,
        "down": 0,
        "auth_fail": 0,
        "timeout": 0,
        "unknown": -1,
    }.items():
        relay = await add_node_relay(db_session, name=status, health_status=status)
        expected[str(relay.id)] = value
    # 停用的实例不再监控，不能一直挂着异常。
    await add_node_relay(
        db_session, node=await add_node(db_session), health_status="down", is_active=False
    )
    await db_session.commit()
    assert await scrape(db_engine, "coreman_relay_health") == expected


async def test_running_tasks_count_everything_a_worker_is_holding(db_session, db_engine):
    assert await scrape(db_engine, "coreman_tasks_running") == {"": 0}
    [bot] = await add_bots(db_session, "demo-bot")
    counts = {"queued": 4, "claimed": 1, "running": 2, "succeeded": 3, "failed": 1}
    db_session.add_all(
        Task(bot_id=bot.id, kind="chat", payload={}, status=status)
        for status, count in counts.items()
        for _ in range(count)
    )
    await db_session.commit()
    assert await scrape(db_engine, "coreman_tasks_running") == {"": 3}


async def test_failed_deliveries_are_counted_until_they_are_cleared(db_session, db_engine):
    assert await scrape(db_engine, "coreman_outbox_failed") == {"": 0}
    [bot] = await add_bots(db_session, "demo-bot")
    items = [
        OutboxItem(
            bot_id=bot.id,
            platform="wecom",
            kind="send",
            dedupe_key=f"{index}:send:final",
            target={},
            payload={},
            status=status,
        )
        for index, status in enumerate(["failed", "failed", "pending", "sent", "skipped"])
    ]
    db_session.add_all(items)
    await db_session.commit()
    assert await scrape(db_engine, "coreman_outbox_failed") == {"": 2}
    await db_session.delete(items[0])
    await db_session.commit()
    assert await scrape(db_engine, "coreman_outbox_failed") == {"": 1}


async def test_gateway_connections_count_enabled_bots_by_state(db_session, db_engine):
    states = {
        "bot-a": "subscribed",
        "bot-b": "subscribed",
        "bot-c": "kicked",
        "bot-off": "disconnected",
    }
    for bot in await add_bots(db_session, *states):
        # 停用的员工本来就不连，不算断线。
        bot.enabled = bot.bot_key != "bot-off"
        db_session.add(
            BotLease(bot_id=bot.id, platform="wecom", connection_state=states[bot.bot_key])
        )
    await db_session.commit()
    # 没有员工处在的状态也要报 0：缺一条的话，监控分不清是没有还是没抓到。
    assert await scrape(db_engine, "coreman_gateway_connections") == {
        "subscribed": 2,
        "kicked": 1,
        "disconnected": 0,
        "connecting": 0,
        "auth_failed": 0,
    }
