"""审计页的筛选要覆盖后端会写的每一种动作和对象类型。"""

import ast
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _constants(module: ast.Module) -> dict[str, str]:
    """模块顶层写成常量的字符串。"""
    return {
        target.id: node.value.value
        for node in module.body
        if isinstance(node, ast.Assign)
        and isinstance(node.value, ast.Constant)
        and isinstance(node.value.value, str)
        for target in node.targets
        if isinstance(target, ast.Name)
    }


def _audited() -> tuple[set[str], set[str]]:
    """审计日志里会写的动作前缀和对象类型。

    直接写的看 `record_audit` 的参数；各路由自己包了一层的（`_audit`、`audited`……），
    动作是调用时传的那个带点的字符串，对象类型紧跟在它后面。
    """
    actions: set[str] = set()
    targets: set[str] = set()
    for file in (ROOT / "coreman").rglob("*.py"):
        source = file.read_text("utf-8")
        if "audit" not in source:
            continue
        module = ast.parse(source)
        names = _constants(module)

        def strings(node: ast.AST, names: dict[str, str] = names) -> set[str]:
            if isinstance(node, ast.IfExp):
                return strings(node.body) | strings(node.orelse)
            if isinstance(node, ast.JoinedStr) and node.values:
                return strings(node.values[0])
            if isinstance(node, ast.BinOp):
                return strings(node.left)
            if isinstance(node, ast.Name):
                return {names[node.id]} if node.id in names else set()
            return (
                {node.value}
                if isinstance(node, ast.Constant) and isinstance(node.value, str)
                else set()
            )

        for call in ast.walk(module):
            if not isinstance(call, ast.Call) or not isinstance(call.func, ast.Name):
                continue
            if "audit" not in call.func.id:
                continue
            for keyword in call.keywords:
                if keyword.arg == "action":
                    actions |= {value for value in strings(keyword.value) if "." in value}
                elif keyword.arg == "target_type":
                    targets |= strings(keyword.value)
            for index, arg in enumerate(call.args):
                found = {v for v in strings(arg) if re.match(r"[a-z_]+\.", v)}
                actions |= found
                if found and call.func.id == "audit" and index + 1 < len(call.args):
                    targets |= {v for v in strings(call.args[index + 1]) if v.isidentifier()}
    return {action.split(".")[0] + "." for action in actions}, targets


def test_audit_page_offers_every_action_prefix_and_target() -> None:
    page = (ROOT / "web/src/views/AuditLogsView.vue").read_text("utf-8")

    def offered(name: str) -> set[str]:
        return set(re.findall(r"'([a-z_]+\.?)'", page.split(f"const {name} = [")[1].split("]")[0]))

    actions, targets = _audited()
    assert {"runtime.", "cron.", "announcement.", "knowledge."} <= actions
    assert {"runtime_node", "api_client", "work_task"} <= targets
    assert (
        sorted(actions - offered("ACTION_PREFIXES")),
        sorted(targets - offered("TARGET_TYPES")),
    ) == ([], [])
