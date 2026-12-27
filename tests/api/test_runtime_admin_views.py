"""运行时管理页读到的内容：实例筛选、私有实例的实时状态、今日用量、进程是否在线、删除模型。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, tzinfo
from types import ModuleType
from typing import Any

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.api.routers import relay_agent, runtime
from coreman.core.db.models import (
    AuditLog,
    Bot,
    ChatLog,
    ModelCatalog,
    ProcessInstance,
    RelayServer,
    Team,
)
from tests.api.conftest import login_as, login_existing
from tests.fakes.runtime_node import add_node_relay

RELAYS = "/api/admin/relay-servers"
CATALOG = "/api/admin/model-catalog"
NOW = datetime(2026, 3, 10, 15, 30, tzinfo=UTC)


def freeze(monkeypatch: pytest.MonkeyPatch, module: ModuleType) -> None:
    """把这个路由看到的「现在」固定下来：跨零点、机器卡顿都不影响结果。"""

    class Frozen(datetime):
        @classmethod
        def now(cls, tz: tzinfo | None = None) -> datetime:
            return NOW.astimezone(tz)

    monkeypatch.setattr(module, "datetime", Frozen)


async def test_private_runtime_live_status_is_only_for_its_owner(
    client: httpx.AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    owner = await login_as(client, db_session, role="ai_committee")
    relay = await add_node_relay(db_session, name="laptop", visibility="private", owner_id=owner.id)
    await db_session.commit()
    asked: list[str] = []

    async def node(target: RelayServer, _: Any, operation: str) -> dict[str, Any]:
        asked.append(operation)
        return {"active_tasks": [{"bot_key": "demo-bot", "speaker": "员工甲"}]}

    monkeypatch.setattr(relay_agent, "call_agent", node)
    url = f"{RELAYS}/{relay.id}/live-status"

    await login_as(client, db_session, role="platform_admin")
    hidden = await client.get(url)
    assert hidden.status_code == 404 and "员工甲" not in hidden.text
    assert asked == []

    await login_existing(client, db_session, owner)
    shown = await client.get(url)
    assert shown.status_code == 200, shown.text
    assert shown.json()["data"]["active_tasks"][0]["speaker"] == "员工甲"


async def test_today_usage_counts_only_today_in_utc(
    client: httpx.AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    freeze(monkeypatch, relay_agent)
    relay = await add_node_relay(db_session, name="busy")
    other = await add_node_relay(db_session, name="other")
    midnight = NOW.replace(hour=0, minute=0)

    def log(request_at: datetime, tokens: int, server: RelayServer = relay) -> ChatLog:
        return ChatLog(
            bot_id=relay.id,
            bot_key="demo-bot",
            platform="wecom",
            relay_server_id=server.id,
            chat_type="single",
            message_type="text",
            status="success",
            request_at=request_at,
            input_tokens=tokens,
            output_tokens=tokens,
        )

    db_session.add_all(
        [
            log(midnight - timedelta(seconds=1), 1000),
            log(midnight, 1),
            log(NOW, 20),
            log(midnight + timedelta(days=1), 4000),
            log(NOW, 300, other),
        ]
    )
    await db_session.commit()
    await login_as(client, db_session, role="platform_admin")

    usage = (await client.get(f"{RELAYS}/{relay.id}/today-usage")).json()["data"]
    assert usage["since"] == "2026-03-10T00:00:00+00:00"
    assert (usage["total"], usage["input_tokens"], usage["output_tokens"]) == (2, 21, 21)
    assert usage["token_reported"] == 2


async def test_relay_list_filters(client: httpx.AsyncClient, db_session: AsyncSession) -> None:
    sales, support = Team(slug="sales", name_zh="甲组"), Team(slug="support", name_zh="乙组")
    db_session.add_all([sales, support])
    await db_session.flush()
    await add_node_relay(db_session, name="alpha", provider="claude", team_id=sales.id)
    await add_node_relay(db_session, name="beta", provider="codex", team_id=support.id)
    await add_node_relay(db_session, name="gamma", provider="claude", is_active=False)
    await db_session.commit()
    await login_as(client, db_session, role="platform_admin")

    async def names(**params: str) -> list[str]:
        data = (await client.get(RELAYS, params=params)).json()["data"]
        assert data["total"] == len(data["items"])
        return [item["name"] for item in data["items"]]

    assert await names() == ["alpha / claude", "beta / codex", "gamma / claude"]
    # 选运行时的地方都带 is_active=true：停用的不能出现在可选名单里。
    assert await names(is_active="true") == ["alpha / claude", "beta / codex"]
    assert await names(is_active="false") == ["gamma / claude"]
    assert await names(model_provider="codex") == ["beta / codex"]
    assert await names(team_id=str(sales.id)) == ["alpha / claude"]
    assert await names(is_active="true", model_provider="claude") == ["alpha / claude"]


async def test_process_is_alive_only_while_its_heartbeat_is_fresh(
    client: httpx.AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    freeze(monkeypatch, runtime)

    def process(name: str, silent: int, **values: Any) -> ProcessInstance:
        return ProcessInstance(
            id=name,
            service="worker",
            version="dev",
            started_at=NOW - timedelta(hours=1),
            heartbeat_at=NOW - timedelta(seconds=silent),
            **values,
        )

    db_session.add_all(
        [
            process("a-stopped", 120, stopped_at=NOW - timedelta(seconds=60)),
            process("b-beating", 5),
            process("c-late", 59),
            process("d-gone", 61),
            process("e-long-gone", 120),
        ]
    )
    await db_session.commit()
    await login_as(client, db_session, role="team_lead")

    rows = (await client.get("/api/admin/runtime/instances")).json()["data"]
    # 没人收尸的进程没有 stopped_at，只能靠心跳看出它已经不在；已停止的排在最后。
    assert [(row["id"], row["alive"], row["stopped_at"] is not None) for row in rows] == [
        ("b-beating", True, False),
        ("c-late", True, False),
        ("d-gone", False, False),
        ("e-long-gone", False, False),
        ("a-stopped", False, True),
    ]


async def add_models(session: AsyncSession) -> None:
    """一个只在用例里出现的 AI 类型：默认的、退役的各一个，备用的两个，排序依次降低。"""
    for model, sort_order, flags in (
        ("demo/main", 30, {"is_default": True}),
        ("demo/old", 20, {"retired": True}),
        ("demo/spare", 10, {}),
        ("demo/last", 5, {}),
    ):
        session.add(ModelCatalog(provider="demo", model=model, sort_order=sort_order, **flags))
    await session.commit()


async def defaults(client: httpx.AsyncClient) -> dict[str, bool]:
    rows = (await client.get(CATALOG, params={"provider": "demo"})).json()["data"]
    return {row["model"]: row["is_default"] for row in rows}


async def test_model_used_by_a_bot_without_runtime_cannot_be_deleted(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    """还没分配运行时的员工看不出属于哪种 AI，按在用处理。"""
    admin = await login_as(client, db_session, role="platform_admin")
    await add_models(db_session)
    bot = Bot(
        bot_key="demo-bot",
        platform="wecom",
        name="演示",
        created_by=admin.id,
        model="demo/spare",
        working_dir="/data/demo-bot",
        credentials_enc="enc",
    )
    db_session.add(bot)
    await db_session.commit()

    refused = await client.delete(f"{CATALOG}/demo/demo%2Fspare")
    assert refused.status_code == 409 and refused.json()["message"] == "仍有机器人使用该模型"
    assert "demo/spare" in await defaults(client)

    bot.model = "demo/main"
    await db_session.commit()
    assert (await client.delete(f"{CATALOG}/demo/demo%2Fspare")).status_code == 200
    assert "demo/spare" not in await defaults(client)


async def test_deleting_the_default_model_hands_it_to_the_next_usable_one(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    await login_as(client, db_session, role="platform_admin")
    await add_models(db_session)

    assert (await client.delete(f"{CATALOG}/demo/demo%2Fmain")).status_code == 200
    # 退役的排得更前也不接：新建员工预选的必须是能用的里面最靠前的那个。
    assert await defaults(client) == {"demo/old": False, "demo/spare": True, "demo/last": False}
    audit = await db_session.scalar(select(AuditLog).where(AuditLog.action == "catalog.delete"))
    assert audit is not None and audit.target_id == "demo/demo/main"
    assert (audit.diff or {})["default_model"] == ["demo/main", "demo/spare"]


async def test_deleting_another_model_leaves_the_default_alone(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    """管理员特意选的默认排得不靠前：删别的模型不能顺手把默认换掉。"""
    await login_as(client, db_session, role="platform_admin")
    for model, sort_order in (("demo/first", 30), ("demo/chosen", 20), ("demo/extra", 10)):
        db_session.add(
            ModelCatalog(
                provider="demo",
                model=model,
                sort_order=sort_order,
                is_default=model == "demo/chosen",
            )
        )
    await db_session.commit()

    assert (await client.delete(f"{CATALOG}/demo/demo%2Fextra")).status_code == 200
    assert await defaults(client) == {"demo/first": False, "demo/chosen": True}
