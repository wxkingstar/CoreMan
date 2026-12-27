"""助理自有工具从个人工具 MCP 入口一路走到各自的实现：报缺口、看和改设置、写汇报。"""

from __future__ import annotations

from typing import Any

import httpx
import pytest
from sqlalchemy import select

from coreman.core.assistants import settings
from coreman.core.assistants.kinds import HANDOVER_KIND
from coreman.core.db.models import AssistantGap, AssistantReport
from tests.api.test_assistant_approval_gate import owner_turn
from tests.api.test_assistant_tool_groups import call, platform_turn
from tests.api.test_feishu_personal import headers

pytestmark = pytest.mark.usefixtures("assistant_master")


async def test_the_owners_turn_reports_a_gap_and_changes_settings(
    client: httpx.AsyncClient, app: Any, db_session: Any
) -> None:
    bot, user, task = await owner_turn(db_session, app, assistant=True)
    bot_id = bot.id
    auth = await headers(app, task, user)
    out = await call(
        client,
        auth,
        "gap_report",
        {"kind": "node_tool", "key": "pandoc", "need": "转换文档格式"},
    )
    assert out["outcome"] == "created" and out["gap"]["id"] == "G001"
    listed = await call(client, auth, "gap_list", {})
    assert [gap["key"] for gap in listed["gaps"]] == ["pandoc"]

    saved = await call(
        client, auth, "assistant_settings_update", {"work_start": "10:00", "work_end": "20:00"}
    )
    assert saved["status"] == "saved"
    shown = await call(client, auth, "assistant_settings_get", {})
    assert (shown["settings"]["work_start"], shown["settings"]["work_end"]) == ("10:00", "20:00")

    db_session.expire_all()
    [gap] = list(
        await db_session.scalars(select(AssistantGap).where(AssistantGap.bot_id == bot_id))
    )
    assert (gap.kind, gap.key, gap.status) == ("node_tool", "pandoc", "open")
    row = await settings.get(db_session, bot_id)
    assert (row.work_start, row.work_end) == ("10:00", "20:00")


async def test_an_unattended_turn_leaves_a_report_for_the_owner(
    client: httpx.AsyncClient, app: Any, db_session: Any
) -> None:
    bot, user, turn = await platform_turn(db_session, app, HANDOVER_KIND)
    bot_id, task_id = bot.id, turn.id
    auth = await headers(app, turn, user)
    out = await call(client, auth, "assistant_report", {"text": "李四改了交货日期。"})
    assert out["status"] == "recorded" and out["urgent"] is False
    db_session.expire_all()
    ids = list(
        await db_session.scalars(select(AssistantReport.id).where(AssistantReport.bot_id == bot_id))
    )
    assert len(ids) == 1
    report = await db_session.get(AssistantReport, ids[0])
    assert (report.text_enc, report.task_id, report.sent_at) == (
        "李四改了交货日期。",
        task_id,
        None,
    )
