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

# 中文写的几段：里面的英文小写单词都是工具名、参数名或可选值。
CHINESE = {
    "牵头一件事": dispatch.LEAD_POLICY,
    "讨论汇总": dispatch.DISCUSSION_NOTE,
    "群里回话算不算答复": dispatch.ANSWERED_NOTE,
}
POLICIES = {
    **CHINESE,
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
    *("asked", "release_plan"),  # ask_human 的返回字段
    *feishu_access.OWN_TOOLS,
    *agent_tools.SCHEMAS,
    *tools.SCHEMAS,
    *tools.PRIVATE_NAMES,
    *(name for schema in agent_tools.SCHEMAS.values() for name in _named(schema)),
    *(name for schema in tools.SCHEMAS.values() for name in _named(schema)),
}


# 不是参数的普通单词：test 环境、GitHub token、readonly=true。
WORDS = {"test", "token", "true"}


@pytest.mark.parametrize("name", list(POLICIES))
def test_policies_only_name_tools_and_parameters_that_exist(name: str) -> None:
    mentioned = set(re.findall(r"[a-z]+(?:_[a-z]+)+", POLICIES[name]))
    assert mentioned - KNOWN == set()


@pytest.mark.parametrize("name", list(CHINESE))
def test_single_word_parameters_exist_too(name: str) -> None:
    """不带下划线的参数名（items、why、light）英文段落里分不出来，中文段落里查得到。"""
    mentioned = set(re.findall(r"(?<![A-Za-z_])[a-z]+(?![A-Za-z_])", CHINESE[name]))
    assert mentioned - KNOWN - WORDS == set()


def test_every_turn_is_told_where_a_task_can_be_cancelled() -> None:
    """有人让员工取消任务时请他去任务页：对话里和任务会话里各说一次，都不能少。

    任务会话里 cancel_task 只取消自己派的子任务；漏了这句，员工会把「取消」当成交付掉。
    """
    for policy in (tools.CHAT_POLICY, agent_tools.TASK_POLICY):
        assert re.search(r"You cannot [^.]*cancel [^.]*on the task page\.", policy)


def test_side_jobs_are_not_split_into_subtasks() -> None:
    """做任务时有人顺带要另一件事：写进交付后的安排，不拆成子任务。

    子任务没结束就交付不了当前这件事，漏了这句，员工会让一件不相干的事把它卡住。
    """
    assert re.search(r"create_task only splits this task: [^.]*aftercare", agent_tools.TASK_POLICY)
