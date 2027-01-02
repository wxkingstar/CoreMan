"""切换运行时当中的干扰：等锁时别人先改了这位员工；换走时他还有后台任务在旧节点上跑。"""

from __future__ import annotations

import uuid
from datetime import timedelta

from sqlalchemy import select

from coreman.core.bus import tasks
from coreman.core.chat import background_runs
from coreman.core.db.models import BackgroundRun, Bot, OutboxItem, Task
from coreman.core.errors import VERSION_CONFLICT
from coreman.core.timeutils import utcnow
from tests.api.test_workspace_copies import ask, stage, switch  # noqa: F401  stage 是夹具
from tests.integration.test_rebalance_destinations_and_queue import changed_while_waiting


async def test_a_switch_gives_up_when_someone_else_changed_the_employee_meanwhile(
    client,
    db_session,
    db_engine,
    stage,  # noqa: F811
):
    """版本号核对过、正等员工这一行的锁，另一位管理员改模型的提交先落库：409，不拿旧信息盖掉他的。"""

    def another_model(row: Bot) -> None:
        row.model = "claude-opus-5-6"

    before = stage.bot.relay_server_id
    response = await changed_while_waiting(
        db_engine, stage.bot.id, another_model, ask(client, db_session, stage, stage.target)
    )

    assert response.status_code == 409, response.text
    assert response.json()["code"] == VERSION_CONFLICT
    await db_session.refresh(stage.bot)
    assert (stage.bot.relay_server_id, stage.bot.model) == (before, "claude-opus-5-6")
    assert stage.bot.workspace_state == "ready" and not stage.target_dir.exists()

    # 刷新之后重试就行。
    await switch(client, db_session, stage, stage.target)
    assert stage.bot.relay_server_id == stage.target.id


async def test_a_switch_stops_background_work_and_tells_who_asked_for_it(
    client,
    db_session,
    stage,  # noqa: F811
):
    """后台命令还在旧节点上、用着旧凭据：换走时关掉，告诉提问人，排在它后面的消息放行。"""
    await db_session.refresh(stage.bot)
    run = BackgroundRun(
        bot_id=stage.bot.id,
        session_key="u1",
        relay_session_id=uuid.uuid4(),
        origin_task_id=1,
        owner_platform_user_id="ou_owner",
        node_id=stage.old.runtime_node_id,
        relay_server_id=stage.old.id,
        platform="feishu",
        chat_id="oc_chat",
        chat_type="single",
        tasks=[
            {"id": "a", "description": "跑测试", "status": "running"},
            {"id": "b", "description": "装依赖", "status": "completed"},
        ],
        deadline=utcnow() + timedelta(hours=1),
        card_ref={"task_id": 1},
    )
    db_session.add(run)
    await db_session.flush()
    waiting = await tasks.enqueue(
        db_session,
        tasks.NewTask(
            bot_id=stage.bot.id,
            kind="chat",
            session_key="u1",
            payload={"background_hold": run.id},
            run_after=run.deadline,
        ),
    )
    await db_session.commit()

    await switch(client, db_session, stage, stage.target)

    assert stage.bot.relay_server_id == stage.target.id
    await db_session.refresh(run)
    assert (run.state, run.close_reason) == ("stopped", "reset")
    assert {t["id"]: t["status"] for t in run.tasks} == {"a": "stopped", "b": "completed"}
    # 旧节点上的进程由这条关闭指令停掉。
    (close,) = await db_session.scalars(
        select(Task).where(Task.bot_id == stage.bot.id, Task.kind == background_runs.CONTROL_KIND)
    )
    assert close.status == "queued"
    assert close.payload == {
        "run_id": run.id,
        "action": "close",
        "reason": "reset",
        "during_switch": True,
    }
    notice = await db_session.scalar(
        select(OutboxItem).where(OutboxItem.dedupe_key == f"bg-end:{run.id}")
    )
    assert notice is not None and notice.target["chat_id"] == "oc_chat"
    said = notice.payload["markdown"]
    assert "后台任务随之停止" in said and "跑测试" in said and "装依赖" not in said
    assert waiting is not None
    await db_session.refresh(waiting)
    assert waiting.payload == {} and waiting.run_after < run.deadline
