"""调度员管理自己建的任务群：群名、公告、置顶、发言权限、移出成员、标签页、解散确认、做完改名。"""

from __future__ import annotations

import contextlib
import json
import uuid
from types import SimpleNamespace
from typing import Any
from urllib.parse import quote

import pytest
from sqlalchemy import select

from coreman.core.db.models import (
    InboundEvent,
    InteractionState,
    OutboxItem,
    Setting,
    Task,
    WorkTask,
)
from coreman.core.platforms.feishu import FeishuError
from coreman.core.work_tasks import agent_tools, flow, group_create, group_manage, tools
from coreman.runtime.worker import work_task_group_cards
from coreman.runtime.worker.chat import work
from tests.integration.test_work_task_group_create import (
    BASE,
    FakeFeishu,
    _args,
    _click,
    _person,
    _setup,
)

GROUP = "/open-apis/im/v1/chats/oc_task_group"
ANN = "/open-apis/docx/v1/chats/oc_task_group/announcement"


class GroupFeishu(FakeFeishu):
    """建群之外的接口按路径给出飞书的典型返回。"""

    def __init__(self) -> None:
        super().__init__()
        self.moderators = ["ou_bob"]

    async def call(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        if path == ANN and method == "GET":
            self.calls.append({"method": method, "path": path, **kwargs})
            return {"code": 0, "data": {"announcement_type": "docx"}}
        if path == f"{ANN}/blocks" and method == "GET":
            self.calls.append({"method": method, "path": path, **kwargs})
            root = {"block_id": "oc_task_group", "children": ["b1", "b2"]}
            return {"code": 0, "data": {"items": [root]}}
        if path == "/open-apis/im/v1/messages":
            self.calls.append({"method": method, "path": path, **kwargs})
            return {"code": 0, "data": {"message_id": "om_notice"}}
        if path == GROUP and method == "GET":
            self.calls.append({"method": method, "path": path, **kwargs})
            return {"code": 0, "data": {"name": "改过的群名（T-0）"}}
        if path == f"{GROUP}/moderation" and method == "GET":
            self.calls.append({"method": method, "path": path, **kwargs})
            return {"code": 0, "data": {"items": [{"user_id": u} for u in self.moderators]}}
        if (path == GROUP and method in ("PUT", "DELETE")) or (
            path.startswith(GROUP + "/") and not path.endswith("/members")
        ):
            self.calls.append({"method": method, "path": path, **kwargs})
            return {"code": 0, "data": {}}
        return await super().call(method, path, **kwargs)


async def _group(db_session, monkeypatch):
    lead, cipher, alice, bob, staff, turn = await _setup(db_session)
    fake = GroupFeishu()
    monkeypatch.setattr(group_create, "make_client", fake)
    cap = tools.Capability(turn.id, lead.id, alice.id, "chat", private=True)
    await tools.invoke(db_session, cap, lead, "create_task_group", _args(staff, [bob]))
    await db_session.commit()
    state = await db_session.scalar(select(InteractionState))
    await _click(
        db_session,
        lead,
        cipher,
        turn,
        state.id,
        user="alice",
        verb="confirm",
        selected={"bots": [], "people": [str(bob.id)]},
    )
    row = await db_session.scalar(select(WorkTask))
    # 第一轮以叫开工的 alice 的身份做（见 test_work_task_own_identity）；用例都从以代表人 bob 的
    # 身份做的一轮开始。
    first = await db_session.scalar(select(Task).where(Task.session_key == f"work:{row.code}"))
    first.user_id = bob.id
    by = {k: v for k, v in first.payload["work_triggered_by"].items() if "act_as" not in k}
    first.payload = {**first.payload, "platform_user_id": "ou_bob", "work_triggered_by": by}
    await db_session.commit()
    fake.calls.clear()
    return lead, cipher, alice, bob, staff, turn, fake, row


async def _use(db_session, row, bot, cipher, turn, name, args):
    result = await agent_tools.invoke(
        db_session, row, bot, name, args, chat_task_id=turn.id, base_url=BASE, cipher=cipher
    )
    await db_session.commit()
    return result


async def test_lead_manages_its_own_group(db_session, monkeypatch: pytest.MonkeyPatch):
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    assert await group_manage.own_group(db_session, row, lead)
    listed = {t["name"] for t in agent_tools.definitions(group_lead=True)}
    assert {"set_announcement", "set_top_notice", "dissolve_group"} <= listed

    assert (await _use(db_session, row, lead, cipher, turn, "update_group", {"name": "新名字"}))[
        "ok"
    ]
    assert fake.calls[-1] == {"method": "PUT", "path": GROUP, "json": {"name": "新名字"}}

    content = "# 目标\n上线退货新流程\n- 需求负责人：alice\n1. 周五前联调\n[任务页](https://e.example.com/t)"
    result = await _use(
        db_session, row, lead, cipher, turn, "set_announcement", {"content": content, "pin": True}
    )
    assert result == {"ok": True, "pinned": True}
    delete, create, pin = fake.calls[-3:]
    assert delete["json"] == {"start_index": 0, "end_index": 2}
    kinds = [b["block_type"] for b in create["json"]["children"]]
    assert kinds == [4, 2, 12, 13, 2]
    link = create["json"]["children"][-1]["text"]["elements"][0]["text_run"]
    assert link["text_element_style"]["link"]["url"] == "https%3A%2F%2Fe.example.com%2Ft"
    assert pin["json"] == {"chat_top_notice": [{"action_type": "2"}]}

    await _use(
        db_session,
        row,
        lead,
        cipher,
        turn,
        "set_top_notice",
        {"what": "message", "text": "周五截止"},
    )
    sent, top = fake.calls[-2:]
    assert json.loads(sent["json"]["content"]) == {"text": "周五截止"}
    assert top["json"]["chat_top_notice"] == [{"action_type": "1", "message_id": "om_notice"}]

    carol = await _person(db_session, "carol")
    await db_session.commit()
    await _use(
        db_session,
        row,
        lead,
        cipher,
        turn,
        "set_speaking",
        {"mode": "moderator_list", "ids": [str(carol.id)]},
    )
    assert fake.calls[-1]["json"] == {
        "moderation_setting": "moderator_list",
        "moderator_added_list": ["ou_carol"],
        "moderator_removed_list": ["ou_bob"],
    }

    removed = await _use(
        db_session, row, lead, cipher, turn, "remove_from_group", {"ids": [str(bob.id)]}
    )
    assert removed["removed"] == ["bob"]
    assert fake.calls[-1]["method"] == "DELETE" and fake.calls[-1]["json"] == {
        "id_list": ["ou_bob"]
    }

    bad = await _use(
        db_session, row, lead, cipher, turn, "add_group_tab", {"name": "文档", "url": "ftp://x"}
    )
    assert bad["error"] == "invalid_arguments" and bad["stop"] is False

    # 别的员工、或不是它建的群：不给管。
    refused = await _use(db_session, row, staff[0], cipher, turn, "update_group", {"name": "x"})
    assert refused["error"] == "refused"


async def test_dissolve_needs_the_owner_to_confirm(db_session, monkeypatch: pytest.MonkeyPatch):
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    result = await _use(db_session, row, lead, cipher, turn, "dissolve_group", {"reason": "做完了"})
    assert result["ok"] and not any(c["method"] == "DELETE" for c in fake.calls)
    card = await db_session.scalar(
        select(OutboxItem).where(OutboxItem.dedupe_key.like("work-task-dissolve:%"))
    )
    assert card.target == {"chat_id": "oc_task_group"}
    state = await db_session.scalar(
        select(InteractionState).where(InteractionState.kind == group_manage.DISSOLVE_KIND)
    )

    async def click(user: str) -> str:

        inbound = InboundEvent(
            bot_id=lead.id,
            platform="feishu",
            platform_msg_id=f"action:{uuid.uuid4()}",
            kind="card_action",
            chat_type="group",
            chat_id="oc_task_group",
            sender_platform_user_id=f"ou_{user}",
            payload={},
            reply_context={"chat_id": "oc_task_group", "message_id": "om_dissolve"},
        )
        db_session.add(inbound)
        await db_session.flush()
        ctx = SimpleNamespace(
            public_base_url=BASE,
            cipher=cipher,
            task=SimpleNamespace(kind="card_action", status="running", cancel_requested_at=None),
        )
        action = {
            "task_id": f"personal:dissolve:{state.id}",
            "event_key": group_manage.DISSOLVE_EVENT,
            "level": f"confirm:{state.id}",
        }
        out = await work_task_group_cards.handle(db_session, ctx, lead, inbound, action)
        await db_session.commit()
        return out

    # 不是提出人也不是代表人（开发类的代表人是技术负责人 bob）：点了不算，但卡片上原地写明。
    await _person(db_session, "carol")
    assert await click("carol") == "work_task_group_dissolve_denied"
    denied = await db_session.scalar(
        select(OutboxItem)
        .where(OutboxItem.kind == "card_update")
        .order_by(OutboxItem.id.desc())
        .limit(1)
    )
    assert denied.target["message_id"] == "om_dissolve"
    text = json.dumps(denied.payload["card"], ensure_ascii=False)
    assert "没有生效" in text and "能确认" in text
    # 按钮还在，能确认的人照样能点。
    assert any(e["tag"] == "button" for e in denied.payload["card"]["body"]["elements"])
    assert not any(c["method"] == "DELETE" for c in fake.calls)
    assert await click("alice") == "work_task_group_dissolved"
    assert fake.calls[-1] == {"method": "DELETE", "path": GROUP}
    await db_session.refresh(row)
    assert row.chat_id is None


async def test_finished_task_marks_the_group_name(db_session, monkeypatch: pytest.MonkeyPatch):
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)

    class Settings:
        def build_cipher(self):
            return cipher

    monkeypatch.setattr(group_manage, "get_settings", lambda: Settings())
    before = row.status
    row.status = "done"
    await flow.settle(
        db_session, row, before_ask=None, before_status=before, actor_id=alice.id, base_url=BASE
    )
    renamed = [c for c in fake.calls if c["method"] == "PUT" and c["path"] == GROUP]
    assert renamed[-1]["json"] == {"name": f"【已完成】{row.code} 改过的群名（T-0）"}
    assert fake.calls[-1]["path"] == f"{GROUP}/top_notice/delete_top_notice"


async def test_announcement_gets_the_platform_footer_once(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    footer = "可选：按状态给任务群分标签 → [说明](https://docs.example.com/tags)"
    db_session.add(Setting(key=group_manage.FOOTER_SETTING, value=footer))
    await db_session.commit()

    await _use(db_session, row, lead, cipher, turn, "set_announcement", {"content": "# 目标\n上线"})
    children = fake.calls[-1]["json"]["children"]
    assert len(children) == 3
    last = children[-1]["text"]["elements"]
    assert last[0]["text_run"]["content"] == "可选：按状态给任务群分标签 → "
    assert last[1]["text_run"]["text_element_style"]["link"]["url"] == quote(
        "https://docs.example.com/tags", safe=""
    )

    # 员工照着读回来的公告重写、已经带着这一行：不再补第二遍。
    await _use(
        db_session, row, lead, cipher, turn, "set_announcement", {"content": f"# 目标\n{footer}"}
    )
    assert len(fake.calls[-1]["json"]["children"]) == 2


def test_group_name_marks_replace_each_other():
    # 旧群名编号在末尾：改标记时挪到标记和标题之间。
    name = group_manage.marked(
        "上线退货新流程（T-1）", group_manage.STAGE_MARKS["developing"], "T-1"
    )
    assert name == "🛠 开发中｜T-1 上线退货新流程"
    name = group_manage.marked(name, group_manage.STAGE_MARKS["released"], "T-1")
    assert name == "🚀 已上线｜T-1 上线退货新流程"
    assert group_manage.marked(name, "【已完成】", "T-1") == "【已完成】T-1 上线退货新流程"


def test_long_group_name_keeps_the_code_and_clips_the_title():
    name = group_manage.marked("长" * 80, group_manage.STAGE_MARKS["merged"], "T-221")
    assert name.startswith("🔀 已合并｜T-221 长")
    assert name.endswith("…")
    assert len(name) == group_manage.NAME_MAX


async def test_stage_change_renames_the_group_and_the_lead_reads_the_board(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)

    class Settings:
        def build_cipher(self):
            return cipher

    monkeypatch.setattr(group_manage, "get_settings", lambda: Settings())
    staged = await _use(
        db_session,
        row,
        lead,
        cipher,
        turn,
        "record_stage",
        {"stage": "pr_open", "url": "https://git.example.com/o/r/pull/1"},
    )
    assert staged["ok"], staged
    renamed = [c for c in fake.calls if c["method"] == "PUT" and c["path"] == GROUP]
    assert renamed[-1]["json"] == {"name": f"🔍 待评审｜{row.code} 改过的群名（T-0）"}

    class Board(GroupFeishu):
        async def call(self, method, path, **kwargs):
            if path == f"{ANN}/blocks":
                items = [
                    {"block_id": "oc_task_group", "children": ["a", "b"]},
                    {"block_id": "a", "text": {"elements": [{"text_run": {"content": "目标"}}]}},
                    {
                        "block_id": "b",
                        "text": {"elements": [{"text_run": {"content": "需求负责人：alice"}}]},
                    },
                ]
                return {"code": 0, "data": {"items": items}}
            return await super().call(method, path, **kwargs)

    monkeypatch.setattr(group_create, "make_client", Board())
    text = await group_manage.read_announcement(lead, cipher, "oc_task_group")
    assert text == "目标\n需求负责人：alice"


def _text_block(*elements: dict[str, Any]) -> dict[str, Any]:
    return {"block_id": "b", "block_type": 2, "text": {"elements": list(elements)}}


@pytest.mark.parametrize(
    ("blocks", "more", "read"),
    [
        ([], False, ""),
        ([_text_block({"text_run": {"content": " "}})], False, ""),
        ([{"block_id": "b", "block_type": 27, "image": {"token": "img"}}], False, None),
        ([_text_block({"mention_user": {"user_id": "ou_bob"}})], False, None),
        ([], True, None),
    ],
    ids=["nothing", "blank-line", "image", "mention", "more-pages"],
)
async def test_an_announcement_without_readable_text_is_not_an_empty_one(
    db_session, monkeypatch: pytest.MonkeyPatch, blocks: list[Any], more: bool, read: str | None
):
    """当成空的，员工会被叫去整篇重写，把原来的图片盖掉。"""
    lead, cipher, *_ = await _group(db_session, monkeypatch)

    class Board(GroupFeishu):
        async def call(self, method, path, **kwargs):
            items = [{"block_id": "oc_task_group", "block_type": 1}, *blocks]
            return {"code": 0, "data": {"items": items, "has_more": more}}

    monkeypatch.setattr(group_create, "make_client", Board())
    assert await group_manage.read_announcement(lead, cipher, "oc_task_group") == read


async def test_progress_card_in_own_group_is_pinned(db_session, monkeypatch: pytest.MonkeyPatch):
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    sub = {
        "title": "对齐接口",
        "brief": "要求写全",
        "assignee": {"type": "bot", "id": str(staff[0].id)},
    }
    assert (await _use(db_session, row, lead, cipher, turn, "create_task", sub))["code"]
    card = await db_session.scalar(
        select(OutboxItem).where(OutboxItem.dedupe_key == f"work-task:{row.id}:progress")
    )
    # 调度员自己建的任务群：网关发出后把这张卡设成群置顶。
    assert card is not None and card.payload["_top_notice"] is True


@pytest.mark.parametrize("readable", [True, False])
async def test_an_unreadable_announcement_is_not_reported_as_empty(
    db_session, monkeypatch, readable: bool
):
    """没读到不等于没写过：说成空的，员工会凭记忆整篇重写，盖掉大家确认过的那版。"""
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)

    class Board(GroupFeishu):
        async def call(self, method, path, **kwargs):
            if path == f"{ANN}/blocks":
                if readable:
                    return {"code": 0, "data": {"items": [{"block_id": "oc_task_group"}]}}
                raise FeishuError(-1, "timeout")
            return await super().call(method, path, **kwargs)

    monkeypatch.setattr(group_create, "make_client", Board())
    ctx = SimpleNamespace(
        task=SimpleNamespace(id=0, payload={"work_task_id": row.id}),
        public_base_url=BASE,
        cipher=cipher,
        session_factory=lambda: contextlib.nullcontext(db_session),
    )
    intake = SimpleNamespace(
        session_key=f"work:{row.code}",
        chat_type="group",
        bot=lead,
        speaker=SimpleNamespace(user_id=alice.id),
    )
    await work.read_board(ctx, intake)
    note = await work.note(db_session, ctx, intake)
    assert ("群公告还是空的" in note) is readable
    assert ("这次没读到群公告" in note) is not readable


async def test_the_person_who_left_is_named(db_session, monkeypatch):
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    carol, gone = await _person(db_session, "carol"), await _person(db_session, "gone")
    gone.status = "disabled"
    await db_session.commit()
    unknown = str(uuid.uuid4())
    for bad, said in ((str(gone.id), "gone"), (unknown, unknown)):
        ids = {"ids": [str(carol.id), bad]}
        result = await _use(db_session, row, lead, cipher, turn, "add_to_group", ids)
        assert result["error"] == "invalid_arguments" and said in result["message"]
