"""运行时相关请求的把关：外部系统按接口组放行、安装选项里的代理 / 路径 / 主机名校验。"""

from __future__ import annotations

import base64
import json
import re
import time
from typing import Any

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.auth.signatures import sign_request
from coreman.core.db.models import Bot, Memory, RelayServer, RuntimeInstallLink
from coreman.core.knowledge.memory import content_hash
from coreman.core.timeutils import utcnow
from tests.api.conftest import login_as
from tests.fakes.runtime_node import add_node_relay
from tests.integration.worker_helpers import seed_bot

# ---- 外部系统签名调用 ---------------------------------------------------------


class Caller:
    """一个拿着签名密钥的外部系统；接口组由管理员勾选。"""

    def __init__(self, client: httpx.AsyncClient, secret: str) -> None:
        self.client, self.secret = client, secret

    async def __call__(self, method: str, path: str, params: dict[str, Any]) -> httpx.Response:
        ts = str(int(time.time()))
        headers = {
            "X-App-Key": "reporter",
            "X-Timestamp": ts,
            "X-Signature": sign_request(method, path, params, ts, "reporter", self.secret),
        }
        sent = {"params": params} if method == "GET" else {"json": params}
        return await self.client.request(method, path, headers=headers, **sent)


async def register(client: httpx.AsyncClient, session: AsyncSession, *scopes: str) -> Caller:
    await login_as(client, session, role="platform_admin")
    created = await client.post(
        "/api/admin/api-clients",
        json={"app_key": "reporter", "name": "Reporter", "scopes": list(scopes)},
    )
    assert created.status_code == 201
    client.cookies.clear()
    return Caller(client, created.json()["data"]["secret"])


@pytest.mark.parametrize("scope", ["tasks", "memories"])
async def test_reports_need_the_relay_scope(
    client: httpx.AsyncClient, db_session: AsyncSession, scope: str
) -> None:
    """只开了别的接口组的系统伪造健康、额度，会让员工被自动换到别的运行时。"""
    relay = await add_node_relay(db_session, name="steady", health_status="healthy")
    await db_session.commit()
    call = await register(client, db_session, scope)
    target = {"server_id": str(relay.id)}

    health = await call("POST", "/api/infra/relay/health", {**target, "status": "down"})
    limits = {"five_hour": {"used_percentage": 99, "resets_at": "2026-03-10T10:00:00Z"}}
    quota = await call("POST", "/api/infra/relay/rate-limits", {**target, "rate_limits": limits})
    assert (health.status_code, quota.status_code) == (403, 403)

    kept = await db_session.get(RelayServer, relay.id, populate_existing=True)
    assert kept is not None
    assert (kept.health_status, kept.health_fail_count) == ("healthy", 0)
    assert kept.rate_limit_5h_used_pct is None


async def seed_memory(session: AsyncSession) -> tuple[Bot, RelayServer]:
    bot, relay, _ = await seed_bot(session)
    session.add(
        Memory(
            bot_id=bot.id,
            file_name="note.md",
            content="员工记忆正文",
            content_hash=content_hash("员工记忆正文"),
            file_mtime=utcnow(),
        )
    )
    await session.commit()
    return bot, relay


def memory_calls(bot: Bot, relay: RelayServer) -> list[tuple[str, str, dict[str, Any]]]:
    target = {"server_id": str(relay.id)}
    entry = {
        "working_dir": bot.working_dir,
        "file_name": "planted.md",
        "content": "外部写入",
        "file_mtime": utcnow().timestamp(),
    }
    return [
        ("GET", "/api/infra/memories", {**target, "working_dir": bot.working_dir}),
        ("GET", "/api/infra/memories/workspaces", target),
        ("POST", "/api/infra/memories/collect", {**target, "memories": [entry]}),
        ("POST", "/api/infra/memories/deploy", {**target, "working_dir": bot.working_dir}),
    ]


@pytest.mark.parametrize("scope", ["tasks", "relay"])
async def test_memories_need_their_own_scope(
    client: httpx.AsyncClient, db_session: AsyncSession, scope: str
) -> None:
    bot, relay = await seed_memory(db_session)
    call = await register(client, db_session, scope)

    for method, path, params in memory_calls(bot, relay):
        refused = await call(method, path, params)
        assert refused.status_code == 403, (path, refused.text)
        assert "员工记忆正文" not in refused.text and bot.working_dir not in refused.text
    assert list(await db_session.scalars(select(Memory.file_name))) == ["note.md"]


async def test_memories_scope_can_read_and_collect(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    """同样的请求换成有权限的系统就能过：上面的 403 确实是缺接口组。"""
    bot, relay = await seed_memory(db_session)
    call = await register(client, db_session, "memories")

    data = {}
    for method, path, params in memory_calls(bot, relay)[:3]:
        response = await call(method, path, params)
        assert response.status_code == 200, (path, response.text)
        data[path.rsplit("/", 1)[-1]] = response.json()["data"]
    assert [row["content"] for row in data["memories"]["memories"]] == ["员工记忆正文"]
    assert data["workspaces"]["working_dirs"] == [bot.working_dir]
    assert data["collect"]["created"] == 1


# ---- 安装选项 -----------------------------------------------------------------

LINKS = "/api/admin/runtime-nodes/install-links"


async def create_link(client: httpx.AsyncClient, options: dict[str, Any]) -> httpx.Response:
    return await client.post(LINKS, json={"workspace_root": "/home/ai/work", "options": options})


BAD_PROXIES = [
    "http://user:hunter22@proxy.example.com:8080",
    "http://user@proxy.example.com:8080",
    "http://:hunter22@proxy.example.com:8080",
    "socks5://proxy.example.com:1080",
    "proxy.example.com:8080",
    "http://",
]
BAD_PATHS = ["bin/tool", "~/bin/tool", "/opt/../etc/tool", "/"]
BAD_HOSTS = [
    [],
    ["https://git.example.com"],
    ["git.example.com/group"],
    ["-git.example.com"],
    ["github.com", "git example"],
]


@pytest.mark.parametrize(
    ("field", "values"),
    [
        ("proxy", BAD_PROXIES),
        ("control_proxy", BAD_PROXIES),
        ("claude_path", BAD_PATHS),
        ("codex_path", BAD_PATHS),
        ("git_hosts", BAD_HOSTS),
    ],
)
async def test_bad_install_options_are_refused(
    client: httpx.AsyncClient, db_session: AsyncSession, field: str, values: list[Any]
) -> None:
    await login_as(client, db_session, role="member")
    for value in values:
        refused = await create_link(client, {field: value})
        assert refused.status_code == 422, value
        assert [error["loc"][-1] for error in refused.json()["errors"]] == [field]
        # 密码不回显。
        assert "hunter22" not in refused.text
    # 也没有留下带着这些值的安装链接。
    assert await db_session.scalar(select(RuntimeInstallLink.id)) is None


async def test_good_install_options_reach_the_install_script(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    await login_as(client, db_session, role="member")
    options = {
        "proxy": "http://proxy.example.com:8080",
        "control_proxy": "https://192.0.2.10:3128",
        "claude_path": "/opt/tools/bin/claude",
        "codex_path": "/usr/local/bin/codex",
        "git_hosts": ["github.com", "git-1.example.com", "192.0.2.20"],
    }
    created = await create_link(client, options)
    assert created.status_code == 200, created.text

    url = created.json()["data"]["url"].replace("http://testserver", "")
    encoded = re.search(r"b64decode\('([A-Za-z0-9+/=]+)'\)", (await client.get(url)).text)
    assert encoded is not None
    config = json.loads(base64.b64decode(encoded.group(1)))
    assert {key: config[key] for key in options} == options
