"""业务系统的取消请求比任务做完晚到一步：结果已经发在群里，不能再补一句「取消了这条任务」。"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.bus import tasks
from coreman.core.db.models import ApiTask, AuditLog, OutboxItem, Task
from tests.api.test_api_task_client_groups_api import _routed, _start


@pytest.mark.parametrize("ended", ["succeeded", "failed"])
async def test_cancelling_a_finished_task_says_nothing_in_the_group(
    client: Any, db_session: AsyncSession, ended: str
) -> None:
    await _routed(client, db_session)
    task_id = await _start(client, "告警 1")
    row = await db_session.get(ApiTask, uuid.UUID(task_id))
    assert row is not None and row.task_id is not None
    await tasks.finish(db_session, row.task_id, status=ended)
    await db_session.commit()

    one = await client.post(f"/api/infra/tasks/run/{task_id}/cancel", json={})
    assert one.status_code == 200, one.text
    assert one.json()["data"]["status"] == ended
    many = await client.post("/api/infra/tasks/run/cancel", json={"ids": [task_id]})
    assert many.status_code == 200, many.text
    assert many.json()["data"]["cancelled"] == []

    said = await db_session.scalars(
        select(OutboxItem.dedupe_key).where(OutboxItem.dedupe_key.like("api-task:%:cancelled"))
    )
    assert said.all() == []
    task = await db_session.get(Task, row.task_id, populate_existing=True)
    assert task is not None and (task.status, task.cancel_requested_at) == (ended, None)
    assert not await db_session.scalar(
        select(AuditLog.id).where(AuditLog.action == "api_task.cancel")
    )
