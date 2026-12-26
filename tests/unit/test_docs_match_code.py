"""文档里写的命令、日志事件、环境变量和数值要和代码一致：改了名字或数值，这里会指出要改哪份文档。"""

from __future__ import annotations

import argparse
import re
import shlex
from pathlib import Path

import pytest

from coreman import cli
from coreman.core.chat import tool_trace
from coreman.core.work_tasks import agent_tools
from coreman.runtime.gateway_feishu import cards, feed, transport

ROOT = Path(__file__).resolve().parents[2]
# 源码里按前缀拼出来、搜不到整名的环境变量。
BUILT_NAMES = {"COREMAN_CLOUD_PROXY_TOKEN"}
COMMAND_DOCS = ("docs/admin-cli.md", "coreman/docs_site/pages/coreman-cli.md")


def read(path: str) -> str:
    return (ROOT / path).read_text(encoding="utf-8")


def documented_commands(text: str) -> list[list[str]]:
    """代码块里 `coreman …` 开头的命令，拆成词；注释去掉，续行接起来。"""
    found = []
    for block in re.findall(r"^```(?:bash|sh)?\n(.*?)^```", text, re.S | re.M):
        for line in block.replace("\\\n", " ").splitlines():
            if not line.startswith("coreman "):
                continue
            line = re.sub(r"\s#\s.*$", "", line)
            # 方括号只表示可以不写；管道后面是别的命令。
            line = re.split(r"\s(?:[|<>]|&&)\s", re.sub(r"[\[\]]", " ", line))[0]
            lexer = shlex.shlex(line, posix=True, punctuation_chars=False)
            lexer.whitespace_split, lexer.commenters = True, ""
            found.append(list(lexer)[1:])
    return found


def problem(words: list[str]) -> str | None:
    """这条命令解析器认不认得：子命令（含 a|b 的写法）和各个选项都要存在。"""
    parsers = [cli.build_parser()]
    rest = list(words)
    while rest:
        subs = [
            action
            for parser in parsers
            for action in parser._actions
            if isinstance(action, argparse._SubParsersAction)
        ]
        if not subs:
            break
        names = rest.pop(0).split("|")
        unknown = [n for n in names if not all(n in sub.choices for sub in subs)]
        if unknown:
            return f"没有这个命令：{unknown[0]}"
        parsers = [sub.choices[n] for sub in subs for n in names]
    for option in re.findall(r"(?<!\S)(--?[a-z][a-z0-9-]*)", " ".join(rest).replace("|", " ")):
        if not any(option in parser._option_string_actions for parser in parsers):
            return f"没有这个选项：{option}"
    return None


@pytest.mark.parametrize("path", COMMAND_DOCS)
def test_documented_commands_exist(path: str) -> None:
    commands = documented_commands(read(path))
    assert len(commands) > 5
    wrong = [f"coreman {' '.join(c)}：{p}" for c in commands if (p := problem(c))]
    assert wrong == []


def source_text() -> str:
    parts = [
        p.read_text(encoding="utf-8", errors="ignore")
        for top in ("coreman", "runtime_daemon", "deploy", "relay", "scripts", ".github")
        for p in (ROOT / top).rglob("*")
        if p.is_file()
        and "node_modules" not in p.parts
        and (
            p.suffix in {".py", ".go", ".sh", ".yml", ".yaml", ".toml", ".example"} or not p.suffix
        )
    ]
    return "\n".join(parts)


def test_documented_environment_variables_and_log_events_exist() -> None:
    source = source_text()
    names = {
        name
        for path in (ROOT / "docs").glob("*.md")
        for name in re.findall(r"\bCOREMAN_[A-Z0-9_]*[A-Z0-9]\b", path.read_text(encoding="utf-8"))
    }
    # 排障表的第二列：反引号里只有小写字母和下划线的是日志事件名。
    for row in re.findall(r"^\|[^|\n]*\|([^|\n]*)\|[^\n]*\|$", read("docs/wecom.md"), re.M):
        names |= set(re.findall(r"`([a-z]+(?:_[a-z]+)+)`", row))
    assert sorted(n for n in names - BUILT_NAMES if n not in source) == []


def test_documented_numbers_match_the_constants() -> None:
    chat = read("docs/feishu.md")
    rich = read("docs/features/feishu-rich-cards.md")
    typing = cards.STREAMING_CONFIG
    every, step = typing["print_frequency_ms"]["default"], typing["print_step"]["default"]
    spacing = transport.CALL_SPACING_SECONDS
    assert f"一轮最多 {tool_trace.MAX_ENTRIES} 条" in read("docs/features/runtime-auto-switch.md")
    assert f"一条链最多问人 {agent_tools.MAX_ASKS_PER_LEAD_CHAIN} 次" in chat
    assert f"流式 {every}ms/{step} 字符/fast，{spacing * 1000:.0f}ms 最小 API 调用间隔" in chat
    assert f"每 {every} 毫秒 {step} 个字" in rich and f"平台调用间隔 {spacing} 秒" in rich
    assert rich.count(f"跑满 {feed.LONG_TASK_SECONDS} 秒") == 2
