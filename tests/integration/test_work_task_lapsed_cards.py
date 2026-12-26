"""过期的卡交回员工之前再看一眼：他刚重新打开、有一轮在跑、后来又发了一张的都不打断；没送到的说清楚。"""

from __future__ import annotations

import asyncio
from datetime import timedelta

import pytest
from sqlalchemy import select, text

from coreman.core.cloud_proxy.confirm import KIND as CLOUD_KIND
from coreman.core.db.models import CredentialRequest, InteractionState, OutboxItem, Task
from coreman.core.db.session import make_session_factory
from coreman.core.systems_catalog import confirm
from coreman.core.timeutils import utcnow
from coreman.core.work_tasks import execute, expiry
from tests.integration.test_work_task_github_hooks import _latest_turn, _turns
from tests.integration.test_work_task_group_create import BASE
from tests.integration.test_work_task_people import (
    HOUR,
    _comment,
    _employee,
    _events,
    _expiry,
    _lapses,
    _parked,
    _staged,
)
from tests.integration.test_work_task_waits import (  # noqa: F401 整个文件都当作开了 webhook
    _ends,
    _opens,
    _webhook_on,
)


async def _expired(s, card: InteractionState) -> None:
    """到期了，清理任务已标成过期；卡上有「重新发起」，还没交回员工。"""
    card.expires_at = utcnow() - timedelta(seconds=1)
    await s.db.commit()
    await confirm.sweep(s.db, utcnow())
    await s.db.commit()
    assert card.status == "expired" and confirm.resendable(card, utcnow())


def _form(s, turn: Task) -> CredentialRequest:
    """这一轮请 alice 填一份凭证。"""
    return CredentialRequest(
        origin_task_id=turn.id,
        user_id=s.alice.id,
        bot_id=s.lead.id,
        origin_kind="chat",
        origin_chat_id=f"work:{s.row.code}",
        origin_chat_type="single",
        fields=[{"key": "API_KEY", "label": "k", "secret": True}],
        expires_at=utcnow() + HOUR,
    )


async def _told_off(s) -> list[str]:
    """写着「已告诉 AI 员工」的卡片更新：交回之后就不能再重新发起了。"""
    cards = await s.db.scalars(
        select(OutboxItem.payload["card"].astext).where(OutboxItem.kind == "card_update")
    )
    return [card for card in cards if "已告诉 AI 员工" in card]


async def _waits_on_a_lock(probe, running: asyncio.Task) -> bool:
    """等到 `running` 卡在行锁上；它没卡住就跑完了的返回 False。"""
    for _ in range(1000):
        if running.done():
            return False
        if await probe.scalar(
            text(
                "SELECT count(*) FROM pg_stat_activity"
                " WHERE datname = current_database() AND wait_event_type = 'Lock'"
            )
        ):
            return True
        await probe.rollback()
        await asyncio.sleep(0.01)
    return False


async def test_a_card_he_is_reopening_right_now_is_not_handed_back(
    db_session, db_engine, monkeypatch
):
    """扫描看到时还是过期的，他正在点「重新发起」、还没提交：等他那边写完再看，是新卡就不动。"""
    s = await _employee(db_session, monkeypatch)
    card = await _parked(s, "write_card")
    await _expired(s, card)
    factory = make_session_factory(db_engine)
    async with factory() as scanning, factory() as probe:
        assert await confirm.resend(
            s.db,
            card,
            {"card": 2},
            utcnow(),
            dedupe_key="reopened",
            chat_id="oc_alice",
            message_id="om_card",
        )
        await s.db.flush()
        scan = asyncio.create_task(expiry.tick(scanning, utcnow(), BASE))
        waited = await _waits_on_a_lock(probe, scan)
        await s.db.commit()
        assert await scan == 0 and waited, "扫描没有等他那边写完"
    await s.db.refresh(s.row)
    await s.db.refresh(card)
    assert card.status == "open" and await _turns(s.db, s.row) == []
    assert s.row.waiting_on["write_card"] and await _events(s, "expired") == []
    assert await _told_off(s) == []


async def test_a_form_that_runs_out_while_its_turn_is_still_going_adds_no_second_turn(
    db_session, monkeypatch
):
    """发表单的那一轮跑得久、还没结束表单就过期了：不另排一轮，等它结束再交回。"""
    s = await _employee(db_session, monkeypatch)
    form = _form(s, s.turn)
    s.db.add(form)
    await s.db.flush()
    assert await _lapses(s, form) == 0 and form.status == "expired"
    assert await _turns(s.db, s.row) == [] and await _events(s, "expired") == []
    await _ends(s, s.turn, "还缺：alice 填一下接口密钥")
    assert await _expiry(s) == 1
    (turn,) = await _turns(s.db, s.row)
    assert "alice没有在时限内处理凭证表单" in turn.payload["work_note"]


async def test_a_lapsed_card_can_still_be_reopened_while_a_turn_is_queued(db_session, monkeypatch):
    """他说了句话、那一轮排着跑着：卡先不作废，他还能点「重新发起」；那一轮结束了再处理。"""
    s = await _employee(db_session, monkeypatch)
    card = await _parked(s, "write_card")
    assert await _comment(s, "进度怎么样了")
    (turn,) = await _turns(s.db, s.row)
    assert await _lapses(s, card) == 0  # 排着
    await _opens(s, turn)
    assert await _expiry(s) == 0  # 跑着
    await s.db.refresh(card)
    assert confirm.resendable(card, utcnow()) and await _told_off(s) == []
    assert await _turns(s.db, s.row) == [] and await _events(s, "expired") == []
    await _ends(s, turn, "还在等她确认。")
    await _expiry(s)
    await s.db.refresh(card)
    assert len(await _events(s, "expired")) == 1
    assert not confirm.resendable(card, utcnow()) and len(await _told_off(s)) == 1


async def test_a_card_that_never_reached_him_is_not_called_ignored(db_session, monkeypatch):
    """平台拒收、作废了的确认卡：交回时说没送到他那里，不说他没处理。"""
    s = await _employee(db_session, monkeypatch)
    card = _staged(s, s.turn, CLOUD_KIND)
    await s.db.flush()
    await _ends(s, s.turn, "提交了，等她确认。")
    await confirm.send_card(s.db, card, {"card": 1}, now=utcnow())
    await s.db.flush()
    sent = await s.db.scalar(
        select(OutboxItem).where(OutboxItem.dedupe_key == card.state["card_key"])
    )
    sent.status, sent.last_error = "failed", "230013: Bot has NO availability to this user."
    await s.db.commit()
    assert await confirm.undelivered(s.db, utcnow()) == 1
    await s.db.commit()
    assert await _expiry(s) == 1
    (turn,) = await _turns(s.db, s.row)
    note = turn.payload["work_note"]
    assert "发给alice的写操作确认卡没能送到他那里，已经作废，没有执行" in note
    assert "没有在时限内处理" not in note
    # 他没见过这张卡：不发「已过期」，这一批照旧是作废的，不改成过期。
    assert await _told_off(s) == []
    await s.db.refresh(card)
    assert card.status == "cancelled"


async def test_a_lapsed_card_is_left_alone_while_the_task_waits_to_retry(db_session, monkeypatch):
    """断了、约好过一会儿自动接着做：还没有排着的一轮，卡也先不作废。"""
    s = await _employee(db_session, monkeypatch)
    card = await _parked(s, "write_card")
    parked = dict(s.row.waiting_on)
    s.row.waiting_on = {"kind": "retry", "reason": "relay", "human_text": "一分钟后自动接着做"}
    assert await _lapses(s, card) == 0
    await s.db.refresh(card)
    assert confirm.resendable(card, utcnow()) and await _events(s, "expired") == []
    # 接着做完那一轮、又停下等这张卡：这时才交回。
    s.row.waiting_on = parked
    await s.db.commit()
    assert await _expiry(s) == 1


async def test_a_card_he_turned_down_is_not_reported_as_undelivered(db_session, monkeypatch):
    """他自己点了取消的：有答复，不算没人处理，也不说没送到。"""
    s = await _employee(db_session, monkeypatch)
    card = await _parked(s, "write_card")
    card.status = "cancelled"
    await s.db.commit()
    assert await _expiry(s) == 0
    assert await _events(s, "expired") == [] and await _turns(s.db, s.row) == []


@pytest.mark.parametrize("open_card", ["write_card", "form"])
async def test_an_open_card_of_another_task_does_not_hold_this_one_back(
    db_session, monkeypatch, open_card
):
    s = await _employee(db_session, monkeypatch)
    card = await _parked(s, "write_card")
    elsewhere = await _latest_turn(s.db, s.root)
    if open_card == "write_card":
        _staged(s, elsewhere, expires_at=utcnow() + HOUR)
    else:
        s.db.add(_form(s, elsewhere))
    assert await _lapses(s, card) == 1
    (turn,) = await _turns(s.db, s.row)
    assert "没有在时限内处理写操作确认卡" in turn.payload["work_note"]


@pytest.mark.parametrize("newer", ["write_card", "form"])
async def test_a_newer_card_still_open_is_waited_for(db_session, monkeypatch, newer):
    s = await _employee(db_session, monkeypatch)
    first = await _parked(s, "write_card")
    assert await _comment(s, "数量改成 3 个")
    (turn,) = await _turns(s.db, s.row)
    await _opens(s, turn)
    if newer == "write_card":
        _staged(s, turn, expires_at=utcnow() + HOUR)
    else:
        s.db.add(_form(s, turn))
    await s.db.flush()
    await _ends(s, turn, "按新的数量重新提交了，等她处理。")
    waiting = dict(s.row.waiting_on)
    assert waiting["kind"] == "human"
    assert await _lapses(s, first) == 0
    assert await _turns(s.db, s.row) == []
    assert (s.row.status, s.row.waiting_on["human_text"]) == ("waiting", waiting["human_text"])
    # 记着，下一轮一起交。
    await execute.start(s.db, s.row, bot=s.lead, trigger="patrol", triggered_by={}, silent=True)
    (after,) = await _turns(s.db, s.row)
    assert "没有在时限内处理写操作确认卡" in after.payload["work_note"]
