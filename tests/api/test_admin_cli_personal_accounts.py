"""管理命令：撤销自己的飞书个人授权，以及自己的企业微信绑定（档位、扫码、续期）。"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from urllib.parse import parse_qs

import httpx
import pytest
import respx

from coreman.admin_cli import schedules
from coreman.core.bots.secrets import CREDENTIALS_AAD
from coreman.core.crypto import Cipher
from coreman.core.db.models import Bot, User, UserIdentity, WecomPersonalBinding
from coreman.core.feishu_personal.revocation import REVOKE_URL
from coreman.core.wecom_personal import binding
from coreman.core.wecom_personal.service import credentials
from tests.api.test_admin_cli import add_user, cli  # noqa: F401
from tests.api.test_feishu_personal import grant
from tests.api.test_wecom_binding import mock_wecom
from tests.api.test_wecom_bot_provisions import _bound, _fake
from tests.api.test_wecom_personal import PERSONAL_BOT, PERSONAL_SECRET, SENDER, bind
from tests.integration.worker_helpers import MASTER, seed_bot

CIPHER = Cipher(MASTER)
# grant、bind 只用到应用里的加密器，不必为造数据再起一个应用。
APP = SimpleNamespace(state=SimpleNamespace(cipher=CIPHER))


async def feishu_bots(session) -> tuple[Bot, Bot]:
    """两个共用一个飞书应用的员工，按名称排在前面的是「A 客服」。"""
    first, _, _ = await seed_bot(session)
    first.platform = "feishu"
    first.credentials_enc = CIPHER.encrypt(
        json.dumps({"app_id": "cli_test", "app_secret": "app-secret"}), CREDENTIALS_AAD
    )
    second = Bot(
        bot_key="a_bot",
        platform="feishu",
        name="A 客服",
        created_by=first.created_by,
        model=first.model,
        working_dir="/data/skills/a_bot",
        credentials_enc=first.credentials_enc,
    )
    session.add(second)
    await session.commit()
    return first, second


async def test_feishu_revoke_only_withdraws_the_named_bot(cli, db_session):  # noqa: F811
    sales, support = await feishu_bots(db_session)
    alice = await add_user(db_session, "alice")
    bob = await add_user(db_session, "bob")
    mine = await grant(db_session, APP, sales, alice)
    mine_elsewhere = await grant(db_session, APP, support, alice)
    theirs = await grant(db_session, APP, sales, bob)

    async def connected() -> list[bool]:
        rows: list[bool] = []
        for row in (mine, mine_elsewhere, theirs):
            await db_session.refresh(row)
            rows.append(row.status == "connected" and row.token_enc is not None)
        return rows

    code, _, err = await cli("me", "feishu-revoke", "没有这个", "--yes", "--as", "alice")
    assert code == 1 and "找不到飞书个人授权" in err
    code, _, err = await cli("me", "feishu-revoke", "销售", "--as", "alice")
    assert code == 1 and "销售" in err and "--yes" in err
    assert await connected() == [True, True, True]

    with respx.mock as mock:
        route = mock.post(REVOKE_URL).mock(return_value=httpx.Response(200, json={"code": 0}))
        code, out, err = await cli("me", "feishu-revoke", "销售", "--yes", "--as", "alice")
    assert code == 0, err
    # 两个令牌都要请飞书作废，只作废一个等于没撤。
    sent = [parse_qs(call.request.content.decode()) for call in route.calls]
    assert {form["token"][0] for form in sent} == {"user-secret", "refresh-secret"}
    assert out.strip() == "已撤销给 销售 的飞书个人授权"
    assert await connected() == [False, True, True]

    # 本地已停用，但飞书没确认：要提醒本人自己去看一眼。
    with respx.mock as mock:
        mock.post(REVOKE_URL).mock(return_value=httpx.Response(500))
        code, out, err = await cli("me", "feishu-revoke", "A 客服", "--yes", "--as", "alice")
    assert code == 0 and "飞书侧未确认撤销" in out, err
    assert await connected() == [False, False, True]


class Clock:
    """命令行的等待与服务端的轮询间隔、二维码有效期走同一个时钟：等待只把时间往前拨。"""

    def __init__(self) -> None:
        self.elapsed = 0.0
        self.waits: list[float] = []

    def now(self) -> datetime:
        return datetime.now(UTC) + timedelta(seconds=self.elapsed)

    def monotonic(self) -> float:
        return self.elapsed

    async def sleep(self, seconds: float) -> None:
        self.waits.append(seconds)
        self.elapsed += seconds


@pytest.fixture
def clock(monkeypatch) -> Clock:
    fake = Clock()
    monkeypatch.setattr(schedules, "time", SimpleNamespace(monotonic=fake.monotonic))
    monkeypatch.setattr(schedules, "asyncio", SimpleNamespace(sleep=fake.sleep))
    monkeypatch.setattr(binding, "_now", fake.now)
    return fake


@pytest.fixture
async def alice(db_session) -> User:
    user = await add_user(db_session, "alice")
    db_session.add(
        UserIdentity(user_id=user.id, platform="wecom", platform_user_id="alice", open_id=SENDER)
    )
    await db_session.commit()
    return user


async def stored(session, user: User) -> WecomPersonalBinding:
    row = await session.get(WecomPersonalBinding, user.id, populate_existing=True)
    assert row is not None
    return row


async def test_wecom_level_and_switch_change_one_at_a_time(cli, db_session, alice):  # noqa: F811
    code, _, err = await cli("me", "wecom-set", "--level", "readonly", "--as", "alice")
    assert code == 1 and "还没有绑定企业微信" in err
    await bind(db_session, APP, alice, level="all")

    code, _, err = await cli("me", "wecom-set", "--as", "alice")
    assert code == 1 and "没有要修改的字段" in err
    code, out, err = await cli("me", "wecom-set", "--level", "readonly", "--as", "alice")
    assert code == 0 and "readonly" in out, err
    row = await stored(db_session, alice)
    assert (row.authorization_level, row.enabled) == ("readonly", True)
    code, _, err = await cli("me", "wecom-set", "--enabled", "off", "--as", "alice")
    assert code == 0, err
    row = await stored(db_session, alice)
    assert (row.authorization_level, row.enabled, row.status) == ("readonly", False, "bound")


async def test_wecom_scan_waits_until_the_member_has_scanned(
    cli,  # noqa: F811
    db_session,
    alice,
    clock,
    monkeypatch,
):
    fake = _fake(monkeypatch)
    # 只要链接时马上返回，不替他等。
    code, out, err = await cli("me", "wecom-scan", "--no-wait", "--as", "alice")
    assert code == 0 and "https://work.weixin.qq.com/ai/qc/" in out, err
    assert clock.waits == [] and fake.queried == []

    waiting, bound = await fake.query("x"), _bound(PERSONAL_BOT, PERSONAL_SECRET)
    fake.queried.clear()
    fake.results = [waiting, bound]
    with respx.mock as mock:
        mock_wecom(mock)
        code, out, err = await cli("me", "wecom-scan", "--as", "alice")
    assert code == 0 and "扫码：succeeded" in out, err
    # 有效期内沿用同一个二维码；按服务端给的间隔查，查到结果就停。
    assert len(fake.generated) == 1 and len(fake.queried) == 2
    assert clock.waits == [binding.POLL_SECONDS] * 2
    row = await stored(db_session, alice)
    assert (row.status, row.scan_status) == ("bound", "succeeded")
    assert credentials(CIPHER, row) == (PERSONAL_BOT, PERSONAL_SECRET)
    assert PERSONAL_SECRET not in out


async def test_wecom_scan_reports_failure_when_the_code_was_not_confirmed_by_the_member(
    cli,  # noqa: F811
    db_session,
    alice,
    clock,
    monkeypatch,
):
    fake = _fake(monkeypatch)
    fake.results = [_bound(PERSONAL_BOT, PERSONAL_SECRET)]
    with respx.mock as mock:
        mock_wecom(mock, authorizer="wo-someone-else-0000000000000000000")
        code, out, err = await cli("me", "wecom-scan", "--as", "alice")
    assert code == 1 and "扫码：failed identity_unlinked" in out, err
    assert (await stored(db_session, alice)).status == "unbound"


async def test_wecom_scan_timeout_leaves_the_session_open_until_cancelled(
    cli,  # noqa: F811
    db_session,
    alice,
    clock,
    monkeypatch,
):
    _fake(monkeypatch)
    code, out, _ = await cli("me", "wecom-scan", "--timeout", "5", "--as", "alice")
    assert code == 1 and "等待超时" in out and "wecom-scan-cancel" in out
    assert clock.waits == [binding.POLL_SECONDS] * 2
    # 停止等待不等于取消：本人稍后扫码，照样由后台完成绑定。
    row = await stored(db_session, alice)
    assert row.scan_status == "pending" and row.scan_enc is not None

    code, out, err = await cli("me", "wecom-scan-cancel", "--as", "alice")
    assert code == 0 and "扫码：cancelled" in out, err
    row = await stored(db_session, alice)
    assert row.scan_status == "cancelled" and row.scan_enc is None


async def test_wecom_renewed_restarts_the_validity_but_a_check_does_not(cli, db_session, alice):  # noqa: F811
    old = datetime.now(UTC) - timedelta(days=6)
    await bind(
        db_session,
        APP,
        alice,
        capabilities={"todo:read": {"state": "ok", "authorized_at": old.isoformat()}},
    )

    async def authorized_at() -> datetime:
        entry = (await stored(db_session, alice)).capabilities["todo:read"]
        assert entry["state"] == "ok"
        return datetime.fromisoformat(entry["authorized_at"])

    with respx.mock as mock:
        mock_wecom(mock)
        code, out, err = await cli("me", "wecom-check", "--as", "alice")
        assert code == 0 and "todo" in out, err
        assert await authorized_at() == old
        code, out, err = await cli("me", "wecom-renewed", "--as", "alice")
    assert code == 0 and "todo" in out, err
    assert await authorized_at() > old + timedelta(days=5)
