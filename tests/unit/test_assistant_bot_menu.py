"""个人助理千人千面菜单构造、条件判断与飞书接口封装的单元测试。"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

from coreman.core.assistants import bot_menu
from coreman.core.feishu_apps import management
from coreman.core.platforms.feishu import FeishuClient, FeishuError


def _mock_client(handler: Any) -> FeishuClient:
    http = httpx.AsyncClient(
        base_url="https://open.feishu.cn",
        transport=httpx.MockTransport(handler),
    )
    client = FeishuClient("cli_example", "secret", http=http)
    client._tokens["tenant"] = ("t-token", 10**12)
    return client


def test_build_items_without_shift_hides_shift_submenu() -> None:
    items = bot_menu.build_items(show_shift=False, assistant_url="https://example.com/my-assistant")
    assert [item["name"] for item in items] == ["看板", "设置"]
    assert items[0]["behaviors"] == [{"type": "send_message", "is_primary": True}]
    assert "children" not in items[0]

    settings_children = items[1]["children"]
    assert [child["name"] for child in settings_children] == ["授权范围", "我的助理"]
    assert settings_children[0]["behaviors"] == [{"type": "send_message", "is_primary": True}]
    assert settings_children[1]["behaviors"][0]["type"] == "target"
    assert (
        settings_children[1]["behaviors"][0]["target"]["common_url"]
        == "https://example.com/my-assistant"
    )


def test_build_items_with_shift_includes_shift_submenu() -> None:
    items = bot_menu.build_items(show_shift=True, assistant_url=None)
    assert [item["name"] for item in items] == ["看板", "上下班", "设置"]
    assert [child["name"] for child in items[1]["children"]] == ["上班", "下班"]
    assert [child["name"] for child in items[2]["children"]] == ["授权范围"]
    for item in items:
        assert item["i18n_name"] == {"zh_cn": item["name"]}
        assert ("behaviors" in item) ^ ("children" in item)


def test_assistant_page_url_requires_https() -> None:
    assert bot_menu.assistant_page_url("https://example.com/") == "https://example.com/my-assistant"
    assert bot_menu.assistant_page_url("http://localhost:8080") is None
    assert bot_menu.assistant_page_url("") is None


def test_should_show_shift_matrix() -> None:
    now = datetime(2026, 12, 21, 9, 0, tzinfo=UTC)
    assert bot_menu.should_show_shift(
        assistant_state="active", watch_enabled=True, paused_at=None, message_range="all"
    )
    assert bot_menu.should_show_shift(
        assistant_state="active", watch_enabled=True, paused_at=None, message_range="group"
    )
    assert bot_menu.should_show_shift(
        assistant_state="active", watch_enabled=True, paused_at=None, message_range=None
    )
    assert not bot_menu.should_show_shift(
        assistant_state="active", watch_enabled=False, paused_at=None, message_range="all"
    )
    assert not bot_menu.should_show_shift(
        assistant_state="active", watch_enabled=True, paused_at=now, message_range="all"
    )
    assert not bot_menu.should_show_shift(
        assistant_state="active", watch_enabled=True, paused_at=None, message_range="none"
    )
    assert not bot_menu.should_show_shift(
        assistant_state="provisioning", watch_enabled=True, paused_at=None, message_range="all"
    )


async def test_set_and_delete_user_bot_menu_requests() -> None:
    seen: list[tuple[str, str, dict[str, Any]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode()) if request.content else {}
        seen.append((request.method, str(request.url), body))
        if request.method == "POST":
            return httpx.Response(200, json={"code": 0, "data": {"bot_menu": {"bot_menu_id": "1"}}})
        if body.get("user_id") == "missing":
            return httpx.Response(
                400, json={"code": management.BOT_MENU_NOT_FOUND, "msg": "no valid menu found"}
            )
        if body.get("user_id") == "invisible":
            return httpx.Response(
                400,
                json={"code": management.BOT_MENU_USER_INVISIBLE, "msg": "invisible"},
            )
        return httpx.Response(200, json={"code": 0, "data": {}})

    client = _mock_client(handler)
    try:
        items = bot_menu.build_items(
            show_shift=False, assistant_url="https://example.com/my-assistant"
        )
        data = await management.set_user_bot_menu(client, user_id="u_1", items=items)
        assert data == {"bot_menu": {"bot_menu_id": "1"}}
        await management.delete_user_bot_menu(client, user_id="u_1")
        # 菜单本来就不存在时（40000027）幂等成功。
        await management.delete_user_bot_menu(client, user_id="missing")
        with pytest.raises(FeishuError) as exc:
            await management.delete_user_bot_menu(client, user_id="invisible")
        assert exc.value.code == management.BOT_MENU_USER_INVISIBLE
    finally:
        await client._http.aclose()

    assert seen[0][0] == "POST"
    assert seen[0][1].endswith("/open-apis/bot/v3/bot_menu?user_id_type=user_id")
    assert seen[0][2]["user_id"] == "u_1"
    assert [i["name"] for i in seen[0][2]["bot_menu"]["bot_menu_items"]] == ["看板", "设置"]
    assert seen[1][0] == "DELETE"
    assert seen[1][1].endswith("/open-apis/bot/v3/bot_menu?user_id_type=user_id")
    assert seen[1][2] == {"user_id": "u_1"}
