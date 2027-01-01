"""不在群里的任务换人做：原本没有权限推进它的人不接着别人的会话，能推进的人回来接回自己的。"""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace

import pytest

from coreman.core.chat import sessions
from coreman.core.chat.dispatch import work_session_key
from coreman.core.db.models import ChatSession
from coreman.core.prompting.system_prompt import Speaker
from coreman.core.work_tasks import service
from coreman.core.work_tasks.service import now
from coreman.runtime.worker.chat.opening import OpenStage
from tests.integration.test_work_task_events_together import _says
from tests.integration.test_work_task_own_identity import _ready
from tests.integration.test_work_task_people import _person


async def _private(db_session, monkeypatch, *, group: bool = False):
    """alice 发起、代表人没锁定的任务；`group`：在任务群里。"""
    s = await _ready(db_session, monkeypatch)
    s.row.principal_pinned = False
    if not group:
        s.row.chat_id = None
    await s.db.commit()
    return s


async def _round(s, person, backend: str = "claude") -> sessions.SessionInfo:
    """这一轮以 `person` 的身份开始，用的是哪个会话。"""

    async def ttl(_key: str, default: int = 0) -> int:
        return default

    ctx = SimpleNamespace(task=SimpleNamespace(payload={}), settings_store=SimpleNamespace(get=ttl))
    intake = SimpleNamespace(
        bot=s.lead,
        relay=None,
        session_key=work_session_key(s.row.code),
        speaker=Speaker(f"ou_{person.id}", person.id, None, None),
        chat_id="",
    )
    info = await OpenStage()._session_info(s.db, ctx, intake, backend)  # type: ignore[arg-type]
    await s.db.commit()
    return info


async def _aside(s) -> ChatSession | None:
    key = work_session_key(s.row.code) + sessions.ASIDE
    return await s.db.get(ChatSession, (s.lead.id, key), populate_existing=True)


async def test_an_outsider_gets_a_session_of_his_own(db_session, monkeypatch):
    s = await _private(db_session, monkeypatch)
    hers = await _round(s, s.alice)
    await _says(s, "查到了什么", s.carol)
    assert s.row.principal_user_id == s.carol.id
    his = await _round(s, s.carol)
    assert his.is_new and his.relay_session_id != hers.relay_session_id
    assert not (his.inherited_from or his.lineage)
    # 他接着说还在自己的会话里；另一个外人也不接着他的。
    assert (await _round(s, s.carol)).relay_session_id == his.relay_session_id
    dave = await _person(s.db, "dave")
    s.row.status, s.row.waiting_on = "waiting", {"kind": "human", "human_text": "要人定"}
    await s.db.commit()
    await _says(s, "我也看看", dave)
    other = await _round(s, dave)
    assert other.relay_session_id not in (his.relay_session_id, hers.relay_session_id)
    # 发起人回来：接回原来的会话，看不到外人那几轮。
    back = await _round(s, s.alice)
    assert back.relay_session_id == hers.relay_session_id and not back.is_new
    assert await _aside(s) is None
    assert (await _round(s, s.alice)).relay_session_id == hers.relay_session_id


async def test_people_who_run_the_task_share_its_session(db_session, monkeypatch):
    s = await _private(db_session, monkeypatch)
    s.row.reviewer_user_id = s.bob.id
    await s.db.commit()
    hers = await _round(s, s.alice)
    his = await _round(s, s.bob)
    assert his.relay_session_id == hers.relay_session_id and his.speaker_changed


async def test_a_group_task_keeps_one_session(db_session, monkeypatch):
    s = await _private(db_session, monkeypatch, group=True)
    hers = await _round(s, s.alice)
    await _says(s, "查到了什么", s.carol)
    assert (await _round(s, s.carol)).relay_session_id == hers.relay_session_id


async def test_a_small_group_task_keeps_one_session(db_session, monkeypatch):
    """群里不跟进的小事也是群里的。"""
    s = await _private(db_session, monkeypatch, group=True)
    s.row.tracked = False
    await s.db.commit()
    hers = await _round(s, s.alice)
    await _says(s, "查到了什么", s.carol)
    assert (await _round(s, s.carol)).relay_session_id == hers.relay_session_id
    assert (await _round(s, s.alice)).relay_session_id == hers.relay_session_id


@pytest.mark.parametrize("when", ["before", "while_aside"])
async def test_a_session_set_aside_still_carries_over_a_switch(db_session, monkeypatch, when):
    """换过运行时：发起人回来时照常续上，外人那几轮不带上。"""
    s = await _private(db_session, monkeypatch)
    hers = await _round(s, s.alice)
    await _says(s, "查到了什么", s.carol)
    if when == "before":
        await sessions.carry_over(s.db, s.lead.id, backend="codex", keep=set())
        his = await _round(s, s.carol, "codex")
    else:
        await _round(s, s.carol)
        await sessions.carry_over(s.db, s.lead.id, backend="codex", keep=set())
        his = await _round(s, s.carol, "codex")
    back = await _round(s, s.alice, "codex")
    assert back.inherited_from == hers.relay_session_id
    assert back.relay_session_id != his.relay_session_id


async def test_his_own_session_is_given_back(db_session, monkeypatch):
    """原来就是他在用的会话：之后他也被记成补话的人，仍然接回来。"""
    s = await _private(db_session, monkeypatch)
    dave = await _person(s.db, "dave")
    first = await _round(s, dave)
    await _says(s, "查到了什么", s.carol)
    await _round(s, s.carol)
    s.row.status, s.row.waiting_on = "waiting", {"kind": "human", "human_text": "要人定"}
    await s.db.commit()
    await _says(s, "接着做", dave)
    assert (await _round(s, dave)).relay_session_id == first.relay_session_id


@pytest.mark.parametrize("why", ["expired", "backend"])
async def test_a_session_that_cannot_go_on_is_not_taken_back(db_session, monkeypatch, why):
    """放到一边的会话过期了、换了底座：发起人回来时另开，也不接外人的。"""
    s = await _private(db_session, monkeypatch)
    hers = await _round(s, s.alice)
    await _says(s, "查到了什么", s.carol)
    his = await _round(s, s.carol)
    kept = await _aside(s)
    assert kept is not None and kept.relay_session_id == hers.relay_session_id
    if why == "expired":
        kept.last_active_at = now() - timedelta(days=30)
    else:
        kept.backend = "codex"
    await s.db.commit()
    back = await _round(s, s.alice)
    assert back.is_new
    assert back.relay_session_id not in (hers.relay_session_id, his.relay_session_id)
    assert await _aside(s) is None


async def test_who_was_borrowed_is_known_from_the_record(db_session, monkeypatch):
    """他成了代表人之后看起来「能管」这件事：看经过里的记号，不看代表人。"""
    s = await _private(db_session, monkeypatch)
    await _says(s, "查到了什么", s.carol)
    assert service.can_manage(s.row, s.carol)
    await _round(s, s.carol)
    assert (await _round(s, s.alice)).is_new
