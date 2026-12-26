"""把 Git 技能发布给全部助理：哪些技能能发、只拉登记的仓库、包内容检查，以及执行前的最后复核。"""

from __future__ import annotations

import base64
import io
import json
import os
import tarfile
import uuid
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import func, select

from coreman.core.assistants import extension_tools, extensions, managed_skills
from coreman.core.bots.secrets import encrypt_json
from coreman.core.db.models import (
    AssistantRelease,
    AssistantSettings,
    AssistantTranscript,
    EnvPreset,
    RelayServer,
    RuntimeCall,
    Skill,
    SkillMcpPool,
    SkillSource,
    User,
)
from coreman.core.db.session import make_session_factory
from coreman.core.knowledge import installation
from coreman.core.personal_credentials import store
from coreman.core.runtime_nodes.transport import envelope_aad, now
from tests.api.conftest import login_as
from tests.api.test_assistant_admin import _assistant
from tests.api.test_assistant_extensions import ROOT, clone, owner_scope
from tests.api.test_assistant_managed_skills import SCRIPT, repository
from tests.api.test_assistant_proxied_writes import configure
from tests.api.test_assistant_runtime_protocol import beat
from tests.api.test_assistant_skill_approval import ARGS, RUN, bind
from tests.api.test_assistant_tool_groups import call
from tests.api.test_runtime_nodes import enrollment
from tests.integration.approval_helpers import install_tower

REPO = "https://example.com/approved.git"
HEAD = "name: demo\ndescription: Demo skill"


# 哪些技能能发布 ---------------------------------------------------------------------------------

NAMING = "技能名不符合平台规范"
RESERVED = "个人凭证名受保护或过长"
NO_INJECTION = "助理全局技能不能注入密钥、环境预设或数据源，请改用业务系统授权"
POOL_ONLY = "仅支持平台账号池的远程 MCP"
POOL_OFF = "请先打开账号池统一授权"
MCP = {"install_type": "mcp", "mcp_oauth": True}
TARGETS: dict[str, tuple[dict[str, Any], str | None]] = {
    "demo.report": ({}, NAMING),
    # 个人凭证名撞上平台保留的变量、或加上前缀后太长，绑不上，脚本永远缺凭证。
    "required-reserved": ({"user_env_vars": {"PATH": {"required": True}}}, RESERVED),
    "required-too-long": ({"user_env_vars": {"K" * 50: {"required": True}}}, RESERVED),
    "only-reserved": ({"user_env_vars": {"PATH": {}}}, RESERVED),
    "pool-preset": ({**MCP, "env_groups": ["fixed"]}, NO_INJECTION),
    "pool-user-var": ({**MCP, "user_env_vars": {"USER_KEY": {}}}, NO_INJECTION),
    "pool-choice": ({**MCP, "selectable_env_groups": {"reports": {}}}, NO_INJECTION),
    "pool-data": ({**MCP, "data_sources": {"mysql": {}}}, NO_INJECTION),
    "direct-mcp": ({"install_type": "mcp"}, POOL_ONLY),
    "plain-git": ({}, None),
    "pool-mcp": (MCP, None),
    "git-with-credential": ({"user_env_vars": {"USER_KEY": {"required": True}}}, None),
    # 有环境预设就还能用，那个绑不上的可选变量不影响。
    "git-with-preset": ({"env_groups": ["fixed"], "user_env_vars": {"PATH": {}}}, None),
}


async def test_the_page_says_why_a_skill_cannot_be_released(client, db_session) -> None:
    """页面上写的原因与真去生成候选时的拒绝一致：不会显示可以发布、点了才失败。"""
    admin = await login_as(client, db_session, role="platform_admin")
    source = SkillSource(key="approved", label="approved", git_url=REPO)
    unregistered = SkillSource(key="local", label="local")
    db_session.add_all([source, unregistered])
    await db_session.flush()
    skills = {
        name: Skill(name=name, enabled=True, source_id=source.id, **fields)
        for name, (fields, _) in TARGETS.items()
    }
    skills["pool-off"] = Skill(name="pool-off", enabled=True, source_id=source.id, **MCP)
    skills["no-repository"] = Skill(name="no-repository", enabled=True, source_id=unregistered.id)
    db_session.add_all(skills.values())
    await db_session.flush()
    db_session.add_all(
        SkillMcpPool(skill_id=skill.id, set_by=admin.id)
        for skill in skills.values()
        if skill.install_type == "mcp" and skill.name != "pool-off"
    )
    await db_session.commit()
    targets = (await client.get(ROOT)).json()["data"]["targets"]
    problems = {t["name"]: t["problem"] for t in targets}
    assert POOL_OFF in problems.pop("pool-off")
    assert problems == {
        **{name: problem for name, (_, problem) in TARGETS.items()},
        "no-repository": "技能来源未登记仓库",
    }
    reasons = {name: problem for name, (_, problem) in TARGETS.items()} | {"pool-off": POOL_OFF}
    for name, problem in reasons.items():
        if problem is None:
            continue
        body = {"skill_id": str(skills[name].id), "revision": skills[name].revision}
        refused = await client.post(ROOT + "/prepare", json=body)
        assert refused.status_code == 422 and problem in refused.text, name


# 只拉登记来源自己的仓库 -------------------------------------------------------------------------


async def test_only_the_registered_repository_is_fetched(client, db_session, monkeypatch) -> None:
    await login_as(client, db_session, role="platform_admin")
    source = SkillSource(key="approved", label="approved", git_url=REPO)
    db_session.add(source)
    await db_session.flush()
    skill = Skill(
        name="demo",
        enabled=True,
        source_id=source.id,
        external_repo_url="https://example.com/elsewhere.git@demo",
    )
    db_session.add(skill)
    await db_session.commit()
    fetched: list[tuple[Any, ...]] = []

    def fake(url: str, target: Path, *rest: Any) -> None:
        fetched.append((url, *rest))
        clone(url, target)

    monkeypatch.setattr(extensions, "clone_repository", fake)

    async def prepare():  # type: ignore[no-untyped-def]
        body = {"skill_id": str(skill.id), "revision": skill.revision}
        return await client.post(ROOT + "/prepare", json=body)

    assert (await prepare()).status_code == 422
    assert not fetched
    assert await db_session.scalar(select(func.count()).select_from(AssistantRelease)) == 0
    # 同一个仓库、只是带着「@技能名」后缀的写法仍然可以，拉取时去掉后缀。
    skill.external_repo_url = REPO + "@demo"
    await db_session.commit()
    assert (await prepare()).status_code == 200
    assert fetched == [(REPO, None, None)]


async def test_a_private_source_is_fetched_with_its_own_token(
    client, db_session, monkeypatch
) -> None:
    """私有仓库：管理员在来源里存的令牌解密后只交给拉取那一步，界面上看不到。"""
    await login_as(client, db_session, role="platform_admin")
    test_token = "test-read-token"
    saved = await client.post(
        "/api/admin/skill-sources",
        json={
            "key": "private",
            "label": "private",
            "git_url": REPO,
            "git_username": "reader",
            "access_token": test_token,
        },
    )
    assert saved.status_code == 200, saved.text
    skill = Skill(name="demo", enabled=True, source_id=uuid.UUID(saved.json()["data"]["id"]))
    db_session.add(skill)
    await db_session.commit()
    fetched: list[tuple[Any, ...]] = []

    def fake(url: str, target: Path, *rest: Any) -> None:
        fetched.append((url, *rest))
        clone(url, target)

    monkeypatch.setattr(extensions, "clone_repository", fake)
    body = {"skill_id": str(skill.id), "revision": skill.revision}
    prepared = await client.post(ROOT + "/prepare", json=body)
    assert prepared.status_code == 200 and test_token not in prepared.text
    assert fetched == [(REPO, test_token, "reader")]


# 包内容检查 -------------------------------------------------------------------------------------


def package(
    monkeypatch: pytest.MonkeyPatch, fill: Callable[[Path], object], head: str = HEAD
) -> tuple[bytes, int, list[str]]:
    """拿一份清单合规的技能，加上 `fill` 写进去的内容，走一遍真正的打包检查。"""

    def fake(url: str, target: Path, *_: Any) -> None:
        target.mkdir()
        (target / "SKILL.md").write_text(f"---\n{head}\n---\nUsage")
        (target.parent / "outside.txt").write_text("outside")
        fill(target)

    monkeypatch.setattr(extensions, "clone_repository", fake)
    return extensions.build_package("demo", (REPO, None, None))


def write(path: str, text: str = "x") -> Callable[[Path], object]:
    def fill(root: Path) -> None:
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text(text)

    return fill


def many(count: int) -> Callable[[Path], object]:
    def fill(root: Path) -> None:
        for index in range(count):
            (root / f"{index}.txt").touch()

    return fill


def deep(levels: int) -> Callable[[Path], object]:
    return lambda root: root.joinpath(*["d"] * levels).mkdir(parents=True)


def test_an_ordinary_package_passes_with_exactly_its_own_files(monkeypatch) -> None:
    def fill(root: Path) -> None:
        for path in ("docs/usage.md", "tools/report.py", ".git/hooks/pre-commit"):
            write(path)(root)

    data, expanded, files = package(monkeypatch, fill)
    assert files == ["SKILL.md", "docs/usage.md", "tools/report.py"]
    assert expanded == len(f"---\n{HEAD}\n---\nUsage") + 2
    with tarfile.open(fileobj=io.BytesIO(data)) as archive:
        assert sorted(m.name for m in archive.getmembers() if m.isfile()) == files


@pytest.mark.parametrize("key", ["hooks", "mcpServers", "mcp", "context", "agent"])
def test_a_manifest_cannot_register_its_own_extensions(monkeypatch, key) -> None:
    """清单其他部分都合规，只多了这一项：拒绝的原因必须就是它。"""
    with pytest.raises(ValueError, match="钩子或扩展"):
        package(monkeypatch, lambda root: None, f"{HEAD}\n{key}: {{}}")


@pytest.mark.parametrize(
    "path",
    [
        ".claude/settings.json",
        ".codex/config.toml",
        ".agents/skills/other.md",
        ".mcp.json",
        "hooks/start.sh",
        "node_modules/index.js",
        "docs/Hooks/start.sh",
        "docs/.GIT/config",
    ],
)
def test_a_package_cannot_carry_runtime_configuration(monkeypatch, path) -> None:
    with pytest.raises(ValueError, match="不支持的技能包内容"):
        package(monkeypatch, write(path))


@pytest.mark.parametrize(
    ("fill", "reason"),
    [
        (lambda r: (r / "notes.md").symlink_to(r.parent / "outside.txt"), "不支持的技能包内容"),
        (lambda r: (r / "docs").symlink_to(r.parent), "不支持的技能包内容"),
        (lambda r: os.link(r.parent / "outside.txt", r / "notes.md"), "只允许普通文件"),
        (lambda r: os.mkfifo(r / "pipe"), "只允许普通文件"),
        (write("docs\\usage.md"), "技能路径不合法"),
        (deep(65), "技能路径不合法"),
        (many(2000), "不支持的技能包内容"),
    ],
    ids=["file_link", "directory_link", "hard_link", "pipe", "backslash", "too_deep", "too_many"],
)
def test_a_package_only_holds_plain_files_of_its_own(monkeypatch, fill, reason) -> None:
    with pytest.raises(ValueError, match=reason):
        package(monkeypatch, fill)


@pytest.mark.parametrize("fill", [deep(64), many(1999)], ids=["depth", "count"])
def test_a_package_exactly_at_a_limit_still_passes(monkeypatch, fill) -> None:
    """64 层目录、连清单共 2000 项，都还在允许范围内。"""
    _, _, files = package(monkeypatch, fill)
    assert "SKILL.md" in files


@pytest.mark.parametrize(
    ("limit", "reason"),
    [("MAX_TOTAL", "包大小"), ("MAX_PACKAGE", "压缩包超过上限")],
    ids=["expanded", "compressed"],
)
def test_a_package_over_a_size_limit_is_refused(monkeypatch, limit, reason) -> None:
    """展开总量按全部文件合计；压缩后另有上限。两个上限都调小了测，不真的写几十兆。"""

    def fill(root: Path) -> None:
        for name in ("a.txt", "b.txt"):
            write(name, "x" * 60)(root)

    package(monkeypatch, fill)
    monkeypatch.setattr(extensions, limit, 120)
    with pytest.raises(ValueError, match=reason):
        package(monkeypatch, fill)


# 排队等节点领取期间配置变了 ---------------------------------------------------------------------


class Queued:
    """一次已经批准、排着队等节点来领的脚本执行，以及它用到的凭证、预设与发布。"""

    def __init__(self, **parts: Any) -> None:
        self.__dict__.update(parts)


async def queued_run(client, app, session, monkeypatch) -> Queued:  # type: ignore[no-untyped-def]
    cipher = app.state.cipher
    _, node, node_auth = await enrollment(client, session)
    node_id = uuid.UUID(node["node_id"])
    abilities = ("assistant_sandbox_v1", "assistant_extensions_v1", "assistant_skill_run_v1")
    ready = await beat(
        client,
        node_auth,
        identity={"machine": "ab" * 32, "uid": 2000},
        **dict.fromkeys(abilities, True),
    )
    assert ready.status_code == 200
    source = SkillSource(key="approved", label="approved", git_url=REPO)
    preset = EnvPreset(
        group_key="fixed",
        label="fixed",
        vars_enc=encrypt_json(cipher, {"DB_NAME": "db-one"}, installation.PRESET_AAD),
    )
    session.add_all([source, preset])
    await session.flush()
    skill = Skill(
        name="demo",
        source_id=source.id,
        enabled=True,
        env_groups=["fixed"],
        user_env_vars={"USER_KEY": {"required": True}},
    )
    session.add(skill)
    await session.commit()
    monkeypatch.setattr(extensions, "clone_repository", repository)
    prepared = await client.post(
        ROOT + "/prepare", json={"skill_id": str(skill.id), "revision": skill.revision}
    )
    assert prepared.status_code == 200, prepared.text
    release = prepared.json()["data"]
    confirm = {"digest": release["digest"], "allow_shared": True, "entrypoints": [SCRIPT]}
    assert (await client.put(f"{ROOT}/{release['id']}", json=confirm)).status_code == 200

    owner = await login_as(client, session)
    bot = await _assistant(session, owner)
    relay = await session.scalar(
        select(RelayServer).where(
            RelayServer.runtime_node_id == node_id, RelayServer.model_provider == "claude"
        )
    )
    relay.assistant_pool = True
    bot.relay_server_id = relay.id
    session.add(AssistantSettings(bot_id=bot.id))
    alias = release["config"]["bindings"]["USER_KEY"]
    credential = await bound(session, cipher, bot, owner, alias)
    await session.commit()

    # 执行时交给节点的只有引用；抓下来，按平台自己的写法排进节点的队列。
    sent = AsyncMock(return_value={"ok": True, "output": "done"})
    monkeypatch.setattr(managed_skills, "call_agent", sent)
    ask = {
        "skill": "demo",
        "entrypoint": SCRIPT,
        "args": ["--day", "today"],
        "domains": [],
        "release_id": release["id"],
    }
    assert (await managed_skills.execute(session, cipher, bot, ask))["output"] == "done"
    scope = sent.await_args.args[3]
    envelope = {
        "method": "POST",
        "path": "/assistant-skill-run",
        "body": base64.b64encode(json.dumps(scope).encode()).decode(),
    }
    call_id = uuid.uuid4()
    session.add(
        RuntimeCall(
            id=call_id,
            node_id=node_id,
            provider="claude",
            request_enc=cipher.encrypt(json.dumps(envelope), envelope_aad(call_id)),
            deadline=now() + timedelta(hours=1),
            consumer_at=now(),
            sandbox=True,
        )
    )
    await session.commit()

    async def poll() -> list[dict[str, Any]]:
        got = await client.post("/api/runtime/poll", headers=node_auth, json={"slots": 1})
        assert got.status_code == 200, got.text
        return got.json()["data"]["commands"]

    return Queued(
        call_id=call_id,
        poll=poll,
        bot=bot,
        owner=owner,
        alias=alias,
        credential=credential,
        preset=preset,
        release_id=uuid.UUID(release["id"]),
    )


async def bound(session, cipher, bot, user, alias, value="key-one"):  # type: ignore[no-untyped-def]
    credential = await store.create(
        session,
        cipher,
        user_id=user.id,
        env_key=alias,
        label="test",
        secret=True,
        value=value,
    )
    await store.bind(session, credential, bot_id=bot.id, env_key=alias)
    return credential


async def test_a_queued_run_is_handed_to_the_node_with_what_was_approved(
    client, app, db_session, monkeypatch
) -> None:
    run = await queued_run(client, app, db_session, monkeypatch)
    [command] = await run.poll()
    body = json.loads(base64.b64decode(command["body"]))
    assert command["id"] == str(run.call_id) and body["release_id"] == str(run.release_id)
    assert (body["entrypoint"], body["args"]) == (SCRIPT, ["--day", "today"])
    assert body["env"] == {"DB_NAME": "db-one", "USER_KEY": "key-one"}
    row = await db_session.get(RuntimeCall, run.call_id, populate_existing=True)
    assert row.status == "running"


@pytest.mark.parametrize("case", ["credential", "removed", "preset", "package", "owner"])
async def test_a_queued_run_is_dropped_when_its_configuration_changed(
    client, app, db_session, monkeypatch, case
) -> None:
    """节点忙时脚本在排队：期间换了凭证、预设、包或所有者，就不能按批准时没见过的样子执行。"""
    cipher = app.state.cipher
    run = await queued_run(client, app, db_session, monkeypatch)
    if case == "credential":
        await store.update_value(
            db_session,
            cipher,
            credential_id=run.credential.id,
            user_id=run.owner.id,
            value="key-two",
        )
    elif case == "removed":
        assert await store.delete(db_session, credential_id=run.credential.id, user_id=run.owner.id)
    elif case == "preset":
        run.preset.vars_enc = encrypt_json(cipher, {"DB_NAME": "db-two"}, installation.PRESET_AAD)
    elif case == "package":
        release = await db_session.get(AssistantRelease, run.release_id, populate_existing=True)
        release.archive = cipher.encrypt_bytes(b"other bytes", extensions.aad(run.release_id))
    else:
        # 新的所有者恰好存着一样的凭证：配置对得上，人对不上。
        other = await login_as(client, db_session)
        await bound(db_session, cipher, run.bot, other, run.alias)
        run.bot.owner_id = other.id
    await db_session.commit()
    assert await run.poll() == []
    row = await db_session.get(RuntimeCall, run.call_id, populate_existing=True)
    assert (row.status, row.error, row.request_enc) == ("failed", "execution_failed", "")


# 申请执行的途中这一轮结束了、或本人不能用了 ------------------------------------------------------


@pytest.mark.parametrize(
    "case", ["unchanged", "next_turn", "released_again", "owner_disabled", "bootstrap_owner"]
)
async def test_a_run_is_not_submitted_when_the_turn_changed_meanwhile(
    client, app, db_session, db_engine, monkeypatch, case
) -> None:
    """计完次数再复查一遍：不再是这一轮、本轮绑的发布换了、或本人不能用了，都不提交审批。"""
    configure(app)
    tower = install_tower(monkeypatch)
    bot, user, task, auth, _ = await owner_scope(client, app, db_session)
    await bind(db_session, task)
    # 发布与节点是否还可用由 `available` 判断，这里只看它之前的那次复查。
    monkeypatch.setattr(managed_skills, "available", AsyncMock(return_value=True))
    charge = extension_tools.charge

    async def charged(*args: Any) -> None:
        await charge(*args)
        async with make_session_factory(db_engine)() as session:
            turn = await session.scalar(
                select(AssistantTranscript).where(AssistantTranscript.bot_id == bot.id)
            )
            owner = await session.get(User, user.id)
            if case == "next_turn":
                turn.pending_extensions = {**turn.pending_extensions, "task": task.id + 1}
            elif case == "released_again":
                managed = {"demo": str(uuid.uuid4())}
                turn.pending_extensions = {**turn.pending_extensions, "managed": managed}
            elif case == "owner_disabled":
                owner.status = "disabled"
            elif case == "bootstrap_owner":
                owner.source = "bootstrap"
            await session.commit()

    monkeypatch.setattr(extension_tools, "charge", charged)
    out = await call(client, auth, RUN, ARGS)
    if case == "unchanged":
        assert out["status"] == "pending_approval" and len(tower.submitted) == 1
    else:
        assert out == {"error": "invalid_tool_or_arguments"} and not tower.submitted
