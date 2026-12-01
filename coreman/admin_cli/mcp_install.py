"""`coreman mcp install`：一条命令把业务系统目录 MCP 装进本机的 Claude Code、Codex、OpenCode、
Antigravity。

调各工具自己的 `mcp add`（全局作用域），不直接改它们的配置文件；已有同名配置时换成新地址。
登录仍由每个工具按 MCP 授权规范自己完成，这里只在最后列出各自的登录步骤。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from coreman.admin_cli import remote

NAME = "coreman-systems"
# Codex 的服务名沿用文档里的写法（config.toml 的表名）。
CODEX_NAME = "coreman_systems"
DEFAULT_TOKEN_ENV = "SSO_TOKEN"
TOKEN_ENV = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}")
TIMEOUT = 60
# agy 与新版 Antigravity 桌面版共用的配置（agy mcp add 写这里）。
AGY_CONFIG = (".gemini", "config", "mcp_config.json")
# 桌面版各自的配置：旧版 Antigravity 与 Antigravity IDE。新版安装时会把前者换成指向
# AGY_CONFIG 的软链接，这种情况由 agy 负责，不重复写。
DESKTOP_CONFIGS = (
    (".gemini", "antigravity", "mcp_config.json"),
    (".gemini", "antigravity-ide", "mcp_config.json"),
)


@dataclass(frozen=True)
class Client:
    key: str
    label: str
    # 用来判断装没装的命令；直接写配置文件的工具为空，看 files。
    executable: str | None
    server_name: str
    # 返回要依次执行的命令；第二项为 True 表示这条失败也继续（如先删掉可能不存在的旧配置）。
    commands: Callable[[str], list[tuple[list[str], bool]]]
    login: str
    # 已经装的是这个地址时返回 True，跳过重装（重装会丢掉工具里保存的登录）。
    unchanged: Callable[[str], bool] | None = None
    # 没有命令行的工具：返回本机存在的配置文件，直接写进去。
    files: Callable[[], list[Path]] | None = None


def _desktop_configs() -> list[Path]:
    """本机 Antigravity 桌面版的 MCP 配置文件：所在目录存在、且不是 agy 那份。"""
    home = Path.home()
    shared = (home.joinpath(*AGY_CONFIG)).resolve()
    out: list[Path] = []
    for parts in DESKTOP_CONFIGS:
        path = home.joinpath(*parts)
        target = path.resolve()
        if path.parent.is_dir() and target != shared and target not in out:
            out.append(target)
    return out


def _write_desktop_config(path: Path, url: str) -> bool:
    """把服务写进桌面版的 mcp_config.json；已经是这个地址时不动并返回 False。"""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        text = ""
    data = json.loads(text) if text.strip() else {}
    servers = data.setdefault("mcpServers", {}) if isinstance(data, dict) else None
    if not isinstance(servers, dict):
        raise ValueError('文件内容不是 {"mcpServers": {...}}')
    if isinstance(servers.get(NAME), dict) and servers[NAME].get("serverUrl") == url:
        return False
    servers[NAME] = {"serverUrl": url}
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if path.exists():
        os.chmod(tmp, path.stat().st_mode & 0o777)
    os.replace(tmp, path)
    return True


def _claude_unchanged(url: str) -> bool:
    """用户作用域里已有同名、同地址的配置。claude mcp remove 会连同保存的登录一起删掉。"""
    try:
        result = _run(["claude", "mcp", "get", NAME])
    except (OSError, subprocess.SubprocessError):
        return False
    if result.returncode != 0:
        return False
    fields = {}
    for line in result.stdout.splitlines():
        key, sep, value = line.partition(":")
        if sep:
            fields[key.strip()] = value.strip()
    return fields.get("Scope", "").startswith("User") and fields.get("URL") == url


CLIENTS = (
    Client(
        "claude",
        "Claude Code",
        "claude",
        NAME,
        # claude mcp add 遇到同名会报错，先删掉用户作用域里的旧配置。
        lambda url: [
            (["claude", "mcp", "remove", "-s", "user", NAME], True),
            (["claude", "mcp", "add", "--transport", "http", "-s", "user", NAME, url], False),
        ],
        f"在 Claude Code 里执行 /mcp，选 {NAME}，在浏览器里登录 CoreMan 并点「允许」",
        _claude_unchanged,
    ),
    Client(
        "codex",
        "Codex",
        "codex",
        CODEX_NAME,
        lambda url: [(["codex", "mcp", "add", CODEX_NAME, "--url", url], False)],
        f"执行 codex mcp login {CODEX_NAME}",
    ),
    Client(
        "opencode",
        "OpenCode",
        "opencode",
        NAME,
        lambda url: [(["opencode", "mcp", "add", "--global", "--url", url, NAME], False)],
        f"执行 opencode mcp auth {NAME}",
    ),
    Client(
        "antigravity",
        "Antigravity",
        "agy",
        NAME,
        lambda url: [(["agy", "mcp", "add", "--type", "http", NAME, url], False)],
        f"在 agy 里执行 /mcp，选 {NAME} 登录",
    ),
    Client(
        "antigravity-desktop",
        "Antigravity 桌面版",
        None,
        NAME,
        lambda url: [],
        f"重启桌面版，在 MCP 服务器列表里点 {NAME} 的登录",
        files=_desktop_configs,
    ),
)
BY_KEY = {c.key: c for c in CLIENTS}


def register(sub: Any) -> None:
    parser = sub.add_parser("mcp", help="本机 Agent 接入业务系统目录 MCP")
    ops = parser.add_subparsers(dest="operation", required=True, metavar="操作")
    names = "、".join(c.label for c in CLIENTS)
    p = ops.add_parser(
        "install",
        help=f"把业务系统目录 MCP 一次装进本机的 {names}",
        description=(
            f"找出本机装了的 {names}，用各自的 mcp add 加上业务系统目录（全局配置，"
            "桌面版直接写它的配置文件；已有同名配置时换成新地址），最后列出每个工具还要做的登录步骤。"
        ),
    )
    p.add_argument(
        "--server",
        default=os.environ.get(remote.SERVER_ENV),
        help=f"CoreMan 地址；不给时取环境变量 {remote.SERVER_ENV}，再取 coreman login 登录的地址",
    )
    p.add_argument(
        "--token-env",
        default=DEFAULT_TOKEN_ENV,
        metavar="变量名",
        help=f"直连系统的令牌放在哪个环境变量里（只传变量名，默认 {DEFAULT_TOKEN_ENV}）",
    )
    p.add_argument(
        "--client",
        action="append",
        choices=list(BY_KEY),
        help="只装这个工具，可重复；不给时装本机找得到的全部",
    )
    p.add_argument("--dry-run", action="store_true", help="只打印要执行的命令，不执行")
    p.set_defaults(local=install)


def _server(args: argparse.Namespace) -> str:
    if args.server:
        return remote.normalize_server(args.server)
    creds = remote.load()
    if creds is None:
        raise remote.RemoteError(
            f"不知道 CoreMan 地址：请用 --server 指定、设置环境变量 {remote.SERVER_ENV}，"
            "或先 coreman login"
        )
    return creds.server


def _run(command: list[str]) -> subprocess.CompletedProcess[str]:
    exe = shutil.which(command[0])
    if exe is None:
        raise FileNotFoundError(command[0])
    return subprocess.run(
        [exe, *command[1:]],
        cwd=Path.home(),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=TIMEOUT,
    )


def _install_files(client: Client, url: str, args: argparse.Namespace) -> bool | None:
    """写配置文件的工具：装上返回 True，失败返回 False，本机没有返回 None。"""
    assert client.files is not None
    paths = client.files()
    if not paths:
        if args.client:
            print(f"✗ {client.label}：没找到它的配置目录", file=sys.stderr)
            return False
        print(f"- {client.label}：没装（没找到单独的配置目录），跳过")
        return None
    ok = True
    for path in paths:
        if args.dry_run:
            print(f"  写入 {path}")
            continue
        try:
            changed = _write_desktop_config(path, url)
        except (OSError, ValueError) as exc:
            print(f"✗ {client.label}：写不了 {path}：{exc}", file=sys.stderr)
            ok = False
            continue
        if changed:
            print(f"✓ {client.label}：已加上 {client.server_name}（{path}）")
        else:
            print(f"✓ {client.label}：已经是这个地址，保留原来的配置和登录（{path}）")
    return ok


def install(args: argparse.Namespace) -> int:
    if not TOKEN_ENV.fullmatch(args.token_env):
        print("--token-env 只能用字母、数字、下划线，不以数字开头，最长 64 个字符", file=sys.stderr)
        return 2
    try:
        server = _server(args)
    except remote.RemoteError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    url = f"{server}/api/systems/mcp?token_env={args.token_env}"
    chosen = [BY_KEY[k] for k in dict.fromkeys(args.client)] if args.client else list(CLIENTS)
    print(f"接入地址：{url}")

    done: list[Client] = []
    failed = False
    for client in chosen:
        if client.files is not None:
            outcome = _install_files(client, url, args)
            if outcome is True:
                done.append(client)
            elif outcome is False:
                failed = True
            continue
        assert client.executable is not None
        if shutil.which(client.executable) is None:
            if args.client:
                print(f"✗ {client.label}：没找到命令 {client.executable}", file=sys.stderr)
                failed = True
            else:
                print(f"- {client.label}：没装（没找到 {client.executable}），跳过")
            continue
        if args.dry_run:
            for command, _ in client.commands(url):
                print(f"  {shlex.join(command)}")
            done.append(client)
            continue
        if client.unchanged is not None and client.unchanged(url):
            print(f"✓ {client.label}：已经是这个地址，保留原来的配置和登录")
            done.append(client)
            continue
        error = None
        for command, optional in client.commands(url):
            try:
                result = _run(command)
            except (OSError, subprocess.SubprocessError) as exc:
                error = str(exc)
                break
            if result.returncode != 0 and not optional:
                error = (result.stderr or result.stdout).strip() or f"退出码 {result.returncode}"
                break
        if error is None:
            print(f"✓ {client.label}：已加上 {client.server_name}")
            done.append(client)
        else:
            print(f"✗ {client.label}：安装失败：{error}", file=sys.stderr)
            failed = True

    if not done and not failed:
        names = "、".join(c.label for c in CLIENTS)
        print(f"本机没找到可安装的工具（{names}）", file=sys.stderr)
        return 1
    if done and not args.dry_run:
        print("\n还没登录过的，在工具里登录一次 CoreMan：")
        for client in done:
            print(f"- {client.label}：{client.login}")
        print(
            f"\n直连系统的令牌放进环境变量 {args.token_env}，不要写进 MCP 配置、提示词或代码仓库。"
        )
    return 1 if failed else 0
