"""「我的企业微信」遇到意外时：二维码失效、企业微信连不上、解绑与调用撞在一起、到期提醒的时机。"""

import asyncio
from datetime import UTC, datetime, timedelta

import httpx
import pytest
import respx
from sqlalchemy import select, text

from coreman.core.db.models import OutboxItem, User, UserReached, WecomPersonalBinding
from coreman.core.db.session import make_session_factory
from coreman.core.wecom_bots import scan
from coreman.core.wecom_personal import binding, gateway, reminders, service
from tests.api.conftest import login_existing
from tests.api.test_wecom_binding import BASE, member, mock_wecom
from tests.api.test_wecom_bot_provisions import _bound, _fake
from tests.api.test_wecom_personal import (
    PERSONAL_BOT,
    PERSONAL_SECRET,
    URL,
    bind,
    call,
    envelope,
    headers,
    mock_whoami,
    setup,
    value,
)
from tests.integration.worker_helpers import seed_bot


async def stored(db_session, user):
    return await db_session.get(WecomPersonalBinding, user.id, populate_existing=True)


async def due(db_session, user, **changes):
    """让下一次查询立刻到点，顺带改几个字段。"""
    row = await stored(db_session, user)
    row.scan_next_poll_at = None
    for key, item in changes.items():
        setattr(row, key, item)
    await db_session.commit()


async def poll(client):
    return (await client.get(BASE + "/scan")).json()["data"]


# 扫码


@pytest.mark.parametrize("code", ["upstream_unavailable", "unexpected_response"])
async def test_a_code_that_cannot_be_generated_says_why_and_can_be_retried(
    client, db_session, monkeypatch, code
):
    fake = _fake(monkeypatch)
    await member(client, db_session)
    fake.generate_error = scan.ScanError(code)
    started = await client.post(BASE + "/scan")
    assert started.status_code == 200
    shown = started.json()["data"]["scan"]
    assert (shown["status"], shown["error"], shown["url"]) == ("failed", code, None)
    # 没生成出来不算用过一次，马上就能再点。
    fake.generate_error = None
    again = (await client.post(BASE + "/scan")).json()["data"]["scan"]
    assert again["status"] == "pending" and again["url"] and again["error"] is None


async def test_an_expired_code_stops_the_page_from_waiting(client, db_session, monkeypatch):
    fake = _fake(monkeypatch)
    user = await member(client, db_session)
    await client.post(BASE + "/scan")
    await due(db_session, user, scan_expires_at=datetime.now(UTC) - timedelta(seconds=1))
    data = await poll(client)
    assert data["scan"]["status"] == "expired" and data["scan"]["error"] == "qr_expired"
    assert data["scan"]["url"] is None and data["scan"]["retry_after"] is None
    assert data["status"] == "unbound"
    # 过期的二维码不再向企业微信查询，手里的凭据也清掉。
    assert fake.queried == [] and (await stored(db_session, user)).scan_enc is None
    assert (await client.post(BASE + "/scan")).json()["data"]["scan"]["status"] == "pending"


async def test_running_out_of_time_after_the_scan_is_told_apart_from_an_expired_code(
    client, db_session, monkeypatch
):
    fake = _fake(monkeypatch)
    user = await member(client, db_session)
    await client.post(BASE + "/scan")
    fake.results += [_bound(PERSONAL_BOT, PERSONAL_SECRET)] * 2
    await due(db_session, user, scan_expires_at=datetime.now(UTC) + timedelta(seconds=30))
    with respx.mock as mock:
        mock.post(gateway.AUTH_URL).mock(return_value=httpx.Response(502))
        assert (await poll(client))["scan"]["status"] == "pending"
        # 扫码赶在二维码快过期时，也要留出时间核对；但只延长一次，不能一直连不上就一直续。
        granted = (await stored(db_session, user)).scan_expires_at
        assert granted > datetime.now(UTC) + binding.VERIFY_GRACE - timedelta(minutes=1)
        deadline = datetime.now(UTC) + timedelta(minutes=1)
        await due(db_session, user, scan_expires_at=deadline)
        assert (await poll(client))["scan"]["status"] == "pending"
        assert (await stored(db_session, user)).scan_expires_at == deadline
    await due(db_session, user, scan_expires_at=datetime.now(UTC) - timedelta(seconds=1))
    data = await poll(client)
    # 本人已经扫过码、只是一直核对不了：不能说成「二维码过期」。
    assert data["scan"]["status"] == "expired" and data["scan"]["error"] == "verify_timeout"
    assert data["status"] == "unbound" and len(fake.queried) == 2


@pytest.mark.parametrize(
    ("code", "shown"),
    [("upstream_unavailable", None), ("unexpected_response", "unexpected_response")],
)
async def test_failed_lookups_slow_down_but_never_past_the_expiry(
    client, db_session, monkeypatch, code, shown
):
    fake = _fake(monkeypatch)
    user = await member(client, db_session)
    await client.post(BASE + "/scan")
    waits = []
    for _ in range(5):
        fake.results.append(scan.ScanError(code))
        await due(db_session, user)
        data = await poll(client)
        assert data["scan"]["status"] == "pending" and data["scan"]["error"] == shown
        waits.append(data["scan"]["retry_after"])
    assert waits == [6, 12, 24, 30, 30]
    # 快到期时最晚也在到期那一刻再查一次，不会等过头。
    expires = datetime.now(UTC) + timedelta(seconds=20)
    fake.results.append(scan.ScanError(code))
    await due(db_session, user, scan_expires_at=expires)
    await poll(client)
    assert (await stored(db_session, user)).scan_next_poll_at == expires
    # 企业微信恢复后回到正常节奏。
    await due(db_session, user, scan_expires_at=datetime.now(UTC) + timedelta(minutes=4))
    assert (await poll(client))["scan"]["retry_after"] == binding.POLL_SECONDS
    # 之后再出错，从头开始放慢。
    fake.results.append(scan.ScanError(code))
    await due(db_session, user)
    assert (await poll(client))["scan"]["retry_after"] == 6


async def test_a_first_check_that_cannot_reach_wecom_still_counts_as_bound(
    client, db_session, monkeypatch
):
    fake = _fake(monkeypatch)
    user = await member(client, db_session)
    await client.post(BASE + "/scan")
    fake.results.append(_bound(PERSONAL_BOT, PERSONAL_SECRET))
    await due(db_session, user)
    with respx.mock as mock:
        for route in mock_wecom(mock).values():
            route.mock(return_value=httpx.Response(502))
        data = await poll(client)
    assert data["status"] == "bound" and data["scan"]["status"] == "succeeded"
    assert data["scan"]["error"] is None and data["error"] is None
    # 没查到结果就是未知，不能写成可用，也不能写成没授权。
    assert (await stored(db_session, user)).capabilities == {}


# 企业微信暂时不可用

OUTAGES = [httpx.Response(502), httpx.ConnectError("refused"), httpx.ReadTimeout("slow")]
OUTAGE_IDS = ["bad-gateway", "refused", "timeout"]


def fail(route, outage):
    key = "return_value" if isinstance(outage, httpx.Response) else "side_effect"
    return route.mock(**{key: outage})


@pytest.mark.parametrize("stage", ["token", "whoami", "business"])
@pytest.mark.parametrize("outage", OUTAGES, ids=OUTAGE_IDS)
async def test_an_outage_never_costs_the_member_the_binding(client, app, db_session, stage, outage):
    _, user, task = await setup(db_session, app)
    checked = datetime.now(UTC) - (timedelta(0) if stage == "business" else timedelta(hours=1))
    changes = {"token_enc": None} if stage == "token" else {}
    await bind(db_session, app, user, verified_at=checked, **changes)
    auth = await headers(app, task, user)
    urls = {
        "token": gateway.AUTH_URL,
        "whoami": gateway.BASE_URL + "/identity/whoami",
        "business": gateway.BASE_URL + "/todo/list",
    }
    with respx.mock as mock:
        fail(mock.post(urls[stage]), outage)
        out = value(await client.post(URL, headers=auth, json=call("todo.list")))
    assert out == {"error": "upstream_unavailable"}
    row = await stored(db_session, user)
    assert row.status == "bound" and row.error is None and row.verified_at == checked
    assert service.credentials(app.state.cipher, row) == (PERSONAL_BOT, PERSONAL_SECRET)
    # 恢复后同一轮里再试就成功，不用重新扫码。
    with respx.mock(assert_all_called=False) as mock:
        mock.post(gateway.AUTH_URL).mock(
            return_value=httpx.Response(200, json={"errcode": 0, "token": "tok-2"})
        )
        mock_whoami(mock)
        mock.post(urls["business"]).mock(return_value=envelope({"items": [1]}))
        assert value(await client.post(URL, headers=auth, json=call("todo.list")))["items"] == [1]


@pytest.mark.parametrize("action", ["check", "renewed"])
async def test_the_page_says_wecom_is_unreachable_and_keeps_the_state(
    client, app, db_session, action
):
    user = await member(client, db_session)
    capabilities = {"todo:read": {"state": "ok", "authorized_at": "2026-10-01T00:00:00+00:00"}}
    await bind(
        db_session,
        app,
        user,
        verified_at=datetime.now(UTC) - timedelta(hours=1),
        capabilities=capabilities,
    )
    with respx.mock as mock:
        mock.post(gateway.BASE_URL + "/identity/whoami").mock(return_value=httpx.Response(502))
        response = await client.post(f"{BASE}/{action}")
    assert response.status_code == 502
    assert response.json()["message"] == "暂时连不上企业微信，请稍后重试"
    row = await stored(db_session, user)
    assert row.status == "bound" and row.credentials_enc and row.capabilities == capabilities


# 解绑、暂停


@pytest.mark.parametrize(
    "change",
    [{"authorization_level": "all"}, {"enabled": True}, {"enabled": False}],
    ids=["level", "resume", "pause"],
)
async def test_an_unbound_member_is_told_to_scan_again(client, app, db_session, change):
    user = await member(client, db_session)
    await bind(db_session, app, user)
    assert (await client.delete(BASE)).json()["data"]["status"] == "unbound"
    before = (await client.get(BASE)).json()["data"]
    response = await client.patch(BASE, json=change)
    assert response.status_code == 409 and "重新扫码绑定" in response.json()["message"]
    after = (await client.get(BASE)).json()["data"]
    assert after == before and after["status"] == "unbound"
    assert after["authorization_level"] == "readonly"


async def test_unbinding_waits_for_a_call_that_is_fetching_a_new_token(
    client, app, db_session, db_engine
):
    _, user, task = await setup(db_session, app)
    await bind(db_session, app, user, token_enc=None)
    auth = await headers(app, task, user)
    await login_existing(client, db_session, user)
    fetching, release = asyncio.Event(), asyncio.Event()

    async def token(request):
        fetching.set()
        await release.wait()
        return httpx.Response(200, json={"errcode": 0, "token": "tok-late"})

    running, unbinding = None, None
    try:
        async with asyncio.timeout(10):
            with respx.mock as mock:
                mock.post(gateway.AUTH_URL).mock(side_effect=token)
                mock.post(gateway.BASE_URL + "/todo/list").mock(
                    return_value=envelope({"items": []})
                )
                running = asyncio.create_task(
                    client.post(URL, headers=auth, json=call("todo.list"))
                )
                await fetching.wait()
                unbinding = asyncio.create_task(client.delete(BASE))
                async with make_session_factory(db_engine)() as observer:
                    # 每轮查询都会让出执行权；只有真的在数据库里排队才算数，不靠等多久来猜。
                    while not await observer.scalar(
                        text(
                            "SELECT count(*) FROM pg_stat_activity"
                            " WHERE datname = current_database()"
                            " AND cardinality(pg_blocking_pids(pid)) > 0"
                        )
                    ):
                        assert not unbinding.done(), "解绑没有等正在换令牌的调用"
                        # 连接列表在一个事务里只取一次，换个事务才看得到新连接。
                        await observer.rollback()
                release.set()
                assert value(await running)["items"] == []
            assert (await unbinding).json()["data"]["status"] == "unbound"
    finally:
        release.set()
        started = [item for item in (running, unbinding) if item is not None]
        for item in started:
            item.cancel()
        await asyncio.gather(*started, return_exceptions=True)
    row = await stored(db_session, user)
    # 刚换到的令牌不能又写回已经解绑的记录。
    assert row.status == "unbound" and row.credentials_enc is None and row.token_enc is None


# 到期提醒


async def remindable(db_session, app, *, left, chat="wecom", others=None):
    """一位绑定了企业微信的本人；left 是离估计到期还剩多久，None 表示估不出来。

    chat 是本人私聊过的员工：企业微信的、飞书的、已停用的，None 表示没私聊过。
    """
    bot, _, _ = await seed_bot(db_session)
    bot.platform = "feishu" if chat == "feishu" else "wecom"
    bot.enabled = chat != "disabled"
    user = User(login_name="remind", display_name="提醒", source="sync")
    db_session.add(user)
    await db_session.flush()
    if chat:
        db_session.add(UserReached(bot_id=bot.id, user_id=user.id, platform_chat_id="chat-remind"))
    # 企业微信已明确说过期的那一项不再估算到期时间。
    authorized = datetime.now(UTC) + (left or timedelta(hours=12)) - service.AUTH_TTL
    entry = {"state": "ok" if left else "expired", "authorized_at": authorized.isoformat()}
    await bind(db_session, app, user, capabilities={"todo:read": entry, **(others or {})})
    return user


@pytest.mark.parametrize(
    ("left", "wording"),
    [
        (timedelta(hours=23), "预计在"),
        (timedelta(days=-1), "可能已经到期"),
        (timedelta(days=-3, hours=1), "可能已经到期"),
    ],
    ids=["23-hours-left", "a-day-late", "almost-three-days-late"],
)
async def test_a_reminder_goes_out_around_the_expiry(db_session, db_engine, app, left, wording):
    # 各项能力分别计时，按最早到期的那项提醒。
    fresh = {"state": "ok", "authorized_at": datetime.now(UTC).isoformat()}
    user = await remindable(db_session, app, left=left, others={"mail:read": fresh})
    assert await reminders.remind(make_session_factory(db_engine), "https://app.example.com") == 1
    [item] = (await db_session.scalars(select(OutboxItem))).all()
    assert wording in item.payload["markdown"]
    assert (await stored(db_session, user)).reminded_at is not None


@pytest.mark.parametrize(
    ("left", "chat"),
    [
        (timedelta(days=3), "wecom"),
        (timedelta(hours=25), "wecom"),
        (timedelta(days=-3, hours=-1), "wecom"),
        (None, "wecom"),
        (timedelta(hours=12), None),
        (timedelta(hours=12), "feishu"),
        (timedelta(hours=12), "disabled"),
    ],
    ids=[
        "three-days-left",
        "25-hours-left",
        "long-expired",
        "unknown-expiry",
        "never-chatted",
        "chatted-on-feishu-only",
        "chatted-with-a-disabled-bot",
    ],
)
async def test_nobody_is_reminded_too_early_too_late_or_without_a_chat(
    db_session, db_engine, app, left, chat
):
    user = await remindable(db_session, app, left=left, chat=chat)
    assert await reminders.remind(make_session_factory(db_engine), "https://app.example.com") == 0
    assert (await db_session.scalars(select(OutboxItem))).all() == []
    # 没发出去就不能记成提醒过，否则真正临近到期时反而收不到。
    assert (await stored(db_session, user)).reminded_at is None
