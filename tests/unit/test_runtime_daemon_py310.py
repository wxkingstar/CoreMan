"""The runtime daemon promises Python 3.10 (`install.sh`, `runtime_daemon/README.md`).

The rest of the repository targets 3.12, and so does the linter: its upgrade rules rewrite
`timezone.utc` into `datetime.UTC`, which does not exist on 3.10 and breaks the daemon at import.
CI only runs 3.12, so this keeps the 3.11+ names out of the daemon's sources.
"""

import ast
from pathlib import Path

import pytest

DAEMON = Path(__file__).resolve().parents[2] / "runtime_daemon"
# Standard library names added after 3.10, as (module, name).
ADDED_AFTER_310 = {
    ("datetime", "UTC"),
    ("asyncio", "timeout"),
    ("asyncio", "timeout_at"),
    ("asyncio", "TaskGroup"),
    ("asyncio", "Runner"),
    ("enum", "StrEnum"),
    ("typing", "Self"),
    ("typing", "Never"),
    ("typing", "LiteralString"),
    ("typing", "NotRequired"),
    ("typing", "Required"),
    ("typing", "Unpack"),
    ("typing", "TypeVarTuple"),
    ("typing", "assert_never"),
    ("typing", "assert_type"),
    ("typing", "reveal_type"),
    ("typing", "override"),
}
MODULES_ADDED_AFTER_310 = {"tomllib"}
SOURCES = sorted(DAEMON.rglob("*.py"))


def _too_new(tree: ast.AST) -> list[str]:
    found: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            if node.module in MODULES_ADDED_AFTER_310:
                found.append(f"{node.lineno}: {node.module}")
            found += [
                f"{node.lineno}: {node.module}.{alias.name}"
                for alias in node.names
                if (node.module, alias.name) in ADDED_AFTER_310
            ]
        elif isinstance(node, ast.Import):
            found += [
                f"{node.lineno}: {alias.name}"
                for alias in node.names
                if alias.name in MODULES_ADDED_AFTER_310
            ]
        elif (
            isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and (node.value.id, node.attr) in ADDED_AFTER_310
        ):
            found.append(f"{node.lineno}: {node.value.id}.{node.attr}")
    return found


def test_the_check_sees_the_daemon_sources() -> None:
    assert DAEMON.joinpath("daemon.py") in SOURCES


@pytest.mark.parametrize("path", SOURCES, ids=lambda p: str(p.relative_to(DAEMON)))
def test_daemon_sources_run_on_python_310(path: Path) -> None:
    # feature_version rejects syntax newer than 3.10 (`except*`, PEP 695 generics).
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path), feature_version=(3, 10))
    assert _too_new(tree) == []


def test_the_check_recognises_what_it_guards_against() -> None:
    tree = ast.parse(
        "import tomllib\n"
        "import asyncio\n"
        "from datetime import UTC, datetime\n"
        "async def f():\n"
        "    async with asyncio.timeout(1):\n"
        "        pass\n"
    )
    assert _too_new(tree) == ["1: tomllib", "3: datetime.UTC", "5: asyncio.timeout"]
