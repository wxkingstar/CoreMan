"""管理接口按「方法 + 路径」逐个都要有命令：`test_cli_coverage.py` 只看路径里的词有没有出现，
同一路径上再加一个删除、修改接口时它发现不了，这里补上。

从解析器里登记的命令出发，读命令行源码里每一处请求的方法与路径（常量、f-string、局部变量、
辅助函数的参数与返回值都展开，展不开的部分当作「任意一段」），再和接口清单逐条比对。没登记成
命令的函数里写了请求也不算数。
"""

from __future__ import annotations

import argparse
import ast
import inspect
import textwrap
from collections.abc import Iterable, Iterator
from functools import cache
from importlib import import_module
from types import FunctionType

from coreman import admin_cli
from coreman.admin_cli.client import AdminClient
from coreman.cli import build_parser
from tests.unit.test_cli_coverage import managed_paths, route_exempt

METHODS = {"GET", "POST", "PUT", "PATCH", "DELETE"}
# 运行时才知道的部分：id、标识、命令行参数的取值。
ANY = "{}"

TODO = "管理台能做、命令行还不能：补上命令后把这一条删掉"
# 「方法 路径」→ 没有专用命令的原因。整条路径都不做命令的写在 test_cli_coverage 的 ROUTE_EXEMPT。
OPERATION_EXEMPT = {
    "GET /api/admin/bots/models": "管理台列表筛选框的候选；命令行直接写模型名",
    "GET /api/admin/model-providers/{provider_id}": (
        "列表已带全部字段，model-providers show 从列表里取"
    ),
    "GET /api/admin/platform-apps/{app_id}": "列表已带全部字段，apps show 从列表里取",
    "GET /api/admin/runtime-nodes/{node_id}/{provider}/session/{session_id}": (
        "给浏览器看的网页；命令行用同一路径下的 events"
    ),
    "GET /api/admin/work-tasks/{code}/events": "详情页往下翻时分页取；tasks show 一次给出全部经过",
    "POST /api/me/credential-requests/{request_id}/confirm": (
        "要私聊链接里的一次性口令，只由本人在打开的页面上确认"
    ),
    "POST /api/me/credential-requests/{request_id}/cancel": (
        "与确认在同一个页面上，只由本人在管理台的登录里操作"
    ),
    "GET /api/admin/auto-switch-events/pending": TODO,
    "GET /api/admin/work-tasks/{code}/writes": TODO,
    "DELETE /api/admin/work-tasks/{code}/attachments/{attachment_id}": TODO,
    "POST /api/admin/runtime-nodes/{node_id}/{provider}/seats/{seat_id}/pause": TODO,
    "POST /api/admin/runtime-nodes/{node_id}/{provider}/seats/{seat_id}/resume": TODO,
}


@cache
def tree(func: FunctionType) -> ast.AST:
    return ast.parse(textwrap.dedent(inspect.getsource(func))).body[0]


@cache
def commands() -> dict[FunctionType, set[str]]:
    """登记了的命令：处理函数 → 子命令名（`args.operation` 的取值）。"""
    out: dict[FunctionType, set[str]] = {}

    def walk(parser: argparse.ArgumentParser, name: str) -> None:
        if handler := parser.get_default("admin"):
            out.setdefault(handler, set()).add(name)
        for action in parser._actions:
            if isinstance(action, argparse._SubParsersAction):
                for child, sub in action.choices.items():
                    walk(sub, child)

    walk(build_parser(), "")
    return out


@cache
def names(func: FunctionType) -> dict[str, object]:
    """函数里能用的全局名字，加上它自己临时导入的。"""
    out = dict(func.__globals__)
    for node in ast.walk(tree(func)):
        if isinstance(node, ast.ImportFrom) and (node.module or "").startswith(admin_cli.__name__):
            module = import_module(str(node.module))
            out |= {alias.asname or alias.name: getattr(module, alias.name) for alias in node.names}
    return out


def called(func: FunctionType, node: ast.AST) -> FunctionType | None:
    """`名字` 指向命令行包里的函数时，返回那个函数。"""
    value = names(func).get(node.id) if isinstance(node, ast.Name) else None
    ours = isinstance(value, FunctionType) and value.__module__.startswith(admin_cli.__name__)
    return value if ours else None  # type: ignore[return-value]


@cache
def reachable() -> set[FunctionType]:
    """登记了的命令能走到的函数，外加按名称找员工、成员等的查找方法。"""
    lookups = [f for f in vars(AdminClient).values() if isinstance(f, FunctionType)]
    queue = [*commands(), *lookups]
    seen: set[FunctionType] = set()
    while queue:
        func = queue.pop()
        if func not in seen:
            seen.add(func)
            queue += [f for node in ast.walk(tree(func)) if (f := called(func, node))]
    return seen


@cache
def calls() -> list[tuple[FunctionType, ast.Call]]:
    return [
        (func, node)
        for func in reachable()
        for node in ast.walk(tree(func))
        if isinstance(node, ast.Call)
    ]


def passed(func: FunctionType, name: str) -> Iterator[tuple[ast.expr, FunctionType]]:
    """各个调用处传给 `func` 的参数 `name` 的表达式，以及调用它的函数。"""
    position = list(inspect.signature(func).parameters).index(name)
    for caller, node in calls():
        if called(caller, node.func) is func:
            given = {k.arg: k.value for k in node.keywords}
            if name in given:
                yield given[name], caller
            elif position < len(node.args):
                yield node.args[position], caller


def assigned(func: FunctionType, name: str) -> Iterator[tuple[ast.expr, int | None]]:
    """函数里给局部变量 `name` 赋的值；拆元组赋值时带上它是第几个。"""
    for node in ast.walk(tree(func)):
        for target in node.targets if isinstance(node, ast.Assign) else []:
            items = target.elts if isinstance(target, ast.Tuple) else [target]
            for index, item in enumerate(items):
                if isinstance(item, ast.Name) and item.id == name:
                    yield node.value, index if isinstance(target, ast.Tuple) else None


def texts(expr: ast.AST, func: FunctionType, index: int | None = None, depth: int = 0) -> set[str]:
    """表达式可能的字符串取值；算不出来的部分写成 `{}`。`index`：表达式是元组时要第几项。"""

    def sub(node: ast.AST, inside: FunctionType = func, item: int | None = None) -> set[str]:
        return texts(node, inside, item, depth + 1) if depth < 12 else {ANY}

    def union(parts: Iterable[set[str]]) -> set[str]:
        return set().union(*parts) or {ANY}

    match expr:
        case ast.Await():
            return sub(expr.value, item=index)
        case ast.Tuple() if index is not None:
            return sub(expr.elts[index])
        case ast.Constant(value=str(text)):
            return {text}
        case ast.FormattedValue():
            return sub(expr.value)
        case ast.JoinedStr():
            out = {""}
            for value in expr.values:
                tails = sub(value)
                out = {head + tail for head in out for tail in tails}
            return out
        case ast.IfExp():
            return sub(expr.body) | sub(expr.orelse)
        case ast.Attribute(value=ast.Name(id="args"), attr="operation"):
            return commands().get(func) or {ANY}
        case ast.Call() if helper := called(func, expr.func):
            returns = [n.value for n in ast.walk(tree(helper)) if isinstance(n, ast.Return)]
            return union(sub(value, helper, index) for value in returns if value)
        case ast.Name(id=name):
            if values := list(assigned(func, name)):
                return union(sub(value, item=item) for value, item in values)
            if name in inspect.signature(func).parameters:
                return union(sub(value, caller) for value, caller in passed(func, name))
            constant = names(func).get(name)
            return {constant} if isinstance(constant, str) else {ANY}
    return {ANY}


@cache
def requests() -> frozenset[tuple[str, str]]:
    """命令行会发出的全部请求：（方法，路径）。"""
    out: set[tuple[str, str]] = set()
    for func, node in calls():
        if not isinstance(node.func, ast.Attribute) or not node.args:
            continue
        name, args = node.func.attr, node.args
        if name in ("request", "stream") and len(args) > 1:
            methods, path = texts(args[0], func) & METHODS, args[1]
        elif name == "collect" or name.upper() in METHODS:
            methods, path = {"GET" if name == "collect" else name.upper()}, args[0]
        else:
            continue
        out |= {(m, p.partition("?")[0]) for m in methods for p in texts(path, func)}
    return frozenset(out)


@cache
def operations() -> list[str]:
    return [
        f"{method.upper()} {path}"
        for path, ops in managed_paths().items()
        if not route_exempt(path)
        for method in ops
        if method.upper() in METHODS
    ]


def has_command(operation: str) -> bool:
    method, path = operation.split(" ", 1)
    route = path.split("/")

    def same(segment: str, sent: str) -> bool:
        # 接口的参数段由命令填一个值；固定的词要原样写在命令里，「任意一段」顶替不了。
        return bool(sent) if segment.startswith("{") else segment == sent

    return any(
        sent_method == method
        and len(sent := sent_path.split("/")) == len(route)
        and all(map(same, route, sent))
        for sent_method, sent_path in requests()
    )


def test_every_management_operation_has_a_command() -> None:
    missing = [op for op in operations() if op not in OPERATION_EXEMPT and not has_command(op)]
    assert not missing, (
        "这些管理接口还没有 coreman 命令：在 coreman/admin_cli 里补上命令"
        "（同时更新 docs/admin-cli.md），或在 OPERATION_EXEMPT 里写明不做的原因：\n"
        + "\n".join(missing)
    )


def test_operation_exemptions_are_still_needed() -> None:
    stale = [op for op in OPERATION_EXEMPT if op not in operations() or has_command(op)]
    assert not stale, "这些豁免的接口已经没有了，或已经有了命令，删掉：\n" + "\n".join(stale)
