"""节点领调用、AI 员工调工具、本人点停止时，另一处正好在改同一行：等它落定，再按最新的样子办。"""

from __future__ import annotations

import json
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

import httpx
import pytest
import respx
from sqlalchemy import select, update

from coreman.core.bus import tasks
from coreman.core.db.models import (
    Bot,
    ChatSession,
    InteractionState,
    OutboxItem,
    RuntimeCall,
    Task,
    WorkTask,
    WorkTaskEvent,
)
from coreman.core.db.session import make_session_factory
from coreman.core.systems_catalog import batch, context, fetch, tools
from coreman.core.wecom_personal import gateway
from coreman.core.work_tasks import tools as work_tools
from coreman.runtime.scheduler.cron import run_tick
from coreman.runtime.worker.cron_handler import CronRunHandler
from tests.api import test_assistant_runtime_protocol as nodes
from tests.api import test_self_reminders as reminders
from tests.api import test_system_batches_admin as batches
from tests.api import test_systems_catalog as systems
from tests.api import test_wecom_callback_intake as callbacks
from tests.api import test_wecom_personal as wecom
from tests.api import test_work_task_tools as work
from tests.api.conftest import _attach_session, login_as
from tests.api.test_escalations import setup as escalation_setup
from tests.api.test_runtime_nodes import enrollment
from tests.integration.overlap import alongside, uncommitted
from tests.integration.test_cron_handler import claim
from tests.integration.worker_helpers import build_ctx

# 复用这几处的假系统与主密钥。
_master = nodes._master
fake = systems.fake
batch_system, storage = batches.fake, batches.storage


def sent(request: Awaitable[Any]) -> Callable[[Any], Awaitable[Any]]:
    async def call(_session: Any) -> Any:
        return await request

    return call


# 节点领取 ---------------------------------------------------------------------------------------


async def test_an_assistant_call_being_claimed_is_not_handed_out_again(
    client, db_session, db_engine, app
) -> None:
    _, body, headers = await enrollment(client, db_session)
    node_id = uuid.UUID(body["node_id"])
    await nodes.beat(client, headers, assistant_sandbox_v1=True, assistant_extensions_v1=True)
    taken = await nodes.queue(db_session, app, node_id, sandbox=True, minutes_ago=5)
    free = await nodes.queue(db_session, app, node_id, sandbox=True, minutes_ago=1)
    async with uncommitted(db_engine) as first:
        row = await first.get(RuntimeCall, taken, with_for_update=True)
        row.status, row.request_enc = "running", ""
        await first.flush()
        claimed, waited = await alongside(db_engine, first, sent(nodes.poll(client, headers, 4)))
    # 不等别人那一条：跳过它，先领没人动的。
    assert claimed == [str(free)] and not waited


# 本人的提醒 -------------------------------------------------------------------------------------


async def _reminder_run(session: Any, app: Any, client: Any, engine: Any) -> tuple[str, Task]:
    _, user, row = await reminders.confirmed(session, app)
    await run_tick(make_session_factory(engine), row.run_at)
    await session.commit()
    task = await claim(session)
    await _attach_session(client, session, user)
    return f"/api/self-reminders/{row.id}/cancel", task


async def test_cancelling_does_not_mark_a_run_that_just_ended_as_stopped(
    client, db_session, db_engine, app
) -> None:
    path, task = await _reminder_run(db_session, app, client, db_engine)
    async with uncommitted(db_engine) as first:
        await tasks.finish(first, task.id, status="failed", error_code="worker_lost")
        response, _ = await alongside(db_engine, first, sent(client.post(path)))
    assert response.status_code == 200, response.text
    await db_session.refresh(task)
    assert (task.status, task.error_code) == ("failed", "worker_lost")
    assert task.cancel_requested_at is None


async def test_cancelling_as_the_reminder_goes_out_still_shows_it_was_sent(
    client, db_session, db_engine, app
) -> None:
    path, task = await _reminder_run(db_session, app, client, db_engine)
    await CronRunHandler().run(build_ctx(db_engine, task))
    async with uncommitted(db_engine) as first:
        await first.execute(update(OutboxItem).values(status="sent"))
        response, _ = await alongside(db_engine, first, sent(client.post(path)))
    assert response.status_code == 200, response.text
    assert response.json()["data"]["deliveries"] == ["sent"]
    assert list(await db_session.scalars(select(OutboxItem.status))) == ["sent"]


# 业务系统 ---------------------------------------------------------------------------------------


async def test_stopping_a_batch_as_it_finishes_leaves_the_outcome_alone(
    client, db_session, db_engine, app, batch_system
) -> None:
    _, _, state = await batches.confirmed(client, app, db_session, db_engine, "A", "B")
    await login_as(client, db_session, role="platform_admin")
    async with uncommitted(db_engine) as first:
        row = await first.get(InteractionState, state.id, with_for_update=True)
        await batch.finish(first, app.state.cipher, row, None, chunk=row.state["chunk"])
        ended = dict(row.state)
        response, _ = await alongside(
            db_engine, first, sent(client.post(f"{batches.URL}/{state.id}/stop"))
        )
    assert response.status_code == 409, response.text
    assert response.json()["message"] == "这个批次不在执行中，或已经在停止"
    await db_session.refresh(state)
    assert batch.phase(state) == "finished" and state.state == ended


async def _spend(session: Any, task: Task, **counts: Any) -> None:
    """同一轮里另一次调用把次数记上了，还没提交。"""
    row = await session.get(Task, task.id, with_for_update=True)
    spent = dict(row.payload.get(context.BUDGET_KEY) or {}) | counts
    row.payload = {**row.payload, context.BUDGET_KEY: spent}
    await session.flush()


async def test_calls_made_side_by_side_share_one_budget(
    client, db_session, db_engine, app, fake
) -> None:
    _, member, task = await systems.turn(db_session)
    auth = systems.bearer(app, task, member)
    async with uncommitted(db_engine) as first:
        await _spend(first, task, calls=tools.MAX_CALLS)
        value, _ = await alongside(
            db_engine, first, sent(systems.call(client, auth, "systems_search", {"query": "q"}))
        )
    assert value["error"] == "catalog_budget_exhausted" and value["stop"] is True
    await db_session.refresh(task)
    assert task.payload[context.BUDGET_KEY]["calls"] == tools.MAX_CALLS + 1


async def test_remembering_permissions_keeps_what_another_call_counted(
    client, db_session, db_engine, app, fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, member, task = await systems.turn(db_session)
    auth = systems.bearer(app, task, member)
    async with uncommitted(db_engine) as first:

        async def handle(request: httpx.Request) -> httpx.Response:
            # 正在问业务系统要权限时，同一轮的另一次调用记了次数。
            if request.url.path == "/api/stock/me":
                await _spend(first, task, calls=7)
            return fake.handle(request)

        monkeypatch.setattr(fetch, "transport_factory", lambda _url: httpx.MockTransport(handle))
        value, _ = await alongside(
            db_engine,
            first,
            sent(systems.call(client, auth, "systems_browse", {"system": "stock"})),
        )
    assert "error" not in value
    await db_session.refresh(task)
    budget = task.payload[context.BUDGET_KEY]
    assert budget["calls"] == 7 and budget["perms"]["stock"]["codes"] == ["stock:doc:read"]


# 企业微信 ---------------------------------------------------------------------------------------


@pytest.mark.parametrize("change", ["conversation_reset", "turn_cancelled"])
async def test_personal_tools_stop_when_the_conversation_or_turn_ends_meanwhile(
    client, db_session, db_engine, app, change: str
) -> None:
    _, user, task = await wecom.setup(db_session, app)
    await wecom.bind(db_session, app, user)
    auth = await wecom.headers(app, task, user)
    with respx.mock(assert_all_called=False) as mock:
        upstream = mock.post(gateway.BASE_URL + "/doc/contents/get").mock(
            return_value=wecom.envelope({"name": "周报", "file_path": "正文"})
        )
        async with uncommitted(db_engine) as first:
            if change == "conversation_reset":
                await first.execute(update(ChatSession).values(relay_session_id=uuid.uuid4()))
            else:
                await first.scalar(select(ChatSession).with_for_update())
                await first.execute(
                    update(Task).where(Task.id == task.id).values(status="cancelled")
                )
            response, _ = await alongside(
                db_engine,
                first,
                sent(
                    client.post(
                        wecom.URL,
                        headers=auth,
                        json=wecom.call("doc.contents.get", {"docid": "d"}),
                    )
                ),
            )
    assert response.status_code == 403, response.text
    assert not upstream.called


async def test_each_answered_file_is_downloaded_once(client, db_session) -> None:
    """企业微信没收到应答会把同一条重推：只下载一次；另发一个文件要另外下载。"""
    bot, _, app, _ = await escalation_setup(client, db_session)
    await callbacks._ask(client, db_session, bot)
    path = f"/api/callbacks/wecom/{app.id}"
    for message_id, media_id in (("m-1", "a"), ("m-1", "a"), ("m-2", "b")):
        message = callbacks._message(
            MsgType="file", MediaId=media_id, Content=None, MsgId=message_id
        )
        pushed = await callbacks._push(client, path, message)
        assert pushed.status_code == 200, pushed.text
    downloads = await db_session.scalars(
        select(Task.payload).where(Task.kind == "escalation_media").order_by(Task.id)
    )
    assert [payload["media_id"] for payload in downloads] == ["a", "b"]


# 任务工具 ---------------------------------------------------------------------------------------


@pytest.mark.parametrize("change", ["cancelled", "reassigned"])
async def test_a_task_taken_away_meanwhile_takes_no_more_progress(
    client, db_session, db_engine, app, change: str
) -> None:
    bot, alice, _, row, _ = await work._setup(db_session)
    colleague = Bot(
        bot_key="colleague",
        name="同事",
        platform=bot.platform,
        created_by=bot.created_by,
        relay_server_id=bot.relay_server_id,
        model=bot.model,
        working_dir="/srv/colleague",
        credentials_enc="unused",
    )
    db_session.add(colleague)
    turn = await tasks.enqueue(
        db_session,
        tasks.NewTask(bot_id=bot.id, kind="chat", user_id=alice.id, session_key=f"work:{row.code}"),
    )
    turn.status = "running"
    await db_session.commit()
    token = work_tools.issue_capability(
        app.state.cipher, task_id=turn.id, bot_id=bot.id, actor_id=alice.id, kind="chat"
    )
    async with uncommitted(db_engine) as first:
        await first.execute(
            update(WorkTask)
            .where(WorkTask.id == row.id)
            .values(
                {"status": "cancelled"}
                if change == "cancelled"
                else {"assignee_bot_id": colleague.id}
            )
        )
        response, _ = await alongside(
            db_engine,
            first,
            sent(
                client.post(
                    work.URL,
                    json=work._call("update_task", {"detail": "已经查完一半"}),
                    headers={"Authorization": f"Bearer {token}"},
                )
            ),
        )
    value = json.loads(response.json()["result"]["content"][0]["text"])
    assert value["error"] == "not_in_task"
    noted = await db_session.scalars(
        select(WorkTaskEvent.kind).where(WorkTaskEvent.work_task_id == row.id)
    )
    assert "progress" not in set(noted)
