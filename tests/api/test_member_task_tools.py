"""成员本机的 Agent 在目录 MCP 上把工作交给 AI 员工：任务工具与 `task-handoff` 技能。"""

from __future__ import annotations

import hashlib
from typing import Any

import httpx
import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.api import mcp_rpc
from coreman.api.routers import systems_catalog as router
from coreman.api.routers.systems_catalog import PUBLIC_PATH
from coreman.core.db.models import AuditLog, BotAllowedUser, Task, User, WorkTask
from coreman.core.systems_catalog import skills
from tests.api.test_systems_catalog_member import agent, call, fake, rpc, setup

__all__ = ["fake"]

BRIEF = "目标：修好筛选\n分支：feat/filter"


@pytest.fixture(autouse=True)
def fresh(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(router, "_member_limit", router._RateLimit(120))


async def test_handing_work_to_an_ai_employee(
    app: Any, db_session: AsyncSession, fake: Any
) -> None:
    bot, member, _, access = await setup(db_session)
    args = {"title": "修好价格筛选", "brief": BRIEF, "assignee": bot.name, "code_state": "pushed"}
    async with agent(app, access) as client:
        names = [t["name"] for t in (await rpc(client, "tools/list"))["result"]["tools"]]
        assert names[-2:] == ["task_create", "task_get"]
        made = await call(client, "task_create", args)
        assert "start_error" not in made and made["assignee"] == bot.name
        assert made["url"].endswith(f"/work-tasks/{made['code']}")
        # 客户端超时后原样重试：还是那一件，也没有再开工一次。
        again = await call(client, "task_create", args)
        assert again["existing"] is True and again["code"] == made["code"]
        got = await call(client, "task_get", {"code": made["code"].lower()})
        assert got["status"] == "waiting" and got["title"] == args["title"]
        later = await call(client, "task_create", {**args, "title": "先放着", "start": False})
        assert later["status"] == "todo"
        assert (await call(client, "task_get", {"code": "T-999999"}))["error"] == "task_not_found"

    row = await db_session.scalar(select(WorkTask).where(WorkTask.code == made["code"]))
    assert row is not None and row.brief == BRIEF
    # 建的人是发起人、代表人和验收人；AI 员工以他的身份做。
    assert row.requester_user_id == row.principal_user_id == row.reviewer_user_id == member.id
    assert row.review_required is True
    runs = select(Task).where(Task.session_key == f"work:{row.code}")
    queued = list(await db_session.scalars(runs))
    assert [t.user_id for t in queued] == [member.id]
    audit = await db_session.scalar(select(AuditLog).where(AuditLog.target_id == row.code))
    assert audit is not None and audit.diff["via"] == "mcp"


async def test_refusals_create_nothing(app: Any, db_session: AsyncSession, fake: Any) -> None:
    bot, _, _, access = await setup(db_session)
    args = {"title": "修好价格筛选", "brief": BRIEF, "assignee": bot.bot_key, "code_state": "none"}
    async with agent(app, access) as client:
        unknown = await call(client, "task_create", {**args, "assignee": "没有这个人"})
        assert unknown["error"] == "assignee_not_found"
        assert {"key": bot.bot_key, "name": bot.name} in unknown["candidates"]
        long = await call(client, "task_create", {**args, "title": "长" * 31})
        assert long["error"] == "invalid_tool_or_arguments"
        # 代码还只在用户本机：接手的员工看不到，不建。
        local = await call(client, "task_create", {**args, "code_state": "local_only"})
        assert local["error"] == "code_not_pushed" and "功能分支" in local["message"]
        # 用户不在这位员工的可用名单里：不建，候选里也没有它。
        other = User(login_name="other", display_name="别人", email="other@example.test")
        db_session.add(other)
        await db_session.flush()
        db_session.add(BotAllowedUser(bot_id=bot.id, user_id=other.id))
        await db_session.commit()
        refused = await call(client, "task_create", args)
        assert refused["error"] == "assignee_not_found" and refused["candidates"] == []
    assert await db_session.scalar(select(func.count()).select_from(WorkTask)) == 0


async def test_the_handoff_skill_is_served(app: Any, db_session: AsyncSession, fake: Any) -> None:
    _, _, _, access = await setup(db_session)
    async with agent(app, access) as client:
        hello = (await rpc(client, "initialize", {"protocolVersion": "2025-11-25"}))["result"]
        assert hello["capabilities"]["resources"] == {}
        assert mcp_rpc.SKILLS_EXTENSION in hello["capabilities"]["extensions"]
        assert skills.HANDOFF_URI in hello["instructions"]
        assert skills.TAKEOVER_URI in hello["instructions"]
        # Codex 平时只看得到说明的第一行：交接和目录都要在里面。
        first = hello["instructions"].splitlines()[0]
        assert "task_create" in first and "systems_search" in first
        listed = (await rpc(client, "skills/list"))["result"]["skills"]
        uri = {"uri": skills.HANDOFF_URI}
        assert (await rpc(client, "skills/get", uri))["result"]["skill"] == listed[0]
        resources = (await rpc(client, "resources/list"))["result"]["resources"]
        assert [r["uri"] for r in resources] == [skills.HANDOFF_URI, skills.TAKEOVER_URI]
        text = (await rpc(client, "resources/read", uri))["result"]["contents"][0]["text"]
        # 客户端按清单核对大小和摘要，对不上就不加载。
        manifest = listed[0]["resources"][0]
        assert manifest["size"] == len(text.encode())
        assert manifest["digest"] == f"sha256:{hashlib.sha256(text.encode()).hexdigest()}"
        front = listed[0]["frontmatter"]
        assert text.startswith(
            f"---\nname: {front['name']}\ndescription: {front['description']}\n---\n"
        )
        missing = await rpc(client, "resources/read", {"uri": "skill://nope/SKILL.md"})
        assert missing["error"]["code"] == -32602


async def test_anonymous_readers_get_neither(app: Any, db_session: AsyncSession, fake: Any) -> None:
    await setup(db_session)
    app.state.settings.systems_catalog_public = True
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        names = [t["name"] for t in (await rpc(client, "tools/list"))["result"]["tools"]]
        assert "task_create" not in names
        assert (await rpc(client, "skills/list"))["result"]["skills"] == []
        body = {"name": "task_create", "arguments": {"title": "x", "brief": "x", "assignee": "x"}}
        reply = await client.post(
            PUBLIC_PATH, json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": body}
        )
        assert "invalid_tool_or_arguments" in reply.text
    assert await db_session.scalar(select(func.count()).select_from(WorkTask)) == 0
