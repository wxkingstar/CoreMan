"""平台告警在什么情况下报、什么时候恢复，以及通知真正发到值班管理员手上的样子。"""

import functools
import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import func, select

from coreman.core import notifications
from coreman.core.bus import app_leases, instances, leases, outbox, tasks
from coreman.core.bus.tasks import NewTask
from coreman.core.crypto import Cipher
from coreman.core.db.models import OutboxItem, PlatformApp, Setting, Task, User, UserIdentity
from coreman.core.db.session import make_session_factory
from coreman.core.observability import alerts
from coreman.core.platforms import wecom
from coreman.runtime.scheduler import reaper
from coreman.runtime.scheduler.notifications import deliver_one
from tests.fakes.runtime_node import add_node
from tests.integration.test_scheduler_reaper import _bot
from tests.integration.worker_helpers import MASTER


@pytest.fixture
async def on_duty(db_session):
    """一位值班管理员，用一个企微通知应用收告警。"""
    user = User(login_name="oncall", display_name="值班", role="platform_admin", source="sync")
    app = PlatformApp(
        platform="wecom",
        name="notify",
        capabilities=["notify"],
        corp_id="ww_alert_demo",
        app_id="1000002",
        secret_enc=Cipher(MASTER).encrypt("demo-secret", "platform_apps.secret_enc"),
    )
    db_session.add_all([user, app])
    await db_session.flush()
    db_session.add(UserIdentity(user_id=user.id, platform="wecom", platform_user_id="oncall"))
    channel = {"platform_app_id": str(app.id), "user_id": str(user.id)}
    db_session.add(Setting(key="alert_channels", value={"version": 1, "channels": [channel]}))
    await db_session.commit()


async def evaluate(session, now: datetime, prefix: str) -> list[tuple[str, bool]]:
    """评估一次，返回这次新排上的通知：（告警，是不是恢复通知）；只看这一类告警。"""
    last = await session.scalar(select(func.coalesce(func.max(OutboxItem.id), 0)))
    await alerts.tick(session, now)
    await session.commit()
    rows = await session.scalars(
        select(OutboxItem)
        .where(OutboxItem.id > last, OutboxItem.kind == "notify")
        .order_by(OutboxItem.id)
    )
    found = [(row.target["alert_key"], row.target["alert_recovered"]) for row in rows]
    return [item for item in found if item[0].startswith(prefix)]


async def reply(session, bot, key: str, kind: str = "send") -> OutboxItem:
    """AI 员工的一条回复（或给同事的一条通知），还在等着发出去。"""
    item = await outbox.add(
        session,
        bot_id=None if kind == "notify" else bot.id,
        platform=bot.platform,
        kind=kind,
        dedupe_key=key,
        target={"chat_id": "zhangsan"},
        payload={"markdown": "答复"},
    )
    assert item is not None
    await session.commit()
    return item


@pytest.mark.parametrize("kind", ["send", "notify"])
async def test_an_undelivered_message_alerts_until_nothing_is_left_failed(
    db_session, on_duty, kind
):
    bot = await _bot(db_session)
    now = datetime.now(UTC)
    item = await reply(db_session, bot, "1:send:final", kind)
    # 主动放弃不发的（内容过期、收件人已停用）不算发送失败。
    dropped = await reply(db_session, bot, "2:send:final", kind)
    await outbox.mark_skipped(db_session, dropped.id, "不用发了")
    await db_session.commit()
    assert await evaluate(db_session, now, "outbox") == []
    await outbox.fail(db_session, item.id, "没有权限")
    await db_session.commit()
    assert await evaluate(db_session, now, "outbox") == [("outbox", False)]
    # 一直没处理也只报这一次。
    assert await evaluate(db_session, now + timedelta(hours=1), "outbox") == []
    await db_session.delete(await db_session.get(OutboxItem, item.id))
    await db_session.commit()
    assert await evaluate(db_session, now + timedelta(hours=2), "outbox") == [("outbox", True)]


async def test_an_alert_that_could_not_be_sent_does_not_raise_another_alert(db_session, on_duty):
    bot = await _bot(db_session)
    now = datetime.now(UTC)
    item = await reply(db_session, bot, "1:send:final")
    await outbox.fail(db_session, item.id, "没有权限")
    await db_session.commit()
    assert await evaluate(db_session, now, "outbox") == [("outbox", False)]
    # 通知应用自己也发不出去：回复那条处理掉之后，只剩告警自己的失败，照样算恢复，也不再报。
    notice = await db_session.scalar(select(OutboxItem).where(OutboxItem.kind == "notify"))
    await outbox.fail(db_session, notice.id, "没有权限")
    await db_session.delete(await db_session.get(OutboxItem, item.id))
    await db_session.commit()
    assert await evaluate(db_session, now, "outbox") == [("outbox", True)]
    assert await evaluate(db_session, now, "outbox") == []


async def finished(session, bot, at: datetime, **counts: int) -> None:
    """各种结局的任务各若干条，都在 `at` 结束。"""
    for status, count in counts.items():
        session.add_all(
            Task(bot_id=bot.id, kind="chat", payload={}, status=status, finished_at=at)
            for _ in range(count)
        )
    await session.commit()


@pytest.mark.parametrize(
    ("counts", "minutes_ago", "fires"),
    [
        ({"failed": 5, "succeeded": 19}, 1, True),
        # 超时也是没做成。
        ({"failed": 3, "timed_out": 2}, 1, True),
        # 失败的条数太少：小团队一两个人碰壁不算大面积。
        ({"failed": 4}, 1, False),
        # 将满十分钟的也还算数。
        ({"failed": 5}, 9, True),
        # 正好两成、没有超过。
        ({"failed": 5, "succeeded": 20}, 1, False),
        # 用户自己停掉的不算失败。
        ({"cancelled": 9, "failed": 1}, 1, False),
        ({"failed": 9}, 11, False),
    ],
)
async def test_widespread_task_failures_alert(db_session, on_duty, counts, minutes_ago, fires):
    bot = await _bot(db_session)
    now = datetime.now(UTC)
    await finished(db_session, bot, now - timedelta(minutes=minutes_ago), **counts)
    expected = [("task_failure", False)] if fires else []
    assert await evaluate(db_session, now, "task_failure") == expected
    # 十分钟前的失败不再算数：报过的恢复，没报过的不会补发一条恢复。
    later = [("task_failure", True)] if fires else []
    assert await evaluate(db_session, now + timedelta(minutes=10), "task_failure") == later


async def test_a_task_lost_with_its_worker_alerts_for_ten_minutes(db_session, on_duty):
    bot = await _bot(db_session)
    now = datetime.now(UTC)
    await instances.register(
        db_session, instance_id="w1", service="worker", version="dev", capacity=2
    )
    # 别的原因失败的任务不算执行进程的事。
    for error_code in ("worker_lost", "relay_error"):
        task = await tasks.enqueue(db_session, NewTask(bot_id=bot.id, kind="command"))
        await db_session.commit()
        assert await tasks.claim(db_session, lane="normal", instance_id="w1")
        if error_code == "worker_lost":
            lost = task
        else:
            await tasks.finish(db_session, task.id, status="failed", error_code=error_code)
        await db_session.commit()
    assert await evaluate(db_session, now, "reaper") == []

    lost.heartbeat_at = now - timedelta(minutes=2)
    await db_session.commit()
    assert await reaper.reap_lost_tasks(db_session, now) == 1
    await db_session.commit()
    await db_session.refresh(lost)
    ended = lost.finished_at
    assert await evaluate(db_session, ended, "reaper") == [("reaper", False)]
    still = ended + timedelta(minutes=9, seconds=59)
    assert await evaluate(db_session, still, "reaper") == []
    over = ended + timedelta(minutes=10)
    assert await evaluate(db_session, over, "reaper") == [("reaper", True)]


async def test_recovery_is_delivered_after_the_alert_it_closes(
    db_session, db_engine, on_duty, monkeypatch
):
    sent = []

    def server(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/cgi-bin/gettoken":
            return httpx.Response(200, json={"errcode": 0, "access_token": "t", "expires_in": 7200})
        body = json.loads(request.content)
        sent.append((body["touser"], body["agentid"], body["text"]["content"]))
        return httpx.Response(200, json={"errcode": 0, "errmsg": "ok"})

    http = httpx.AsyncClient(base_url=wecom.BASE_URL, transport=httpx.MockTransport(server))
    monkeypatch.setattr(
        notifications, "WeComClient", functools.partial(wecom.WeComClient, http=http)
    )
    factory, cipher = make_session_factory(db_engine), Cipher(MASTER)

    async def deliver() -> list[tuple[str, int, str]]:
        sent.clear()
        while await deliver_one(factory, cipher):
            pass
        return list(sent)

    now = datetime.now(UTC)
    bot = await _bot(db_session)
    for round_ in range(2):  # 同一个故障好了又犯，第二轮的两条也都要发出来。
        item = await reply(db_session, bot, f"{round_}:send:final")
        await outbox.fail(db_session, item.id, "没有权限")
        await db_session.commit()
        await evaluate(db_session, now, "outbox")
        [(user, agent, content)] = await deliver()
        assert (user, agent) == ("oncall", 1000002)
        assert content.startswith("CoreMan 运行告警\n") and "发送失败" in content

        await db_session.delete(await db_session.get(OutboxItem, item.id))
        await db_session.commit()
        await evaluate(db_session, now, "outbox")
        [(user, agent, content)] = await deliver()
        assert (user, agent) == ("oncall", 1000002)
        assert content.startswith("CoreMan 告警恢复\n") and "发送失败" in content
    await http.aclose()


@pytest.mark.parametrize("state", ["kicked", "auth_failed", "disconnected"])
@pytest.mark.parametrize("owner", ["bot", "assistant_app"])
async def test_connections_that_cannot_heal_alert_at_once(db_session, on_duty, owner, state):
    await instances.register(
        db_session, instance_id="gw-a", service="gateway", version="dev", capacity=None
    )
    if owner == "bot":
        bot = await _bot(db_session)
        await leases.ensure_rows(db_session, "wecom")
        assert await leases.acquire(db_session, bot_id=bot.id, platform="wecom", instance_id="gw-a")
        await leases.set_state(db_session, bot.id, state, instance_id="gw-a")
        key = f"gateway:{bot.id}"
    else:
        app = PlatformApp(
            platform="feishu",
            name="个人助理",
            capabilities=["assistant"],
            app_id="cli_example",
            secret_enc="x",
        )
        db_session.add(app)
        await db_session.flush()
        await app_leases.ensure_rows(db_session)
        assert await app_leases.acquire(db_session, app.id, "gw-a")
        await app_leases.set_state(db_session, app.id, state, instance_id="gw-a")
        key = f"gateway:app:{app.id}"
    await db_session.commit()
    now = datetime.now(UTC)
    # 普通断线多半自己会连上，先等五分钟；被顶掉、凭证被拒不会自己好，马上报。
    heals = state == "disconnected"
    assert await evaluate(db_session, now, key) == ([] if heals else [(key, False)])
    assert await evaluate(db_session, now + timedelta(seconds=299), key) == []
    later = await evaluate(db_session, now + timedelta(seconds=300), key)
    assert later == ([(key, False)] if heals else [])


async def test_disabling_a_node_closes_its_failed_release_switch(db_session, on_duty):
    now = datetime.now(UTC)
    retired, serving = await add_node(db_session, name="旧机器"), await add_node(db_session)
    for node in (retired, serving):
        await alerts.observe_release_switch(db_session, node, "failed", "磁盘空间不足", now)
    await db_session.commit()
    # 在用的节点一直挂着，等人处理。
    assert await evaluate(db_session, now + timedelta(hours=1), "release_switch:") == []

    retired.is_active = False
    await db_session.commit()
    closed = await evaluate(db_session, now + timedelta(hours=2), "release_switch:")
    assert closed == [(alerts.release_switch_key(retired.id), True)]
    notice = await db_session.scalar(select(OutboxItem).order_by(OutboxItem.id.desc()).limit(1))
    assert "已停用" in notice.payload["content"]
    row = await db_session.get(alerts.AlertState, alerts.release_switch_key(serving.id))
    assert row.firing
