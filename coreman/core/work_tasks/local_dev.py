"""开发者把一件事的开发接到自己电脑上做：谁接着、到哪一步，记在顶层任务的 `delivery["local_dev"]`。

AI 员工照旧牵头（验收、复测、答复别人），只是不再派人改代码、不发合并和发布卡。接手、说改好了、交回
的动作在 `takeover`；这里只有状态和判断，别的模块都能引用。
"""

from __future__ import annotations

import re
import uuid
from datetime import datetime
from typing import Any

from coreman.core.db.models import WorkTask
from coreman.core.work_tasks.service import ZONE

KEY = "local_dev"
# 正在改；这一轮改好了，交给牵头的员工测试、验收。
WORKING, READY = "working", "ready"

# PR 标题、分支名里的任务编号：`T-123`，或分支名里常写的 `t123`（不带横线的至少三位，免得把
# `t5` 这样的词当成编号）。前后不能是别的字母数字。
_CODE = re.compile(r"(?<![A-Za-z0-9])[Tt](?:-(\d{1,9})|(\d{3,9}))(?![A-Za-z0-9])")
CODES_MAX = 10


def codes_in(*texts: Any) -> list[str]:
    found = (m.group(1) or m.group(2) for text in texts for m in _CODE.finditer(str(text or "")))
    return list(dict.fromkeys(f"T-{number}" for number in found))[:CODES_MAX]


def of(root: WorkTask | None) -> dict[str, Any]:
    """谁接着：{user_id, name, at, state}；没人接手是空的。"""
    return dict(((root.delivery if root is not None else None) or {}).get(KEY) or {})


def working(root: WorkTask | None) -> bool:
    return of(root).get("state") == WORKING


def holder(root: WorkTask | None) -> uuid.UUID | None:
    raw = of(root).get("user_id")
    return uuid.UUID(raw) if raw else None


def put(root: WorkTask, value: dict[str, Any] | None) -> None:
    data = {k: v for k, v in (root.delivery or {}).items() if k != KEY}
    root.delivery = {**data, KEY: value} if value else data


def _since(held: dict[str, Any]) -> str:
    return f"{datetime.fromisoformat(held['at']).astimezone(ZONE):%m-%d %H:%M}（北京时间）"


def line(root: WorkTask) -> str:
    """给人看的一句；没人接手是空的。"""
    held = of(root)
    if not held:
        return ""
    doing = "在本地开发" if held["state"] == WORKING else "在本地改好了一轮"
    return f"{held['name']}{doing}，{_since(held)}"


def rules(root: WorkTask) -> str:
    """每一轮都告诉牵头员工的规矩；没人接手是空的。"""
    held = of(root)
    if not held:
        return ""
    name = held["name"]
    shared = (
        f"有新的修改意见、测出来的问题，在群里 @ {name}写清要改什么，由他改；不要派员工改代码，"
        "也不要动他的分支。验收、复测、核对、答复别人照常由你推进。"
        f"他的 PR 标题或分支写了任务编号的，平台自动关联，合并和部署结果自动记在阶段里，"
        "不用派人去查。"
    )
    if held["state"] == WORKING:
        return (
            f"【本地开发】{name}从 {_since(held)}起在自己电脑上做这件事的开发，还没说改好。{shared}"
            "合并和发布由他自己做，现在不发合并卡、发布卡。手上没有别的事就直接结束这一轮，"
            "不用约时间来看：他说改好了或交回来，平台会叫你。"
        )
    return (
        f"【本地开发】{name}说这一轮改好了，接着安排复测和验收。{shared}"
        "还没合并、没上线的，照常发合并卡、发布卡。"
    )
