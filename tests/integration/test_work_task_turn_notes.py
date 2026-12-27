"""交给 AI 员工那一轮的说明：答的人没有飞书身份时写明白、照样交回；自己建的东西太多时说没列全。"""

from __future__ import annotations

from sqlalchemy import delete

from coreman.core.db.models import UserIdentity
from tests.integration.test_work_task_approval_led import _note
from tests.integration.test_work_task_github_hooks import _turns
from tests.integration.test_work_task_people import _employee
from tests.integration.test_work_task_progress import _setup, _tool
from tests.integration.test_work_task_waits import _answers, _stuck


async def test_an_answer_from_someone_without_feishu_is_handed_back_as_the_principal(
    db_session, monkeypatch
):
    """只在网页登录过的人答了：没法以他的身份叫员工，改以代表人的身份开这一轮，话不丢。"""
    s = await _employee(db_session, monkeypatch, running=False)
    await s.db.execute(delete(UserIdentity).where(UserIdentity.user_id == s.bob.id))
    s.row.requester_bot_id = None  # 直接派给它的事：卡住了卡发给人，不交回上级
    ask_id = await _stuck(s)
    await _answers(s, s.bob, ask_id)
    (turn,) = await _turns(s.db, s.row)
    note = turn.payload["work_note"]
    assert "用 example.com" in note and "bob答的" in note and "他没有飞书身份" in note
    assert "先请代表人确认" in note
    assert turn.user_id == s.alice.id and s.row.principal_user_id == s.alice.id
    assert s.row.ask is None


async def test_when_too_much_was_made_the_note_says_the_list_is_cut(db_session) -> None:
    lead, _, alice, root = await _setup(db_session)

    async def make(batch: int) -> list[str]:
        made = [f"测试单据 B{batch}-{n:02d}（{'备注' * 45}）" for n in range(20)]
        out = await _tool(
            db_session, root, lead, "update_task", {"detail": "造数", "created": made}
        )
        assert out["ok"], out
        return made

    # 一批放得下：全列出来，不说有没列的。
    first = await make(1)
    note = await _note(db_session, root, lead, alice.id)
    assert all(one in note for one in first) and "更早的没有列出来" not in note

    second = await make(2)
    note = await _note(db_session, root, lead, alice.id)
    # 留最近的，最早的让位；开头说明前面还有，免得它以为清理完了。
    assert all(one in note for one in second) and first[0] not in note
    assert note.count("更早的没有列出来，任务页的经过里有") == 1
    listed = [one for one in first if one in note]
    assert listed and listed == first[-len(listed) :]
    assert note.index("更早的没有列出来") < note.index(listed[0]) < note.index(second[-1])
