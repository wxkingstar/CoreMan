"""任务页接口：所有登录成员都能看列表和详情，包括给 Agent 看的那一层。"""

from __future__ import annotations

import httpx
import pytest
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models import (
    GroupObserveDecision,
    Task,
    User,
    UserIdentity,
    UserReached,
    WorkTask,
    WorkTaskEvent,
    WorkTaskSignal,
)
from coreman.core.timeutils import utcnow
from coreman.core.work_tasks import aftercare, service
from tests.api.conftest import _attach_session, login_as
from tests.api.my_assistant_helpers import as_bot_token, as_cli
from tests.integration.worker_helpers import seed_bot


async def _seed(db_session: AsyncSession) -> WorkTask:
    bot, _, _ = await seed_bot(db_session)
    decision = GroupObserveDecision(
        bot_id=bot.id,
        chat_id="oc_1",
        mode="shadow",
        outcome="dispatched",
        probability=0.9,
        state={"recent_messages": [{"sender": "李雷", "sender_kind": "human", "text": "退货率?"}]},
        dispatch={"plan": {"action": "create"}},
    )
    db_session.add(decision)
    await db_session.flush()
    task = WorkTask(
        title="查上周退货率",
        summary="算出上周退货率",
        status="shadow",
        platform="feishu",
        chat_id="oc_1",
        requester_name="李雷",
        assignee_bot_id=bot.id,
        dispatcher_bot_id=bot.id,
        decision_id=decision.id,
        brief="口径按退货单数除以签收单数",
    )
    db_session.add(task)
    await db_session.flush()
    db_session.add(
        WorkTaskEvent(
            work_task_id=task.id,
            kind="created",
            actor_type="bot",
            actor_id=str(bot.id),
            human_text="试运行：调度员会交给销售",
            agent_detail={"reason": "数据问题"},
        )
    )
    await db_session.commit()
    return task


async def test_any_member_sees_tasks_and_the_agent_layer(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    task = await _seed(db_session)
    await login_as(client, db_session, role="member")
    listed = await client.get("/api/admin/work-tasks", params={"status": "shadow"})
    assert listed.status_code == 200
    data = listed.json()["data"]
    assert [i["code"] for i in data["items"]] == [task.code]
    assert data["items"][0]["assignee"]["name"] == "销售"
    assert data["counts"] == {"shadow": 1}
    assert (await client.get("/api/admin/work-tasks", params={"q": "库存"})).json()["data"][
        "items"
    ] == []
    detail = (await client.get(f"/api/admin/work-tasks/{task.code}")).json()["data"]
    assert detail["events"][0]["human_text"] == "试运行：调度员会交给销售"
    assert detail["events"][0]["actor_name"] == "销售"
    assert detail["agent"]["brief"] == "口径按退货单数除以签收单数"
    assert detail["agent"]["decision"]["recent_messages"][0]["text"] == "退货率?"
    assert detail["agent"]["decision"]["dispatch"] == {"plan": {"action": "create"}}
    assert (await client.get("/api/admin/work-tasks/T-999999")).status_code == 404
    assert (await client.get("/api/admin/work-tasks", params={"status": "x"})).status_code == 400


async def test_detail_lists_avatars_of_the_people_in_it(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    task = await _seed(db_session)
    me = await login_as(client, db_session, role="member", display_name="韩梅梅")
    me.avatar_url = "https://example.com/hmm.png"
    task.requester_user_id = me.id
    await db_session.commit()
    detail = (await client.get(f"/api/admin/work-tasks/{task.code}")).json()["data"]
    assert detail["avatars"] == {"韩梅梅": "https://example.com/hmm.png"}


async def test_the_list_shows_goals_only_and_counts_what_is_inside(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    """列表默认只列顶层的事；拆出来的步骤和问人的决策点收在它下面，只写个数。"""
    root = await _seed(db_session)
    root.status, root.root_id = "in_progress", root.id
    asker = await _member(db_session, "asked")
    rows = [
        WorkTask(title="对齐接口文档", status="done", parent_id=root.id, root_id=root.id, depth=1),
        WorkTask(
            title="仓储侧开发", status="in_progress", parent_id=root.id, root_id=root.id, depth=1
        ),
        WorkTask(
            title="问：结算口径按哪种？",
            status="todo",
            parent_id=root.id,
            root_id=root.id,
            depth=1,
            code=f"{root.code}-Q1",
            brief="[问题]\n背景",
            assignee_user_id=asker.id,
        ),
    ]
    db_session.add_all(rows)
    await db_session.commit()
    await login_as(client, db_session, role="member")

    listed = (await client.get("/api/admin/work-tasks")).json()["data"]
    assert [i["code"] for i in listed["items"]] == [root.code]
    assert {k: listed["items"][0][k] for k in ("steps", "steps_done", "decisions")} == {
        "steps": 2,
        "steps_done": 1,
        "decisions": 1,
    }
    assert listed["items"][0]["decisions_open"] == 1
    assert listed["counts"] == {"in_progress": 1}

    # 要逐条看、或者按关键词找时，步骤和决策点照样列得出来。
    everything = (await client.get("/api/admin/work-tasks", params={"scope": "all"})).json()
    assert len(everything["data"]["items"]) == 4
    found = (await client.get("/api/admin/work-tasks", params={"q": "仓储侧"})).json()["data"]
    assert [i["title"] for i in found["items"]] == ["仓储侧开发"]


async def test_the_home_list_tells_me_what_is_coming_my_way(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    """还在进行的事里，后续步骤点到我名字的：现在不用我处理，但提前让我看到。"""
    await login_as(client, db_session, display_name="alice")
    root = WorkTask(title="订单与仓储系统对接", status="in_progress")
    db_session.add(root)
    await db_session.flush()
    root.root_id = root.id
    db_session.add_all(
        [
            WorkTask(title="两边联调", status="in_progress", parent_id=root.id, root_id=root.id),
            WorkTaskEvent(
                work_task_id=root.id,
                kind="plan",
                actor_type="bot",
                human_text="",
                agent_detail={"steps": ["两边联调", "请 alice 同意合并", "合并后发测试环境"]},
            ),
        ]
    )
    await db_session.commit()

    home = (await client.get("/api/admin/work-tasks", params={"view": "needs_me"})).json()["data"]
    assert home["items"] == []
    assert home["upcoming"] == [
        {"code": root.code, "title": "订单与仓储系统对接", "step": "请 alice 同意合并"}
    ]
    # 别的栏不算这个；事情办完了也不再预告。
    assert (await client.get("/api/admin/work-tasks")).json()["data"]["upcoming"] == []
    root.status = "done"
    await db_session.commit()
    home = (await client.get("/api/admin/work-tasks", params={"view": "needs_me"})).json()["data"]
    assert home["upcoming"] == []


async def test_detail_lists_where_the_after_delivery_items_went(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    alice = await login_as(client, db_session, display_name="alice")
    made = (await client.post("/api/admin/work-tasks", json={"title": "对接仓储系统"})).json()
    code = made["data"]["code"]
    other = (await client.post("/api/admin/work-tasks", json={"title": "配好告警群"})).json()
    row = await db_session.scalar(select(WorkTask).where(WorkTask.code == code))
    row.status, row.summary = "done", "测试环境联调通过"
    # 以前交付时留的「还要人处理」清单不再显示，也没有地方勾了：存量一并关掉。
    db_session.add(
        WorkTaskEvent(
            work_task_id=row.id,
            kind="submitted",
            actor_type="human",
            actor_id=str(alice.id),
            human_text="交付",
            agent_detail={"followups": ["合并 PR #12"]},
        )
    )
    db_session.add(
        WorkTaskEvent(
            work_task_id=row.id,
            kind="aftercare",
            actor_type="bot",
            human_text="待办：alice 配好告警群",
            agent_detail={
                "kind": "todo",
                "to_id": str(alice.id),
                "to_name": "alice",
                "text": "配好告警群",
                "code": other["data"]["code"],
            },
        )
    )
    await db_session.commit()

    seen = (await client.get(f"/api/admin/work-tasks/{code}")).json()["data"]["overview"]
    assert "followups" not in seen
    assert seen["aftercare"] == [
        {
            "kind": "todo",
            "to_name": "alice",
            "text": "配好告警群",
            "code": other["data"]["code"],
            "status": "todo",
            "choice": "",
        }
    ]
    gone = await client.post(f"/api/admin/work-tasks/{code}/followups/0", json={"done": True})
    assert gone.status_code in (404, 405)


async def test_starting_everything_handed_to_agents_after_delivery(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    """交付后安排给 AI 员工的事：任务页上点一下一起开工，以点的人的身份做；管不了的人点不了。"""
    bot = await _feishu_bot(db_session)
    alice = await login_as(client, db_session, display_name="alice")
    db_session.add(UserIdentity(user_id=alice.id, platform="feishu", platform_user_id="ou_alice"))
    await db_session.commit()
    made = await client.post("/api/admin/work-tasks", json={"title": "对接仓储系统"})
    row = await db_session.scalar(
        select(WorkTask).where(WorkTask.code == made.json()["data"]["code"])
    )
    row.status, row.summary = "done", "已上线"
    item = {"kind": "ai", "to_id": str(bot.id), "to_name": bot.name, "text": "补测试"}
    await aftercare.route(db_session, row, [item], bot=bot, result="已上线", base_url="")
    await db_session.commit()
    page = f"/api/admin/work-tasks/{row.code}"
    (left,) = (await client.get(page)).json()["data"]["overview"]["follow"]
    assert (left["text"], left["code"], left["choice"]) == ("补测试", "", "")
    later = {"picks": {left["key"]: "later"}}
    put_off = (await client.post(f"{page}/start-follow-ups", json=later)).json()["data"]
    assert [x["choice"] for x in put_off["overview"]["follow"]] == ["later"]
    wrong = {"picks": {left["key"]: "maybe"}}
    assert (await client.post(f"{page}/start-follow-ups", json=wrong)).status_code == 422

    started = await client.post(f"{page}/start-follow-ups")
    assert started.json()["data"]["overview"]["follow"] == []
    task = await db_session.scalar(select(WorkTask).where(WorkTask.title == "补测试"))
    assert task.claimed_at is not None and task.principal_user_id == alice.id
    assert (await client.post(f"{page}/start-follow-ups")).status_code == 409
    await login_as(client, db_session, display_name="bob")
    assert (await client.post(f"{page}/start-follow-ups")).status_code == 403


async def test_the_list_leaves_out_automatic_records_unless_asked(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    """自动记下的接口任务、求助默认不列：它们是机器之间的流水，一多就把人建的事淹没了。"""
    alice = await login_as(client, db_session, display_name="alice")
    made = (await client.post("/api/admin/work-tasks", json={"title": "整理供应商名单"})).json()
    mine = made["data"]["code"]
    db_session.add_all(
        [
            WorkTask(
                title="业务系统发起的私聊任务",
                status="done",
                source="api",
                origin_ref="api:1",
                requester_user_id=alice.id,
                principal_user_id=alice.id,
            ),
            WorkTask(
                title="求助：库存口径",
                status="in_progress",
                source="collaboration",
                origin_ref="bot_help:1",
                principal_user_id=alice.id,
            ),
        ]
    )
    await db_session.commit()

    for view in ("all", "created"):
        listed = (await client.get("/api/admin/work-tasks", params={"view": view})).json()["data"]
        assert [i["code"] for i in listed["items"]] == [mine], view
        assert listed["counts"] == {"todo": 1}
    # 要看时带 records；按关键词找时不用带也找得到。
    everything = (await client.get("/api/admin/work-tasks", params={"records": True})).json()
    assert {i["title"] for i in everything["data"]["items"]} == {
        "整理供应商名单",
        "业务系统发起的私聊任务",
        "求助：库存口径",
    }
    found = (await client.get("/api/admin/work-tasks", params={"q": "库存口径"})).json()["data"]
    assert [i["mirror"] for i in found["items"]] == [True]
    # 只看还没结束的：首页「我发起、还在进行的」用。
    params = {"view": "created", "unfinished": True, "records": True}
    going = (await client.get("/api/admin/work-tasks", params=params)).json()["data"]
    assert {i["status"] for i in going["items"]} == {"todo", "in_progress"}


# ---- 任务平台：人在网页上的操作 --------------------------------------------------------------


async def _member(db_session: AsyncSession, name: str) -> User:
    user = User(login_name=name, display_name=name, email=f"{name}@example.test", role="member")
    db_session.add(user)
    await db_session.flush()
    return user


@pytest.mark.parametrize("by", ["page", "command line", "bot token"])
async def test_an_answer_says_whether_the_person_was_on_the_page(
    client: httpx.AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, by: str
) -> None:
    """命令行、令牌可能在 Agent 手里：和本人在页面上点的分开记。"""
    bob = await _member(db_session, "bob")
    await login_as(client, db_session, display_name="alice")
    made = await client.post(
        "/api/admin/work-tasks",
        json={"title": "整理名单", "assignee": {"type": "human", "id": str(bob.id)}},
    )
    task = made.json()["data"]
    await _attach_session(client, db_session, bob)
    if by == "command line":
        await as_cli(client, db_session, bob)
    elif by == "bot token":
        as_bot_token(client, monkeypatch, bob)
    ok = await client.post(
        f"/api/admin/work-tasks/{task['code']}/answer",
        json={"ask_id": task["ask"]["id"], "option": "accept"},
    )
    assert ok.status_code == 200, ok.text
    event = await db_session.scalar(
        select(WorkTaskEvent).where(WorkTaskEvent.kind == "accept_accept")
    )
    assert event.agent_detail["channel"] == ("web" if by == "page" else "api")


async def _feishu_bot(db_session: AsyncSession):
    bot, _, _ = await seed_bot(db_session)
    bot.platform = "feishu"
    await db_session.commit()
    return bot


async def test_person_to_person_accept_and_deliver(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    bob = await _member(db_session, "bob")
    alice = await login_as(client, db_session, display_name="alice")
    made = await client.post(
        "/api/admin/work-tasks",
        json={
            "title": "整理供应商名单",
            "summary": "列出上季度合作过的",
            "assignee": {"type": "human", "id": str(bob.id)},
        },
    )
    assert made.status_code == 200, made.text
    task = made.json()["data"]
    assert task["status"] == "todo" and task["assignee"]["name"] == "bob"
    assert task["ask"]["kind"] == "accept" and task["ask"]["mine"] is False
    assert task["now"].startswith("等bob做")
    code = task["code"]

    await _attach_session(client, db_session, bob)
    mine = (await client.get("/api/admin/work-tasks", params={"view": "needs_me"})).json()["data"]
    assert [i["code"] for i in mine["items"]] == [code] and mine["needs_me"] == 1
    ask = mine["items"][0]["ask"]
    assert ask["mine"] is True
    assert [o["label"] for o in ask["options"]] == [
        "已完成",
        "收到",
        "转给别人",
        "不该我做",
        "不用做",
    ]
    # 不该我做要写理由。
    bad = await client.post(
        f"/api/admin/work-tasks/{code}/answer", json={"ask_id": ask["id"], "option": "decline"}
    )
    assert bad.status_code == 422
    # 有话要问：转给提出人回复，不再是被派的人的待办；他回复后再回到被派的人手上。
    other = await client.post(
        f"/api/admin/work-tasks/{code}/answer",
        json={"ask_id": ask["id"], "option": "other", "text": "明天再看可以吗"},
    )
    asked = other.json()["data"]["ask"]
    assert asked["kind"] == "asked" and asked["mine"] is False
    assert asked["said"] == "bob：明天再看可以吗"
    mine = (await client.get("/api/admin/work-tasks", params={"view": "needs_me"})).json()["data"]
    assert mine["items"] == []
    await _attach_session(client, db_session, alice)
    mine = (await client.get("/api/admin/work-tasks", params={"view": "needs_me"})).json()["data"]
    assert [i["code"] for i in mine["items"]] == [code]
    said = await client.post(
        f"/api/admin/work-tasks/{code}/answer",
        json={"ask_id": asked["id"], "option": "again", "text": "可以"},
    )
    renewed = said.json()["data"]["ask"]
    assert renewed["kind"] == "accept" and renewed["said"] == "alice：可以"
    await _attach_session(client, db_session, bob)
    stale = await client.post(
        f"/api/admin/work-tasks/{code}/answer", json={"ask_id": ask["id"], "option": "accept"}
    )
    assert stale.status_code == 409
    ok = await client.post(
        f"/api/admin/work-tasks/{code}/answer", json={"ask_id": renewed["id"], "option": "accept"}
    )
    # 早先的「接受」（旧的命令行、接口调用）照收：等于自己做，问题还在他手上，等他点「已完成」。
    own = ok.json()["data"]
    assert own["status"] == "in_progress" and own["now"] == "bob在做，做完点「已完成」"
    assert own["ask"]["mine"] and own["ask"]["options"][0] == {"key": "done", "label": "已完成"}
    # 同一个问题再答一次（例如卡片上又点了）：已经变了。
    again = await client.post(
        f"/api/admin/work-tasks/{code}/answer", json={"ask_id": ask["id"], "option": "accept"}
    )
    assert again.status_code == 409
    done = await client.post(
        f"/api/admin/work-tasks/{code}/complete", json={"text": "名单已放进共享表"}
    )
    data = done.json()["data"]
    assert data["status"] == "done" and data["summary"] == "名单已放进共享表"
    texts = [e["human_text"] for e in data["events"]]
    assert "bob：有话要问，明天再看可以吗" in texts and "bob已完成：名单已放进共享表" in texts
    assert alice.id != bob.id


async def test_handing_to_an_agent_waits_to_be_driven_and_review_reject_reruns(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    bot = await _feishu_bot(db_session)
    alice = await login_as(client, db_session, display_name="alice")
    made = await client.post(
        "/api/admin/work-tasks",
        json={
            "title": "查上周退货率",
            "brief": "口径按退货单数除以签收单数",
            "assignee": {"type": "bot", "id": str(bot.id)},
        },
    )
    task = made.json()["data"]
    assert task["needs_drive"] is True and task["start_mode"] == "manual"
    assert task["review_required"] is True and task["reviewer"]["id"] == str(alice.id)
    assert "还没开工" in task["now"] and f"做 {task['code']}" in task["now"]
    mine = (await client.get("/api/admin/work-tasks", params={"view": "needs_me"})).json()["data"]
    assert [i["code"] for i in mine["items"]] == [task["code"]]
    # 没有被叫开工：不会排任何一轮。
    assert (await db_session.scalar(select(func.count()).select_from(Task))) == 0

    # 交付后待验收，退回：要排一轮重做（代表人和员工私聊过、有飞书身份）。
    db_session.add(UserIdentity(user_id=alice.id, platform="feishu", platform_user_id="ou_alice"))
    db_session.add(UserReached(bot_id=bot.id, user_id=alice.id, platform_chat_id="oc_dm"))
    row = await db_session.scalar(select(WorkTask).where(WorkTask.code == task["code"]))
    service.to_review(row, "上周退货率 4.2%")
    row.claimed_at = row.created_at
    await db_session.commit()
    detail = (await client.get(f"/api/admin/work-tasks/{task['code']}")).json()["data"]
    assert detail["status"] == "review" and detail["ask"]["mine"] is True
    rejected = await client.post(
        f"/api/admin/work-tasks/{task['code']}/answer",
        json={"ask_id": detail["ask"]["id"], "option": "reject", "text": "要按渠道拆开"},
    )
    data = rejected.json()["data"]
    assert data["status"] == "waiting" and data["now"] == f"排队等{bot.name}开始"
    queued = await db_session.scalar(select(Task))
    assert queued.session_key == f"work:{task['code']}" and queued.user_id == alice.id
    assert (
        queued.payload["work_trigger"] == "rerun" and queued.payload["work_note"] == "要按渠道拆开"
    )


async def test_starting_an_agent_from_the_task_page(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    bot = await _feishu_bot(db_session)
    alice = await login_as(client, db_session, display_name="alice")
    body = {"title": "查上周退货率", "assignee": {"type": "bot", "id": str(bot.id)}}

    # 选了现在开工，但她没有飞书身份、没法以她的身份做：任务照样建好，告诉她原因，留着等人叫。
    made = (await client.post("/api/admin/work-tasks", json={**body, "start": True})).json()["data"]
    assert "没有飞书身份" in made["start_error"] and made["needs_drive"] is True
    assert made["status"] == "todo" and made["principal"]["id"] == str(alice.id)
    assert [e["human_text"] for e in made["events"] if e["kind"] == "start_failed"] == [
        f"没能直接开工：{made['start_error']}"
    ]
    assert (await db_session.scalar(select(func.count()).select_from(Task))) == 0
    refused = await client.post(f"/api/admin/work-tasks/{made['code']}/start")
    assert refused.status_code == 409 and "没有飞书身份" in refused.text

    # 有了飞书身份、还没和这位员工私聊过：照样能开工，这一轮不出声，结果记在任务上。
    db_session.add(UserIdentity(user_id=alice.id, platform="feishu", platform_user_id="ou_alice"))
    await db_session.commit()
    started = (await client.post(f"/api/admin/work-tasks/{made['code']}/start")).json()["data"]
    assert started["status"] == "waiting" and started["now"] == f"排队等{bot.name}开始"
    assert started["needs_drive"] is False and "start_error" not in started
    claimed = next(e for e in started["events"] if e["kind"] == "claimed")
    assert claimed["human_text"] == f"alice在任务页叫{bot.name}开工，以alice的身份做"
    assert claimed["agent_detail"]["reply"] == "task_page"
    queued = await db_session.scalar(select(Task))
    assert queued.session_key == f"work:{made['code']}" and queued.user_id == alice.id
    assert queued.payload["work_trigger"] == "web" and queued.payload["work_silent"] is True
    again = await client.post(f"/api/admin/work-tasks/{made['code']}/start")
    assert again.status_code == 409

    # 私聊过以后：回复发到她和它的私聊。新建时选现在开工，建好就排上；不选（接口默认）照旧等人叫。
    db_session.add(UserReached(bot_id=bot.id, user_id=alice.id, platform_chat_id="oc_dm"))
    await db_session.commit()
    now = (await client.post("/api/admin/work-tasks", json={**body, "start": True})).json()["data"]
    assert now["status"] == "waiting" and "start_error" not in now
    loud = await db_session.scalar(select(Task).order_by(Task.id.desc()).limit(1))
    assert loud.payload["work_silent"] is False
    later = (await client.post("/api/admin/work-tasks", json=body)).json()["data"]
    assert later["status"] == "todo" and later["needs_drive"] is True

    # 转交给 AI 员工时选现在开工也一样；交给人的任务没有开工这回事。
    plain = (await client.post("/api/admin/work-tasks", json={"title": "订团建场地"})).json()[
        "data"
    ]
    no_agent = await client.post(f"/api/admin/work-tasks/{plain['code']}/start")
    assert no_agent.status_code == 409 and "没有派给 AI 员工" in no_agent.text
    handed = await client.post(
        f"/api/admin/work-tasks/{plain['code']}/assign",
        json={"assignee": {"type": "bot", "id": str(bot.id)}, "start": True},
    )
    assert handed.json()["data"]["status"] == "waiting"
    # 两种转交的写法都写明是谁做的。
    assert "alice交给" in [e["human_text"] for e in handed.json()["data"]["events"]][1]
    assert (await db_session.scalar(select(func.count()).select_from(Task))) == 3


async def test_only_participants_change_a_task_but_anyone_can_comment(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    await login_as(client, db_session, display_name="alice")
    code = (await client.post("/api/admin/work-tasks", json={"title": "订团建场地"})).json()[
        "data"
    ]["code"]
    long = await client.post("/api/admin/work-tasks", json={"title": "x" * 31})
    assert long.status_code == 422
    await login_as(client, db_session, display_name="carol")
    assert (
        await client.post(f"/api/admin/work-tasks/{code}/cancel", json={"text": "不需要了"})
    ).status_code == 403
    commented = await client.post(
        f"/api/admin/work-tasks/{code}/comment", json={"text": "推荐 A 场地"}
    )
    assert commented.json()["data"]["can_manage"] is False
    watched = await client.post(f"/api/admin/work-tasks/{code}/watch", json={"on": True})
    assert watched.json()["data"]["watching"] is True
    listed = (await client.get("/api/admin/work-tasks", params={"view": "watching"})).json()
    assert [i["code"] for i in listed["data"]["items"]] == [code]
    # 管理员（AI 委员会、平台管理员）不是参与人也能改。
    await login_as(client, db_session, display_name="dave", role="ai_committee")
    assert (await client.get(f"/api/admin/work-tasks/{code}")).json()["data"]["can_manage"] is True
    assert (
        await client.post(f"/api/admin/work-tasks/{code}/cancel", json={"text": "不需要了"})
    ).status_code == 200


async def test_reject_still_counts_when_the_agent_cannot_take_it_back(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    """代表人没私聊过这位员工：退回照样生效，改成等人叫它开工。"""
    bot = await _feishu_bot(db_session)
    await login_as(client, db_session, display_name="alice")
    code = (
        await client.post(
            "/api/admin/work-tasks",
            json={"title": "查上周退货率", "assignee": {"type": "bot", "id": str(bot.id)}},
        )
    ).json()["data"]["code"]
    row = await db_session.scalar(select(WorkTask).where(WorkTask.code == code))
    service.to_review(row, "4.2%")
    row.claimed_at = row.created_at
    await db_session.commit()
    ask = (await client.get(f"/api/admin/work-tasks/{code}")).json()["data"]["ask"]
    assert ask["can_answer"] is True
    rejected = await client.post(
        f"/api/admin/work-tasks/{code}/answer",
        json={"ask_id": ask["id"], "option": "reject", "text": "按渠道拆开"},
    )
    data = rejected.json()["data"]
    assert rejected.status_code == 200 and data["status"] == "todo" and data["needs_drive"] is True
    assert any("没能自动交回" in e["human_text"] for e in data["events"])


async def test_changing_the_reviewer_moves_the_question(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    bob = await _member(db_session, "bob")
    await login_as(client, db_session, display_name="alice")
    code = (
        await client.post(
            "/api/admin/work-tasks",
            json={"title": "写周报", "assignee": {"type": "human", "id": str(bob.id)}},
        )
    ).json()["data"]["code"]
    row = await db_session.scalar(select(WorkTask).where(WorkTask.code == code))
    service.to_review(row, "写好了")
    await db_session.commit()
    carol = await _member(db_session, "carol")
    await db_session.commit()
    moved = await client.patch(
        f"/api/admin/work-tasks/{code}", json={"reviewer_user_id": str(carol.id)}
    )
    assert moved.json()["data"]["ask"]["to"]["id"] == str(carol.id)


async def test_stats_show_backlog_and_first_pass_rate(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    bob = await _member(db_session, "bob")
    await login_as(client, db_session, display_name="alice")
    for title in ("写周报", "订场地"):
        await client.post(
            "/api/admin/work-tasks",
            json={"title": title, "assignee": {"type": "human", "id": str(bob.id)}},
        )
    # 自动记下的记录不算进积压，按来源那张表里单独标出来。
    db_session.add(
        WorkTask(
            title="求助：库存口径",
            status="in_progress",
            source="collaboration",
            origin_ref="bot_help:9",
            assignee_user_id=bob.id,
        )
    )
    await db_session.commit()
    stats = (await client.get("/api/admin/work-tasks/stats", params={"days": 7})).json()["data"]
    assert stats["backlog"][0]["assignee"]["name"] == "bob" and stats["backlog"][0]["open"] == 2
    assert {s["source"]: (s["created"], s["record"]) for s in stats["by_source"]} == {
        "web": (2, False),
        "collaboration": (1, True),
    }
    assert stats["agent_first_pass_rate"] is None


async def test_signals_report(client: httpx.AsyncClient, db_session: AsyncSession) -> None:
    await login_as(client, db_session, display_name="alice")
    task = await _seed(db_session)
    db_session.add(
        WorkTaskSignal(
            work_task_id=task.id,
            kind="stuck",
            source="check",
            occurred_at=utcnow(),
            note="nobody",
        )
    )
    await db_session.commit()
    url = "/api/admin/work-tasks/signals"
    out = (await client.get(url)).json()["data"]
    assert out["days"] == 1 and out["wakes"] == []
    assert [(r["reason"], r["count"]) for r in out["nobody"]["by_reason"]] == [("nobody", 1)]
    assert (await client.get(url, params={"days": 31})).status_code == 422


async def test_detail_lists_status_of_every_task_code_on_the_page(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    task = await _seed(db_session)
    related = WorkTask(title="对接约定", status="done", requester_name="李雷")
    child = WorkTask(title="拉退货明细", status="in_progress", requester_name="李雷")
    mentioned = WorkTask(title="重推单据", status="waiting", requester_name="李雷")
    db_session.add_all([related, mentioned])
    await db_session.flush()
    child.parent_id = task.id
    db_session.add(child)
    await db_session.flush()
    task.related_codes = [related.code]
    db_session.add(
        WorkTaskEvent(
            work_task_id=task.id,
            kind="subtask",
            actor_type="system",
            human_text=f"等{mentioned.code}、T-99999 和 {task.code} 的结果",
        )
    )
    await db_session.commit()
    await login_as(client, db_session, role="member")
    detail = (await client.get(f"/api/admin/work-tasks/{task.code}")).json()["data"]
    assert detail["linked"] == {
        related.code: {"title": "对接约定", "status": "done"},
        child.code: {"title": "拉退货明细", "status": "in_progress"},
        mentioned.code: {"title": "重推单据", "status": "waiting"},
    }


async def test_detail_returns_only_events_after_the_given_one(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    task = await _seed(db_session)
    for text in ("拉明细", "算比率"):
        db_session.add(
            WorkTaskEvent(
                work_task_id=task.id, kind="progress", actor_type="system", human_text=text
            )
        )
    await db_session.commit()
    await login_as(client, db_session, role="member")
    full = (await client.get(f"/api/admin/work-tasks/{task.code}")).json()["data"]
    ids = [e["id"] for e in full["events"]]
    assert len(ids) == 3
    assert "events_after" not in full

    part = (
        await client.get(f"/api/admin/work-tasks/{task.code}", params={"after_event": ids[0]})
    ).json()["data"]
    assert [e["id"] for e in part["events"]] == ids[1:]
    assert part["events_after"] == ids[0]
    # 其余字段照旧全量。
    assert part["overview"] == full["overview"]
    assert part["agent"] == full["agent"]

    latest = (
        await client.get(f"/api/admin/work-tasks/{task.code}", params={"after_event": ids[-1]})
    ).json()["data"]
    assert latest["events"] == []
    bad = await client.get(f"/api/admin/work-tasks/{task.code}", params={"after_event": -1})
    assert bad.status_code in (400, 422)


async def test_detail_limits_events_and_pages_older_ones(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    task = await _seed(db_session)
    for i in range(5):
        db_session.add(
            WorkTaskEvent(
                work_task_id=task.id, kind="progress", actor_type="system", human_text=f"第{i}步"
            )
        )
    await db_session.commit()
    await login_as(client, db_session, role="member")
    url = f"/api/admin/work-tasks/{task.code}"
    full = (await client.get(url)).json()["data"]
    ids = [e["id"] for e in full["events"]]
    assert len(ids) == 6
    assert "events_more" not in full

    head = (await client.get(url, params={"events_limit": 2})).json()["data"]
    assert [e["id"] for e in head["events"]] == ids[-2:]
    assert head["events_more"] is True
    assert head["overview"] == full["overview"]
    # 条数不超过上限时不截，也不带 events_more。
    assert "events_more" not in (await client.get(url, params={"events_limit": 6})).json()["data"]

    older = (await client.get(f"{url}/events", params={"before": ids[-2], "limit": 3})).json()
    assert [e["id"] for e in older["data"]["events"]] == ids[1:4]
    assert older["data"]["events"][0] == full["events"][1]
    assert older["data"]["events_more"] is True
    oldest = (await client.get(f"{url}/events", params={"before": ids[1], "limit": 3})).json()
    assert [e["id"] for e in oldest["data"]["events"]] == ids[:1]
    assert oldest["data"]["events_more"] is False
    missing = await client.get(f"{url}/events")
    assert missing.status_code in (400, 422)


async def test_detail_as_markdown_for_ai(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    task = await _seed(db_session)
    child = WorkTask(title="拉退货|明细", status="done", requester_name="李雷", parent_id=task.id)
    db_session.add(child)
    await db_session.commit()
    await login_as(client, db_session, role="member")
    resp = await client.get(f"/api/admin/work-tasks/{task.code}", params={"format": "md"})
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/markdown")
    text = resp.text
    assert text.startswith(f"# {task.code} 查上周退货率\n")
    assert "- 状态：旁听" in text
    assert "- 执行人：销售（AI）" in text
    assert "## 子任务" in text
    assert f"| {child.code} | 拉退货\\|明细 | 已完成 |" in text
    assert "## 交给 AI 员工的背景\n\n口径按退货单数除以签收单数" in text
    assert "销售：试运行：调度员会交给销售" in text
    assert '细节：{"reason":"数据问题"}' in text
    assert "退货率?" in text
    bad = await client.get(f"/api/admin/work-tasks/{task.code}", params={"format": "x"})
    assert bad.status_code in (400, 422)


def test_timeline_keeps_milestones_for_people() -> None:
    from coreman.core.work_tasks.view import milestone

    def event(kind: str, text: str, detail: dict | None = None) -> WorkTaskEvent:
        return WorkTaskEvent(kind=kind, human_text=text, agent_detail=detail or {})

    assert milestone(event("created", "调度员自己牵头"))
    assert milestone(event("progress", "退货链路已走通"))
    assert milestone(event("subtask", "问王五（T-9）：要走哪种寄售？"))
    assert milestone(event("claimed", "李雷叫销售开工", {"trigger": "chat"}))
    assert not milestone(event("claimed", "等的事都有结果了，销售接着做", {"trigger": "resume"}))
    assert not milestone(event("started", "销售继续处理"))
    assert not milestone(event("subtask", "拆出 T-9：拉退货明细（销售）"))
    assert not milestone(event("waiting", ""))


async def test_a_dispatched_task_waiting_on_a_person_can_be_handed_back(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    """调度员派的任务（auto）停下来等代表人：页面上同样能叫它接着做，评论也交回它。"""
    bot = await _feishu_bot(db_session)
    alice = await login_as(client, db_session, display_name="alice")
    db_session.add(UserIdentity(user_id=alice.id, platform="feishu", platform_user_id="ou_alice"))
    db_session.add(UserReached(bot_id=bot.id, user_id=alice.id, platform_chat_id="oc_dm"))
    row = WorkTask(
        title="核对邮件可见性",
        status="waiting",
        start_mode="auto",
        assignee_bot_id=bot.id,
        principal_user_id=alice.id,
        requester_user_id=alice.id,
        waiting_on={"kind": "human", "user_id": str(alice.id), "human_text": "等确认：查完了"},
    )
    db_session.add(row)
    await db_session.commit()
    row.claimed_at = row.created_at
    await db_session.commit()
    detail = (await client.get(f"/api/admin/work-tasks/{row.code}")).json()["data"]
    assert detail["needs_drive"] is True and "接着做" in detail["now"]
    commented = await client.post(
        f"/api/admin/work-tasks/{row.code}/comment", json={"text": "再查未匹配的邮件"}
    )
    data = commented.json()["data"]
    assert data["status"] == "waiting" and data["now"] == f"排队等{bot.name}开始"
    queued = await db_session.scalar(select(Task))
    assert queued.payload["work_trigger"] == "comment"
    assert queued.payload["work_note"] == "再查未匹配的邮件"


async def _with_agent(client: httpx.AsyncClient, db_session: AsyncSession):
    """alice 已经叫 AI 员工开工的一件事，第一轮还排着。"""
    bot = await _feishu_bot(db_session)
    alice = await login_as(client, db_session, display_name="alice")
    db_session.add(UserIdentity(user_id=alice.id, platform="feishu", platform_user_id="ou_alice"))
    await db_session.commit()
    made = await client.post(
        "/api/admin/work-tasks",
        json={
            "title": "查上周退货率",
            "brief": "只看上周",
            "assignee": {"type": "bot", "id": str(bot.id)},
            "start": True,
        },
    )
    data = made.json()["data"]
    assert data["status"] == "waiting", made.text
    return bot, data["code"]


async def _turns(db_session: AsyncSession) -> list[Task]:
    query = select(Task).order_by(Task.id).execution_options(populate_existing=True)
    return list(await db_session.scalars(query))


async def test_changing_what_is_asked_for_reaches_the_agent_as_one_turn(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    _, code = await _with_agent(client, db_session)
    path = f"/api/admin/work-tasks/{code}"
    assert (await client.patch(path, json={"priority": "high"})).status_code == 200
    assert len(await _turns(db_session)) == 1  # 优先级不影响怎么做，不叫它

    changed = await client.patch(path, json={"brief": "上周和上上周都要"})
    assert changed.status_code == 200, changed.text
    assert (await client.patch(path, json={"title": "查两周退货率"})).status_code == 200
    # 开工那一轮还没开始：改的并进去，不另排。
    (turn,) = await _turns(db_session)
    assert turn.payload["work_triggered_by"]["joined"] == ["edited"]
    note = turn.payload["work_note"]
    assert "只看上周" in note and "上周和上上周都要" in note and "查两周退货率" in note


async def test_reopening_puts_the_agent_back_to_work_with_the_reason(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    _, code = await _with_agent(client, db_session)
    path = f"/api/admin/work-tasks/{code}"
    cancelled = await client.post(f"{path}/cancel", json={"text": "先不做了"})
    assert cancelled.status_code == 200, cancelled.text
    (stopped,) = await _turns(db_session)
    assert stopped.status == "cancelled" or stopped.cancel_requested_at is not None

    again = await client.post(f"{path}/reopen", json={"text": "还是要做，口径换成签收单"})
    data = again.json()["data"]
    assert data["status"] == "waiting" and "start_error" not in data
    turn = (await _turns(db_session))[-1]
    assert turn.id != stopped.id and "口径换成签收单" in turn.payload["work_note"]


async def test_handing_it_to_someone_else_stops_the_queued_turn(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    _, code = await _with_agent(client, db_session)
    bob = await _member(db_session, "bob")
    await db_session.commit()
    handed = await client.post(
        f"/api/admin/work-tasks/{code}/assign",
        json={"assignee": {"type": "human", "id": str(bob.id)}},
    )
    assert handed.status_code == 200, handed.text
    (stopped,) = await _turns(db_session)
    assert stopped.status == "cancelled" or stopped.cancel_requested_at is not None


async def test_the_agents_own_command_line_does_not_wake_it(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    """员工这一轮里用他登录过的命令行改任务、写进展：不把自己再叫起来。"""
    _, code = await _with_agent(client, db_session)
    await db_session.execute(update(Task).values(status="running"))
    await db_session.execute(update(WorkTask).values(status="in_progress", waiting_on=None))
    await db_session.commit()
    path = f"/api/admin/work-tasks/{code}"
    alice = await db_session.scalar(select(User).where(User.display_name == "alice"))
    assert alice is not None
    await as_cli(client, db_session, alice)
    changed = await client.patch(path, json={"brief": "进展：已查完上周"})
    assert changed.status_code == 200, changed.text
    said = await client.post(f"{path}/comment", json={"text": "已查完上周"})
    assert said.status_code == 200, said.text
    assert len(await _turns(db_session)) == 1

    # 没有以他的身份在跑的一轮：是他本人用命令行说的，照常叫。
    await db_session.execute(update(Task).values(status="succeeded"))
    await db_session.commit()
    assert (await client.patch(path, json={"brief": "上上周也要"})).status_code == 200
    assert "上上周也要" in (await _turns(db_session))[-1].payload["work_note"]


async def test_changes_on_the_page_reach_an_agent_at_work(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    _, code = await _with_agent(client, db_session)
    await db_session.execute(update(Task).values(status="running"))
    await db_session.execute(update(WorkTask).values(status="in_progress", waiting_on=None))
    await db_session.commit()
    path = f"/api/admin/work-tasks/{code}"
    assert (await client.post(f"{path}/comment", json={"text": "也看退款"})).status_code == 200
    assert [turn.status for turn in await _turns(db_session)] == ["running", "queued"]


async def test_handing_an_agent_led_task_to_a_person_from_the_page(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    """任务页转交 AI 员工牵头的事：默认只换个人点卡；整件事由他负责要先选子任务怎么办。"""
    bot = await _feishu_bot(db_session)
    bob = await _member(db_session, "bob")
    alice = await login_as(client, db_session, display_name="alice")
    body = {"title": "上线新页面", "assignee": {"type": "bot", "id": str(bot.id)}}
    code = (await client.post("/api/admin/work-tasks", json=body)).json()["data"]["code"]
    row = await db_session.scalar(select(WorkTask).where(WorkTask.code == code))
    question = WorkTask(
        title="问：用哪个名字？",
        brief="[问题]\n名字",
        status="todo",
        parent_id=row.id,
        root_id=row.id,
        requester_bot_id=bot.id,
        assignee_user_id=alice.id,
        principal_user_id=alice.id,
        ask=service.make_ask(
            kind="question",
            to_user_id=alice.id,
            question="用哪个名字？",
            options=[{"key": "a", "label": "A"}],
        ),
    )
    db_session.add(question)
    await db_session.commit()
    to_bob = {"assignee": {"type": "human", "id": str(bob.id)}}
    path = f"/api/admin/work-tasks/{code}"
    shown = (await client.get(path)).json()["data"]["handover"]
    assert [c["code"] for c in shown["cards"]] == [question.code]

    kept = await client.post(f"{path}/assign", json=to_bob)
    assert kept.status_code == 200 and kept.json()["data"]["assignee"]["type"] == "bot"
    asked = (await client.get(f"/api/admin/work-tasks/{question.code}")).json()["data"]
    assert asked["ask"]["to"]["id"] == str(bob.id)

    refused = await client.post(f"{path}/assign", json={**to_bob, "mode": "whole"})
    assert refused.status_code == 422 and question.code in refused.text
    whole = await client.post(
        f"{path}/assign", json={**to_bob, "mode": "whole", "children": "stop"}
    )
    data = whole.json()["data"]
    assert data["assignee"]["id"] == str(bob.id) and data["ask"]["kind"] == "accept"
    assert data["handover"] is None
    await db_session.refresh(question)
    assert question.status == "cancelled"


async def test_only_changing_hands_counts_as_a_handoff(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    """首次指派不算交接；之后真的换了人才算。"""
    bob, carol = await _member(db_session, "bob"), await _member(db_session, "carol")
    await login_as(client, db_session, display_name="alice")
    url = "/api/admin/work-tasks"

    async def finished(*people: User) -> float:
        body = {"title": "整理名单", "assignee": {"type": "human", "id": str(people[0].id)}}
        code = (await client.post(url, json=body)).json()["data"]["code"]
        for person in people[1:]:
            to = {"assignee": {"type": "human", "id": str(person.id)}}
            assert (await client.post(f"{url}/{code}/assign", json=to)).status_code == 200
        row = await db_session.scalar(select(WorkTask).where(WorkTask.code == code))
        assert row is not None
        row.status, row.closed_at = "done", utcnow()
        await db_session.commit()
        return (await client.get(f"{url}/stats")).json()["data"]["handoffs_per_task"]

    assert await finished(bob) == 0
    assert await finished(bob, carol) == 0.5


async def test_the_page_api_wants_a_time_zone_on_deadlines(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    await login_as(client, db_session, display_name="alice")
    url, naive = "/api/admin/work-tasks", "2026-12-30T18:00:00"
    body = {"title": "整理名单", "due_at": naive}
    assert (await client.post(url, json=body)).status_code == 422
    made = await client.post(url, json={**body, "due_at": f"{naive}+08:00"})
    code = made.json()["data"]["code"]
    assert (await client.patch(f"{url}/{code}", json={"due_at": naive})).status_code == 422
