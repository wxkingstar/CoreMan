"""公开仓库门禁：受 Git 管理的文件名和文本里不得出现公司名（公司邮箱、办公机用户名也都带着它）。

测试数据用 `example.com`、`/Users/alice` 这类占位值。和下游 MCP 服务约定的协议标识是例外，
改名要两边一起升级。失败信息只给位置，不重复命中的内容。
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
# 拆开写，免得这个文件自己命中。
COMPANY = "loop" + "ly"
PROTOCOL_NAMES = (f"{COMPANY}_files", f"{COMPANY}_file_result")
# 协议标识只在完整出现时放行，`<标识>_x`、`x_<标识>` 照样拦。
FORBIDDEN = re.compile(
    rf"(?!(?<![A-Za-z0-9_])(?-i:{'|'.join(PROTOCOL_NAMES)})(?![A-Za-z0-9_])){COMPANY}",
    re.IGNORECASE,
)


def _tracked_files() -> list[str]:
    out = subprocess.run(["git", "ls-files", "-z"], cwd=ROOT, check=True, capture_output=True)
    return [name for name in out.stdout.decode().split("\0") if name]


def _hits(name: str, text: str) -> list[str]:
    found = [f"{name}（文件名）"] if FORBIDDEN.search(name) else []
    lines = enumerate(text.splitlines(), start=1)
    return found + [f"{name}:{number}" for number, line in lines if FORBIDDEN.search(line)]


def test_tracked_files_do_not_mention_the_company() -> None:
    names = _tracked_files()
    assert names
    found = []
    for name in names:
        path = ROOT / name
        # 本地删了还没提交的文件、链接都跳过；图片等二进制只查文件名。
        raw = path.read_bytes() if path.is_file() and not path.is_symlink() else b""
        text = "" if b"\0" in raw[:8000] else raw.decode("utf-8", errors="replace")
        found += _hits(name, text)
    assert not found, "公开仓库里不能写公司名或公司邮箱，请换成占位值：\n" + "\n".join(found)


@pytest.mark.parametrize(
    "text",
    [
        COMPANY,
        f"{COMPANY.title()} Browser",
        f"ops@{COMPANY}.com",
        f"Ops@{COMPANY.title()}.com",
        f"/Users/{COMPANY}2/workspace",
        f"{COMPANY}-mcp",
        f"{COMPANY}_files_v2",
        f"my_{COMPANY}_files",
        f"{COMPANY}_files 和 dev@{COMPANY}.com",
    ],
)
def test_company_name_and_mail_are_caught(text: str) -> None:
    assert _hits("a.md", f"第一行\n{text}") == ["a.md:2"]


@pytest.mark.parametrize("text", [f'"{name}"' for name in PROTOCOL_NAMES] + ["ops@example.com"])
def test_protocol_names_and_placeholders_pass(text: str) -> None:
    assert _hits("a.md", text) == []


def test_file_names_are_checked() -> None:
    assert _hits(f"docs/{COMPANY}-files.md", "") == [f"docs/{COMPANY}-files.md（文件名）"]
