"""把管理台声明的返回类型（web/src/api/*.ts）当成约定，核对接口真正返回的内容。

前端的返回字段全靠手写类型，页面用例的假数据也照着它造：后端把字段改名，前端用例全绿，页面上那块
却空了。页面只能用类型里声明过的字段（vue-tsc 会查），所以只要「声明的字段，接口真的会返回」成立，
两边就对得上。这里只认这些文件用到的那部分 TypeScript 写法，遇到不认识的会直接报错。
"""

from __future__ import annotations

import functools
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

API = Path(__file__).resolve().parents[1] / "web" / "src" / "api"

_TOKEN = re.compile(
    r"/\*.*?\*/|//[^\n]*|\s+"  # 注释与空白
    r"|(?P<token>'[^']*'|[A-Za-z_$][\w$]*|\d+|=>|[{}()\[\]<>|&;:,?=.])",
    re.S,
)
_SCALARS: dict[str, type | tuple[type, ...]] = {
    "string": str,
    "number": (int, float),
    "boolean": bool,
}


@dataclass
class _Parser:
    """类型表达式 → 元组：("ref", 名字, 参数)、("object", {字段: (可省略, 类型)}) 等。"""

    source: str
    at: int

    def peek(self) -> str:
        while found := _TOKEN.match(self.source, self.at):
            if found["token"]:
                return found["token"]
            self.at = found.end()
        raise ValueError(f"不认识的写法：{self.source[self.at : self.at + 40]!r}")

    def take(self, *expected: str) -> str:
        token = self.peek()
        if expected and token not in expected:
            raise ValueError(f"应为 {expected}：{self.source[self.at : self.at + 40]!r}")
        self.at += len(token)
        return token

    def eat(self, token: str) -> bool:
        if self.peek() != token:
            return False
        self.at += len(token)
        return True

    def type(self) -> tuple[Any, ...]:
        self.eat("|")
        parts = [self.both()]
        while self.eat("|"):
            parts.append(self.both())
        return parts[0] if len(parts) == 1 else ("union", parts)

    def both(self) -> tuple[Any, ...]:
        parts = [self.item()]
        while self.eat("&"):
            parts.append(self.item())
        return parts[0] if len(parts) == 1 else ("both", parts)

    def item(self) -> tuple[Any, ...]:
        self.eat("readonly")
        out = self.primary()
        while self.eat("["):
            if self.eat("]"):
                out = ("array", out)
            else:
                out = ("index", out, self.type())
                self.take("]")
        return out

    def primary(self) -> tuple[Any, ...]:
        token = self.take()
        if token == "(":
            inner = self.type()
            self.take(")")
            return inner
        if token == "{":
            return ("object", self.members())
        if token == "typeof":
            return ("values", self.take())
        if token.startswith("'"):
            return ("literal", token[1:-1])
        if token in ("true", "false"):
            return ("literal", token == "true")
        if token.isdigit():
            return ("literal", int(token))
        args = []
        if self.eat("<"):
            args.append(self.type())
            while self.eat(","):
                args.append(self.type())
            self.take(">")
        return ("ref", token, args)

    def members(self) -> dict[str, tuple[bool, tuple[Any, ...]]]:
        out = {}
        while not self.eat("}"):
            name = self.take().strip("'")
            optional = self.eat("?")
            self.take(":")
            out[name] = (optional, self.type())
            while self.eat(";") or self.eat(","):
                pass
        return out


@dataclass(frozen=True)
class _Module:
    """一个接口文件：里面声明的类型、常量列表，以及从别的文件引入的名字。"""

    path: Path
    source: str
    imports: dict[str, Path]

    def parse(self, start: int) -> _Parser:
        return _Parser(self.source, start)

    @functools.cached_property
    def names(self) -> dict[str, re.Match[str]]:
        found = re.finditer(r"^(?:export )?(interface|type) (\w+)", self.source, re.M)
        return {match[2]: match for match in found}

    def declaration(self, name: str) -> tuple[list[str], tuple[Any, ...]]:
        """（类型参数，类型）；`extends` 当成合在一起。"""
        parser, params, bases = self.parse(self.names[name].end()), [], []
        if parser.eat("<"):
            params.append(parser.take())
            while parser.eat(","):
                params.append(parser.take())
            parser.take(">")
        if self.names[name][1] == "type":
            parser.take("=")
            return params, parser.type()
        if parser.eat("extends"):
            bases.append(parser.item())
            while parser.eat(","):
                bases.append(parser.item())
        parser.take("{")
        return params, ("both", [*bases, ("object", parser.members())])

    def values(self, name: str) -> list[str]:
        pattern = rf"^export const {name}\b[^=]*= \[(.*?)\] as const"
        found = re.search(pattern, self.source, re.M | re.S)
        assert found, f"{self.path.name} 里没有常量列表 {name}"
        return re.findall(r"'([^']*)'", found[1])


@functools.cache
def _module(path: Path) -> _Module:
    source, imports = path.read_text(encoding="utf-8"), {}
    for names, target in re.findall(r"import type \{([^}]*)\} from '([^']+)'", source):
        file = API / (target.rsplit("/", 1)[-1] + ".ts")
        imports |= {name.strip(): file for name in names.split(",") if name.strip()}
    return _Module(path, source, imports)


def response_of(function: str) -> tuple[_Module, tuple[Any, ...]]:
    """`文件.对象.函数`（或 `文件.函数`）声明的返回类型，即它 `call<…>` 里写的那个。"""
    file, *names = function.split(".")
    module, at = _module(API / f"{file}.ts"), 0
    for name in names:
        pattern = re.compile(rf"^(?:export const {name}\b|  {name}: )", re.M)
        found = pattern.search(module.source, at)
        assert found, f"{file}.ts 里没有 {'.'.join(names)}"
        at = found.end()
    start = module.source.index("call<", at) + len("call<")
    return module, module.parse(start).type()


@dataclass
class FieldContract:
    """一组接口返回和它们声明的类型逐项比对，边比边记下哪些字段出现过。"""

    problems: list[str] = field(default_factory=list)
    declared: dict[str, set[str]] = field(default_factory=dict)
    seen: dict[str, set[str]] = field(default_factory=dict)

    def check(self, function: str, data: Any) -> None:
        module, kind = response_of(function)
        self._check(module, kind, data, function, {}, self.problems)

    def never_returned(self) -> dict[str, set[str]]:
        """类型 → 声明了、但给过的返回里一次都没出现的可省略字段（必有的缺了直接算 problem）。"""
        missing = {owner: names - self.seen[owner] for owner, names in self.declared.items()}
        return {owner: names for owner, names in missing.items() if names}

    def _check(
        self,
        module: _Module,
        kind: tuple[Any, ...],
        value: Any,
        where: str,
        bound: dict[str, Any],
        problems: list[str],
    ) -> None:
        tag = kind[0]
        if tag == "ref":
            name, args = kind[1], kind[2]
            if name in bound:
                return self._check(*bound[name][:2], value, where, bound[name][2], problems)
            if name in ("unknown", "any"):
                return None
            if name in ("null", "undefined", "void"):
                if value is not None:
                    problems.append(f"{where}：声明是空的，实际是 {value!r}")
                return None
            if name in _SCALARS:
                fits = isinstance(value, _SCALARS[name])
                if not fits or (name == "number" and isinstance(value, bool)):
                    problems.append(f"{where}：声明是 {name}，实际是 {value!r}")
                return None
            if name == "Record" and self._keys(module, args[0]) is None:
                if not isinstance(value, dict):
                    problems.append(f"{where}：声明是对象，实际是 {value!r}")
                    return None
                for key, item in value.items():
                    self._check(module, args[0], key, f"{where} 的键", bound, problems)
                    self._check(module, args[1], item, f"{where}[*]", bound, problems)
                return None
        if tag in ("array",):
            if not isinstance(value, list):
                problems.append(f"{where}：声明是列表，实际是 {value!r}")
                return None
            for item in value:
                self._check(module, kind[1], item, f"{where}[]", bound, problems)
            return None
        if tag == "literal":
            if value != kind[1] or isinstance(value, bool) != isinstance(kind[1], bool):
                problems.append(f"{where}：声明是 {kind[1]!r}，实际是 {value!r}")
            return None
        if tag == "index":
            allowed = self._keys(module, kind) or []
            if value not in allowed:
                problems.append(f"{where}：{value!r} 不在 {allowed} 里")
            return None
        if tag == "union":
            return self._union(module, kind[1], value, where, bound, problems)
        owner, fields = self._fields(module, kind, bound, where)
        if owner is None:
            return self._check(*fields, value, where, {}, problems)
        if not isinstance(value, dict):
            problems.append(f"{where}：声明是对象，实际是 {value!r}")
            return None
        self.declared.setdefault(owner, set()).update(fields)
        self.seen.setdefault(owner, set()).update(name for name in fields if name in value)
        for name, (optional, home, inner, scope) in fields.items():
            if name in value:
                self._check(home, inner, value[name], f"{owner}.{name}", scope, problems)
            elif not optional:
                problems.append(f"{owner}.{name}：页面当它一定有，接口没有返回")
        return None

    def _union(
        self,
        module: _Module,
        options: list[tuple[Any, ...]],
        value: Any,
        where: str,
        bound: dict[str, Any],
        problems: list[str],
    ) -> None:
        empty = ("ref", "null", [])
        if value is None and empty in options:
            return
        rest = [option for option in options if option != empty]
        attempts = []
        for option in rest:
            found: list[str] = []
            self._check(module, option, value, where, bound, found)
            if not found:
                return
            attempts.append(found)
        # 只剩一种可能时说清楚差在哪；字面量的几选一只报一句。
        problems.extend(
            attempts[0] if len(attempts) == 1 else [f"{where}：{value!r} 不是声明的任何一种"]
        )

    def _keys(self, module: _Module, kind: tuple[Any, ...]) -> list[Any] | None:
        """只能取几个字面量的类型有哪几个；不是这种类型时为 None。"""
        tag = kind[0]
        if tag == "literal":
            return [kind[1]]
        if tag == "union":
            parts = [self._keys(module, part) for part in kind[1]]
            return None if None in parts else [key for part in parts for key in part or []]
        if tag == "index" and kind[1][0] == "values":
            return module.values(kind[1][1])
        if tag == "index":
            _, home, inner, _ = self._fields(module, kind[1], {}, "")[1][kind[2][1]]
            return self._keys(home, inner)
        if tag == "ref" and kind[1] in module.names:
            return self._keys(module, module.declaration(kind[1])[1])
        return None

    def _fields(
        self, module: _Module, kind: tuple[Any, ...], bound: dict[str, Any], where: str
    ) -> tuple[Any, Any]:
        """展开成（所属类型名，字段）；是别的类型的别名时名字为 None，字段位置放那个类型。"""
        tag = kind[0]
        if tag == "object":
            return where, {n: (opt, module, inner, bound) for n, (opt, inner) in kind[1].items()}
        if tag == "both":
            merged: dict[str, Any] = {}
            for part in kind[1]:
                merged |= self._fields(module, part, bound, where)[1]
            return where, merged
        assert tag == "ref", f"{where}：还不认识这种写法 {kind}"
        name, args = kind[1], kind[2]
        if name in ("Partial", "Omit", "Pick"):
            fields = self._fields(module, args[0], bound, where)[1]
            if name == "Partial":
                return where, {n: (True, *rest) for n, (_, *rest) in fields.items()}
            keys = {k[1] for k in (args[1][1] if args[1][0] == "union" else [args[1]])}
            return where, {n: f for n, f in fields.items() if (n in keys) == (name == "Pick")}
        if name == "Record":
            keys = self._keys(module, args[0])
            assert keys is not None, f"{where}：还不认识这种写法 {kind}"
            return where, {key: (False, module, args[1], bound) for key in keys}
        if name not in module.names:
            assert name in module.imports, f"{module.path.name} 里没有类型 {name}"
            return self._fields(_module(module.imports[name]), kind, bound, where)
        params, body = module.declaration(name)
        scope = {p: (module, a, bound) for p, a in zip(params, args, strict=True)}
        if body[0] not in ("object", "both") and not (
            body[0] == "ref" and body[1] in ("Partial", "Omit", "Pick")
        ):
            return None, (module, body)
        return name, self._fields(module, body, scope, name)[1]
