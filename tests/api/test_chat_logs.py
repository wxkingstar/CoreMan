import uuid
from datetime import UTC, datetime, timedelta

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models import Bot, BotMember, ChatLog, Team, User
from tests.api.conftest import login_as


async def _seed(db_session: AsyncSession) -> tuple[Bot, Bot, User]:
    team = Team(slug="sales", name_zh="销售")
    other = Team(slug="ops", name_zh="运维")
    db_session.add_all([team, other])
    await db_session.flush()
    creator = User(login_name="creator", display_name="创建者", team_id=team.id)
    stranger = User(login_name="stranger", display_name="路人", team_id=other.id)
    db_session.add_all([creator, stranger])
    await db_session.flush()
    mine = Bot(
        bot_key="mine",
        platform="wecom",
        name="销售助理",
        created_by=creator.id,
        team_id=team.id,
        model="m",
        working_dir="/d",
        credentials_enc="enc:v1:x",
    )
    theirs = Bot(
        bot_key="theirs",
        platform="wecom",
        name="运营助理",
        created_by=stranger.id,
        team_id=other.id,
        model="m",
        working_dir="/d",
        credentials_enc="enc:v1:x",
    )
    db_session.add_all([mine, theirs])
    await db_session.flush()
    now = datetime.now(UTC)
    seeds = [
        (mine, creator.id, "success"),
        (mine, None, "error"),
        (theirs, stranger.id, "success"),
        (theirs, creator.id, "stopped"),
    ]
    for i, (bot, uid, status) in enumerate(seeds):
        db_session.add(
            ChatLog(
                bot_id=bot.id,
                bot_key=bot.bot_key,
                platform="wecom",
                user_id=uid,
                user_login="creator" if uid == creator.id else None,
                chat_type="single",
                chat_id="c",
                session_key="c",
                message_type="text",
                message_content=f"问题{i}" + "x" * 300,
                response_content=f"回答{i}",
                status=status,
                latency_ms=100 * (i + 1),
                input_tokens=10,
                output_tokens=5,
                request_at=now - timedelta(minutes=i),
                tools_used=["Bash"],
            )
        )
    await db_session.commit()
    return mine, theirs, creator


async def test_visibility_by_role(client: httpx.AsyncClient, db_session: AsyncSession) -> None:
    mine, theirs, creator = await _seed(db_session)
    from tests.api.conftest import login_existing

    await login_existing(client, db_session, creator)
    data = (await client.get("/api/admin/chat-logs")).json()["data"]
    assert {d["bot_name"] for d in data["items"]} == {"销售助理", "运营助理"}
    # 我的 bot 2 条 + 我参与的 1 条
    assert data["total"] == 3 and {d["bot_key"] for d in data["items"]} == {"mine", "theirs"}
    assert all(
        "response_content" not in d and len(d["message_preview"]) <= 200 for d in data["items"]
    )
    outsider = await login_as(client, db_session, role="member", team_id=None)
    assert (await client.get("/api/admin/chat-logs")).json()["data"]["total"] == 0
    db_session.add(BotMember(bot_id=theirs.id, user_id=outsider.id, added_by=outsider.id))
    await db_session.commit()
    assert (await client.get("/api/admin/chat-logs")).json()["data"]["total"] == 2
    await login_as(client, db_session, role="team_lead", team_id=mine.team_id)
    assert (await client.get("/api/admin/chat-logs")).json()["data"]["total"] == 2
    await login_as(client, db_session, role="ai_committee")
    assert (await client.get("/api/admin/chat-logs")).json()["data"]["total"] == 4
    r = await client.get("/api/admin/chat-logs", params={"status": "error", "bot_id": str(mine.id)})
    assert r.json()["data"]["total"] == 1
    r = await client.get("/api/admin/chat-logs", params={"keyword": "回答3"})
    assert r.json()["data"]["total"] == 1 and r.json()["data"]["items"][0]["status"] == "stopped"
    r = await client.get("/api/admin/chat-logs", params={"user": "crea"})
    assert r.json()["data"]["total"] == 2


async def test_detail_and_stats(client: httpx.AsyncClient, db_session: AsyncSession) -> None:
    mine, theirs, creator = await _seed(db_session)
    from tests.api.conftest import login_existing

    await login_existing(client, db_session, creator)
    theirs_log = (
        await db_session.execute(
            select(ChatLog).where(ChatLog.bot_id == theirs.id, ChatLog.status == "success")
        )
    ).scalar_one()
    assert (await client.get(f"/api/admin/chat-logs/{theirs_log.id}")).status_code == 404
    mine_log = (
        await db_session.execute(
            select(ChatLog).where(ChatLog.bot_id == mine.id, ChatLog.status == "success")
        )
    ).scalar_one()
    d = (await client.get(f"/api/admin/chat-logs/{mine_log.id}")).json()["data"]
    assert d["response_content"] == "回答0" and d["message_content"].startswith("问题0")
    assert d["bot_name"] == "销售助理"
    assert d["tools_used"] == ["Bash"]
    stats = (await client.get("/api/admin/chat-logs/stats")).json()["data"]
    assert {r["bot_name"] for r in stats["by_bot"]} == {"销售助理", "运营助理"}
    assert stats["total"] == 3 and stats["by_status"] == {"success": 1, "error": 1, "stopped": 1}
    assert stats["tokens"]["input"] == 30 and stats["avg_latency_ms"] > 0
    assert [b["bot_key"] for b in stats["by_bot"]] == ["mine", "theirs"]
    assert stats["by_bot"][0]["total"] == 2
    r = await client.get("/api/admin/chat-logs/stats", params={"bot_id": str(uuid.uuid4())})
    assert r.json()["data"]["total"] == 0


async def test_feishu_private_content_is_owner_only(client, db_session, monkeypatch):
    from coreman.api import bot_auth
    from tests.api.conftest import login_existing

    mine, _, creator = await _seed(db_session)
    row = (await db_session.scalars(select(ChatLog).where(ChatLog.user_id == creator.id))).first()
    row.platform = "feishu"
    row.chat_type = "single"
    row.message_content = "private-unique-secret"
    await db_session.commit()
    for role in ("platform_admin", "ai_committee", "team_lead"):
        await login_as(client, db_session, role=role, team_id=mine.team_id)
        assert (await client.get(f"/api/admin/chat-logs/{row.id}")).status_code == 404
        data = (
            await client.get("/api/admin/chat-logs", params={"keyword": "private-unique-secret"})
        ).json()["data"]
        assert data["total"] == 0
        stats = (
            await client.get(
                "/api/admin/chat-logs/stats", params={"keyword": "private-unique-secret"}
            )
        ).json()["data"]
        assert stats["total"] == 0
    await login_existing(client, db_session, creator)
    assert (await client.get(f"/api/admin/chat-logs/{row.id}")).status_code == 200

    async def token_user(request, session):
        request.state.bot_token_authenticated = True
        request.state.admin_session = None
        return creator

    monkeypatch.setattr(bot_auth, "token_user", token_user)
    client.cookies.set("bot_token", "verified-owner-token")
    assert (await client.get(f"/api/admin/chat-logs/{row.id}")).status_code == 404
    assert (
        await client.get("/api/admin/chat-logs", params={"keyword": "private-unique-secret"})
    ).json()["data"]["total"] == 0


async def test_running_turns_are_listed_and_counted_apart(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    mine, _, _ = await _seed(db_session)
    await login_as(client, db_session, role="platform_admin")
    row = (
        await db_session.scalars(
            select(ChatLog).where(ChatLog.bot_id == mine.id).order_by(ChatLog.id)
        )
    ).first()
    assert row is not None
    row.status, row.latency_ms, row.response_content = "running", None, None
    await db_session.commit()
    listed = (await client.get("/api/admin/chat-logs", params={"status": "running"})).json()
    assert [item["id"] for item in listed["data"]["items"]] == [row.id]
    stats = (await client.get("/api/admin/chat-logs/stats")).json()["data"]
    assert stats["by_status"]["running"] == 1
    # 进行中不算成功也不算出错。
    bot = next(b for b in stats["by_bot"] if b["bot_id"] == str(mine.id))
    assert bot["total"] == 2 and bot["success"] + bot["error"] == 1


async def test_trace_business_token_id_to_turn(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    from coreman.core.db.models import BusinessTokenIssue
    from tests.api.conftest import login_existing

    mine, theirs, creator = await _seed(db_session)
    logs = {
        log.bot_id: log
        for log in await db_session.scalars(select(ChatLog).where(ChatLog.status == "success"))
    }
    for i, bot in enumerate((mine, theirs)):
        logs[bot.id].task_id = 1000 + i
        db_session.add(
            BusinessTokenIssue(
                purpose="chat",
                task_id=1000 + i,
                bot_id=bot.id,
                subject="creator",
                system_key="erp",
                provider="sso",
                audience="erp",
                token_id=f"jti-{bot.bot_key}",
                expires_at=datetime.now(UTC) + timedelta(hours=1),
            )
        )
    await db_session.commit()
    await login_existing(client, db_session, creator)
    data = (await client.get("/api/admin/chat-logs", params={"token_id": "jti-mine"})).json()
    assert [d["id"] for d in data["data"]["items"]] == [logs[mine.id].id]
    stats = await client.get("/api/admin/chat-logs/stats", params={"token_id": "jti-mine"})
    assert stats.json()["data"]["total"] == 1
    # 看不见的对话，拿着它的 token_id 也查不到。
    r = await client.get("/api/admin/chat-logs", params={"token_id": "jti-theirs"})
    assert r.json()["data"]["total"] == 0
    r = await client.get("/api/admin/chat-logs", params={"token_id": "nope"})
    assert r.json()["data"]["total"] == 0
    detail = (await client.get(f"/api/admin/chat-logs/{logs[mine.id].id}")).json()["data"]
    tokens = [(t["system_key"], t["token_id"], t["provider"]) for t in detail["business_tokens"]]
    assert tokens == [("erp", "jti-mine", "sso")]
    untraced = (
        await db_session.scalars(
            select(ChatLog).where(ChatLog.bot_id == mine.id, ChatLog.status == "error")
        )
    ).one()
    d = (await client.get(f"/api/admin/chat-logs/{untraced.id}")).json()["data"]
    assert d["business_tokens"] == []


async def _seed_aged(db_session: AsyncSession, bot: Bot, days: int, text: str) -> None:
    db_session.add(
        ChatLog(
            bot_id=bot.id,
            bot_key=bot.bot_key,
            platform="wecom",
            chat_type="group",
            chat_id="g",
            session_key="g",
            message_type="text",
            message_content=text,
            response_content="好的",
            status="success",
            input_tokens=10,
            output_tokens=5,
            request_at=datetime.now(UTC) - timedelta(days=days),
        )
    )
    await db_session.commit()


async def test_keyword_search_covers_recent_days_unless_widened(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    """按正文搜索没给时间范围时只查最近 30 天，并在应答里写明；给了范围或 all_time 才查更早的。"""
    mine, _, _ = await _seed(db_session)
    await _seed_aged(db_session, mine, 29, "季度盘点-近")
    await _seed_aged(db_session, mine, 31, "季度盘点-远")
    await login_as(client, db_session, role="ai_committee")

    async def search(path: str = "", **params: str) -> dict:
        r = await client.get(
            f"/api/admin/chat-logs{path}", params={"keyword": "季度盘点", **params}
        )
        return r.json()["data"]

    for path in ("", "/stats"):
        data = await search(path)
        assert data["total"] == 1 and data["keyword_window_days"] == 30
        # 明确说了查全部时间：不再套默认范围。
        data = await search(path, all_time="true")
        assert data["total"] == 2 and data["keyword_window_days"] is None
        # 明确给了起止时间：按给的来，哪怕只给了一头。
        since = (datetime.now(UTC) - timedelta(days=60)).isoformat()
        data = await search(path, since=since)
        assert data["total"] == 2 and data["keyword_window_days"] is None
        until = (datetime.now(UTC) - timedelta(days=30)).isoformat()
        data = await search(path, until=until)
        assert data["total"] == 1 and data["keyword_window_days"] is None
    assert [d["message_preview"] for d in (await search())["items"]] == ["季度盘点-近"]
    assert [d["message_preview"] for d in (await search(until=until))["items"]] == ["季度盘点-远"]


async def test_browsing_without_keyword_is_not_limited_to_recent_days(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    """不带关键词的列表与统计照旧查全部时间：默认范围只约束正文搜索。"""
    mine, _, _ = await _seed(db_session)
    await _seed_aged(db_session, mine, 400, "很久以前")
    await login_as(client, db_session, role="ai_committee")
    listing = (await client.get("/api/admin/chat-logs")).json()["data"]
    assert listing["total"] == 5 and listing["keyword_window_days"] is None
    assert listing["items"][-1]["message_preview"] == "很久以前"
    stats = (await client.get("/api/admin/chat-logs/stats")).json()["data"]
    assert stats["total"] == 5 and stats["keyword_window_days"] is None
    # 别的筛选项不触发默认范围。
    r = await client.get("/api/admin/chat-logs", params={"chat_type": "group"})
    assert r.json()["data"]["total"] == 1 and r.json()["data"]["keyword_window_days"] is None
