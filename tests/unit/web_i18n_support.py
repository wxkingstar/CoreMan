"""读管理台的语言文件（测试辅助）：把 web/src/i18n 里的 TypeScript 对象字面量解析成字典。

后端测试环境没有 Node，这里只认语言文件实际用到的写法（对象、字符串、注释）；写法超出范围
就报错，不会悄悄漏读。
"""

from __future__ import annotations

import re
from functools import cache
from pathlib import Path
from typing import Any

I18N_DIR = Path(__file__).resolve().parents[2] / "web" / "src" / "i18n"
LOCALES = ("zh", "en", "ja")

_TOKEN = re.compile(
    r"""(?P<skip>\s+|//[^\n]*|/\*.*?\*/)
    |(?P<string>'(?:\\.|[^'\\])*'|"(?:\\.|[^"\\])*"|`(?:\\.|[^`\\])*`)
    |(?P<word>[A-Za-z_$][\w$]*|\d+)
    |(?P<mark>[{}:,+])""",
    re.X | re.S,
)
_OBJECT = re.compile(
    r"^(?:export )?(?:default (?=\{)|const (?P<name>\w+)(?:: [^=\n]+)? = (?=\{))", re.M
)
_IMPORT = re.compile(
    r"^import (?:\{ (?P<names>[^}]+) \}|(?P<default>\w+)) from '\./(?P<file>\w+)'", re.M
)


def _object(text: str, pos: int) -> dict[str, Any]:
    def token() -> tuple[str, str]:
        nonlocal pos
        while True:
            found = _TOKEN.match(text, pos)
            assert found, f"语言文件里有不认识的写法：{text[pos : pos + 60]!r}"
            pos = found.end()
            if found.lastgroup != "skip":
                return str(found.lastgroup), found.group()

    def body() -> dict[str, Any]:
        out: dict[str, Any] = {}
        while True:
            kind, key = token()
            if key == "}":
                return out
            if key == ",":
                continue
            assert kind in ("string", "word"), f"应为条目名：{key!r}"
            assert token()[1] == ":", f"{key} 后面应为冒号"
            kind, value = token()
            assert kind == "string" or value == "{", f"{key} 的值应为文字或对象：{value!r}"
            out[key.strip("'\"")] = body() if value == "{" else value[1:-1]

    assert token()[1] == "{"
    return body()


@cache
def _file(name: str) -> dict[str, dict[str, Any]]:
    text = (I18N_DIR / f"{name}.ts").read_text(encoding="utf-8")
    return {m["name"] or "default": _object(text, m.end()) for m in _OBJECT.finditer(text)}


@cache
def messages(locale: str) -> dict[str, Any]:
    """某种语言的全部文案，按 index.ts 的拼法合并各命名空间。"""
    index = (I18N_DIR / "index.ts").read_text(encoding="utf-8")
    sources: dict[str, dict[str, Any]] = {}
    for m in _IMPORT.finditer(index):
        objects = _file(m["file"])
        if m["default"]:
            sources[m["default"]] = objects.get("default") or objects[m["default"]]
        else:
            sources |= {name: objects[name] for name in m["names"].split(", ")}
    merged = re.search(rf"\b{locale}: \{{ \.\.\.{locale}, ([^}}]*)\}}", index)
    assert merged, f"index.ts 里找不到 {locale} 的合并写法"
    pairs = re.findall(r"(\w+): (\w+)", merged[1])
    return {**sources[locale], **{space: sources[name] for space, name in pairs}}


def text_at(locale: str, key: str) -> str | None:
    """点号路径对应的文案；没有这一条或它是一组时返回 None。"""
    node: Any = messages(locale)
    for part in key.split("."):
        node = node.get(part) if isinstance(node, dict) else None
    return node if isinstance(node, str) else None
