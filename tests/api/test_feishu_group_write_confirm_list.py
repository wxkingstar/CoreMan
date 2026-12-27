"""群里替提问人改飞书：删除、移动、分享、改动已有的任务与日程，一律先发确认卡，点了才执行。"""

from __future__ import annotations

from typing import Any

import httpx
import pytest
import respx
from sqlalchemy import select

from coreman.core.db.models import (
    FeishuGroupAction,
    FeishuPersonalGrant,
    InteractionState,
    OutboxItem,
)
from coreman.core.feishu_docs import confirm, write_policy
from coreman.core.feishu_personal import endpoints
from coreman.core.feishu_personal.tools import TOOLS
from tests.api.test_feishu_group_docs import DOC, group
from tests.api.test_feishu_group_write import call, fully_connected

EVENT = {"calendar_id": "cal", "event_id": "evt"}
RECORD = {"app_token": "AppToken1234", "table_id": "tblOrders", "record_id": "recFirst"}
# 手写的名单：以后整理分类表时，把其中任何一个挪到「直接执行」都要先过这里。
MUST_CONFIRM: list[tuple[str, dict[str, Any], str]] = [
    ("feishu_calendar_delete_event", EVENT, "删除日程"),
    ("feishu_task_delete", {"task_guid": "TaskGuid1234"}, "删除任务"),
    ("feishu_base_delete_record", RECORD, "删除多维表记录"),
    ("feishu_task_update", {"task_guid": "TaskGuid1234", "completed": True}, "修改任务"),
    ("feishu_calendar_update_event", {**EVENT, "summary": "改名"}, "修改日程"),
    ("feishu_calendar_reply", {**EVENT, "rsvp_status": "decline"}, "回复日程邀请"),
    # 只订会议室、不带人：不能靠「带了别人就确认」那条规则兜住。
    ("feishu_calendar_add_attendees", {**EVENT, "room_ids": ["omm_room"]}, "邀请参会人"),
    (
        "feishu_move_file",
        {"token": "DocToken1234", "type": "docx", "folder_token": "FolderToken1"},
        "移动文件",
    ),
    (
        "feishu_share_document",
        {"token": "DocToken1234", "doc_type": "docx", "member_open_ids": ["ou_peer"]},
        "修改文档权限",
    ),
]


@pytest.mark.parametrize(("name", "args", "title"), MUST_CONFIRM, ids=[t[0] for t in MUST_CONFIRM])
async def test_the_change_waits_for_the_askers_confirmation(
    client, app, db_session, name, args, title
):
    bot, user, task = await group(db_session, app, f"处理一下 {DOC}")
    await fully_connected(db_session, app, bot, user)
    allowed = await db_session.get(FeishuPersonalGrant, (bot.id, user.id))
    allowed.authorization_level = "all"
    await db_session.commit()
    with respx.mock(assert_all_called=False) as mock:
        upstream = mock.route().mock(
            return_value=httpx.Response(200, json={"code": 0, "msg": "", "data": {}})
        )
        out = await call(client, app, task, name, args)
    # 提问人已经授权、参数也齐：拦住它的只有「要先确认」，飞书那边一个请求都没收到。
    assert (out.get("status"), upstream.call_count) == ("pending_confirmation", 0), out
    state = (
        await db_session.scalars(
            select(InteractionState).where(InteractionState.kind == confirm.KIND)
        )
    ).one()
    assert state.state["tool"] == name and state.status == "open"
    card = (await db_session.scalars(select(OutboxItem))).one()
    assert card.target == {"chat_id": "oc_group"}
    assert card.payload["card"]["header"]["title"]["content"] == f"确认：{title}"
    actions = await db_session.execute(select(FeishuGroupAction.tool, FeishuGroupAction.status))
    assert [tuple(row) for row in actions.all()] == [(name, "pending_confirmation")]


def test_every_group_tool_that_deletes_needs_confirmation():
    """以后放进群里的删除类工具也一样：按它真正发出的请求认，不靠名字。"""
    deleting = {
        name
        for name in write_policy.GROUP_TOOLS
        if endpoints.ENDPOINTS[TOOLS[name].endpoint].method == "DELETE"
    }
    assert {"feishu_task_delete", "feishu_base_delete_record"} <= deleting
    assert {write_policy.GROUP_TOOLS[name] for name in deleting} == {"confirm"}


def test_the_confirmation_list_is_complete():
    """新加的确认类工具在上面补一条，才算真的走过一遍。"""
    listed = {name for name, _, _ in MUST_CONFIRM}
    assert listed == {n for n, kind in write_policy.GROUP_TOOLS.items() if kind == "confirm"}
