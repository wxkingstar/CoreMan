"""技能本地安装的边界：明文只给本人登录、来源令牌不外带、说得清的失败，以及访问日志不留安装令牌。"""

from __future__ import annotations

import asyncio
import logging
import socket
from collections.abc import Iterator

import httpx
import pytest
import uvicorn
from sqlalchemy import select
from uvicorn.logging import AccessFormatter

from coreman.core.auth.system_access import PLATFORM_AUDIENCE, token_subject
from coreman.core.auth.tokens import active_key, issue_token
from coreman.core.bots.secrets import encrypt_json
from coreman.core.db.models import AuditLog, EnvPreset, SkillSource
from coreman.core.knowledge import local_install
from coreman.core.timeutils import utcnow
from tests.api.conftest import login_as
from tests.api.test_oauth_server import bearer_client, tokens
from tests.api.test_skill_local_install import PRESET_AAD, archive_of, seed

REPO = "https://git.example.com/group/skills.git"


async def add_preset(session, cipher, key: str, **values: str) -> None:
    session.add(
        EnvPreset(group_key=key, label=key, vars_enc=encrypt_json(cipher, values, PRESET_AAD))
    )
    await session.commit()


async def install_path(client, session, app, skill) -> str:
    """登录成员手里那条安装命令对应的地址。"""
    member = await login_as(client, session, role="member")
    token = local_install.seal_token(app.state.cipher, member.id, skill.id, utcnow())
    return local_install.SCRIPT_PATH + token


def record_fetch(monkeypatch, result=None) -> list[tuple]:
    calls = []

    def fetch(*args):
        calls.append(args)
        if isinstance(result, Exception):
            raise result
        return archive_of({"SKILL.md": "---\nname: report\n---\n"})

    monkeypatch.setattr(local_install, "fetch_skill", fetch)
    return calls


@pytest.mark.parametrize("identity", ["bot-token", "oauth"])
async def test_plain_values_and_install_commands_need_the_person_logged_in(
    client, db_session, app, identity
):
    """员工回合里的令牌、本机 Agent 的 OAuth 令牌都能认出平台管理员，但取不到明文和安装命令。"""
    cipher = app.state.cipher
    skill = await seed(db_session, cipher, env_groups=["db_main"])
    await add_preset(db_session, cipher, "db_main", DB_PASSWORD="plain-value")
    if identity == "oauth":
        issued, _, admin = await tokens(client, db_session, scope="api")
        admin.role = "platform_admin"
        await db_session.commit()
        agent = bearer_client(app, issued["access_token"])
    else:
        admin = await login_as(client, db_session, role="platform_admin")
        token = issue_token(
            await active_key(db_session, cipher),
            cipher,
            issuer="coreman",
            login=await token_subject(db_session, admin),
            name=admin.display_name,
            audience=PLATFORM_AUDIENCE,
            ttl=3600,
        )
        await db_session.commit()
        agent = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
            cookies={"bot_token": token},
        )
    export = f"/api/admin/skills/{skill.id}/env-exports"
    command = f"/api/admin/skills/{skill.id}/local-install"
    async with agent:
        # 令牌本身有效：别的管理接口照常认得出是他。
        me = await agent.get("/api/admin/auth/me")
        assert me.status_code == 200 and me.json()["data"]["role"] == "platform_admin"
        for path, body in ((export, {}), (command, None)):
            refused = await agent.post(path, json=body)
            assert refused.status_code == 403, refused.text
            assert "plain-value" not in refused.text
    exported = select(AuditLog).where(AuditLog.action == "skill.env_export")
    assert await db_session.scalar(exported) is None

    # 同一个人在管理台里登录着就能取。
    allowed = await client.post(export, json={})
    assert allowed.status_code == 200, allowed.text
    assert "export DB_PASSWORD=plain-value" in allowed.json()["data"]["text"]


@pytest.mark.parametrize(
    ("source_url", "skill_url"),
    [
        pytest.param(REPO, "https://other.example.com/group/skills.git", id="other-host"),
        pytest.param(REPO, "https://git.example.com/elsewhere/skills.git", id="other-project"),
        pytest.param(None, REPO, id="source-without-repository"),
    ],
)
async def test_source_token_is_never_used_for_another_repository(
    client, db_session, app, monkeypatch, source_url, skill_url
):
    skill = await seed(db_session, app.state.cipher, external_repo_url=skill_url)
    source = await db_session.get(SkillSource, skill.source_id)
    source.git_url = source_url
    await db_session.commit()
    calls = record_fetch(monkeypatch)
    path = await install_path(client, db_session, app, skill)
    refused = await client.get(path + "/archive")
    assert refused.status_code == 409, refused.text
    assert "仓库与来源不一致" in refused.json()["message"]
    assert calls == []


async def test_source_token_follows_the_same_repository_in_either_notation(
    client, db_session, app, monkeypatch
):
    ssh = "git@git.example.com:group/skills.git"
    skill = await seed(db_session, app.state.cipher, external_repo_url=ssh)
    calls = record_fetch(monkeypatch)
    path = await install_path(client, db_session, app, skill)
    archive = await client.get(path + "/archive")
    assert archive.status_code == 200, archive.text
    assert calls == [(ssh, "report", "source-token", "demo-user")]


async def test_other_repository_is_fetched_without_a_token_when_the_source_has_none(
    client, db_session, app, monkeypatch
):
    other = "https://other.example.com/group/skills.git"
    skill = await seed(db_session, app.state.cipher, external_repo_url=other)
    source = await db_session.get(SkillSource, skill.source_id)
    source.access_token_enc = None
    await db_session.commit()
    calls = record_fetch(monkeypatch)
    path = await install_path(client, db_session, app, skill)
    assert (await client.get(path + "/archive")).status_code == 200
    assert calls == [(other, "report", None, None)]


async def test_archive_failures_tell_the_member_what_is_wrong(client, db_session, app, monkeypatch):
    skill = await seed(db_session, app.state.cipher)
    path = await install_path(client, db_session, app, skill)
    calls = record_fetch(monkeypatch, OverflowError(60 * 1024 * 1024))
    too_large = await client.get(path + "/archive")
    assert too_large.status_code == 413, too_large.text
    assert "50 MB" in too_large.json()["message"]

    calls.clear()
    source = await db_session.get(SkillSource, skill.source_id)
    source.git_url = source.access_token_enc = None
    await db_session.commit()
    missing = await client.get(path + "/archive")
    assert missing.status_code == 409, missing.text
    assert "没有 Git 来源" in missing.json()["message"]
    assert calls == []
    installed = select(AuditLog).where(AuditLog.action == "skill.local_install")
    assert await db_session.scalar(installed) is None


async def test_env_export_names_the_group_that_no_longer_exists(client, db_session, app):
    cipher = app.state.cipher
    skill = await seed(db_session, cipher, env_groups=["db_main", "db_gone"])
    await add_preset(db_session, cipher, "db_main", DB_PASSWORD="plain-value")
    await login_as(client, db_session, role="platform_admin")
    refused = await client.post(f"/api/admin/skills/{skill.id}/env-exports", json={})
    assert refused.status_code == 409, refused.text
    assert "db_gone" in refused.json()["message"] and "plain-value" not in refused.text
    exported = select(AuditLog).where(AuditLog.action == "skill.env_export")
    assert await db_session.scalar(exported) is None


@pytest.fixture
def access_lines() -> Iterator[list[str]]:
    """按 uvicorn 的格式收下访问日志。用 setLevel 改级别：日志库缓存了「这一级要不要记」。"""
    lines: list[str] = []

    class Collect(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            lines.append(self.format(record))

    collector = Collect()
    collector.setFormatter(AccessFormatter("%(request_line)s %(status_code)s", use_colors=False))
    access = logging.getLogger("uvicorn.access")
    handlers, level = access.handlers, access.level
    access.handlers = [collector]
    access.setLevel(logging.INFO)
    yield lines
    access.handlers = handlers
    access.setLevel(level)


async def test_access_log_hides_install_tokens_only(
    client, db_session, app, monkeypatch, access_lines
):
    """用真的 uvicorn 发请求：访问日志里看得到有人下载，看不到能拿来下载的令牌。"""
    skill = await seed(db_session, app.state.cipher)
    record_fetch(monkeypatch)
    path = await install_path(client, db_session, app, skill)
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    server = uvicorn.Server(uvicorn.Config(app, lifespan="off", log_config=None))
    serving = asyncio.create_task(server.serve(sockets=[sock]))
    try:
        async with asyncio.timeout(20):
            while not server.started:  # noqa: ASYNC110 uvicorn 只给一个布尔标记
                await asyncio.sleep(0.01)
            base = f"http://127.0.0.1:{sock.getsockname()[1]}"
            async with httpx.AsyncClient(base_url=base, trust_env=False) as visitor:
                assert (await visitor.get(path)).status_code == 200
                assert (await visitor.get(path + "/archive")).status_code == 200
                assert (await visitor.get("/api/admin/auth/me?from=menu")).status_code == 401
    finally:
        server.should_exit = True
        await asyncio.wait_for(serving, 10)
        sock.close()
    assert access_lines == [
        "GET /api/skill-install/[REDACTED] HTTP/1.1 200 OK",
        "GET /api/skill-install/[REDACTED] HTTP/1.1 200 OK",
        "GET /api/admin/auth/me?from=menu HTTP/1.1 401 Unauthorized",
    ]
