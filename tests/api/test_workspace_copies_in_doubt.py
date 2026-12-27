"""旧副本清理里拿不准、出意外的情况：不删目录、登记留着，一条出错不挡后面的。"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import event
from sqlalchemy.exc import OperationalError

from coreman.core.bots import stale_copies
from coreman.core.db.models import RuntimeNode, WorkspaceCopy
from coreman.core.db.session import make_session_factory
from coreman.core.timeutils import utcnow
from tests.api.test_workspace_copies import (  # noqa: F401  stage 是夹具
    copies,
    stage,
    switch,
    tick,
)
from tests.fakes.runtime_node import add_node_relay

NOTHING = {"slimmed": 0, "removed": 0, "retry": 0, "checked": 0}


async def two_left_behind(client, db_session, stage) -> None:  # noqa: F811
    """先后离开两处目录：先是 source_dir，再是 target_dir。"""
    await switch(client, db_session, stage, stage.target)
    await switch(client, db_session, stage, stage.old, directory=stage.src_root / "beside")


def crash_on(monkeypatch, stage, directory) -> None:  # noqa: F811
    """清理 `directory` 时抛出没料到的异常。"""

    async def call(relay, cipher, operation, payload=None):
        if (payload or {}).get("working_dir") == str(directory):
            raise RuntimeError("unexpected")
        return await stage.call(relay, cipher, operation, payload)

    monkeypatch.setattr(stale_copies, "call_agent", call)


async def test_an_unexpected_error_postpones_that_copy_and_goes_on_with_the_next(
    client,
    db_session,
    db_engine,
    stage,  # noqa: F811
    monkeypatch,
):
    """出错的那条不推后就一直占着队头，几条坏的能让所有节点的清理停下来。"""
    await two_left_behind(client, db_session, stage)
    crash_on(monkeypatch, stage, stage.source_dir)
    factory, now = make_session_factory(db_engine), utcnow() + timedelta(days=8)

    assert (await stale_copies.tick(factory, stage.cipher, now)) == {**NOTHING, "slimmed": 1}

    rows = {row.working_dir: row for row in await copies(db_session)}
    bad, good = rows[str(stage.source_dir)], rows[str(stage.target_dir)]
    assert (bad.stage, bad.attempts, bad.error_code) == ("full", 1, "unexpected")
    assert bad.next_attempt_at == now + stale_copies.BACKOFF_MAX
    assert (stage.source_dir / "notes.txt").exists()
    assert good.stage == "slim" and not (stage.target_dir / "notes.txt").exists()

    # 毛病没了，到时间照常清理。
    monkeypatch.setattr(stale_copies, "call_agent", stage.call)
    assert (await stale_copies.tick(factory, stage.cipher, now)) == NOTHING
    later = now + stale_copies.BACKOFF_MAX
    assert (await stale_copies.tick(factory, stage.cipher, later))["slimmed"] == 1


async def test_an_unexpected_error_while_probing_postpones_only_that_report(
    client,
    db_session,
    db_engine,
    stage,  # noqa: F811
    monkeypatch,
):
    """节点报上来、等着探测的也一样：探测出了意外的那条推后，另一条照常探完。"""
    await switch(client, db_session, stage, stage.target)
    odd, fine = (str(stage.src_root / name) for name in ("odd", "fine"))
    items = [{"working_dir": path, "bot_id": stage.bot.id, "bytes": 1} for path in (odd, fine)]
    await stale_copies.report_found(db_session, stage.old, items)
    await db_session.commit()

    async def same(bot, current, relay, working_dir, cipher):
        if working_dir == odd:
            raise RuntimeError("unexpected")
        return False

    monkeypatch.setattr(stale_copies, "_same_directory", same)
    now = utcnow()

    counts = await stale_copies.tick(make_session_factory(db_engine), stage.cipher, now)

    assert counts == {**NOTHING, "checked": 1}
    rows = {row.working_dir: row for row in await copies(db_session)}
    assert (rows[odd].stage, rows[odd].attempts, rows[odd].error_code) == ("found", 1, "unexpected")
    assert rows[odd].next_attempt_at == now + stale_copies.BACKOFF_MAX
    assert (rows[fine].attempts, rows[fine].error_code) == (0, None)


async def test_failing_to_postpone_still_goes_on_with_the_next(
    client,
    db_session,
    db_engine,
    stage,  # noqa: F811
    monkeypatch,
):
    await two_left_behind(client, db_session, stage)
    crash_on(monkeypatch, stage, stage.source_dir)

    def lost(conn, cursor, statement, parameters, context, executemany):
        if statement.startswith("UPDATE workspace_copies") and "unexpected" in parameters:
            raise OperationalError(statement, {}, Exception("connection lost"))

    event.listen(db_engine.sync_engine, "before_cursor_execute", lost)
    try:
        counts = await tick(db_engine, stage, timedelta(days=8))
    finally:
        event.remove(db_engine.sync_engine, "before_cursor_execute", lost)

    assert counts == {**NOTHING, "slimmed": 1}
    attempts = {row.working_dir: row.attempts for row in await copies(db_session)}
    assert attempts == {str(stage.source_dir): 0, str(stage.target_dir): 0}


async def test_an_employee_without_an_instance_keeps_every_copy(
    client,
    db_session,
    db_engine,
    stage,  # noqa: F811
):
    """员工现在没绑实例：说不清他的内容在哪一份里，到期也不动，等他绑回来再处理。"""
    await switch(client, db_session, stage, stage.target)
    stage.bot.relay_server_id = None
    await db_session.commit()
    stage.calls.clear()

    counts = await tick(db_engine, stage, timedelta(days=40))

    assert counts == {**NOTHING, "retry": 1} and stage.calls == []
    assert (stage.source_dir / "notes.txt").exists()
    (row,) = await copies(db_session)
    assert (row.attempts, row.error_code) == (1, "bot_unbound")

    stage.bot.relay_server_id = stage.target.id
    await db_session.commit()
    assert (await tick(db_engine, stage, timedelta(days=42)))["removed"] == 1


@pytest.mark.parametrize(
    ("answer", "reason"),
    [
        ({}, "bad_node_answer"),
        ({"done": "yes"}, "bad_node_answer"),
        ({"done": False}, "bad_node_answer"),
        ({"done": False, "reason": 7}, "bad_node_answer"),
        ({"done": False, "reason": "too_large"}, "too_large"),
    ],
    ids=["empty", "not_a_bool", "no_reason", "odd_reason", "too_large"],
)
async def test_a_copy_the_node_did_not_clean_stays_registered(
    client,
    db_session,
    db_engine,
    stage,  # noqa: F811
    monkeypatch,
    answer,
    reason,
):
    """节点答得不对、或说这次没动：不能当成清掉了，登记没了目录就一直占着盘。"""
    await switch(client, db_session, stage, stage.target)

    async def call(relay, cipher, operation, payload=None):
        if operation == "workspace-retire":
            return {"success": True, **answer}
        return await stage.call(relay, cipher, operation, payload)

    monkeypatch.setattr(stale_copies, "call_agent", call)
    now = utcnow() + timedelta(days=40)

    counts = await stale_copies.tick(make_session_factory(db_engine), stage.cipher, now)

    assert counts == {**NOTHING, "retry": 1}
    (row,) = await copies(db_session)
    assert (row.stage, row.attempts, row.error_code) == ("full", 1, reason)
    assert row.next_attempt_at == now + timedelta(hours=1)


async def test_a_copy_with_another_workspace_inside_waits_until_that_one_is_gone(
    client,
    db_session,
    db_engine,
    stage,  # noqa: F811
):
    """旧副本里面有平台不知道的另一份工作目录：节点不动它，登记留着稍后再看。"""
    await switch(client, db_session, stage, stage.target)
    inner = stage.source_dir / "inner"
    inner.mkdir()
    (inner / ".coreman-workspace.json").write_text('{"bot_id": "someone-else"}')

    assert (await tick(db_engine, stage, timedelta(days=40)))["retry"] == 1

    assert (stage.source_dir / "notes.txt").exists() and inner.exists()
    (row,) = await copies(db_session)
    assert (row.attempts, row.error_code) == (1, "nested_workspace")

    (inner / ".coreman-workspace.json").unlink()
    assert (await tick(db_engine, stage, timedelta(days=41)))["removed"] == 1
    assert not stage.source_dir.exists() and await copies(db_session) == []


async def test_a_directory_taken_over_just_before_cleaning_is_not_touched(
    client,
    db_session,
    db_engine,
    stage,  # noqa: F811
    monkeypatch,
):
    """平台刚核对完归属、还没动手，目录换了主人：节点说不是他的，登记作废，目录不动。"""
    await switch(client, db_session, stage, stage.target)

    async def call(relay, cipher, operation, payload=None):
        if operation == "workspace-retire":
            marker = stage.source_dir / ".coreman-workspace.json"
            marker.write_text('{"bot_id": "someone-else"}')
        return await stage.call(relay, cipher, operation, payload)

    monkeypatch.setattr(stale_copies, "call_agent", call)

    assert await tick(db_engine, stage, timedelta(days=40)) == NOTHING

    assert (stage.old.id, "workspace-retire") in stage.calls
    assert (stage.source_dir / "notes.txt").exists()
    assert await copies(db_session) == []


async def test_a_slimmed_copy_is_left_alone_until_it_is_due_for_removal(
    client,
    db_session,
    db_engine,
    stage,  # noqa: F811
):
    """已经瘦过身的提前轮到了：不再让节点瘦一遍，等到删除的期限。"""
    await switch(client, db_session, stage, stage.target)
    assert (await tick(db_engine, stage, timedelta(days=8)))["slimmed"] == 1
    (row,) = await copies(db_session)
    row.next_attempt_at = utcnow()
    await db_session.commit()
    stage.calls.clear()

    assert await tick(db_engine, stage, timedelta(days=9)) == NOTHING

    assert stage.calls == []
    (row,) = await copies(db_session)
    assert row.stage == "slim" and row.next_attempt_at == row.left_at + stale_copies.REMOVE_AFTER


@pytest.mark.parametrize("reported_first", [True, False])
async def test_a_reported_copy_gives_way_to_the_one_with_a_leave_time(
    db_session,
    stage,  # noqa: F811
    reported_first,
):
    """同一份目录节点报过、平台又登记过离开时间，不论谁先：留平台登记的，那条才知道何时清理。"""
    node = await db_session.get(RuntimeNode, stage.old.runtime_node_id)
    sibling = await add_node_relay(db_session, provider="codex", node=node)
    stray, now = str(stage.src_root / "left-behind"), utcnow()
    earlier, later = now - timedelta(hours=2), now - timedelta(hours=1)
    shared: dict[str, Any] = {"bot_id": stage.bot.id, "working_dir": stray}
    db_session.add_all(
        [
            WorkspaceCopy(
                **shared,
                relay_server_id=sibling.id,
                stage="found",
                source="node",
                created_at=earlier if reported_first else later,
            ),
            WorkspaceCopy(
                **shared,
                relay_server_id=stage.old.id,
                stage="full",
                left_at=now - timedelta(hours=1),
                next_attempt_at=now + timedelta(days=7),
                created_at=later if reported_first else earlier,
            ),
        ]
    )
    await db_session.commit()

    await stale_copies.report_found(
        db_session, sibling, [{"working_dir": stray, "bot_id": stage.bot.id, "bytes": 9}]
    )
    await db_session.commit()

    (row,) = await copies(db_session)
    assert (row.relay_server_id, row.stage, row.source) == (stage.old.id, "full", "switch")
    assert row.size_bytes == 9 and row.left_at is not None


async def test_a_reported_copy_in_use_again_is_no_longer_listed(
    db_session,
    stage,  # noqa: F811
):
    """报上来等确认的目录又有员工用上了：节点还在报也不再列给管理员，免得他确认清理。"""
    stray = str(stage.src_root / "left-behind")
    item = {"working_dir": stray, "bot_id": stage.bot.id, "bytes": 9}
    await stale_copies.report_found(db_session, stage.old, [item])
    await db_session.commit()
    assert [row.working_dir for row in await copies(db_session)] == [stray]

    stage.bot.working_dir = stray
    await db_session.commit()
    await stale_copies.report_found(db_session, stage.old, [item])
    await db_session.commit()

    assert await copies(db_session) == []
