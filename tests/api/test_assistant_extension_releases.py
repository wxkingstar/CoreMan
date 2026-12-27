"""助理全局技能的发布管理：谁能发、发的是哪一份、旧版怎么换掉、数量与总量上限。"""

from __future__ import annotations

import asyncio
import hashlib
import io
import secrets
import tarfile
import uuid
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.assistants import extensions, managed_skills
from coreman.core.bots.secrets import encrypt_json
from coreman.core.db.models import (
    AssistantRelease,
    AssistantSettings,
    AssistantTranscript,
    BusinessSystem,
    EnvPreset,
    RelayServer,
    Skill,
    SkillSource,
    User,
)
from coreman.core.db.session import make_session_factory
from coreman.core.knowledge import installation, mcp_pool
from coreman.core.systems_catalog import mcp_client
from tests.api.conftest import login_as, login_existing
from tests.api.my_assistant_helpers import as_bot_token
from tests.api.test_assistant_admin import _assistant
from tests.api.test_assistant_extensions import LISTING, ROOT, TOOL, pool_skill

ENTRY = "tools/report.py"


class Repositories:
    """假的 Git 仓库：地址最后一段是技能名，内容由用例随时改。"""

    def __init__(self) -> None:
        self.guides: dict[str, str] = {}
        self.scripts: dict[str, list[str]] = {}
        self.cloned: list[str] = []
        self.broken: Exception | None = None

    def clone(self, url: str, target: Path, *_: Any) -> None:
        self.cloned.append(url)
        if self.broken is not None:
            raise self.broken
        name = url.rsplit("/", 1)[1].removesuffix(".git")
        target.mkdir()
        body = self.guides.get(name, "Usage")
        (target / "SKILL.md").write_text(f"---\nname: {name}\ndescription: Demo\n---\n{body}")
        for script in self.scripts.get(name, []):
            (target / script).parent.mkdir(exist_ok=True)
            (target / script).write_text("pass")


@pytest.fixture
def repos(monkeypatch: pytest.MonkeyPatch) -> Repositories:
    found = Repositories()
    monkeypatch.setattr(extensions, "clone_repository", found.clone)
    return found


async def git_skill(session: AsyncSession, name: str = "demo", **columns: Any) -> Skill:
    source = SkillSource(
        key=f"source-{name}", label="global", git_url=f"https://example.com/{name}.git"
    )
    session.add(source)
    await session.flush()
    skill = Skill(name=name, enabled=True, source_id=source.id, **columns)
    session.add(skill)
    await session.commit()
    return skill


async def configured_skill(app: FastAPI, session: AsyncSession, repos: Repositories) -> Skill:
    """带共享环境预设的技能：只有平台管理员能发布和撤销。"""
    session.add(
        EnvPreset(
            group_key="fixed",
            label="fixed",
            vars_enc=encrypt_json(
                app.state.cipher, {"API_KEY": secrets.token_hex(14)}, installation.PRESET_AAD
            ),
        )
    )
    repos.scripts["demo"] = [ENTRY]
    return await git_skill(session, env_groups=["fixed"])


def target_of(skill: Skill) -> dict[str, Any]:
    return {"skill_id": str(skill.id), "revision": skill.revision}


async def candidate(client: httpx.AsyncClient, skill: Skill, **body: Any) -> dict[str, Any]:
    reply = await client.post(ROOT + "/prepare", json={**target_of(skill), **body})
    assert reply.status_code == 200, reply.text
    data: dict[str, Any] = reply.json()["data"]
    return data


async def put(client: httpx.AsyncClient, made: dict[str, Any], **body: Any) -> httpx.Response:
    return await client.put(f"{ROOT}/{made['id']}", json={"digest": made["digest"], **body})


async def releases(session: AsyncSession) -> dict[str, bool]:
    """库里的发布与候选：编号 → 是否已发布。"""
    rows = await session.execute(select(AssistantRelease.id, AssistantRelease.published))
    return {str(row[0]): row[1] for row in rows.all()}


async def listed(client: httpx.AsyncClient, skill: Skill) -> dict[str, Any]:
    targets = (await client.get(ROOT)).json()["data"]["targets"]
    return next(item for item in targets if item["skill_id"] == str(skill.id))


def refused(reply: httpx.Response, status: int, message: str) -> None:
    assert reply.status_code == status, reply.text
    assert message in reply.json()["message"]


async def test_a_new_version_replaces_the_old_one_from_the_next_turn(
    client: httpx.AsyncClient, app: FastAPI, db_session: AsyncSession, repos: Repositories
) -> None:
    admin = await login_as(client, db_session, role="platform_admin")
    bot = await _assistant(db_session, admin)
    skill = await git_skill(db_session)
    relay = await db_session.get(RelayServer, bot.relay_server_id)
    assert relay is not None and relay.runtime_node_id is not None
    transfer = uuid.uuid4()
    db_session.add_all(
        [
            AssistantSettings(bot_id=bot.id),
            AssistantTranscript(
                bot_id=bot.id,
                session_id=uuid.uuid4(),
                pending_transfer=transfer,
                pending_node_id=relay.runtime_node_id,
            ),
        ]
    )
    await db_session.commit()

    async def next_turn() -> str:
        packet, _ = await extensions.prepare(
            db_session,
            bot_id=bot.id,
            transfer=transfer,
            task_id=1,
            unattended=False,
            withheld=False,
            personal=False,
        )
        [item] = packet["skills"]
        assert relay is not None and relay.runtime_node_id is not None
        data = await extensions.download(
            db_session,
            app.state.cipher,
            node_id=relay.runtime_node_id,
            transfer=transfer,
            release_id=uuid.UUID(item["release_id"]),
        )
        await db_session.commit()
        assert data is not None
        with tarfile.open(fileobj=io.BytesIO(data)) as archive:
            guide = archive.extractfile("SKILL.md")
            assert guide is not None
            return guide.read().decode().rsplit("\n", 1)[1]

    repos.guides["demo"] = "first"
    first = await candidate(client, skill)
    assert (await put(client, first)).status_code == 200
    assert await next_turn() == "first"

    repos.guides["demo"] = "second"
    second = await candidate(client, skill)
    # 新候选还没发布：助理照旧用已发布的那一份。
    assert await releases(db_session) == {first["id"]: True, second["id"]: False}
    assert await next_turn() == "first"
    assert (await put(client, second)).status_code == 200
    assert await releases(db_session) == {second["id"]: True}
    assert await next_turn() == "second"


async def test_the_number_of_released_skills_is_capped(
    client: httpx.AsyncClient,
    app: FastAPI,
    db_session: AsyncSession,
    repos: Repositories,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(extensions, "MAX_SKILLS", 1)
    admin = await login_as(client, db_session, role="platform_admin")
    skill, extra = await git_skill(db_session), await git_skill(db_session, "extra")
    first = await candidate(client, skill)
    assert (await put(client, first)).status_code == 200
    over = await candidate(client, extra)
    refused(await put(client, over), 409, "超过上限")
    assert await releases(db_session) == {first["id"]: True, over["id"]: False}
    # 满额时给已发布的技能换新版不算新增。
    repos.guides["demo"] = "second"
    renewed = await candidate(client, skill)
    assert (await put(client, renewed)).status_code == 200

    # 账号池 MCP 没有技能包要下载：满额时照样能发，发了也不占技能的名额。
    async def tools(*_: Any, **__: Any) -> dict[str, Any]:
        return {"result": LISTING}

    monkeypatch.setattr(mcp_pool, "call", tools)
    pool = await candidate(client, await pool_skill(app, db_session, admin), tools=[TOOL])
    assert (await put(client, pool)).status_code == 200
    assert (await put(client, await candidate(client, skill))).status_code == 200


@pytest.mark.parametrize("measure", ["size", "expanded"])
async def test_the_total_size_is_capped_both_packed_and_unpacked(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    repos: Repositories,
    monkeypatch: pytest.MonkeyPatch,
    measure: str,
) -> None:
    await login_as(client, db_session, role="platform_admin")
    if measure == "expanded":
        # 容易压缩的内容：压缩后很小，展开后才占地方。
        repos.guides.update(demo="a" * 20000, extra="b" * 20000)
    skill, extra = await git_skill(db_session), await git_skill(db_session, "extra")
    assert (await put(client, await candidate(client, skill))).status_code == 200
    added = await candidate(client, extra)
    rows = (
        await db_session.execute(select(AssistantRelease.size, AssistantRelease.expanded))
    ).all()
    totals = {"size": sum(row[0] for row in rows), "expanded": sum(row[1] for row in rows)}
    other = "size" if measure == "expanded" else "expanded"
    assert totals[measure] - 1 > totals[other]
    monkeypatch.setattr(extensions, "MAX_TOTAL", totals[measure] - 1)
    refused(await put(client, added), 409, "超过上限")
    assert (await releases(db_session))[added["id"]] is False
    # 恰好等于上限可以发。
    monkeypatch.setattr(extensions, "MAX_TOTAL", totals[measure])
    assert (await put(client, added)).status_code == 200


async def test_released_names_may_not_differ_only_by_case(
    client: httpx.AsyncClient, db_session: AsyncSession, repos: Repositories
) -> None:
    """技能按名字解到同一个目录，节点的文件系统可能不分大小写。"""
    await login_as(client, db_session, role="platform_admin")
    lower, upper = await git_skill(db_session), await git_skill(db_session, "DEMO")
    first, second = await candidate(client, lower), await candidate(client, upper)
    # 对方还只是候选、没有发布，不算重名。
    assert (await put(client, first)).status_code == 200
    refused(await put(client, second), 409, "大小写")
    assert await releases(db_session) == {first["id"]: True, second["id"]: False}
    # 先撤下原来那个就能发。
    assert (await client.delete(f"{ROOT}/{first['id']}")).status_code == 200
    assert (await put(client, second)).status_code == 200


async def test_a_bot_token_cannot_manage_releases_even_for_an_admin(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    repos: Repositories,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    admin = await login_as(client, db_session, role="platform_admin")
    skill, extra = await git_skill(db_session), await git_skill(db_session, "extra")
    live = await candidate(client, skill)
    assert (await put(client, live)).status_code == 200
    waiting = await candidate(client, extra)
    before = await releases(db_session)
    repos.cloned.clear()

    as_bot_token(client, monkeypatch, admin)
    replies = [
        await client.get(ROOT),
        await client.post(ROOT + "/prepare", json=target_of(skill)),
        await client.get(f"{ROOT}/{waiting['id']}/archive"),
        await put(client, waiting),
        await client.delete(f"{ROOT}/{live['id']}"),
    ]
    assert [reply.status_code for reply in replies] == [403] * 5
    assert await releases(db_session) == before and repos.cloned == []


async def test_publishing_the_same_candidate_twice_keeps_it_released(
    client: httpx.AsyncClient, db_session: AsyncSession, repos: Repositories
) -> None:
    await login_as(client, db_session, role="ai_committee")
    made = await candidate(client, await git_skill(db_session))
    assert (await put(client, made)).status_code == 200
    refused(await put(client, made), 409, "候选已失效")
    assert await releases(db_session) == {made["id"]: True}


async def test_a_second_click_during_the_upstream_check_does_not_undo_the_first(
    client: httpx.AsyncClient,
    app: FastAPI,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """核对上游工具清单时不持锁：这段时间里另一次点击发布完了，回来要认得出候选已经用过。"""
    admin = await login_as(client, db_session, role="platform_admin")
    skill = await pool_skill(app, db_session, admin)
    meanwhile: list[httpx.Response] = []
    made: dict[str, Any] = {}

    async def tools(session: AsyncSession, *_: Any, **__: Any) -> dict[str, Any]:
        await session.commit()
        if made and not meanwhile:
            meanwhile.append(httpx.Response(0))
            meanwhile[0] = await put(client, made)
        return {"result": LISTING}

    monkeypatch.setattr(mcp_pool, "call", tools)
    made.update(await candidate(client, skill, tools=[TOOL]))
    refused(await put(client, made), 409, "候选已失效")
    assert meanwhile[0].status_code == 200
    assert await releases(db_session) == {made["id"]: True}


async def test_a_second_click_waits_for_the_first_to_finish(
    client: httpx.AsyncClient,
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    repos: Repositories,
) -> None:
    """连点两次发布：第一次还没提交时第二次要等，等到之后按「已经发布」拒绝。"""
    await login_as(client, db_session, role="platform_admin")
    made = await candidate(client, await git_skill(db_session))
    factory = make_session_factory(db_engine)
    async with factory() as first, factory() as probe:
        # 第一次点击：拿着发布锁把候选改成已发布，还没提交。
        await first.execute(text("LOCK TABLE assistant_releases IN SHARE ROW EXCLUSIVE MODE"))
        await first.execute(text("UPDATE assistant_releases SET published = true"))
        holder = await first.scalar(text("SELECT pg_backend_pid()"))
        second = asyncio.create_task(put(client, made))
        waiting = text(
            "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database()"
            " AND wait_event_type = 'Lock' AND :holder = ANY(pg_blocking_pids(pid))"
        )
        async with asyncio.timeout(10):
            while not await probe.scalar(waiting, {"holder": holder}):
                await probe.rollback()
                assert not second.done()
        await first.commit()
        refused(await second, 409, "候选已失效")
    assert await releases(db_session) == {made["id"]: True}


async def test_only_whoever_made_a_candidate_may_download_and_publish_it(
    client: httpx.AsyncClient, db_session: AsyncSession, repos: Repositories
) -> None:
    author = await login_as(client, db_session, role="ai_committee")
    made = await candidate(client, await git_skill(db_session))
    archive = f"{ROOT}/{made['id']}/archive"
    await login_as(client, db_session, role="platform_admin")
    refused(await client.get(archive), 404, "候选包不可用")
    refused(await put(client, made), 409, "候选已失效")
    assert await releases(db_session) == {made["id"]: False}

    await login_existing(client, db_session, author)
    downloaded = await client.get(archive)
    assert downloaded.status_code == 200
    assert hashlib.sha256(downloaded.content).hexdigest() == made["digest"]
    assert (await put(client, made)).status_code == 200
    # 核对只针对还没发布的候选，发布之后这个入口就关上。
    refused(await client.get(archive), 404, "候选包不可用")


async def test_a_candidate_whose_bytes_do_not_match_its_digest_is_not_handed_out(
    client: httpx.AsyncClient, db_session: AsyncSession, repos: Repositories
) -> None:
    await login_as(client, db_session, role="ai_committee")
    made = await candidate(client, await git_skill(db_session))
    await db_session.execute(text("UPDATE assistant_releases SET digest = repeat('0', 64)"))
    await db_session.commit()
    refused(await client.get(f"{ROOT}/{made['id']}/archive"), 409, "校验失败")


async def test_only_a_platform_admin_revokes_or_publishes_a_configured_skill(
    client: httpx.AsyncClient, app: FastAPI, db_session: AsyncSession, repos: Repositories
) -> None:
    admin = await login_as(client, db_session, role="platform_admin")
    skill = await configured_skill(app, db_session, repos)
    live = await candidate(client, skill)
    confirm = {"entrypoints": [ENTRY], "allow_shared": True}
    assert (await put(client, live, **confirm)).status_code == 200
    shown = await listed(client, skill)
    assert shown["problem"] is None and shown["can_revoke"] is True

    await login_as(client, db_session, role="ai_committee")
    shown = await listed(client, skill)
    assert "仅平台管理员" in shown["problem"] and shown["can_revoke"] is False
    refused(await client.delete(f"{ROOT}/{live['id']}"), 403, "仅平台管理员")
    assert await releases(db_session) == {live["id"]: True}

    # 生成候选之后被降为目录管理员：候选还是本人的，也不能再发布。
    await login_existing(client, db_session, admin)
    renewed = await candidate(client, skill)
    row = await db_session.get(User, admin.id)
    assert row is not None
    row.role = "ai_committee"
    await db_session.commit()
    refused(await put(client, renewed, **confirm), 403, "仅平台管理员")
    assert await releases(db_session) == {live["id"]: True, renewed["id"]: False}


async def test_a_catalog_admin_revokes_an_ordinary_skill(
    client: httpx.AsyncClient, db_session: AsyncSession, repos: Repositories
) -> None:
    """只有带配置的技能收归平台管理员；普通技能谁发的都可以由目录管理员撤下。"""
    await login_as(client, db_session, role="platform_admin")
    skill = await git_skill(db_session)
    live = await candidate(client, skill)
    assert (await put(client, live)).status_code == 200
    await login_as(client, db_session, role="ai_committee")
    shown = await listed(client, skill)
    assert shown["problem"] is None and shown["can_revoke"] is True
    assert (await client.delete(f"{ROOT}/{live['id']}")).status_code == 200
    assert await releases(db_session) == {}


@pytest.mark.parametrize(
    "change",
    [
        "UPDATE skills SET revision = revision + 1",
        "UPDATE skill_sources SET version = version + 1",
        "UPDATE skills SET enabled = false",
        "UPDATE skills SET env_groups = '{fixed}'",
    ],
    ids=["skill", "source", "disabled", "configured"],
)
async def test_a_candidate_made_before_the_skill_changed_cannot_be_published(
    client: httpx.AsyncClient, db_session: AsyncSession, repos: Repositories, change: str
) -> None:
    await login_as(client, db_session, role="platform_admin")
    made = await candidate(client, await git_skill(db_session))
    await db_session.execute(text(change))
    await db_session.commit()
    refused(await put(client, made), 409, "请重新生成候选")
    assert await releases(db_session) == {made["id"]: False}


async def test_a_skill_that_changes_while_its_candidate_is_made_leaves_no_candidate(
    client: httpx.AsyncClient,
    app: FastAPI,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """去上游取清单时不持锁，这期间技能更新了：当场要求重来，不留一个发不出去的候选。"""
    admin = await login_as(client, db_session, role="platform_admin")
    skill = await pool_skill(app, db_session, admin)

    async def tools(session: AsyncSession, *_: Any, **__: Any) -> dict[str, Any]:
        await session.commit()
        await db_session.execute(text("UPDATE skills SET revision = revision + 1"))
        await db_session.commit()
        return {"result": LISTING}

    monkeypatch.setattr(mcp_pool, "call", tools)
    body = {**target_of(skill), "tools": [TOOL]}
    assert (await client.post(ROOT + "/prepare", json=body)).status_code == 409
    assert await releases(db_session) == {}


async def test_candidates_left_by_earlier_versions_must_be_made_again(
    client: httpx.AsyncClient,
    app: FastAPI,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """以前能给业务系统生成候选，也能把会改数据的工具标成只读；升级前留下的这两种都不再发布。"""
    admin = await login_as(client, db_session, role="platform_admin")
    skill = await pool_skill(app, db_session, admin)
    system = BusinessSystem(
        key="stock", name="库存", token_delivery="mcp", mcp_url="https://stock.example.com/mcp"
    )
    db_session.add(system)
    await db_session.flush()

    async def tools(*_: Any, **__: Any) -> dict[str, Any]:
        return {"result": LISTING}

    monkeypatch.setattr(mcp_pool, "call", tools)
    rule = {**TOOL, "schema_digest": mcp_client.tool_digest(LISTING, TOOL["name"])}
    common: dict[str, Any] = {"background": False, "size": 0, "expanded": 0, "set_by": admin.id}
    by_system = AssistantRelease(
        system_key=system.key, revision=1, tools=[], digest="1" * 64, **common
    )
    writes = AssistantRelease(
        skill_id=skill.id,
        revision=skill.revision,
        source_version=1,
        tools=[{**rule, "destructiveHint": True}],
        digest="2" * 64,
        **common,
    )
    db_session.add_all([by_system, writes])
    await db_session.commit()
    for row, message in ((by_system, "自动开放"), (writes, "只能发布为写")):
        made = {"id": str(row.id), "digest": row.digest}
        refused(await put(client, made), 409, message)
    assert set((await releases(db_session)).values()) == {False}


async def test_a_failed_candidate_says_why_and_leaves_nothing_behind(
    client: httpx.AsyncClient, app: FastAPI, db_session: AsyncSession, repos: Repositories
) -> None:
    admin = await login_as(client, db_session, role="platform_admin")
    skill, pool = await git_skill(db_session), await pool_skill(app, db_session, admin)

    async def fails(status: int, message: str, target: Skill, **body: Any) -> None:
        reply = await client.post(ROOT + "/prepare", json={**target_of(target), **body})
        refused(reply, status, message)
        # 原始报错里可能有仓库地址，不带给页面。
        assert "example.com" not in reply.text
        assert await releases(db_session) == {}

    # 页面还停在旧版本、或技能已经删掉：在拉仓库之前就拒绝。
    await fails(409, "技能已变化", skill, revision=skill.revision + 1)
    await fails(409, "技能已变化", skill, skill_id=str(uuid.uuid4()))
    # 普通技能没有环境预设与数据源可选。
    await fails(422, "不支持选择配置", skill, selected_env_groups=["reports"])
    await fails(422, "不支持选择配置", skill, data_source="doris")
    assert repos.cloned == []
    repos.broken = ValueError("cannot read https://example.com/demo.git")
    await fails(422, "登记来源不可用", skill)
    assert repos.cloned == ["https://example.com/demo.git"]
    # 账号池里还没有账号：列不出上游的工具。
    await fails(422, "请检查上游授权", pool, tools=[TOOL])


async def test_a_tool_may_be_named_only_once(
    client: httpx.AsyncClient,
    app: FastAPI,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """同一个工具同时标成只读和可写，以哪条为准就说不清了。"""
    admin = await login_as(client, db_session, role="platform_admin")
    skill = await pool_skill(app, db_session, admin)

    async def tools(*_: Any, **__: Any) -> dict[str, Any]:
        return {"result": LISTING}

    monkeypatch.setattr(mcp_pool, "call", tools)
    body = {**target_of(skill), "tools": [TOOL, {**TOOL, "access": "write"}]}
    refused(await client.post(ROOT + "/prepare", json=body), 422, "工具名不能重复")
    assert await releases(db_session) == {}


async def test_a_configured_skill_needs_an_entry_script_and_a_small_package(
    client: httpx.AsyncClient,
    app: FastAPI,
    db_session: AsyncSession,
    repos: Repositories,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await login_as(client, db_session, role="platform_admin")
    skill = await configured_skill(app, db_session, repos)
    repos.scripts["demo"] = ["tools/notes.txt"]
    reply = await client.post(ROOT + "/prepare", json=target_of(skill))
    refused(reply, 422, "Python 入口")
    repos.scripts["demo"] = [ENTRY]
    monkeypatch.setattr(managed_skills, "MAX_ARCHIVE", 10)
    reply = await client.post(ROOT + "/prepare", json=target_of(skill))
    refused(reply, 422, "压缩包上限")
    assert await releases(db_session) == {}


async def test_publishing_checks_presets_again_and_refuses_unrelated_options(
    client: httpx.AsyncClient, app: FastAPI, db_session: AsyncSession, repos: Repositories
) -> None:
    await login_as(client, db_session, role="platform_admin")
    configured = await configured_skill(app, db_session, repos)
    made = await candidate(client, configured)
    # 候选生成之后预设被删掉。
    await db_session.execute(text("DELETE FROM env_presets"))
    await db_session.commit()
    reply = await put(client, made, entrypoints=[ENTRY], allow_shared=True)
    refused(reply, 409, "环境预设已不可用")

    plain = await candidate(client, await git_skill(db_session, "plain"))
    for extra in ({"entrypoints": [ENTRY]}, {"allow_shared": True}):
        refused(await put(client, plain, **extra), 422, "不支持脚本授权")
    assert await releases(db_session) == {made["id"]: False, plain["id"]: False}
