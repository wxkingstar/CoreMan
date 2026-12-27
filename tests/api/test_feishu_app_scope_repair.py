"""缺权限提醒的两头：真的去问飞书应用缺什么，以及补齐没发起、没成功时卡片怎么说。"""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.bots.secrets import CREDENTIALS_AAD, encrypt_json
from coreman.core.db.models import FeishuAppRegistration
from coreman.core.feishu_apps import management, manifest, registration, scope_prompt
from coreman.core.feishu_apps.scope_prompt import fetch_missing as real_fetch_missing
from coreman.core.platforms.feishu import FeishuClient
from tests.api.test_feishu_app_registrations import URL
from tests.api.test_feishu_app_scope_prompt import (
    MISSING,
    _action,
    _app_lacks,
    _click,
    _creator_setup,
    _fake_scan,
    _outbox,
    _started,
)

OBSERVE = "im:message.group_msg.include_bot:read"


class FeishuApp:
    """飞书那边的应用信息：默认清单里的权限全开（没开旁听要的那几项）。"""

    def __init__(self) -> None:
        self.tenant = set(manifest.tenant_scopes())
        self.user = set(manifest.USER_SCOPES)
        self.failure: Callable[[httpx.Request], httpx.Response] | None = None

    def handle(self, request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("tenant_access_token/internal"):
            return httpx.Response(200, json={"code": 0, "tenant_access_token": "t", "expire": 7200})
        assert (request.method, request.url.path) == ("GET", management.V6_APP)
        if self.failure is not None:
            return self.failure(request)
        scopes = [
            {
                "scope": name,
                "token_types": [
                    kind
                    for kind, granted in (("tenant", self.tenant), ("user", self.user))
                    if name in granted
                ],
            }
            for name in sorted(self.tenant | self.user)
        ]
        return httpx.Response(
            200, json={"code": 0, "data": {"app": {"app_id": "cli_test", "scopes": scopes}}}
        )

    def client(self, app_id: str, secret: str) -> FeishuClient:
        assert (app_id, secret) == ("cli_test", "app-secret")
        http = httpx.AsyncClient(
            base_url="https://open.feishu.cn", transport=httpx.MockTransport(self.handle)
        )
        return FeishuClient(app_id, secret, http=http)


@pytest.fixture
def feishu_app(monkeypatch: pytest.MonkeyPatch) -> FeishuApp:
    fake = FeishuApp()
    monkeypatch.setattr(scope_prompt, "FeishuClient", fake.client)
    # tests/conftest.py 默认把查询换成「查不到」，这里换回真的。
    monkeypatch.setattr(scope_prompt, "fetch_missing", real_fetch_missing)
    return fake


def _text(card: dict[str, Any]) -> str:
    return "\n".join(e["content"] for e in card["body"]["elements"] if e["tag"] == "markdown")


def _buttons(card: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    return [
        (e["text"]["content"], e["behaviors"][0])
        for e in card["body"]["elements"]
        if e["tag"] == "button"
    ]


def _retry(task: Any) -> list[tuple[str, dict[str, Any]]]:
    return [("重新补齐", {"type": "callback", "value": _action(task)})]


async def _last_card(db_session: AsyncSession, kind: str = "card_update") -> dict[str, Any]:
    card: dict[str, Any] = (await _outbox(db_session, kind))[-1].payload["card"]
    return card


async def test_the_card_lists_what_feishu_says_the_app_lacks(
    app: FastAPI, db_session: AsyncSession, feishu_app: FeishuApp
) -> None:
    bot, user, task = await _creator_setup(db_session, app)
    cipher = app.state.cipher
    assert not await scope_prompt.offer(db_session, cipher, bot, user.id, "oc_private", task.id)

    # docx:document:readonly 两种身份都要：只开了用户身份的，应用身份仍算缺。
    assert "docx:document:readonly" in feishu_app.user
    feishu_app.tenant.remove("docx:document:readonly")
    feishu_app.user.remove("im:message.send_as_user")
    scope_prompt._checked.clear()
    assert await scope_prompt.offer(db_session, cipher, bot, user.id, "oc_private", task.id)
    text = _text(await _last_card(db_session, "send"))
    assert "还缺 2 项权限" in text
    assert "缺少：docx:document:readonly、im:message.send_as_user\n" in text


async def test_an_observing_bot_is_asked_for_and_repaired_with_the_observe_scope(
    app: FastAPI, db_session: AsyncSession, feishu_app: FeishuApp, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, user, task = await _creator_setup(db_session, app)
    cipher = app.state.cipher
    feishu_app.tenant |= set(manifest.GROUP_HISTORY_SCOPES)
    # 没开旁听的员工不为这一项打扰创建者。
    assert not await scope_prompt.offer(db_session, cipher, bot, user.id, "oc_private", task.id)

    bot.group_observe = "shadow"
    await db_session.commit()
    scope_prompt._checked.clear()
    assert await scope_prompt.offer(db_session, cipher, bot, user.id, "oc_private", task.id)
    text = _text(await _last_card(db_session, "send"))
    assert "还缺 1 项权限" in text and f"缺少：{OBSERVE}\n" in text

    # 点了补齐要连这一项一起申请，否则确认完仍然缺，第二天又来提醒。
    fake = _fake_scan(monkeypatch)
    out = await scope_prompt.handle(db_session, cipher, bot, _click(), _action(task))
    assert out == "feishu_app_scopes_started"
    assert fake.begins[-1]["observe"] is True


def _offline(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("offline", request=request)


@pytest.mark.parametrize(
    "failure",
    [
        lambda request: httpx.Response(200, json={"code": 0, "data": {}}),
        lambda request: httpx.Response(400, json={"code": 99991672, "msg": "denied"}),
        _offline,
    ],
    ids=["no-app-in-response", "refused", "network"],
)
async def test_an_unreadable_app_is_neither_lacking_nor_complete(
    app: FastAPI,
    db_session: AsyncSession,
    feishu_app: FeishuApp,
    monkeypatch: pytest.MonkeyPatch,
    failure: Callable[[httpx.Request], httpx.Response],
) -> None:
    bot, user, task = await _creator_setup(db_session, app)
    cipher = app.state.cipher
    feishu_app.failure = failure
    # 读不到应用信息时权限列表是空的，不能当成全部缺失去提醒。
    assert not await scope_prompt.offer(db_session, cipher, bot, user.id, "oc_private", task.id)
    assert await _outbox(db_session, "send") == []

    # 之前发出的卡片被点：也不能当成已经补齐，照常发起。
    _fake_scan(monkeypatch)
    out = await scope_prompt.handle(db_session, cipher, bot, _click(), _action(task))
    assert out == "feishu_app_scopes_started"
    assert [b[0] for b in _buttons(await _last_card(db_session))] == ["去飞书确认"]


async def test_clicking_when_no_app_is_bound_says_so(
    app: FastAPI, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, _, task = await _creator_setup(db_session, app)
    cipher = app.state.cipher
    bot.credentials_enc = encrypt_json(cipher, {}, CREDENTIALS_AAD)
    fake = _fake_scan(monkeypatch)
    out = await scope_prompt.handle(db_session, cipher, bot, _click(), _action(task))
    assert out == "feishu_app_scopes_unbound" and fake.begins == []
    card = await _last_card(db_session)
    assert "还没有关联飞书应用" in _text(card) and _buttons(card) == []


async def test_a_scan_that_cannot_start_explains_and_can_be_retried(
    app: FastAPI, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, user, task = await _creator_setup(db_session, app)
    cipher = app.state.cipher
    _app_lacks(monkeypatch, MISSING)
    fake = _fake_scan(monkeypatch)

    async def down(**kwargs: object) -> registration.Begin:
        raise registration.RegistrationError("upstream_unavailable")

    monkeypatch.setattr(registration, "begin", down)
    out = await scope_prompt.handle(db_session, cipher, bot, _click(1), _action(task))
    await db_session.commit()
    assert out == "feishu_app_scopes_unavailable"
    card = await _last_card(db_session)
    assert "飞书暂时无法创建应用（upstream_unavailable）" in _text(card)
    assert _buttons(card) == _retry(task)
    assert list(await db_session.scalars(select(FeishuAppRegistration))) == []

    # 飞书恢复后点「重新补齐」：换成确认链接。
    monkeypatch.setattr(registration, "begin", fake.begin)
    out = await scope_prompt.handle(db_session, cipher, bot, _click(2), _action(task))
    await db_session.commit()
    assert out == "feishu_app_scopes_started"
    assert _buttons(await _last_card(db_session)) == [
        ("去飞书确认", {"type": "open_url", "default_url": URL})
    ]

    # 一小时内发起得太多：不再找飞书要二维码，原因写在卡片上。
    db_session.add_all(
        FeishuAppRegistration(
            user_id=user.id,
            bot_id=bot.id,
            purpose="update",
            status="cancelled",
            expires_at=datetime.now(UTC),
        )
        for _ in range(9)
    )
    await db_session.commit()
    out = await scope_prompt.handle(db_session, cipher, bot, _click(3), _action(task))
    assert out == "feishu_app_scopes_unavailable" and len(fake.begins) == 1
    card = await _last_card(db_session)
    assert "过于频繁" in _text(card) and _buttons(card) == _retry(task)


@pytest.mark.parametrize(
    ("result", "late", "status", "reason"),
    [
        (registration.Poll("expired"), False, "expired", "确认链接过期了（10 分钟内有效）"),
        (None, True, "expired", "确认链接过期了（10 分钟内有效）"),
        (
            registration.Poll("succeeded", "cli_other", "other-secret", "ou_x"),
            False,
            "failed",
            "确认的不是这个员工绑定的飞书应用",
        ),
        (registration.Poll("lark_unsupported"), False, "failed", "飞书没有完成补齐"),
    ],
    ids=["feishu-says-expired", "past-our-deadline", "another-app", "other-failure"],
)
async def test_an_unfinished_repair_tells_why_and_offers_a_retry(
    app: FastAPI,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    result: registration.Poll | None,
    late: bool,
    status: str,
    reason: str,
) -> None:
    bot, _, task, fake, row = await _started(db_session, app, monkeypatch)
    before = bot.credentials_enc
    if result is not None:
        fake.results.append(result)
    if late:
        row.expires_at = datetime.now(UTC) - timedelta(seconds=1)
        await db_session.commit()

    await scope_prompt.sweep(app.state.session_factory, app.state.cipher)
    await db_session.refresh(row)
    await db_session.refresh(bot)
    assert (row.status, row.secret_enc) == (status, None)
    assert bot.credentials_enc == before
    card = await _last_card(db_session)
    assert reason in _text(card) and "需要的话再点一次" in _text(card)
    assert _buttons(card) == _retry(task)
    assert "other-secret" not in json.dumps(card, ensure_ascii=False)
