"""调度员知识库的管理接口：只有 AI 委员会与平台管理员能用；设置、运行记录、群黑名单、条目与清除。"""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import select

from coreman.core.db.models import AuditLog, Bot, KnowledgeChat, KnowledgeItem, KnowledgeRun
from coreman.core.kb import runner
from tests.api.conftest import login_as
from tests.fakes.runtime_node import add_node_relay

BASE = "/api/admin/knowledge"


async def seed(db_session, owner_id) -> Bot:
    relay = await add_node_relay(db_session, health_status="healthy")

    def bot(key: str, name: str, **values) -> Bot:
        return Bot(
            bot_key=key,
            name=name,
            platform="feishu",
            created_by=owner_id,
            relay_server_id=relay.id,
            model="m",
            working_dir=f"/w/{key}",
            credentials_enc="unused",
            **values,
        )

    lead = bot("lead", "调度员", group_role="dispatcher")
    db_session.add_all([lead, bot("alpha", "订单助手")])
    await db_session.flush()
    run = KnowledgeRun(
        bot_id=lead.id,
        mode="daily",
        status="ok",
        provider="claude",
        compiled=2,
        summary="改了 docs/roles.md",
        detail={"lint": []},
        finished_at=datetime.now(UTC),
    )
    db_session.add(run)

    def item(topic: str, text: str, **values) -> KnowledgeItem:
        values.setdefault("source_kind", "task")
        values.setdefault("source_ref", "T-1")
        values.setdefault("kind", "role")
        return KnowledgeItem(bot_id=lead.id, topic=topic, text=text, **values)

    group_ref = "group:feishu:oc_a_b:2026-11-27"
    db_session.add_all(
        [
            item("退款", "退款由订单助手处理。", status="compiled"),
            item("分工", "对接由运营负责人拍板。", source_kind="group", source_ref=group_ref),
            # 群标识里的下划线不能被当成通配符：这个群的条目不该被一起清掉。
            item(
                "别的群",
                "别的群里定的事。",
                source_kind="group",
                source_ref=group_ref.replace("_", "x"),
            ),
            item("", "", status="dropped", dropped_reason="金额", kind="term"),
        ]
    )
    db_session.add_all(
        [
            KnowledgeChat(platform="feishu", chat_id="oc_a_b", name="订单对接"),
            KnowledgeChat(
                platform="feishu", chat_id="oc_ext", name="供应商", skip_reason="external"
            ),
        ]
    )
    await db_session.commit()
    return lead


async def test_only_managers_reach_the_knowledge_base(client, db_session) -> None:
    await login_as(client, db_session, role="team_lead")
    for method, path in (
        ("get", ""),
        ("get", "/runs"),
        ("get", "/chats"),
        ("get", "/items"),
    ):
        assert (await getattr(client, method)(BASE + path)).status_code == 403
    assert (await client.put(BASE + "/settings", json={"enabled": True})).status_code == 403
    assert (await client.post(BASE + "/items/purge", json={"ids": [1]})).status_code == 403
    await login_as(client, db_session, role="ai_committee")
    assert (await client.get(BASE)).status_code == 200
    assert (await client.get(BASE + "/runs")).status_code == 200


async def test_review_recipient_is_admin_only_and_reversible(client, db_session) -> None:
    await login_as(client, db_session, role="ai_committee")
    url = BASE + "/settings"
    assert (await client.put(url, json={"review_only_me": True})).status_code == 403
    admin = await login_as(client, db_session, role="platform_admin")
    for body, expected in [
        ({"review_only_me": True}, str(admin.id)),
        ({"review": "weekly"}, str(admin.id)),
        ({"review_only_me": False}, None),
    ]:
        response = await client.put(url, json=body)
        assert response.json()["data"]["review_recipient_id"] == expected


async def test_settings_runs_chats_and_items(client, db_session) -> None:
    admin = await login_as(client, db_session, role="platform_admin")
    await seed(db_session, admin.id)

    first = (await client.get(BASE)).json()["data"]
    assert first["enabled"] is False and first["bot_key"] is None
    assert first["candidates"] == [{"bot_key": "lead", "name": "调度员"}]
    assert first["review"] == "daily" and "薪酬" in first["sensitive_keywords"]

    # 没指定承接员工就开启、指定的不是调度员：都拒绝，并说明原因。
    refused = await client.put(BASE + "/settings", json={"enabled": True})
    assert refused.status_code == 422 and "先指定" in refused.json()["message"]
    wrong = await client.put(BASE + "/settings", json={"bot_key": "alpha"})
    assert wrong.status_code == 422 and "调度员" in wrong.json()["message"]
    body = {
        "bot_key": "lead",
        "enabled": True,
        "hour": 3,
        "timezone": "Asia/Tokyo",
        "quota_7d": 90,
        "review": "weekly",
        "sensitive_keywords": ["董事会", " Board "],
    }
    saved = await client.put(BASE + "/settings", json=body)
    assert saved.status_code == 200, saved.text
    data = saved.json()["data"]
    assert data["enabled"] is True and data["bot_key"] == "lead"
    assert data["schedule"] == {"hour": 3, "timezone": "Asia/Tokyo"}
    assert data["quota"] == {"seven_day": 90, "five_hour": 80}
    assert data["review"] == "weekly" and data["sensitive_keywords"] == ["董事会", "board"]
    assert (await client.put(BASE + "/settings", json={"hour": 24})).status_code == 422
    assert (await client.put(BASE + "/settings", json={"timezone": "Nowhere/X"})).status_code == 422

    runs = (await client.get(BASE + "/runs")).json()["data"]
    assert runs["total"] == 1 and runs["items"][0]["summary"] == "改了 docs/roles.md"

    chats = (await client.get(BASE + "/chats")).json()["data"]
    assert {row["chat_id"]: row["state"] for row in chats["items"]} == {
        "oc_a_b": "scanning",
        "oc_ext": "external",
    }
    skipped = (await client.get(BASE + "/chats", params={"state": "skipped"})).json()["data"]
    assert [row["name"] for row in skipped["items"]] == ["供应商"]

    items = (await client.get(BASE + "/items")).json()["data"]
    assert items["total"] == 4
    grouped = (await client.get(BASE + "/items", params={"source_kind": "group"})).json()["data"]
    assert grouped["total"] == 2
    found = (await client.get(BASE + "/items", params={"q": "退款"})).json()["data"]
    assert [row["topic"] for row in found["items"]] == ["退款"]
    by_id = (
        await client.get(BASE + "/items", params={"q": f"k-{found['items'][0]['id']}"})
    ).json()["data"]
    assert by_id["total"] == 1
    assert (await client.get(BASE + "/items", params={"status": "nope"})).status_code == 422

    actions = set(
        (
            await db_session.execute(
                select(AuditLog.action).where(AuditLog.target_type == "knowledge")
            )
        )
        .scalars()
        .all()
    )
    assert actions == {"knowledge.settings.update"}


async def test_blocking_a_group_and_purging_items(client, db_session) -> None:
    admin = await login_as(client, db_session, role="platform_admin")
    await seed(db_session, admin.id)
    store = client._transport.app.state.settings_store  # type: ignore[attr-defined]

    blocked = await client.post(
        BASE + "/chats/exclude", json={"platform": "feishu", "chat_id": "oc_a_b"}
    )
    assert blocked.status_code == 200 and blocked.json()["data"] == {"purged_items": 1}
    manual = (await client.get(BASE + "/chats", params={"state": "manual"})).json()["data"]
    assert [row["chat_id"] for row in manual["items"]] == ["oc_a_b"]
    rows = (await client.get(BASE + "/items", params={"source_kind": "group"})).json()["data"]
    assert {row["topic"]: (row["status"], row["text"]) for row in rows["items"]} == {
        "分工": ("purged", ""),
        "别的群": ("pending", "别的群里定的事。"),
    }
    assert (await client.get(BASE)).json()["data"]["purge_pending"] is True

    back = await client.post(
        BASE + "/chats/include", json={"platform": "feishu", "chat_id": "oc_a_b"}
    )
    assert back.status_code == 200
    again = await client.post(
        BASE + "/chats/include", json={"platform": "feishu", "chat_id": "oc_a_b"}
    )
    assert again.status_code == 404
    db_session.expire_all()
    chat = await db_session.get(KnowledgeChat, ("feishu", "oc_a_b"))
    assert chat is not None and not chat.manual and chat.scan_from is not None

    await store.set(runner.PURGE_KEY, False)
    kept = (await client.get(BASE + "/items", params={"q": "退款"})).json()["data"]["items"][0]
    purged = await client.post(BASE + "/items/purge", json={"ids": [kept["id"], kept["id"], 10**9]})
    assert purged.status_code == 200 and purged.json()["data"] == {"purged_items": 1}
    assert await store.get(runner.PURGE_KEY) is True
    assert (await client.post(BASE + "/items/purge", json={"ids": []})).status_code == 422

    actions = (
        (
            await db_session.execute(
                select(AuditLog.action)
                .where(AuditLog.target_type == "knowledge")
                .order_by(AuditLog.id)
            )
        )
        .scalars()
        .all()
    )
    assert actions == [
        "knowledge.chat.exclude",
        "knowledge.chat.include",
        "knowledge.item.purge",
    ]
