"""定时执行什么时候不推送：没有变化、接连失败；恢复、停用时各说一次。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.bus import tasks
from coreman.core.cron import quiet
from coreman.core.crypto import Cipher
from coreman.core.db.models import Bot, CronJob, CronRun, OutboxItem, User
from coreman.core.db.session import make_session_factory
from coreman.core.i18n.messages import msg
from coreman.runtime.scheduler.cron import recover_runs, run_tick
from coreman.runtime.worker.cron_handler import CronRunHandler
from tests.fakes import fake_relay as fr
from tests.integration.test_cron_handler import claim
from tests.integration.test_cron_scheduler import job
from tests.integration.worker_helpers import MASTER, build_ctx

FAILED = msg("cron_failed", name="日报", bot="销售", reason="{reason}").split("{reason}")[0]
SKIP = "def should_trigger(ctx):\n    return {'trigger': False, 'reason': 'nothing'}"


class Runs:
    """按真实入口一次次跑同一个任务。"""

    def __init__(self, engine: AsyncEngine, session: AsyncSession, row: CronJob) -> None:
        self.engine, self.session, self.row = engine, session, row
        self.factory = make_session_factory(engine)
        self.now = datetime.now(UTC)

    async def _due(self, manual: bool) -> Any:
        await self.session.refresh(self.row)
        # 同一个时间点只会入队一次。
        self.now += timedelta(seconds=1)
        if manual:
            self.row.force_run_at, self.row.force_run_by = self.now, self.row.created_by
        else:
            self.row.next_run_at = self.now
        await self.session.commit()
        await run_tick(self.factory, self.now)
        return await claim(self.session)

    async def __call__(
        self, reply: str | None, *, manual: bool = False, scenario: str = "relay_error"
    ) -> tuple[CronRun, list[str]]:
        """`reply` 为 None 是失败的一次。返回运行记录和这次新推送的内容。"""
        seen = set(await self.session.scalars(select(OutboxItem.id)))
        task = await self._due(manual)
        if reply is not None:
            fr.SCENARIOS["quiet"] = lambda: [fr._text(reply), fr.FINISH, fr.DONE]
        fake = fr.FakeRelay("quiet" if reply is not None else scenario)
        ctx = build_ctx(self.engine, task, relay_client_factory=lambda _: fake.client())
        await CronRunHandler().run(ctx)
        return await self._result(seen)

    async def lost(self) -> tuple[CronRun, list[str]]:
        seen = set(await self.session.scalars(select(OutboxItem.id)))
        task = await self._due(False)
        await tasks.finish(self.session, task.id, status="failed", error_code="gone")
        await self.session.commit()
        await recover_runs(self.factory, self.now, Cipher(MASTER))
        return await self._result(seen)

    async def _result(self, seen: set[int]) -> tuple[CronRun, list[str]]:
        run = await self.session.scalar(
            select(CronRun)
            .order_by(CronRun.id.desc())
            .limit(1)
            .execution_options(populate_existing=True)
        )
        assert run is not None
        return run, await self.pushed(seen)

    async def pushed(self, seen: set[int]) -> list[str]:
        items = await self.session.scalars(select(OutboxItem).order_by(OutboxItem.id))
        return [i.payload["markdown"] for i in items if i.id not in seen]

    async def a_day_later(self) -> None:
        """把已有的运行记录都推到一天前。"""
        for run in await self.session.scalars(select(CronRun)):
            run.finished_at = datetime.now(UTC) - timedelta(days=1)
        await self.session.commit()


@pytest.fixture
async def runs(db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: Any) -> Runs:
    monkeypatch.setattr(fr, "SCENARIOS", dict(fr.SCENARIOS))
    row = await job(db_session, datetime.now(UTC), target_chats=["test-group"], execution_mode="ai")
    return Runs(db_engine, db_session, row)


@pytest.mark.parametrize(
    "reply", ["CRON_NO_PUSH", " `CRON_NO_PUSH`\n", "CRON_NO_PUSH\n\nCRON_NO_PUSH"]
)
async def test_only_the_marker_is_recorded_and_not_sent(runs: Runs, reply: str) -> None:
    run, pushed = await runs(reply)
    assert pushed == []
    assert run.status == "success" and "CRON_NO_PUSH" in (run.reply or "")
    assert run.delivery == {"quiet": quiet.NOTHING}


@pytest.mark.parametrize(
    ("reply", "kept"),
    [
        ("库存少了 3 件\nCRON_NO_PUSH", "库存少了 3 件"),
        ("没有变化时我会回复 CRON_NO_PUSH", "没有变化时我会回复 CRON_NO_PUSH"),
        ("CRON_NO_PUSH\n但有一件要留意", "CRON_NO_PUSH\n但有一件要留意"),
    ],
)
async def test_text_around_the_marker_is_sent(runs: Runs, reply: str, kept: str) -> None:
    run, (text,) = await runs(reply)
    assert run.status == "success"
    assert text.endswith(f"\n\n{kept}" + msg("cron_push_footer"))


async def test_marker_does_not_hide_an_incomplete_run(runs: Runs) -> None:
    run, (text,) = await runs("CRON_NO_PUSH\nCRON_INCOMPLETE: 读不到库存")
    assert run.status == "incomplete"
    assert "读不到库存" in text and "CRON_NO_PUSH" not in text


async def test_manual_run_always_answers(runs: Runs) -> None:
    run, (text,) = await runs("CRON_NO_PUSH", manual=True)
    assert run.trigger_kind == "manual" and msg("cron_nothing_to_report") in text
    # 失败也一样：刚报过，手动再跑一次仍要告诉他。
    await runs(None)
    _, (again,) = await runs(None, manual=True)
    assert again.startswith(FAILED)


async def test_repeated_failures_are_told_once_a_day_then_recovery(runs: Runs) -> None:
    _, (first,) = await runs(None)
    assert first.startswith(FAILED) and first.endswith(msg("cron_failed_first"))
    for _ in range(2):
        run, pushed = await runs(None)
        assert pushed == [] and run.status == "failed" and run.error_message
        assert run.delivery == {"quiet": quiet.REPEATED}
    # 进程中断补的失败记录同样不逐次报。
    assert (await runs.lost())[1] == []
    await runs.a_day_later()
    _, (reminder,) = await runs(None)
    assert reminder.endswith(msg("cron_failed_again", count=5))
    _, (back,) = await runs("今天的日报")
    assert msg("cron_recovered_notice", count=5) + "今天的日报" in back
    # 恢复只说一次；再失败重新从头报。
    _, (normal,) = await runs("第二份日报")
    assert "已恢复" not in normal
    assert (await runs(None))[1][0].endswith(msg("cron_failed_first"))


async def test_recovery_is_told_even_with_nothing_to_report(runs: Runs) -> None:
    await runs(None)
    run, (text,) = await runs("CRON_NO_PUSH")
    assert text == msg("cron_recovered", name="日报", bot="销售", count=1)
    assert run.delivery["recovered"] == 1 and run.delivery["outbox_ids"]
    assert (await runs("CRON_NO_PUSH"))[1] == []


async def test_recovered_precheck_that_skips_is_told_once(runs: Runs) -> None:
    async def script(text: str | None) -> None:
        await runs.session.refresh(runs.row)
        runs.row.precheck_script = text
        await runs.session.commit()

    await script("not python(")
    run, (_,) = await runs("用不到")
    assert run.status == "failed_precheck"
    await script(SKIP)
    run, (text,) = await runs("用不到")
    assert run.status == "skipped"
    assert text == msg("cron_recovered", name="日报", bot="销售", count=1)
    assert (await runs("用不到"))[1] == []
    # 模型那一步失败的，执行前检查跳过说明不了已经恢复。
    await script(None)
    await runs(None)
    await script(SKIP)
    assert (await runs("用不到"))[1] == []


async def test_editing_the_job_starts_over(runs: Runs) -> None:
    await runs(None)
    assert (await runs(None))[1] == []
    await runs.session.refresh(runs.row)
    runs.row.prompt = "换个写法"
    await runs.session.commit()
    _, (text,) = await runs(None)
    assert text.endswith(msg("cron_failed_again", count=3))


async def test_failure_that_reached_nobody_is_not_counted_as_told(runs: Runs) -> None:
    # 只发给一个没有绑定身份的人：入不了队。
    stranger = User(login_name="stranger", display_name="stranger")
    runs.session.add(stranger)
    await runs.session.flush()
    await runs.session.refresh(runs.row)
    runs.row.target_chats, runs.row.target_users = [], [stranger.id]
    await runs.session.commit()
    for _ in range(2):
        run, pushed = await runs(None)
        assert pushed == [] and run.delivery["errors"] and "quiet" not in run.delivery


async def _expire(runs: Runs) -> list[str]:
    seen = set(await runs.session.scalars(select(OutboxItem.id)))
    await runs.session.refresh(runs.row)
    runs.row.expires_at = runs.now
    await runs.session.commit()
    await run_tick(runs.factory, runs.now)
    await runs.session.refresh(runs.row)
    assert not runs.row.enabled
    # 停用后不会再扫到它，也就不会再说第二次。
    await run_tick(runs.factory, runs.now)
    return await runs.pushed(seen)


async def test_stopping_while_failing_is_told_once(runs: Runs) -> None:
    await runs(None)
    await runs(None)
    assert await _expire(runs) == [msg("cron_stopped", name="日报", bot="销售", count=2)]


async def test_stopping_a_healthy_job_says_nothing(runs: Runs) -> None:
    await runs("今天的日报")
    assert await _expire(runs) == []


async def test_person_who_stops_it_is_not_told(runs: Runs) -> None:
    await runs(None)
    session, row = runs.session, runs.row
    await session.refresh(row)
    row.target_chats, creator = [], row.created_by
    row.target_users = [creator]
    await session.commit()
    seen = set(await session.scalars(select(OutboxItem.id)))
    bot = await session.get(Bot, row.bot_id)
    await quiet.tell_stopped(session, row, bot, runs.now, by=creator)
    assert await runs.pushed(seen) == []
    row.target_chats = ["test-group"]
    await quiet.tell_stopped(session, row, bot, runs.now, by=creator)
    assert await runs.pushed(seen) == [msg("cron_stopped", name="日报", bot="销售", count=1)]
