"""任务工具的服务名跟着工具定义变。

Claude 和 Codex 把加载过的工具说明记在会话里，续聊时不更新：名字不变，开着的任务会话就接着照旧
说明做，新加的参数它看不到。
"""

from __future__ import annotations

import re
from typing import Any

import pytest

from coreman.core.work_tasks import agent_tools, runtime_switch, tools


@pytest.mark.parametrize(
    ("described", "name"),
    [
        (agent_tools.DESCRIPTIONS, "update_task"),
        (tools.DESCRIPTIONS, "get_task"),
        (tools.PRIVATE_DESCRIPTIONS, "create_task"),
        (runtime_switch.DESCRIPTIONS, runtime_switch.OVERVIEW_TOOL),
    ],
)
def test_a_changed_description_changes_the_name(
    monkeypatch: pytest.MonkeyPatch, described: dict[str, Any], name: str
) -> None:
    assert tools._mount_key() == tools.MOUNT_KEY
    monkeypatch.setitem(described, name, described[name] + "（改过）")
    assert tools._mount_key() != tools.MOUNT_KEY


def test_a_new_parameter_changes_the_name(monkeypatch: pytest.MonkeyPatch) -> None:
    schema = agent_tools.SCHEMAS["update_task"]
    wider = {**schema, "properties": {**schema["properties"], "added": {"type": "string"}}}
    monkeypatch.setitem(agent_tools.SCHEMAS, "update_task", wider)
    assert tools._mount_key() != tools.MOUNT_KEY


def test_the_name_fits_every_runtime() -> None:
    # 驱动只认这种写法的 key；完整的工具名模型接口最多收 64 个字符。
    assert re.fullmatch(r"[a-z][a-z0-9_]{0,49}", tools.MOUNT_KEY)
    names = {*agent_tools.DESCRIPTIONS, *runtime_switch.DESCRIPTIONS}
    names |= {t["name"] for t in tools.definitions(private=True, dispatcher=True)}
    assert max(len(f"mcp__system_{tools.MOUNT_KEY}__{name}") for name in names) <= 64
