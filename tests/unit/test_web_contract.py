"""后端会写出来的取值，网页要有文案，不然用户看到的就是内部代码。"""

import re
from pathlib import Path

import pytest

from coreman.core.chat import dispatch
from coreman.core.db.models import User
from coreman.core.db.models.bus import TASK_KINDS
from coreman.core.work_tasks import execute

ROOT = Path(__file__).resolve().parents[2]
TOKEN = re.compile(
    r"//[^\n]*"  # 注释
    r"|(?:(?P<key>\w+)|\"(?P<quoted>\w+)\"|'(?P<single>\w+)')\s*:(?!:)"
    r"|'(?:\\.|[^'\\])*'|\"(?:\\.|[^\"\\])*\"|`[^`]*`"  # 文案本身
    r"|(?P<brace>[{}])"
)


def _label_paths() -> set[str]:
    """中文文案的全部键，写成 `a.b.c`。另外两种语言的键和中文一致，由类型检查和 i18n.spec 保证。"""
    paths: set[str] = set()
    stack: list[str] = []
    name = ""
    for token in TOKEN.finditer((ROOT / "web/src/i18n/zh.ts").read_text("utf-8")):
        if key := token["key"] or token["quoted"] or token["single"]:
            name = key
            paths.add(".".join([*stack[1:], name]))
        elif token["brace"] == "{":
            stack.append(name)
        elif token["brace"] == "}":
            stack.pop()
    return paths


def _user_sources() -> set[str]:
    sql = next(
        str(c.sqltext)  # type: ignore[attr-defined]
        for c in User.__table__.constraints  # type: ignore[attr-defined]
        if "source IN" in str(getattr(c, "sqltext", ""))
    )
    return set(re.findall(r"'(\w+)'", sql))


def _written(*files: str, name: str) -> set[str]:
    """源码里给 `name` 写的字面量。"""
    found: set[str] = set()
    for file in files:
        for line in re.findall(rf"\b{name}\s*=\s*(.+)", (ROOT / file).read_text("utf-8")):
            found |= set(re.findall(r"\"(\w+)\"", line.split("==")[0]))
    return found


CASES = {
    "workTasks.triggers": set(execute.TRIGGERS),
    "groupObserve.outcomes": set(dispatch.OUTCOMES.values())
    | _written("coreman/core/chat/alert_sources.py", name="outcome"),
    "bots.activeDialog.kinds": set(TASK_KINDS),
    "users.sources": _user_sources(),
    "cron": _written(
        "coreman/runtime/scheduler/cron.py",
        "coreman/core/cloud_proxy/resume.py",
        "coreman/core/chat/human_collaboration.py",
        name="trigger_kind",
    ),
}


@pytest.mark.parametrize("path", CASES)
def test_every_value_has_a_label(path: str) -> None:
    assert len(CASES[path]) >= 4
    labels = _label_paths()
    assert {value for value in CASES[path] if f"{path}.{value}" not in labels} == set()
