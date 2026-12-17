"""个人助理全局发布命令只通过管理 API 操作。"""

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


@pytest.mark.parametrize(
    "command",
    [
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


async def test_configured_git_release(capsys: pytest.CaptureFixture[str]) -> None:
    args = ("assistants", "extensions")
    entries = ["tools/report.py", "tools/query.py"]
    config = {
        "env_groups": ["shared", "sales_doris", "ops"],
        "selected_env_groups": ["sales", "ops"],
        "data_source": "doris",
        "user_env_vars": ["PERSONAL_KEY"],
        "bindings": {"PERSONAL_KEY": "ASSISTANT_REPORT_KEY"},
        "entrypoints": [*entries, "tools/unreviewed.py"],
    }
    preview = {
        "id": ID,
        "digest": DIGEST,
        "background": False,
        "files": [*entries, "tools/unreviewed.py", "SKILL.md"],
        "tools": [],
        "config": config,
    }
    calls = await run(
        *args,
        "prepare",
        "--skill-id",
        ID,
        "--revision",
        "3",
        "--env-group",
        "sales",
        "--env-group",
        "ops",
        "--data-source",
        "doris",
        "--yes",
        response=preview,
    )
    assert calls == [
        (
            "POST",
            f"{EXT}/prepare",
            {
                "skill_id": ID,
                "revision": 3,
                "background": False,
                "tools": [],
                "selected_env_groups": ["sales", "ops"],
                "data_source": "doris",
            },
        )
    ]
    out = capsys.readouterr().out
    for key in [
        "PERSONAL_KEY → ASSISTANT_REPORT_KEY",
        "候选入口",
        "sales_doris",
        "Tower",
        "--allow-shared",
        "--entrypoint",
    ]:
        assert key in out
    published = {**preview, "valid": True, "config": {**config, "entrypoints": entries}}
    calls = await run(
        *args,
        "publish",
        ID,
        "--digest",
        DIGEST,
        "--entrypoint",
        entries[0],
        "--entrypoint",
        entries[1],
        "--allow-shared",
        "--yes",
        response=published,
    )
    assert calls == [
        (
            "PUT",
            f"{EXT}/{ID}",
            {
                "digest": DIGEST,
                "entrypoints": entries,
                "allow_shared": True,
            },
        )
    ]
    out = capsys.readouterr().out
    assert "tools/report.py" in out and "已批准的入口" in out and "tools/unreviewed.py" not in out
    target = {
        "skill_id": ID,
        "revision": 3,
        "release": published,
        "config": {
            "env_groups": ["shared"],
            "selectable_env_groups": ["sales", "ops", "inventory"],
            "data_sources": ["mysql", "doris"],
            "default_data_source": "mysql",
            "user_env_vars": ["PERSONAL_KEY"],
            "required_vars": ["PERSONAL_KEY"],
            "bindings": config["bindings"],
        },
    }
    await run(*args, "list", response={"targets": [target]})
    out = capsys.readouterr().out
    for key in [
        "inventory",
        "mysql",
        "PERSONAL_KEY → ASSISTANT_REPORT_KEY",
        "tools/query.py",
        "sales_doris",
    ]:
        assert key in out


async def test_shared_approval_requires_an_entrypoint() -> None:
    with pytest.raises(CliError, match="--entrypoint"):
        await run(
            "assistants", "extensions", "publish", ID, "--digest", DIGEST, "--allow-shared", "--yes"
        )


async def test_configured_git_options_are_foreground_only() -> None:
    with pytest.raises(CliError, match="--background"):
        await run(
            "assistants",
            "extensions",
            "prepare",
            "--skill-id",
            ID,
            "--revision",
            "3",
            "--env-group",
            "sales",
            "--background",
            "--yes",
        )


async def test_system_mcp_is_automatic(capsys: pytest.CaptureFixture[str]) -> None:
    args = ("assistants", "extensions")
    target = {
        "kind": "system",
        "name": "ERP",
        "skill_id": None,
        "system_key": "erp",
        "revision": 7,
        "release": None,
        "problem": None,
    }
    disabled = {**target, "name": "库存", "system_key": "stock", "problem": "业务系统已停用"}
    response = {"targets": [target, disabled]}
    assert await run(*args, "list", response=response) == [("GET", EXT, None)]
    out = capsys.readouterr().out
    assert any("erp" in line and "自动开放" in line for line in out.splitlines())
    assert any(
        "stock" in line and "不可用" in line and "业务系统已停用" in line
        for line in out.splitlines()
    )
    await run(*args, "list", "--json", response=response)
    assert json.loads(capsys.readouterr().out) == response["targets"]
    with pytest.raises(SystemExit) as exc:
        await run(*args, "prepare", "--system-key", "erp", "--revision", "7", "--yes")
    assert exc.value.code == 2


async def test_pool_mcp_policy(capsys: pytest.CaptureFixture[str]) -> None:
    tools = [{"name": "区域:查询", "access": "read"}, {"name": "update_order", "access": "write"}]
    calls = await run(
        "assistants",
        "extensions",
        "prepare",
        "--skill-id",
        ID,
        "--revision",
        "7",
        "--tool",
        "区域:查询:read",
        "--tool",
        "update_order:write",
        "--background",
        "--yes",
        response={
            "files": [],
            "tools": [tools[0], {**tools[1], "readOnlyHint": False, "destructiveHint": True}],
        },
    )
    assert calls == [
        (
            "POST",
            f"{EXT}/prepare",
            {
                "skill_id": ID,
                "revision": 7,
                "background": True,
                "tools": tools,
            },
        )
    ]
    out = capsys.readouterr().out
    assert "区域:查询" in out and "update_order" in out and "Tower" in out
    assert "上游声明会修改数据的工具只能发布为写" in out
    assert "readOnlyHint" in out and "destructiveHint" in out and "否" in out and "是" in out


@pytest.mark.parametrize(
    "tool", ["get_item", "get_item:id", ":read", "a b:read", "a\x7fb:write", "a" * 129 + ":read"]
)
async def test_invalid_mcp_policy(tool: str) -> None:
    with pytest.raises(CliError, match="工具名"):
        await run(
            "assistants",
            "extensions",
            "prepare",
            "--skill-id",
            ID,
            "--revision",
            "7",
            "--tool",
            tool,
            "--yes",
        )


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
