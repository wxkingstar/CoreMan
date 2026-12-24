"""不授权消息这一档：向飞书申请的权限里没有任何消息权限，消息类接口一律不调；别的照常（含发邮件）。"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from coreman.core.assistants import chat_guard, message_range, provisioning
from coreman.core.assistants import tools as assistant_tools
from coreman.core.feishu_open import webpage
from coreman.core.feishu_personal import endpoints, permissions
from coreman.core.feishu_personal import service as personal
from coreman.core.feishu_personal.errors import PersonalError
from coreman.runtime.worker.chat import personal as chat_personal

# 应用把用得到的用户权限全开了。
APP_SCOPES = sorted(
    {scope for e in endpoints.ENDPOINTS.values() for scope in (*e.scopes, *e.also)}
    | {"im:message", "im:message.send_as_user", "offline_access"}
)


def is_message(endpoint: endpoints.Endpoint) -> bool:
    return any(permissions.is_message_scope(scope) for scope in endpoint.scopes)


async def requested(monkeypatch: pytest.MonkeyPatch, chosen: str) -> list[str]:
    """这个消息范围下，「全部」档位向飞书申请哪些权限。"""

    async def app_scopes(*_: Any, **__: Any) -> list[str]:
        return list(APP_SCOPES)

    monkeypatch.setattr(permissions, "app_user_scopes", app_scopes)
    row = SimpleNamespace(app_id="cli_example", message_range=chosen)
    return await personal._scopes_for_level(row, "app-secret", "all")  # type: ignore[arg-type]


async def test_no_message_permission_is_requested(monkeypatch: pytest.MonkeyPatch) -> None:
    scopes = await requested(monkeypatch, "none")
    assert [scope for scope in scopes if permissions.is_message_scope(scope)] == []
    # 含消息的那一种申请的，正好多出消息与群的权限。
    everything = await requested(monkeypatch, "all")
    extra = set(everything) - set(scopes)
    assert extra and all(permissions.is_message_scope(scope) for scope in extra)
    assert set(scopes) <= set(everything)


async def test_everything_but_messages_stays_reachable(monkeypatch: pytest.MonkeyPatch) -> None:
    granted = frozenset(await requested(monkeypatch, "none"))
    with_messages = frozenset(await requested(monkeypatch, "all"))
    for name, endpoint in endpoints.ENDPOINTS.items():
        reason = endpoints.denied(endpoint, "all", granted)
        if is_message(endpoint):
            assert reason is not None, name
        else:
            # 发邮件、改日程、处理审批等与含消息的那一种一样够得着。
            assert reason == endpoints.denied(endpoint, "all", with_messages), name
    assert endpoints.denied(endpoints.ENDPOINTS["mail.send_draft"], "all", granted) is None


def test_message_endpoints_are_refused_whatever_feishu_handed_back() -> None:
    """本人以前同意过消息权限、飞书又一并发了下来：平台照样不调消息类接口。"""
    row = SimpleNamespace(
        message_range="none",
        authorization_level="all",
        requested_scopes=list(APP_SCOPES),
        scopes=list(APP_SCOPES),
    )
    for name, endpoint in endpoints.ENDPOINTS.items():
        if endpoint.path.startswith("/im/"):
            with pytest.raises(PersonalError) as caught:
                personal._check(row, endpoint)  # type: ignore[arg-type]
            assert caught.value.code == "outside_selected_authorization", name
    personal._check(row, endpoints.ENDPOINTS["mail.send_draft"])  # type: ignore[arg-type]
    # 接口表里读消息、搜消息的入口都在 /im/ 下：上面这一道没有漏的。
    assert all(e.path.startswith("/im/") for e in endpoints.ENDPOINTS.values() if is_message(e))


def test_narrowing_and_its_report() -> None:
    scopes = ["offline_access", "im:message", "im:chat:read", "search:message", "mail:user_mailbox"]
    assert permissions.narrow(scopes, "none") == ["offline_access", "mail:user_mailbox"]
    assert permissions.range_enforced("none", ["offline_access", "mail:user_mailbox"])
    # 飞书把以前同意过的消息权限一并发了下来：如实报告没收住。
    assert not permissions.range_enforced("none", ["offline_access", "im:message"])
    with pytest.raises(ValueError, match="invalid_message_range"):
        permissions.narrow(scopes, "nothing")


def test_no_chat_is_managed() -> None:
    assert chat_guard.RANGE_KINDS["none"] == frozenset()
    assert set(chat_guard.RANGE_KINDS) == set(message_range.RANGES) == set(message_range.TITLES)
    assert set(message_range.HINTS) == set(message_range.RANGES)


def test_the_offer_lets_the_owner_choose(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = SimpleNamespace(tower_display_name=None, tower_web_url=None)
    monkeypatch.setattr(provisioning, "get_settings", lambda: settings)
    card = provisioning.offer_card("t")
    buttons = [item for item in card["body"]["elements"] if item["tag"] == "button"]
    assert [(button["text"]["content"], button["behaviors"][0]["value"]) for button in buttons] == [
        ("开通（不授权消息）", {"assistant": "provision_no_messages", "token": "t"}),
        ("开通（含消息）", {"assistant": "provision", "token": "t"}),
    ]
    assert provisioning.OFFER_ACTIONS == {"provision_no_messages": "none", "provision": "all"}
    text = str(card["body"]["elements"][0]["content"])
    assert "不申请任何消息权限" in text and "授权范围" in text
    # 授权卡片与欢迎语按选的那一种说话。
    plain = str(provisioning.grant_card("https://example.com/v", "none"))
    assert "不申请任何消息权限" in plain and "读消息" not in plain
    assert "读消息" in str(provisioning.grant_card("https://example.com/v"))
    assert webpage("https://example.com/v") in plain
    welcome = provisioning.welcome_text("none")
    assert "我不会看你的飞书消息" in welcome and "授权范围" in welcome
    assert "才开始看你的飞书消息" not in welcome


def test_the_turn_note_says_messages_are_off() -> None:
    def grant(chosen: str) -> Any:
        return SimpleNamespace(
            status="connected", token_enc=b"x", authorization_level="all", message_range=chosen
        )

    rules, note = chat_personal.feishu_guidance(
        grant("none"), "https://example.com", scheduled=False
    )
    # 规则段逐字不变（续聊时底座不认后来的变更），状态只进本轮块。
    assert (
        rules
        == chat_personal.feishu_guidance(grant("all"), "https://example.com", scheduled=False)[0]
    )
    assert "不含消息" in note and "含发邮件" in note and "授权范围" in note


def test_a_turn_without_personal_tools_keeps_only_its_groups() -> None:
    base = [
        {"name": "feishu_calendar_events", "description": "", "inputSchema": {"type": "object"}},
        {
            "name": "feishu_authorization_status",
            "description": "",
            "inputSchema": {"type": "object"},
        },
    ]
    groups = ("knowledge",)
    with_personal = {item["name"] for item in assistant_tools.definitions(base, groups=groups)}
    without = {
        item["name"] for item in assistant_tools.definitions(base, groups=groups, personal=False)
    }
    assert {"feishu_calendar_events", "feishu_authorization_status"} <= with_personal
    assert without == with_personal - {"feishu_calendar_events", "feishu_authorization_status"}
    assert without
