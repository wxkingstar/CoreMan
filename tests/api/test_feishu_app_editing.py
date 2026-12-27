"""飞书应用管理页的改动真的发到了飞书：申请权限、帮助文档链接、事件菜单，以及审核中的版本。"""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models import AuditLog
from coreman.core.feishu_apps import management
from tests.api.test_feishu_app_management import Feishu, _setup

APPLY = f"{management.V6_SCOPES}/apply"
V7 = "/open-apis/application/v7/applications/cli_bound"


async def _audits(db_session: AsyncSession, action: str) -> int:
    count = await db_session.scalar(
        select(func.count()).select_from(AuditLog).where(AuditLog.action == action)
    )
    return count or 0


def _app(feishu: Feishu) -> dict[str, Any]:
    data: Any = feishu.routes[("GET", management.V6_APP)][1]["data"]
    app: dict[str, Any] = data["app"]
    return app


async def test_scope_apply_reaches_feishu_and_refusals_are_explained(
    client: httpx.AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    feishu, _, bot = await _setup(client, db_session, monkeypatch)
    path = f"/api/admin/bots/{bot.id}/feishu-app/scopes/apply"
    r = await client.post(path)
    assert r.status_code == 200, r.text
    assert [(c.method, c.url.path) for c in feishu.calls] == [("POST", APPLY)]
    assert await _audits(db_session, "bot.feishu_app_scopes_apply") == 1

    # 飞书没受理：说明原因，也不留下「已申请」的审计。
    feishu.routes[("POST", APPLY)] = (400, {"code": 212004, "msg": "applied"})
    r = await client.post(path)
    assert r.status_code == 422 and "已经申请过" in r.json()["message"]
    assert await _audits(db_session, "bot.feishu_app_scopes_apply") == 1


async def test_help_link_is_sent_to_feishu(
    client: httpx.AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    feishu, _, bot = await _setup(client, db_session, monkeypatch)
    path = f"/api/admin/bots/{bot.id}/feishu-app/base"
    base = {"name": "销售助手", "description": "卖货"}

    r = await client.patch(path, json={**base, "help_use": "http://docs.example.com/guide"})
    assert r.status_code == 422 and feishu.calls == []

    link = "https://docs.example.com/guide"
    r = await client.patch(path, json={**base, "help_use": link, "language": "en_us"})
    assert r.status_code == 200, r.text
    # 没填时不带这个字段，免得把应用里原有的链接冲掉。
    r = await client.patch(path, json=base)
    assert r.status_code == 200, r.text
    assert [(c.method, c.url.path) for c in feishu.calls] == [("PATCH", f"{V7}/base")] * 2
    assert [json.loads(c.content) for c in feishu.calls] == [
        {"i18ns": [{"i18n_key": "en_us", **base, "help_use": link}]},
        {"i18ns": [{"i18n_key": "zh_cn", **base}]},
    ]


async def test_event_menu_carries_its_event_key(
    client: httpx.AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    feishu, _, bot = await _setup(client, db_session, monkeypatch)
    r = await client.patch(
        f"/api/admin/bots/{bot.id}/feishu-app/bot",
        json={
            "menu_enabled": True,
            "menus": [
                {"menu_id": "top", "name": "更多", "kind": "submenu"},
                {
                    "menu_id": "report",
                    "parent_menu_id": "top",
                    "name": "今日报表",
                    "kind": "event",
                    "event_key": "daily_report",
                },
            ],
        },
    )
    assert r.status_code == 200, r.text
    [sent] = feishu.calls
    assert (sent.method, sent.url.path) == ("PATCH", f"{V7}/ability")
    top, report = json.loads(sent.content)["bot"]["bot_menus"]
    assert "event_key" not in top
    assert report == {
        "menu_id": "report",
        "parent_menu_id": "top",
        "default_name": "今日报表",
        "i18n_name": {"zh_cn": "今日报表"},
        "sort": 0,
        "menu_content_type": management.MENU_TYPES["event"],
        "event_key": "daily_report",
    }


async def test_saving_menus_keeps_icons_and_names_in_other_languages(
    client: httpx.AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """在飞书后台配的图标和其他语言名称：读出来再存回去原样还在，只有改过的名称变。"""
    feishu, _, bot = await _setup(client, db_session, monkeypatch)
    path = f"/api/admin/bots/{bot.id}/feishu-app"
    nodes = [
        {
            "menu_id": "library",
            "default_name": "帮助",
            "i18n_name": {"zh_cn": "帮助", "en_us": "Help", "ja_jp": "ヘルプ"},
            "sort": 0,
            "menu_content_type": management.MENU_TYPES["message"],
            "ud_icon": {"token": "app_outlined", "color": "blue"},
        },
        {
            "menu_id": "custom",
            "default_name": "反馈",
            "i18n_name": {"zh_cn": "反馈", "en_us": "Feedback"},
            "sort": 1,
            "menu_content_type": management.MENU_TYPES["message"],
            "icon_file_key": "img_v3_demo",
        },
        {
            "menu_id": "plain",
            "default_name": "其他",
            "i18n_name": {"zh_cn": "其他"},
            "sort": 2,
            "menu_content_type": management.MENU_TYPES["message"],
        },
    ]
    # 没配图标时飞书可能给空值，不能当成图标存回去。
    read = [*nodes[:2], {**nodes[2], "icon_file_key": "", "ud_icon": {"token": "", "color": ""}}]
    _app(feishu)["online_version_id"] = "oav_online"
    version = {"ability": {"bot": {"bot_menu_enable": True, "bot_menus": read}}}
    feishu.routes[("GET", f"{management.V6_APP}/app_versions/oav_online")] = (
        200,
        {"code": 0, "data": {"app_version": {"version_id": "oav_online", **version}}},
    )
    menus = (await client.get(path)).json()["data"]["versions"]["online"]["bot"]["menus"]

    async def save() -> list[dict[str, Any]]:
        feishu.calls.clear()
        r = await client.patch(f"{path}/bot", json={"menu_enabled": True, "menus": menus})
        assert r.status_code == 200, r.text
        return json.loads(feishu.calls[-1].content)["bot"]["bot_menus"]

    assert await save() == nodes
    menus[0]["name"] = "使用帮助"
    renamed = {"zh_cn": "使用帮助", "en_us": "Help", "ja_jp": "ヘルプ"}
    assert (await save())[0] == {**nodes[0], "default_name": "使用帮助", "i18n_name": renamed}


LINK = {"name": "文档", "kind": "link", "pc_url": "https://docs.example.com"}


@pytest.mark.parametrize(
    ("menus", "reason"),
    [
        ([{"menu_id": "a", "name": "报表", "kind": "event"}], "事件菜单需要填写事件标识"),
        ([{**LINK, "menu_id": "a"}, {**LINK, "menu_id": "a"}], "菜单标识不能重复"),
        (
            [{**LINK, "menu_id": "a"}, {**LINK, "menu_id": "b", "parent_menu_id": "a"}],
            "子菜单只能挂在",
        ),
        (
            [
                {"menu_id": "a", "name": "报表", "kind": "event", "event_key": "report"},
                {**LINK, "menu_id": "b", "parent_menu_id": "a"},
            ],
            "子菜单只能挂在",
        ),
        ([{**LINK, "menu_id": "b", "parent_menu_id": "gone"}], "子菜单只能挂在"),
    ],
    ids=[
        "event-without-key",
        "duplicate-id",
        "parent-is-a-link",
        "parent-is-an-event",
        "parent-missing",
    ],
)
async def test_broken_menus_are_stopped_before_feishu(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    menus: list[dict[str, Any]],
    reason: str,
) -> None:
    feishu, _, bot = await _setup(client, db_session, monkeypatch)
    r = await client.patch(
        f"/api/admin/bots/{bot.id}/feishu-app/bot", json={"menu_enabled": True, "menus": menus}
    )
    assert r.status_code == 422 and reason in r.text
    assert feishu.calls == []


async def test_overview_shows_the_version_under_review_next_to_the_online_one(
    client: httpx.AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    feishu, _, bot = await _setup(client, db_session, monkeypatch)
    path = f"/api/admin/bots/{bot.id}/feishu-app"
    app = _app(feishu)

    def version(version_id: str, number: str, menu: str) -> None:
        bot_ability = {
            "bot_menu_enable": True,
            "bot_menus": [{"menu_id": "m", "default_name": menu, "menu_content_type": 3}],
        }
        feishu.routes[("GET", f"{management.V6_APP}/app_versions/{version_id}")] = (
            200,
            {
                "code": 0,
                "data": {
                    "app_version": {
                        "version_id": version_id,
                        "version": number,
                        "ability": {"bot": bot_ability},
                    }
                },
            },
        )

    version("oav_online", "1.0.3", "线上菜单")
    version("oav_review", "1.0.4", "新菜单")

    app["online_version_id"] = "oav_online"
    data = (await client.get(path)).json()["data"]
    assert data["app"]["under_review"] is False and data["versions"]["under_review"] is None

    app["unaudit_version_id"] = "oav_review"
    data = (await client.get(path)).json()["data"]
    assert data["app"]["under_review"] is True
    review, online = data["versions"]["under_review"], data["versions"]["online"]
    # 编辑菜单以审核中的版本为底稿：内容也要读得到，不能只有一个标记。
    assert (review["version"], review["bot"]["menus"][0]["name"]) == ("1.0.4", "新菜单")
    assert (online["version"], online["bot"]["menus"][0]["name"]) == ("1.0.3", "线上菜单")

    # 第一次提交发布：还没有线上版本，审核中的照样要看得到。
    app["online_version_id"] = ""
    data = (await client.get(path)).json()["data"]
    assert data["app"]["under_review"] is True and data["versions"]["online"] is None
    assert data["versions"]["under_review"]["version"] == "1.0.4"
