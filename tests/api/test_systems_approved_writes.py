"""批准卡上列明的业务系统写操作：人点同意后 24 小时内照原样提交就直接执行，差一点都照旧发确认卡。"""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models import (
    Bot,
    BotSystemGrant,
    BusinessSystem,
    InteractionState,
    SystemCatalog,
    Task,
    User,
    WorkTask,
    WorkTaskEvent,
)
from coreman.core.systems_catalog import approved_writes, proxy, work_writes
from coreman.core.timeutils import utcnow
from coreman.core.work_tasks import agent_tools, approval, cards, service, view
from tests.api import test_systems_write_confirm as single
from tests.api.test_systems_catalog import bearer, call
from tests.api.test_systems_work_writes import _work
from tests.api.test_systems_write_confirm import draft, outcomes, posts, release, stage

fake = single.fake
PLAN = {
    "action": "补两张草稿单并作废旧单据",
    "impact": "只动这两张",
    "verify": "按编号再查一遍",
    "rollback": "作废新建的单据",
    "ships_code": False,
}
CANCEL = {
    "system": "stock",
    "operation_id": "cancelDocument",
    "path_params": {"id": "D1"},
    "body": {"reason": "录入错误"},
}
NOTE = {"title": "作废旧单据", "target": "单据 D1"}


@pytest.fixture(autouse=True)
def storage(app: Any, tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    app.state.settings = app.state.settings.model_copy(
        update={"object_storage_root": str(tmp_path)}
    )
    monkeypatch.setattr(proxy, "get_settings", lambda: app.state.settings)


def listed(sku: str, **extra: Any) -> dict[str, Any]:
    return {
        "system": "stock",
        "operation_id": "createDraft",
        "body": {"sku": sku, "quantity": 1},
        "title": f"给 {sku} 建一张草稿单",
        **extra,
    }


async def _ready(client: Any, app: Any, db_session: AsyncSession) -> tuple[Bot, User, Task, Any]:
    """目录已经拉过的一轮。"""
    bot, _, user, task, _, row = await _work(db_session, app)
    auth = bearer(app, task, user)
    await call(client, auth, "systems_describe", {"system": "stock", "operation_id": "createDraft"})
    return bot, user, task, row


async def _request(
    db_session: AsyncSession, bot: Bot, task: Task, row: WorkTask, writes: Any
) -> dict[str, Any]:
    out = await agent_tools.invoke(
        db_session,
        row,
        bot,
        "request_approval",
        {**PLAN, "writes": writes},
        chat_task_id=task.id,
        base_url="https://example.test",
    )
    await db_session.commit()
    return out


async def _approve(
    db_session: AsyncSession, bot: Bot, user: User, task: Task, row: WorkTask, writes: Any
) -> WorkTaskEvent:
    """请批准、他点了同意。"""
    out = await _request(db_session, bot, task, row, writes)
    assert out.get("ok"), out
    asked = await db_session.scalar(
        select(WorkTaskEvent)
        .where(WorkTaskEvent.work_task_id == row.id, WorkTaskEvent.kind == "approval_request")
        .order_by(WorkTaskEvent.id.desc())
    )
    assert asked is not None
    service.ask_approve(row, user.id, PLAN["action"], proposal=asked.agent_detail["proposal"])
    await db_session.flush()
    result = await service.answer(
        db_session, row, user, ask_id=row.ask["id"], option="approve", text="", channel="feishu"
    )
    row.status, row.waiting_on = "in_progress", None
    await db_session.commit()
    assert result.approved is not None
    return result.approved


async def _done(db_session: AsyncSession, row: WorkTask) -> list[WorkTaskEvent]:
    found = await db_session.scalars(
        select(WorkTaskEvent)
        .where(WorkTaskEvent.work_task_id == row.id, WorkTaskEvent.kind == approved_writes.EVENT)
        .order_by(WorkTaskEvent.id)
    )
    return list(found)


async def test_a_listed_write_runs_once_without_another_card(client, app, db_session, fake) -> None:
    bot, user, task, row = await _ready(client, app, db_session)
    event = await _approve(
        db_session, bot, user, task, row, [listed("SKU-1"), {**CANCEL, **NOTE_ARGS}]
    )
    # 键的先后、写法不一样，规范化后是同一个请求。
    same = {**draft("SKU-1"), "body": {"quantity": 1, "sku": "SKU-1"}}
    first, cancelled, again = await stage(client, app, task, user, same, CANCEL, same)
    assert first["ok"] and cancelled["ok"], (first, cancelled)
    assert "批准" in first["note"]
    # 每条只能用一次：第二次照旧发确认卡。
    assert again["status"] == "pending_confirmation"
    assert len(posts(fake)) == 2 and await release(app, task)
    assert [o for _, o in await outcomes(db_session)] == [
        "work_approved_ok",
        "work_approved_ok",
        "proposed",
    ]
    one, two = await _done(db_session, row)
    assert "同意" in one.human_text and "SKU-1" in one.human_text
    assert one.agent_detail["approved"] == event.id
    assert one.agent_detail["ask_id"] == event.agent_detail["ask_id"]
    assert "D1" in two.agent_detail["text"]


NOTE_ARGS = {"title": NOTE["title"], "target": NOTE["target"]}


@pytest.mark.parametrize("environment", ["production", "sand"])
async def test_it_works_on_live_systems(client, app, db_session, fake, environment) -> None:
    bot, user, task, row = await _ready(client, app, db_session)
    system = await db_session.get(BusinessSystem, "stock")
    system.environment = environment
    await db_session.commit()
    await _approve(db_session, bot, user, task, row, [listed("SKU-1")])
    (out,) = await stage(client, app, task, user, draft("SKU-1"))
    assert out["ok"]


async def test_two_calls_at_once_use_it_once(client, app, db_session, fake) -> None:
    bot, user, task, row = await _ready(client, app, db_session)
    await _approve(db_session, bot, user, task, row, [listed("SKU-1")])
    auth = bearer(app, task, user)
    outs = await asyncio.gather(
        *(call(client, auth, "systems_call", draft("SKU-1")) for _ in range(3))
    )
    assert sum(1 for out in outs if out.get("ok")) == 1
    assert len(posts(fake)) == 1


async def _still_asks(client, app, db_session, fake, task, user, args=None) -> None:
    before = len(posts(fake))
    (out,) = await stage(client, app, task, user, args or draft("SKU-1"))
    assert out.get("status") == "pending_confirmation", out
    assert len(posts(fake)) == before


@pytest.mark.parametrize(
    "change",
    [
        {"body": {"sku": "SKU-1", "quantity": 2}},
        {"body": {"sku": "SKU-2", "quantity": 1}},
    ],
)
async def test_any_difference_still_asks(client, app, db_session, fake, change) -> None:
    bot, user, task, row = await _ready(client, app, db_session)
    await _approve(db_session, bot, user, task, row, [listed("SKU-1")])
    await _still_asks(client, app, db_session, fake, task, user, {**draft("SKU-1"), **change})


async def test_a_changed_header_still_asks(client, app, db_session, fake) -> None:
    bot, user, task, row = await _ready(client, app, db_session)
    price = {
        "system": "stock",
        "operation_id": "setPrice",
        "headers": {"If-Match": "12"},
        "body": {"price": 9},
    }
    await _approve(db_session, bot, user, task, row, [{**price, "title": "改价格"}])
    note = {"note": {"title": "改价格", "target": "SKU-1"}}
    await _still_asks(
        client, app, db_session, fake, task, user, {**price, "headers": {"If-Match": "13"}, **note}
    )
    (out,) = await stage(client, app, task, user, price)
    assert out["ok"] and fake.matched == ["12"]


async def test_a_day_later_it_asks_again(client, app, db_session, fake) -> None:
    bot, user, task, row = await _ready(client, app, db_session)
    event = await _approve(db_session, bot, user, task, row, [listed("SKU-1")])
    event.created_at = utcnow() - timedelta(hours=24, minutes=1)
    await db_session.commit()
    await _still_asks(client, app, db_session, fake, task, user)


async def test_someone_elses_approval_does_not_count(client, app, db_session, fake) -> None:
    bot, user, task, row = await _ready(client, app, db_session)
    event = await _approve(db_session, bot, user, task, row, [listed("SKU-1")])
    event.actor_id = str(uuid.uuid4())
    await db_session.commit()
    await _still_asks(client, app, db_session, fake, task, user)


@pytest.mark.parametrize("kind", ["approve_decline", "review_reject", "reopened", "delivered"])
async def test_an_overturned_or_finished_approval_is_gone(
    client, app, db_session, fake, kind
) -> None:
    bot, user, task, row = await _ready(client, app, db_session)
    await _approve(db_session, bot, user, task, row, [listed("SKU-1")])
    service.add_event(db_session, row, kind=kind, actor_type="human", actor_id=str(user.id))
    await db_session.commit()
    await _still_asks(client, app, db_session, fake, task, user)


async def test_while_a_new_request_waits_nothing_runs(client, app, db_session, fake) -> None:
    """又请他批准、还没答的时候：前一张卡批的也先不用。"""
    bot, user, task, row = await _ready(client, app, db_session)
    await _approve(db_session, bot, user, task, row, [listed("SKU-1")])
    service.ask_approve(row, user.id, "换个做法", proposal=None)
    await db_session.commit()
    before = len(posts(fake))
    (out,) = await stage(client, app, task, user, draft("SKU-1"))
    assert not out.get("ok") and len(posts(fake)) == before


@pytest.mark.parametrize("change", ["paused", "cancelled", "root_paused", "root_cancelled"])
async def test_a_paused_or_cancelled_task_uses_no_approval(
    client, app, db_session, fake, monkeypatch, change
) -> None:
    """人刚点了暂停或取消，这一轮还没停下来：批准过的正式环境写操作也不能再直接发出去。"""
    bot, user, task, row = await _ready(client, app, db_session)
    await _approve(db_session, bot, user, task, row, [listed("SKU-1")])
    at = await db_session.get(WorkTask, row.root_id) if change.startswith("root_") else row
    assert at is not None and (at.id != row.id) == change.startswith("root_")
    if change.endswith("paused"):
        at.status, at.waiting_on = "waiting", {"kind": "paused", "human_text": "alice暂停了"}
    else:
        at.status = "cancelled"
    await db_session.commit()

    # 调用进来时任务还开着，查到批准之后才被停下。
    async def still(*_: Any) -> bool:
        return True

    monkeypatch.setattr(work_writes, "direct", still)
    before = len(posts(fake))
    (out,) = await stage(client, app, task, user, draft("SKU-1"))
    assert not out.get("ok") and len(posts(fake)) == before
    assert await _done(db_session, row) == []


async def test_an_earlier_card_still_counts_after_another_approval(
    client, app, db_session, fake
) -> None:
    bot, user, task, row = await _ready(client, app, db_session)
    await _approve(db_session, bot, user, task, row, [listed("SKU-1")])
    await _approve(db_session, bot, user, task, row, [listed("SKU-2")])
    first, second = await stage(client, app, task, user, draft("SKU-1"), draft("SKU-2"))
    assert first["ok"] and second["ok"]


async def test_a_changed_operation_asks_again(client, app, db_session, fake) -> None:
    """批准之后操作的定义变了（例如风险变高）：他同意的不是现在这个。"""
    bot, user, task, row = await _ready(client, app, db_session)
    await _approve(db_session, bot, user, task, row, [listed("SKU-1")])
    catalog = await db_session.get(SystemCatalog, "stock")
    compiled = json.loads(json.dumps(catalog.compiled))
    compiled["operations"]["createDraft"]["risk"] = "destructive"
    catalog.compiled, catalog.spec_sha256 = compiled, "0" * 64
    await db_session.commit()
    await _still_asks(client, app, db_session, fake, task, user)


async def test_a_failure_uses_it_up(client, app, db_session, fake) -> None:
    import httpx

    bot, user, task, row = await _ready(client, app, db_session)
    await _approve(db_session, bot, user, task, row, [listed("SKU-1")])
    fake.routes[("POST", "/api/stock/documents")] = lambda request: httpx.Response(
        500, json={"message": "boom"}
    )
    first, again = await stage(client, app, task, user, draft("SKU-1"), draft("SKU-1"))
    assert first["ok"] is False and "用掉" in first["note"]
    assert again["status"] == "pending_confirmation"
    (event,) = await _done(db_session, row)
    assert "没有成功" in event.human_text


async def test_an_approval_without_a_list_changes_nothing(client, app, db_session, fake) -> None:
    """老的批准（没有清单）照旧：写操作仍发确认卡，卡片、说明照常显示。"""
    bot, user, task, row = await _ready(client, app, db_session)
    event = await _approve(db_session, bot, user, task, row, None)
    assert "writes" not in event.agent_detail["proposal"]
    assert len(approval.lines(event.agent_detail["proposal"])) == 5
    await _still_asks(client, app, db_session, fake, task, user)
    text = await approval.note(db_session, row, user.id)
    assert text is not None and "批准不替代平台的业务系统确认卡" in text


# ---- 收哪些 ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("item", "said"),
    [
        (
            {"system": "stock", "operation_id": "refundSupplier", "title": "退款"},
            "资金",
        ),
        ({"system": "stock", "operation_id": "listDocuments", "title": "查单据"}, "只读"),
        ({"system": "stock", "operation_id": "noSuch", "title": "x"}, "noSuch"),
        ({"system": "billing", "operation_id": "createDraft", "title": "x"}, "billing"),
        (listed("SKU-1", body={"sku": "SKU-1"}), "quantity"),
        (listed("SKU-1", title=""), "title"),
        (listed("SKU-1", batch={"upload_id": "x"}), "batch"),
        (listed("S" * 400, title="建单"), "太长"),
        (listed("SKU-1", title="合并 PR #12"), "合并卡"),
    ],
)
async def test_what_the_list_refuses(client, app, db_session, fake, item, said) -> None:
    bot, _, task, row = await _ready(client, app, db_session)
    out = await _request(db_session, bot, task, row, [item])
    assert out["error"] == "invalid_arguments" and said in out["message"], out


async def test_duplicates_and_long_lists_are_refused(client, app, db_session, fake) -> None:
    bot, _, task, row = await _ready(client, app, db_session)
    same = {**listed("SKU-1"), "body": {"quantity": 1, "sku": "SKU-1"}}
    out = await _request(db_session, bot, task, row, [listed("SKU-1"), same])
    assert out["error"] == "invalid_arguments" and "重复" in out["message"]
    out = await _request(db_session, bot, task, row, [listed(f"SKU-{n}") for n in range(11)])
    assert out["error"] == "invalid_arguments" and "10" in out["message"]


async def test_the_employee_needs_the_write_grant(client, app, db_session, fake) -> None:
    bot, _, task, row = await _ready(client, app, db_session)
    grant = await db_session.get(BotSystemGrant, (bot.id, "stock"))
    grant.allow_write = False
    await db_session.commit()
    out = await _request(db_session, bot, task, row, [listed("SKU-1")])
    assert out["error"] == "invalid_arguments" and "系统权限" in out["message"]


@pytest.mark.parametrize(
    ("path", "operation_id"),
    [
        ("/api/repos/{repo}/pulls/{number}/merge", "mergePull"),
        ("/api/apps/{id}/deploy", "deployApp"),
        ("/api/apps/{id}/actions", "rollbackApp"),
        ("/api/repos/{repo}/releases", "createEntry"),
    ],
)
def test_operations_that_ship_code_never_enter_the_list(path, operation_id) -> None:
    op = {"path": path, "summary": "做一件事"}
    assert approved_writes.ships(op, operation_id, "做一件事")
    assert not approved_writes.ships(
        {"path": "/api/stock/release", "summary": "释放库存"}, "releaseStock", "释放预留库存"
    )


# ---- 给人看、给 AI 看 ----------------------------------------------------------------------


async def test_the_card_lists_every_write_in_plain_words(client, app, db_session, fake) -> None:
    bot, user, task, row = await _ready(client, app, db_session)
    await _request(db_session, bot, task, row, [listed("SKU-1"), {**CANCEL, **NOTE_ARGS}])
    asked = await db_session.scalar(
        select(WorkTaskEvent).where(WorkTaskEvent.kind == "approval_request")
    )
    proposal = asked.agent_detail["proposal"]
    service.ask_approve(row, user.id, PLAN["action"], proposal=proposal)
    shown = "\n".join(cards.plan_lines(row.ask))
    assert "不再另发确认卡" in shown and "24 小时" in shown
    assert "1. 库存 · " in shown and "给 SKU-1 建一张草稿单" in shown and "SKU-1" in shown
    assert "作废旧单据" in shown and "id=D1" in shown and "录入错误" in shown
    # 删了恢复不了的要写明。
    assert "删除后无法恢复" in shown


async def test_a_long_object_is_shown_whole(client, app, db_session, fake) -> None:
    """对象写在网址里：再长也要在卡上看得全，不能中间省掉一截让他同意。"""
    bot, _, task, row = await _ready(client, app, db_session)
    whole = "D" + "0123456789" * 12
    item = {**CANCEL, **NOTE_ARGS, "path_params": {"id": whole}}
    await _request(db_session, bot, task, row, [item])
    asked = await db_session.scalar(
        select(WorkTaskEvent).where(WorkTaskEvent.kind == "approval_request")
    )
    assert whole in "\n".join(approval.lines(asked.agent_detail["proposal"]))


async def test_the_page_never_gets_the_raw_request(client, app, db_session, fake) -> None:
    """自己做、照方案做的那一份（doing）也只给人看的那几行，不带请求体和摘要。"""
    bot, user, task, row = await _ready(client, app, db_session)
    event = await _approve(db_session, bot, user, task, row, [listed("SKU-1")])
    service.ask_approve(row, user.id, PLAN["action"], proposal=None)
    row.ask = {**row.ask, "doing": event.agent_detail["proposal"]}
    doing = view.ask_out(row, {}, user)["doing"]
    assert all(isinstance(one, str) for one in doing["writes"]), doing["writes"]


async def test_the_next_turn_is_told_what_is_left(client, app, db_session, fake) -> None:
    bot, user, task, row = await _ready(client, app, db_session)
    await _approve(db_session, bot, user, task, row, [listed("SKU-1"), listed("SKU-2")])
    text = await approval.note(db_session, row, user.id)
    assert text is not None
    assert '"sku": "SKU-1"' in text and '"sku": "SKU-2"' in text and "createDraft" in text
    assert "列明的" in text and "批准不替代平台的业务系统确认卡" in text
    await stage(client, app, task, user, draft("SKU-1"))
    text = await approval.note(db_session, row, user.id)
    assert text is not None and '"sku": "SKU-1"' not in text and '"sku": "SKU-2"' in text


async def test_work_handed_to_a_person_can_carry_the_list(client, app, db_session, fake) -> None:
    """派给人的方案（create_task 的 proposal）一样能带：执行的是方案里那位员工。"""
    bot, _, user, task, root, row = await _work(db_session, app)
    lead = await db_session.get(Bot, root.assignee_bot_id)
    bot.accept_bot_help = True
    await db_session.commit()
    auth = bearer(app, task, user)
    await call(client, auth, "systems_describe", {"system": "stock", "operation_id": "createDraft"})
    args = {
        "title": "补草稿单",
        "brief": "见方案",
        "assignee": {"type": "human", "id": str(user.id)},
        "proposal": {**PLAN, "bot_id": str(bot.id), "writes": [listed("SKU-1")]},
    }
    made = await agent_tools.invoke(
        db_session, root, lead, "create_task", args, chat_task_id=task.id, base_url="https://e.test"
    )
    await db_session.commit()
    assert "code" in made, made
    child = await db_session.scalar(select(WorkTask).where(WorkTask.code == made["code"]))
    assert child.ask["proposal"]["writes"][0]["operation_id"] == "createDraft"


async def test_the_states_stay_empty_when_everything_was_approved(
    client, app, db_session, fake
) -> None:
    bot, user, task, row = await _ready(client, app, db_session)
    await _approve(db_session, bot, user, task, row, [listed("SKU-1")])
    await stage(client, app, task, user, draft("SKU-1"))
    assert (await db_session.scalars(select(InteractionState))).all() == []
    assert not await release(app, task)
