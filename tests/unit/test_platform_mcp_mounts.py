"""平台自己的工具（任务工具、账号池技能）挂给驱动的样子。

样例 `tests/fixtures/platform_mcp_mounts.json` 两头共用：这里断言平台产出与它一致，驱动的
`system_mcp_test.go` 断言同一份样例都能挂上。
"""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

from coreman.core.auth.system_access import MCP_MOUNTS_ENV
from coreman.core.crypto import Cipher
from coreman.core.knowledge import mcp_pool
from coreman.runtime.worker.chat import work_tools

ROOT = Path(__file__).resolve().parents[2]
MOUNTS = json.loads((ROOT / "tests/fixtures/platform_mcp_mounts.json").read_text("utf-8"))
SKILL = SimpleNamespace(id=uuid.UUID(int=1), name="figma")
BOT: Any = SimpleNamespace(id=uuid.UUID(int=2), platform="feishu", kind="standard")


async def mount(monkeypatch: pytest.MonkeyPatch, source: str, base: str) -> dict[str, str]:
    env: dict[str, str] = {}
    cipher = Cipher(b"0" * 32)
    if source == "work_tools":
        assert work_tools.mount(
            env,
            cipher=cipher,
            bot=BOT,
            task_id=1,
            actor_id=None,
            kind="chat",
            public_base_url=base,
            mcp_supported=True,
        ) is bool(env)
    else:

        async def installed(*_: object) -> list[Any]:
            return [SKILL]

        monkeypatch.setattr(mcp_pool, "mounted_skills", installed)
        await mcp_pool.mount(
            None,  # type: ignore[arg-type]
            env,
            cipher=cipher,
            bot=BOT,
            public_base_url=base,
            mcp_supported=True,
        )
    return env


@pytest.mark.parametrize("sample", MOUNTS, ids=lambda s: f"{s['source']}-{s['base']}")
async def test_mounts_match_what_the_drivers_accept(
    monkeypatch: pytest.MonkeyPatch, sample: dict[str, Any]
) -> None:
    env = await mount(monkeypatch, sample["source"], sample["base"])
    [entry] = json.loads(env[MCP_MOUNTS_ENV])
    assert env[f"BOT_TOKEN_{entry.pop('key').upper()}"]
    assert entry == {"url": sample["url"], "platform": sample["platform"]}


def test_quickstart_default_address_is_covered() -> None:
    doc = yaml.safe_load((ROOT / "deploy/quickstart/compose.yaml").read_text("utf-8"))
    default = doc["services"]["api"]["environment"]["PUBLIC_BASE_URL"]
    assert default == "${COREMAN_PUBLIC_URL:-http://localhost:${COREMAN_PORT:-8080}}"
    assert {m["source"] for m in MOUNTS if m["base"] == "http://localhost:8080"} == {
        "work_tools",
        "mcp_pool",
    }


@pytest.mark.parametrize(
    "base",
    [
        "http://127.0.0.1:8080",
        "http://192.168.1.20:8080",
        "http://100.64.0.8:8080",
        "http://[fd00::8]:8080",
        "http://coreman:8080",
        "http://coreman.local",
        "http://coreman.internal/base",
    ],
)
@pytest.mark.parametrize("source", ["work_tools", "mcp_pool"])
async def test_private_http_addresses_are_mounted(
    monkeypatch: pytest.MonkeyPatch, source: str, base: str
) -> None:
    [entry] = json.loads((await mount(monkeypatch, source, base))[MCP_MOUNTS_ENV])
    assert entry["url"].startswith(base) and entry["platform"] is True


@pytest.mark.parametrize("base", ["http://coreman.example.com", "http://8.8.8.8:8080"])
@pytest.mark.parametrize("source", ["work_tools", "mcp_pool"])
async def test_public_http_address_gets_no_token(
    monkeypatch: pytest.MonkeyPatch, source: str, base: str
) -> None:
    # 不挂载，也就不签令牌；任务工具返回 False，提示词里不会写它的用法。
    assert await mount(monkeypatch, source, base) == {}
