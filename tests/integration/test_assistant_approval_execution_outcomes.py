"""批准（或在确认卡上点了确认）之后，执行出了岔子时各项的结局怎么记、怎么告诉助理：

授权失效、意外异常、升级后参数过不了校验、合单里前面已发出而后面失败、发出后提交失败、
合单执行卡住后的收口。
"""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.assistants import keys
from coreman.core.assistants.approvals import batch, execute, service, tower
from coreman.core.assistants.kinds import APPROVAL_EXECUTE_KIND, APPROVAL_RESULT_KIND
from coreman.core.crypto import Cipher
from coreman.core.db.models import AssistantApproval, Bot, FeishuPersonalGrant, Task
from coreman.core.db.session import make_session_factory
from coreman.core.feishu_personal import endpoints
from coreman.core.feishu_personal.service import PersonalError
from coreman.core.timeutils import utcnow
from tests.integration.approval_helpers import (
    CFG,
    FakeFeishu,
    FakeTower,
    assistant_turn,
    decided,
    install,
    pending,
    queued,
    reply,
)
from tests.integration.test_assistant_write_batches import (
    away,
    body_text,
    click,
    last_update,
    present,
    press,
    release,
    resumed,
    second_reply,
    stage,
    staged_and_sent,
    state_of,
    submitted,
)
from tests.integration.worker_helpers import MASTER

pytestmark = pytest.mark.usefixtures("assistant_master", "runtime_settings")


@pytest.fixture(autouse=True)
def tower_configured(monkeypatch: pytest.MonkeyPatch) -> None:
    """部署配好了审批系统：本轮结束时合并提交读的是部署配置。"""
    monkeypatch.setattr(tower, "config", lambda settings, target=tower.TARGET: CFG)


def third_reply() -> dict[str, Any]:
    return {**reply(), "text": "合同我也一起带上。", "uuid": "u3"}


class BreaksAt(FakeFeishu):
    """第 `at` 次写时抛 `error`（飞书没有收到），其余照常。"""

    def __init__(self, at: int, error: Exception) -> None:
        super().__init__()
        self.at, self.error, self.attempts = at, error, 0

    async def __call__(
        self, session: Any, cipher: Any, scope: Any, method: str, path: str, **kw: Any
    ) -> dict[str, Any]:
        endpoint = endpoints.match(method, path)
        assert endpoint is not None
        if endpoint.kind != "read":
            self.attempts += 1
            if self.attempts == self.at:
                raise self.error
        return await super().__call__(session, cipher, scope, method, path, **kw)


async def approved_one(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, feishu: FakeFeishu | None = None
) -> tuple[AssistantApproval, Task, FakeFeishu, FakeTower]:
    """一张单独成单、已批准的回复，以及排下的执行任务。"""
    feishu, fake = install(monkeypatch, feishu)
    _, _, scope = await assistant_turn(session)
    row = await pending(session, scope)
    await decided(session, row)
    (job,) = await queued(session, APPROVAL_EXECUTE_KIND)
    return row, job, feishu, fake


async def run(engine: AsyncEngine, row: AssistantApproval, job: Task) -> str:
    return await execute.run(make_session_factory(engine), Cipher(MASTER), row.id, job, CFG)


async def reload(session: AsyncSession, row: AssistantApproval) -> AssistantApproval:
    found = await session.get(AssistantApproval, row.id, populate_existing=True)
    assert found is not None
    return found


async def results(session: AsyncSession) -> list[dict[str, Any]]:
    return [dict(task.payload) for task in await queued(session, APPROVAL_RESULT_KIND)]


# 授权失效 ----------------------------------------------------------------------------------


@pytest.mark.parametrize("change", [{"status": "revoked"}, {"token_enc": None}])
async def test_confirming_after_the_authorization_lapsed_explains_and_runs_nothing(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    change: dict[str, Any],
) -> None:
    """卡片还有效、授权却没了：整批不执行，卡片改成说明，助理也知道原因。"""
    bot, scope, state, feishu, _ = await staged_and_sent(db_session, db_engine, monkeypatch)
    grant = await db_session.get(FeishuPersonalGrant, (bot.id, scope.user_id))
    assert grant is not None
    for name, value in change.items():
        setattr(grant, name, value)
    await db_session.commit()
    pressed = await press(db_session, bot, scope.task, state.id)
    assert await click(db_session, db_engine, pressed) == "assistant_write_refused"
    assert feishu.writes == []
    shown = body_text(await last_update(db_session))
    assert "授权已不能执行" in shown and "authorization_required" in shown
    assert "整批都没有执行" in shown
    note = await resumed(db_session, state)
    assert note is not None and "授权已不能执行" in note and "authorization_required" in note
    assert (await state_of(db_session)).status == "submitted"


# 意外异常、参数过不了校验 --------------------------------------------------------------------


async def test_an_unexpected_error_still_closes_the_approval(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    broken = BreaksAt(1, RuntimeError("内部细节不外传"))
    row, job, feishu, fake = await approved_one(db_session, monkeypatch, broken)
    assert await run(db_engine, row, job) == "failed"
    row = await reload(db_session, row)
    assert (row.status, row.error_code) == ("failed", "execution_error")
    # 只记类型，不记异常里的文字。
    assert row.result_enc == {
        "results": {"done": [], "failure": {"error": "execution_error", "type": "RuntimeError"}}
    }
    assert feishu.writes == []
    assert fake.reported == [(row.approval_id, "failed", "execution_error")]
    assert [one["status"] for one in await results(db_session)] == ["failed"]


async def test_an_unexpected_error_on_a_confirmed_card_is_shown_as_a_failure(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    install(monkeypatch, BreaksAt(1, RuntimeError("boom")))
    bot, _, scope = await present(db_session)
    await stage(db_session, scope, reply())
    assert await release(db_engine, scope) == batch.CARD
    state = await state_of(db_session)
    pressed = await press(db_session, bot, scope.task, state.id)
    assert await click(db_session, db_engine, pressed) == "assistant_write_failed"
    assert "❌ 1. " in body_text(await last_update(db_session))
    note = await resumed(db_session, state)
    assert note is not None and "execution_error" in note and "不要自行重试" in note


async def test_a_draft_the_upgraded_tool_no_longer_accepts_fails_with_that_reason(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """等审批的这几天里平台升级，工具多了一个必填参数：旧草稿不发出去，原因写清楚。"""
    row, job, feishu, fake = await approved_one(db_session, monkeypatch)
    tool = execute.PERSONAL_TOOLS["feishu_reply_message"]

    class Upgraded(tool.args):  # type: ignore[name-defined,misc]
        audience: str

    monkeypatch.setitem(
        execute.PERSONAL_TOOLS, "feishu_reply_message", replace(tool, args=Upgraded)
    )
    assert await run(db_engine, row, job) == "failed"
    row = await reload(db_session, row)
    assert (row.status, row.error_code) == ("failed", "invalid_tool_or_arguments")
    assert feishu.writes == []
    assert fake.reported == [(row.approval_id, "failed", "invalid_tool_or_arguments")]


# 前面已发出、后面失败 ------------------------------------------------------------------------


async def test_items_already_sent_stay_executed_when_a_later_one_fails(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """合单第一条已经发给对方、第二条失败：第一条仍是「已执行」，助理再起草同一句会被拦下。"""
    broken = BreaksAt(2, PersonalError("feishu_request_failed", upstream_code=230001))
    feishu, fake = install(monkeypatch, broken)
    _, _, scope = await away(db_session)
    await stage(db_session, scope, reply(), second_reply(), third_reply())
    assert await release(db_engine, scope) == batch.TOWER
    rows = await batch_rows(db_session)
    head = rows[0]
    await decided(db_session, head)
    (job,) = await queued(db_session, APPROVAL_EXECUTE_KIND)
    assert await run(db_engine, head, job) == "settled"
    first, second, third = await service.members(db_session, head, lock=False)
    assert (first.status, first.error_code) == ("executed", None)
    assert first.executed_at is not None
    assert first.result_enc["results"][0]["message_id"] == "om_sent_1"
    assert (second.status, second.error_code) == ("failed", "feishu_request_failed")
    assert (third.status, third.error_code) == ("failed", service.SKIPPED)
    # 飞书只收到第一条；第三条没有再试。
    assert [body["uuid"] for _, _, body in feishu.writes] == ["u1"] and broken.attempts == 2
    assert fake.reported == [(head.approval_id, "failed", "feishu_request_failed")]
    assert len(await results(db_session)) == 1
    text_ = service.batch_text([first, second, third])
    assert text_.count("已批准，平台已按提交时的参数原样执行") == 1
    # 换一轮又起草第一条的同一句：认得出已经发过，不会再给对方发一遍。
    (again,) = await stage(db_session, scope, reply())
    assert again["status"] == "already_executed" and again["approval_id"] == str(first.id)


async def batch_rows(session: AsyncSession) -> list[AssistantApproval]:
    head = await session.scalar(
        select(AssistantApproval).where(AssistantApproval.id == AssistantApproval.batch_id)
    )
    assert head is not None
    return await service.members(session, head, lock=False)


async def test_a_card_says_which_items_went_out_before_the_failure(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    broken = BreaksAt(2, PersonalError("feishu_request_failed", upstream_code=230001))
    install(monkeypatch, broken)
    bot, _, scope = await present(db_session)
    await stage(db_session, scope, reply(), second_reply(), third_reply())
    assert await release(db_engine, scope) == batch.CARD
    state = await state_of(db_session)
    pressed = await press(db_session, bot, scope.task, state.id)
    assert await click(db_session, db_engine, pressed) == "assistant_write_failed"
    marks = [line[0] for line in body_text(await last_update(db_session)).split("\n")[1:]]
    assert marks == ["✅", "❌", "⏸"]
    assert [body["uuid"] for _, _, body in broken.writes] == ["u1"] and broken.attempts == 2
    note = await resumed(db_session, state)
    assert note is not None
    one, two, three = (note.index(f"\n{n}. ") for n in (1, 2, 3))
    assert "：成功" in note[one:two] and "om_sent_1" in note[one:two]
    assert "：失败" in note[two:three] and "feishu_request_failed" in note[two:three]
    assert "未执行" in note[three:]


# 发出之后本地提交失败 ------------------------------------------------------------------------


class CommitBreaks(FakeFeishu):
    """飞书收下了这次写，但调用它的那个会话随后提交时数据库出错。"""

    async def __call__(
        self, session: Any, cipher: Any, scope: Any, method: str, path: str, **kw: Any
    ) -> dict[str, Any]:
        before = len(self.writes)
        out = await super().__call__(session, cipher, scope, method, path, **kw)
        if len(self.writes) > before:

            async def commit() -> None:
                await session.execute(text("SELECT 1 / 0"))

            session.commit = commit
        return out


async def test_a_message_that_went_out_is_executed_even_if_saving_afterwards_fails(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """消息已经发出，执行那个会话保存授权状态时失败：单照样按已执行收口，不留到超时才关。"""
    row, job, feishu, fake = await approved_one(db_session, monkeypatch, CommitBreaks())
    assert await run(db_engine, row, job) == "executed"
    row = await reload(db_session, row)
    assert (row.status, row.error_code) == ("executed", None)
    assert row.result_enc["results"][0]["message_id"] == "om_sent_1"
    assert len(feishu.writes) == 1
    assert fake.reported == [(row.approval_id, "executed", None)]
    assert [one["status"] for one in await results(db_session)] == ["executed"]


# 合单执行卡住后的收口 ------------------------------------------------------------------------


async def approved_batch(
    session: AsyncSession, engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch, *, minutes: int
) -> tuple[AssistantApproval, Task, FakeFeishu, FakeTower, Bot]:
    """一张两项的合单，`minutes` 分钟前批准；返回第一项与挂在它上面的执行任务。"""
    rows, feishu, fake, scope = await submitted(session, engine, monkeypatch)
    await decided(session, rows[0])
    for row in await service.members(session, rows[0], lock=False):
        row.decided_at = utcnow() - timedelta(minutes=minutes)
    await session.commit()
    (job,) = await queued(session, APPROVAL_EXECUTE_KIND)
    bot = await session.get(Bot, scope.bot.id)
    assert bot is not None
    return rows[0], job, feishu, fake, bot


async def lose(session: AsyncSession, job: Task) -> None:
    """执行任务已经失败，没有人会再来执行。"""
    await session.execute(text("UPDATE tasks SET status = 'failed' WHERE id = :id"), {"id": job.id})
    await session.commit()


async def outcome(session: AsyncSession, head: AssistantApproval) -> list[tuple[str, str | None]]:
    rows = await service.members(session, head, lock=False)
    return [(row.status, row.error_code) for row in rows]


async def test_a_batch_whose_task_is_still_queued_is_left_alone(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """执行任务只挂在第一项上：还在排队时，其余各项也算有人管，整张单都不提前关。"""
    head, _, _, fake, _ = await approved_batch(db_session, db_engine, monkeypatch, minutes=16)
    assert await execute.recover_stuck(db_session, utcnow(), CFG) == 0
    await db_session.commit()
    assert await outcome(db_session, head) == [("approved", None)] * 2
    assert fake.reported == [] and await results(db_session) == []


async def test_a_batch_whose_task_died_is_closed_as_a_whole_and_told_once(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    head, job, feishu, fake, _ = await approved_batch(
        db_session, db_engine, monkeypatch, minutes=16
    )
    await lose(db_session, job)
    assert await execute.recover_stuck(db_session, utcnow(), CFG) == 2
    await db_session.commit()
    assert await outcome(db_session, head) == [("failed", "execution_not_started")] * 2
    assert fake.reported == [(head.approval_id, "failed", "execution_not_started")]
    (told,) = await results(db_session)
    assert (told["approval_id"], told["status"]) == (str(head.id), "settled")
    assert feishu.writes == []


async def test_a_stuck_batch_missing_its_first_item_is_still_told_as_the_same_approval(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """第一项已经单独撤回、只剩后面的卡住：结果仍按整张单（第一项的编号）投回，撤回的不动。"""
    head, job, _, _, _ = await approved_batch(db_session, db_engine, monkeypatch, minutes=16)
    await db_session.execute(
        text("UPDATE assistant_approvals SET status = 'withdrawn' WHERE id = :id"), {"id": head.id}
    )
    await lose(db_session, job)
    assert await execute.recover_stuck(db_session, utcnow(), CFG) == 1
    await db_session.commit()
    assert await outcome(db_session, head) == [
        ("withdrawn", None),
        ("failed", "execution_not_started"),
    ]
    (told,) = await results(db_session)
    assert (told["approval_id"], told["status"]) == (str(head.id), "settled")


@pytest.mark.parametrize("reason", ["assistant_inactive", "content_locked"])
async def test_a_stuck_batch_of_a_stopped_assistant_is_closed_without_a_turn(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, reason: str
) -> None:
    """助理已停用，或所有者的数据密钥已销毁：关掉整张单并上报，但没有会话可以投回。"""
    head, job, _, fake, bot = await approved_batch(db_session, db_engine, monkeypatch, minutes=16)
    if reason == "assistant_inactive":
        bot.enabled = False
    else:
        assert bot.owner_id is not None
        await keys.destroy_key(db_session, bot.owner_id)
    await lose(db_session, job)
    assert await execute.recover_stuck(db_session, utcnow(), CFG) == 2
    await db_session.commit()
    found = await db_session.execute(
        text("SELECT DISTINCT status, error_code FROM assistant_approvals WHERE batch_id = :id"),
        {"id": head.id},
    )
    assert [tuple(row) for row in found] == [("failed", reason)]
    assert fake.reported == [(head.approval_id, "failed", reason)]
    turns = await db_session.scalar(
        text("SELECT count(*) FROM tasks WHERE kind = :kind"), {"kind": APPROVAL_RESULT_KIND}
    )
    assert turns == 0
