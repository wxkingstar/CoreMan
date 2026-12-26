"""调度员打理自己建的任务群：标签页、移出成员、公告、置顶、群描述；飞书拒绝时说清原因、不耽误开工。"""

from __future__ import annotations

from typing import Any

import pytest
import respx
from sqlalchemy import select

from coreman.core.bus import instances, tasks
from coreman.core.chat import dispatch
from coreman.core.db.models import GroupObserveDecision, WorkTask, WorkTaskEvent
from coreman.core.platforms.feishu import FeishuError
from coreman.core.work_tasks import group_create, group_manage
from coreman.runtime.worker.chat_handler import ChatTaskHandler
from tests.fakes.fake_relay import FakeRelay
from tests.integration.test_group_dispatch import (
    _own_task_group,
    another_bot,
    dispatcher_bot,
)
from tests.integration.test_group_observe import (
    CHAT,
    FakeDecider,
    quiet_down,
    run_observe,
    say,
    tasks_of,
)
from tests.integration.test_work_task_group_manage import ANN, GROUP, GroupFeishu, _group, _use
from tests.integration.worker_helpers import build_ctx, turn_block

NO_SCOPE = 99991672
UNPIN = f"{GROUP}/top_notice/delete_top_notice"
PIN = f"{GROUP}/top_notice/put_top_notice"
TABS = f"{GROUP}/chat_tabs"
MODERATION = f"{GROUP}/moderation"
BOARD = f"{ANN}/blocks/oc_task_group/children"
DOCS = "https://docs.example.com/prd?id=1"


class Refusing(GroupFeishu):
    """某一个接口报错，别的照常。"""

    def __init__(self, method: str, path: str, code: int) -> None:
        super().__init__()
        self.down, self.code = (method, path), code

    async def call(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        body = await super().call(method, path, **kwargs)
        if (method, path) == self.down:
            raise FeishuError(self.code, "refused")
        return body


class Answering(GroupFeishu):
    """某一个接口换成给定的返回。"""

    def __init__(self, path: str, data: dict[str, Any]) -> None:
        super().__init__()
        self.path, self.data = path, data

    async def call(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        body = await super().call(method, path, **kwargs)
        return {"code": 0, "data": self.data} if path == self.path else body


async def _notes(db_session, row: WorkTask) -> list[str]:
    """经过里员工留下的几笔，按先后。"""
    return list(
        await db_session.scalars(
            select(WorkTaskEvent.human_text)
            .where(WorkTaskEvent.work_task_id == row.id, WorkTaskEvent.actor_type == "bot")
            .order_by(WorkTaskEvent.id)
        )
    )


def _writes(fake: GroupFeishu) -> list[dict[str, Any]]:
    return [c for c in fake.calls if c["method"] != "GET"]


# ---- 标签页、移出成员 ----------------------------------------------------------------------


async def test_a_tab_is_added_to_the_group(db_session, monkeypatch: pytest.MonkeyPatch):
    lead, cipher, _, _, _, turn, fake, row = await _group(db_session, monkeypatch)
    result = await _use(
        db_session, row, lead, cipher, turn, "add_group_tab", {"name": "需求文档", "url": DOCS}
    )
    assert result == {"ok": True}
    assert fake.calls == [
        {
            "method": "POST",
            "path": TABS,
            "json": {
                "chat_tabs": [
                    {"tab_name": "需求文档", "tab_type": "url", "tab_content": {"url": DOCS}}
                ]
            },
        }
    ]
    assert (await _notes(db_session, row))[-1] == "加了群标签页：需求文档"


async def test_removing_members_never_removes_the_lead_itself(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    lead, cipher, _, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)

    async def remove(*ids: Any) -> dict[str, Any]:
        fake.calls.clear()
        args = {"ids": [str(i) for i in ids]}
        return await _use(db_session, row, lead, cipher, turn, "remove_from_group", args)

    # 员工按飞书应用移出，同事按飞书身份移出；名单里夹带的自己不动。
    result = await remove(lead.id, staff[0].id, bob.id)
    assert result == {"ok": True, "removed": ["bob", "员工e0"]}
    sent = [(c["method"], c["path"], c["params"], c["json"]) for c in fake.calls]
    members = f"{GROUP}/members"
    assert sent == [
        ("DELETE", members, {"member_id_type": "user_id"}, {"id_list": ["ou_bob"]}),
        ("DELETE", members, {"member_id_type": "app_id"}, {"id_list": ["cli_e0"]}),
    ]
    assert (await _notes(db_session, row))[-1] == "移出群：bob、员工e0"

    # 名单里一位同事都没有：照样移出员工。
    result = await remove(staff[1].id)
    assert result == {"ok": True, "removed": ["员工e1"]}
    assert [c["json"] for c in fake.calls] == [{"id_list": ["cli_e1"]}]

    # 只写了自己：没有人可移，不去问飞书。
    result = await remove(lead.id)
    assert result["error"] == "invalid_arguments" and "没有要移出的人" in result["message"]
    assert fake.calls == []

    staff[1].credentials_enc = ""
    await db_session.commit()
    result = await remove(staff[1].id)
    assert result["error"] == "refused" and "「员工e1」没有配好飞书应用" in result["message"]
    assert fake.calls == []


# ---- 群描述、公告、置顶 --------------------------------------------------------------------


async def test_the_description_changes_without_touching_the_name(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    lead, cipher, _, _, _, turn, fake, row = await _group(db_session, monkeypatch)

    async def update(**args: str) -> dict[str, Any]:
        return await _use(db_session, row, lead, cipher, turn, "update_group", args)

    assert await update(description="退货改版，周五前上线") == {"ok": True}
    # 描述可以清空。
    assert await update(description="") == {"ok": True}
    assert fake.calls == [
        {"method": "PUT", "path": GROUP, "json": {"description": "退货改版，周五前上线"}},
        {"method": "PUT", "path": GROUP, "json": {"description": ""}},
    ]
    fake.calls.clear()
    empty = await update()
    assert empty["error"] == "invalid_arguments" and "至少给一个" in empty["message"]
    too_long = await update(description="长" * (group_manage.DESCRIPTION_MAX + 1))
    assert too_long["error"] == "invalid_arguments" and "群描述最多" in too_long["message"]
    assert fake.calls == []


async def test_a_long_announcement_is_written_in_order(db_session, monkeypatch: pytest.MonkeyPatch):
    """飞书一次最多插 50 段：分几次写，接着上一批往后排。"""
    lead, cipher, _, _, _, turn, fake, row = await _group(db_session, monkeypatch)
    lines = [f"第 {i} 段" for i in range(119)]
    content = "\n".join(["## 分工", "", *lines])
    result = await _use(
        db_session, row, lead, cipher, turn, "set_announcement", {"content": content}
    )
    assert result == {"ok": True, "pinned": False}
    posts = [c["json"] for c in fake.calls if c["path"].endswith("/children")]
    assert [(p["index"], len(p["children"])) for p in posts] == [(0, 50), (50, 50), (100, 20)]
    written = [block for p in posts for block in p["children"]]
    assert written[0] == {
        "block_type": 5,
        "heading3": {"elements": [{"text_run": {"content": "分工"}}]},
    }
    assert [b["text"]["elements"][0]["text_run"]["content"] for b in written[1:]] == lines
    # 没说要置顶就不动群置顶。
    assert not any(c["path"] == PIN for c in fake.calls)


async def test_the_group_pin_is_cleared_or_set_to_the_announcement(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    lead, cipher, _, _, _, turn, fake, row = await _group(db_session, monkeypatch)

    async def pin(**args: str) -> dict[str, Any]:
        fake.calls.clear()
        return await _use(db_session, row, lead, cipher, turn, "set_top_notice", args)

    assert await pin(what="clear") == {"ok": True}
    assert fake.calls == [{"method": "POST", "path": UNPIN}]
    assert (await _notes(db_session, row))[-1] == "取消了群置顶"

    assert await pin(what="announcement") == {"ok": True}
    assert fake.calls == [
        {"method": "POST", "path": PIN, "json": {"chat_top_notice": [{"action_type": "2"}]}}
    ]
    assert (await _notes(db_session, row))[-1] == "设了群置顶"

    wrong = await pin(what="everything")
    assert wrong["error"] == "invalid_arguments" and "what 要是" in wrong["message"]
    wrong = await _use(db_session, row, lead, cipher, turn, "set_speaking", {"mode": "nobody"})
    assert wrong["error"] == "invalid_arguments" and "mode 要是" in wrong["message"]
    assert fake.calls == []


async def test_a_notice_without_a_message_id_is_not_pinned(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    lead, cipher, _, _, _, turn, _, row = await _group(db_session, monkeypatch)
    fake = Answering("/open-apis/im/v1/messages", {})
    monkeypatch.setattr(group_create, "make_client", fake)
    args = {"what": "message", "text": "周五截止"}
    result = await _use(db_session, row, lead, cipher, turn, "set_top_notice", args)
    assert result["error"] == "refused" and "没有返回消息号" in result["message"]
    assert [c["path"] for c in fake.calls] == ["/open-apis/im/v1/messages"]
    assert "设了群置顶" not in await _notes(db_session, row)


# ---- 飞书拒绝 ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("code", "says"),
    [
        pytest.param(NO_SCOPE, "缺少这项应用身份权限，请管理员开通并发布新版本", id="no_scope"),
        pytest.param(232011, "飞书返回错误 232011", id="other"),
    ],
)
@pytest.mark.parametrize(
    ("tool", "args", "method", "path", "what"),
    [
        ("update_group", {"name": "新名字"}, "PUT", GROUP, "改群信息没成"),
        ("set_announcement", {"content": "目标"}, "GET", ANN, "读群公告没成"),
        ("add_group_tab", {"name": "文档", "url": DOCS}, "POST", TABS, "加标签页没成"),
    ],
    ids=["name", "announcement", "tab"],
)
async def test_a_refusal_from_feishu_says_what_failed_and_why(
    db_session, monkeypatch: pytest.MonkeyPatch, tool, args, method, path, what, code, says
):
    lead, cipher, _, _, _, turn, _, row = await _group(db_session, monkeypatch)
    before = await _notes(db_session, row)
    fake = Refusing(method, path, code)
    monkeypatch.setattr(group_create, "make_client", fake)
    result = await _use(db_session, row, lead, cipher, turn, tool, args)
    assert result["error"] == "refused" and result["stop"] is True
    assert what in result["message"] and says in result["message"]
    # 没做成的不记进经过。
    assert await _notes(db_session, row) == before


@pytest.mark.parametrize(
    ("tool", "args", "method", "path", "what"),
    [
        ("remove_from_group", {}, "DELETE", f"{GROUP}/members", "移出群成员没成"),
        ("set_top_notice", {"what": "clear"}, "POST", UNPIN, "取消群置顶没成"),
        ("set_top_notice", {"what": "announcement"}, "POST", PIN, "群置顶没成"),
        (
            "set_top_notice",
            {"what": "message", "text": "周五截止"},
            "POST",
            "/open-apis/im/v1/messages",
            "发置顶消息没成",
        ),
        ("set_speaking", {"mode": "moderator_list"}, "GET", MODERATION, "读发言权限没成"),
        ("set_speaking", {"mode": "moderator_list"}, "PUT", MODERATION, "改发言权限没成"),
        ("set_announcement", {"content": "目标"}, "GET", f"{ANN}/blocks", "读群公告没成"),
        (
            "set_announcement",
            {"content": "目标"},
            "DELETE",
            f"{BOARD}/batch_delete",
            "清空旧公告没成",
        ),
        ("set_announcement", {"content": "目标"}, "POST", BOARD, "写群公告没成"),
    ],
    ids=[
        "remove",
        "unpin",
        "pin",
        "notice",
        "read_speaking",
        "set_speaking",
        "read_board",
        "clear_board",
        "write_board",
    ],
)
async def test_every_step_that_feishu_refuses_is_named(
    db_session, monkeypatch: pytest.MonkeyPatch, tool, args, method, path, what
):
    lead, cipher, _, bob, _, turn, _, row = await _group(db_session, monkeypatch)
    before = await _notes(db_session, row)
    fake = Refusing(method, path, NO_SCOPE)
    monkeypatch.setattr(group_create, "make_client", fake)
    if tool in ("remove_from_group", "set_speaking"):
        args = {**args, "ids": [str(bob.id)]}
    result = await _use(db_session, row, lead, cipher, turn, tool, args)
    assert result["error"] == "refused" and result["stop"] is True
    assert what in result["message"] and "缺少这项应用身份权限" in result["message"]
    # 停在这一步，不接着往下做，也不记成做过。
    assert (fake.calls[-1]["method"], fake.calls[-1]["path"]) == (method, path)
    assert await _notes(db_session, row) == before


async def test_an_old_style_announcement_is_left_alone(db_session, monkeypatch: pytest.MonkeyPatch):
    lead, cipher, _, _, _, turn, _, row = await _group(db_session, monkeypatch)
    fake = Answering(ANN, {"announcement_type": "doc"})
    monkeypatch.setattr(group_create, "make_client", fake)
    result = await _use(
        db_session, row, lead, cipher, turn, "set_announcement", {"content": "目标"}
    )
    assert result["error"] == "refused" and "旧版群公告，暂时改不了" in result["message"]
    assert _writes(fake) == []


# ---- 公告读不到时照常开工 ------------------------------------------------------------------


@pytest.mark.parametrize("why", ["feishu_down", "no_app"])
async def test_an_unreadable_announcement_does_not_stop_the_leads_turn(
    db_engine, db_session, monkeypatch: pytest.MonkeyPatch, why
):
    lead, cipher, _, _, _, _, _, row = await _group(db_session, monkeypatch)
    fake = Refusing("GET", f"{ANN}/blocks", NO_SCOPE)
    monkeypatch.setattr(group_create, "make_client", fake)
    if why == "no_app":
        lead.credentials_enc = ""
    await instances.register(
        db_session, instance_id="worker-test", service="worker", version="dev", capacity=8
    )
    await db_session.commit()
    # 先排的是私聊里建群的那一轮，后一条才是调度员在任务群里牵头的一轮。
    await tasks.claim(db_session, lane="normal", instance_id="worker-test")
    work_turn = await tasks.claim(db_session, lane="normal", instance_id="worker-test")
    await db_session.commit()
    assert work_turn is not None and work_turn.session_key == f"work:{row.code}"
    relay = FakeRelay()
    ctx = build_ctx(db_engine, work_turn, relay_client_factory=lambda _: relay.client())
    with respx.mock(assert_all_called=False) as mock:
        mock.route(host="open.feishu.cn").respond(200, json={"code": 99991663, "msg": "no"})
        await ChatTaskHandler().run(ctx)
        await ctx.chat_logs.drain(5)
    asked = [c for c in fake.calls if c["path"] == f"{ANN}/blocks"]
    assert len(asked) == (1 if why == "feishu_down" else 0)
    # 这一轮照常发给了模型，任务内容都在。
    (request,) = relay.requests
    assert f"任务 {row.code}" in turn_block(request)


# ---- 一个群里同时开着两件 ------------------------------------------------------------------


@pytest.mark.parametrize("then", ["done", "led_by_another"])
async def test_words_in_a_group_with_two_open_goals_are_not_pushed_into_one(
    db_engine, db_session, monkeypatch: pytest.MonkeyPatch, then
):
    """分不清话是对哪件说的：照常判断，不直接塞给其中一件；只剩一件归它牵头了才直接归它。"""

    async def human_count(bot, chat_id, cipher):
        return 5

    monkeypatch.setattr(dispatch, "human_count", human_count)
    bot = await dispatcher_bot(db_session, "on")
    first = await _own_task_group(db_session, bot)
    second = WorkTask(
        title="盘点报表",
        source="dispatch",
        platform="feishu",
        chat_id=CHAT,
        assignee_bot_id=bot.id,
        dispatcher_bot_id=bot.id,
        requester_user_id=first.requester_user_id,
        principal_user_id=first.principal_user_id,
        tracked=True,
        status="waiting",
        waiting_on={"kind": "queue"},
    )
    db_session.add(second)
    await db_session.flush()
    db_session.add(
        WorkTaskEvent(
            work_task_id=second.id,
            kind="comment",
            actor_type="human",
            human_text="建了任务群",
            agent_detail={"chat_id": CHAT},
        )
    )
    await db_session.commit()

    async def hear(mid: str, text: str) -> tuple[str, FakeDecider]:
        await say(db_session, bot, mid, text, user="u1")
        observe = (await tasks_of(db_session, bot, "group_observe"))[-1]
        await quiet_down(db_session, bot)
        decider = FakeDecider(0.0)
        await run_observe(db_engine, db_session, observe, decider)
        decision = await db_session.scalar(
            select(GroupObserveDecision).order_by(GroupObserveDecision.id.desc()).limit(1)
        )
        return decision.outcome, decider

    outcome, decider = await hear("om1", "字段名统一用下划线")
    assert outcome == "below_threshold" and len(decider.calls) == 1
    assert await tasks_of(db_session, bot, "chat") == []

    if then == "done":
        second.status, second.waiting_on = "done", None
    else:
        second.assignee_bot_id = (await another_bot(db_session, bot, "helper", "员工e9")).id
    await db_session.commit()
    outcome, decider = await hear("om2", "字段名还是用驼峰")
    assert outcome == "task_group" and decider.calls == []
    assert [c.session_key for c in await tasks_of(db_session, bot, "chat")] == [
        f"work:{first.code}"
    ]
