"""任务平台的几段规则和工具对得上：点到的工具名、参数名、可选值都真的存在。

规则和工具说明分开维护，很容易对不上：讨论汇总的说明里叫模型填过一个从来没有的参数。
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from typing import Any

import pytest

from coreman.core.chat import dispatch
from coreman.core.work_tasks import agent_tools, feishu_access, tools

POLICIES = {
    "牵头一件事": dispatch.LEAD_POLICY,
    "讨论汇总": dispatch.DISCUSSION_NOTE,
    "做任务": agent_tools.TASK_POLICY,
    "任务工具": tools.POLICY,
    "对话里": tools.CHAT_POLICY,
    "私聊建任务": tools.PRIVATE_POLICY,
    "定时任务": tools.CRON_POLICY,
}


def _named(schema: Any) -> Iterator[str]:
    """一份参数说明里的全部参数名和可选值，嵌套的也算。"""
    if isinstance(schema, dict):
        yield from schema.get("properties") or ()
        yield from (value for value in schema.get("enum") or () if isinstance(value, str))
        for value in schema.values():
            yield from _named(value)
    elif isinstance(schema, list):
        for value in schema:
            yield from _named(value)


KNOWN = {
    "coreman_feishu_docs",  # 飞书文档工具所在的 MCP
    "release_plan",  # ask_human 的返回字段
    *feishu_access.OWN_TOOLS,
    *agent_tools.SCHEMAS,
    *tools.SCHEMAS,
    *tools.PRIVATE_NAMES,
    *(name for schema in agent_tools.SCHEMAS.values() for name in _named(schema)),
    *(name for schema in tools.SCHEMAS.values() for name in _named(schema)),
}


@pytest.mark.parametrize("name", list(POLICIES))
def test_policies_only_name_tools_and_parameters_that_exist(name: str) -> None:
    mentioned = set(re.findall(r"[a-z]+(?:_[a-z]+)+", POLICIES[name]))
    assert mentioned - KNOWN == set()
