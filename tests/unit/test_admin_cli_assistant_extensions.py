"""受管模式和全局发布命令只通过管理 API 操作。"""

import argparse
import hashlib
import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from coreman.admin_cli.client import AdminClient, CliError
from coreman.admin_cli.platform import register_assistants, register_settings, resolve_assistant

BASE = "/api/admin/assistants"
EXT = f"{BASE}/extensions"
ID = "12345678-abcd-4321-abcd-123456789abc"
ARCHIVE = b"private archive bytes"
DIGEST = hashlib.sha256(ARCHIVE).hexdigest()


async def run(*argv: str, response: Any = None) -> list[tuple[str, str, Any]]:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers()
    register_assistants(sub)
    register_settings(sub)
    args = parser.parse_args(list(argv))
    calls = []

    def handle(req: httpx.Request) -> httpx.Response:
        calls.append((req.method, req.url.path, json.loads(req.content) if req.content else None))
        if req.url.path == BASE:
            owner = {"login_name": "alice", "display_name": "Alice"}
            return httpx.Response(200, json={"data": {"items": [{"bot_id": ID, "owner": owner}]}})
        if req.url.path.endswith("/archive"):
            return httpx.Response(200, content=ARCHIVE)
        return httpx.Response(200, json={"data": response})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handle), base_url="https://example.com"
    ) as http:
        assert await args.admin(AdminClient(http, None), args) == 0
    return calls


async def test_ambiguous_owner_and_id_prefix() -> None:
    def handle(_: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "data": {
                    "items": [
                        {"bot_id": ID, "owner": {"login_name": "alice", "display_name": "Alice"}},
                        {"bot_id": "beef", "owner": {"login_name": "1234", "display_name": "Bob"}},
                    ]
                }
            },
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handle), base_url="https://example.com"
    ) as http:
        with pytest.raises(CliError, match="匹配到多个"):
            await resolve_assistant(AdminClient(http, None), "1234")


async def test_opt_in(capsys: pytest.CaptureFixture[str]) -> None:
    path = f"{BASE}/{ID}/managed-extensions"
    calls = await run("assistants", "extensions", "impact", "alice", response={"direct": ["erp"]})
    assert calls == [("GET", BASE, None), ("GET", path, None)]
    assert "erp" in capsys.readouterr().out
    calls = await run("assistants", "extensions", "enable", ID[:8], "--yes")
    assert calls[-1] == ("PUT", path, {"enabled": True})


@pytest.mark.parametrize(
    "command",
    [
        ["enable", "alice"],
        ["prepare", "--skill-id", ID, "--revision", "3"],
        ["publish", ID, "--digest", DIGEST],
        ["revoke", ID],
    ],
)
async def test_writes_require_confirmation(command: list[str]) -> None:
    with pytest.raises(CliError, match="--yes"):
        await run("assistants", "extensions", *command)


async def test_global_releases(capsys: pytest.CaptureFixture[str]) -> None:
    args = ("assistants", "extensions")
    target = {"skill_id": ID, "system_key": None, "revision": 3, "release": None}
    assert await run(*args, "list", response={"targets": [target]}) == [("GET", EXT, None)]
    assert ID in capsys.readouterr().out
    summary = {"id": ID, "digest": DIGEST, "tools": [], "background": False, "files": ["SKILL.md"]}
    calls = await run(
        *args, "prepare", "--skill-id", ID, "--revision", "3", "--yes", response=summary
    )
    assert calls == [
        (
            "POST",
            f"{EXT}/prepare",
            {"skill_id": ID, "revision": 3, "tools": [], "background": False},
        )
    ]
    out = capsys.readouterr().out
    assert ID in out and DIGEST in out and "SKILL.md" in out
    calls = await run(*args, "publish", ID, "--digest", DIGEST, "--yes", response=summary)
    assert calls == [("PUT", f"{EXT}/{ID}", {"digest": DIGEST})]
    assert await run(*args, "revoke", ID, "--yes") == [("DELETE", f"{EXT}/{ID}", None)]


async def test_mcp_policy() -> None:
    calls = await run(
        "assistants",
        "extensions",
        "prepare",
        "--system-key",
        "erp",
        "--revision",
        "7",
        "--tool",
        "get_order:id,region",
        "--tool",
        "list_regions",
        "--background",
        "--yes",
        "--json",
    )
    assert calls == [
        (
            "POST",
            f"{EXT}/prepare",
            {
                "system_key": "erp",
                "revision": 7,
                "background": True,
                "tools": [
                    {"name": "get_order", "fields": ["id", "region"]},
                    {"name": "list_regions", "fields": []},
                ],
            },
        )
    ]


async def test_review_archive(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = tmp_path / "review.tar.gz"
    args = ("assistants", "extensions", "archive", ID, "-o", str(path), "--digest")
    with pytest.raises(CliError, match="摘要不匹配"):
        await run(*args, "0" * 64)
    assert not path.exists()
    assert await run(*args, DIGEST, "--json") == [("GET", f"{EXT}/{ID}/archive", None)]
    assert path.read_bytes() == ARCHIVE
    assert path.stat().st_mode & 0o077 == 0
    out = capsys.readouterr().out
    assert json.loads(out)["digest"] == DIGEST and ARCHIVE.decode() not in out
    path.write_bytes(b"existing")
    with pytest.raises(CliError, match="无法保存"):
        await run(*args, DIGEST)
    assert path.read_bytes() == b"existing"


async def test_web_domains_setting() -> None:
    calls = await run("settings", "set", 'assistant_web_domains=["docs.example.com"]')
    assert calls == [
        ("PUT", "/api/admin/settings", {"assistant_web_domains": ["docs.example.com"]})
    ]
