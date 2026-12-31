"""开发模式的子任务带上主任务编号：节点据此在同一主任务的会话之间沿用代码副本。"""

from __future__ import annotations

import pytest

from coreman.core.db.models import WorkTask
from tests.integration.test_work_task_execution import _run
from tests.integration.test_work_task_stuck import _started


@pytest.mark.parametrize("dev_mode", [True, False])
async def test_subtask_carries_the_code_of_its_root_task(
    db_engine, db_session, monkeypatch, dev_mode
):
    bot, row, *_ = await _started(db_session)
    bot.dev_mode = dev_mode
    root = WorkTask(code="T-900", title="目标", status="in_progress")
    db_session.add(root)
    await db_session.flush()
    row.parent_id = row.root_id = root.id
    await db_session.commit()
    _, body = await _run(db_engine, db_session, monkeypatch, f"{row.code} 完成：好了")
    assert body["env_vars"].get("COREMAN_WORKTREE_GROUP") == ("T-900" if dev_mode else None)


async def test_task_without_a_parent_is_its_own_group(db_engine, db_session, monkeypatch):
    bot, row, *_ = await _started(db_session)
    bot.dev_mode = True
    await db_session.commit()
    _, body = await _run(db_engine, db_session, monkeypatch, f"{row.code} 完成：好了")
    assert body["env_vars"]["COREMAN_WORKTREE_GROUP"] == row.code
