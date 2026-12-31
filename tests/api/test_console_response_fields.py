"""管理台页面读的字段，接口真的会返回：拿真实返回和前端声明的类型逐项比对（见 frontend_types）。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.assistants import gaps, jobs, keys, sealed
from coreman.core.db.models import (
    BusinessSystem,
    GroupObserveDecision,
    Task,
    User,
    WorkTask,
    WorkTaskEvent,
    WorkTaskRun,
)
from coreman.core.relay.quota import Quota, save_quota
from coreman.core.systems_catalog import mcp_client
from tests.api.conftest import login_as, login_existing
from tests.api.my_assistant_helpers import URL
from tests.api.test_my_assistant_board import _seed as seed_board
from tests.frontend_types import FieldContract
from tests.integration.auto_switch_helpers import backend, other_relay, seat
from tests.integration.evacuate_helpers import crew
from tests.integration.job_helpers import owner_with_key, spawned
from tests.integration.test_rebalance import _log
from tests.integration.test_work_task_approval import PLAN, _use
from tests.integration.test_work_task_ship import MERGE_CARD, RELEASE_CARD, _ask
from tests.integration.test_work_task_ship import _setup as _setup_ship
from tests.integration.test_work_task_subtasks import _setup
from tests.integration.worker_helpers import seed_bot


class Pages:
    """像页面那样请求接口，每次都把返回和那个函数声明的类型比一遍。"""

    def __init__(self, client: httpx.AsyncClient) -> None:
        self.client, self.contract = client, FieldContract()

    async def read(self, function: str, url: str, method: str = "GET", **kwargs: Any) -> Any:
        response = await self.client.request(method, url, **kwargs)
        assert response.status_code in (200, 201), f"{url}：{response.text}"
        data = response.json()["data"]
        self.contract.check(function, data)
        return data

    def settle(self, *types: str, absent: dict[str, set[str]]) -> None:
        """返回和声明一致，而且比到了 `types` 这些类型（列表是空的就什么都没比）。

        声明成可省略的字段，后端改名后也不算不一致，所以要求每个都至少返回过一次；这里的数据本来
        就不会带上的写在 `absent`。
        """
        assert sorted(set(self.contract.problems)) == []
        assert self.contract.never_returned() == absent
        assert set(types) - self.contract.declared.keys() == set()


async def test_runtime_pages(client: httpx.AsyncClient, db_session: AsyncSession) -> None:
    bots, claude, node = await crew(db_session, 3)
    db_session.add_all([_log(bots[0], claude, 600), _log(bots[1], claude, 300)])
    # 新版节点上报的样子：每种 AI 都带版本、健康状况、模型和支持哪些操作。
    reported = {
        "version": "2.1.0",
        "health": "healthy",
        "detail": "",
        "models": [bots[0].model],
        "login_refresh_v1": True,
        "seat_quota_probe_v1": True,
        "claude_setup_token_v1": True,
        "claude_token_import_v1": True,
        "claude_background_sessions_v1": True,
        "custom_provider_v1": True,
    }
    await other_relay(
        db_session, "node-2", "codex", used=(5, 5), capabilities={"codex": backend(**reported)}
    )
    token = {**seat("spare", ""), "auth": "token", "token_expires_at": 4102444800}
    seats = seat("default", "a@example.com", active=True), token
    node.capabilities = {"claude": backend(*seats, **reported)}
    await db_session.commit()
    window = {"resets_at": datetime.now(UTC) + timedelta(hours=3)}
    quota = Quota.model_validate(
        {
            "five_hour": {"used_percentage": 10, **window},
            "seven_day": {"used_percentage": 60, **window},
            "plan_type": "team",
            "account_verified": True,
            "account": "a@example.com",
            "source": "probe",
        }
    )
    assert await save_quota(db_session, claude.id, quota)
    await db_session.commit()
    await login_as(client, db_session, role="platform_admin")
    page = Pages(client)
    await page.read("runtimeNodes.runtimeNodes.list", "/api/admin/runtime-nodes")
    await page.read("admin.relays.list", "/api/admin/relay-servers")
    await page.read("admin.relays.models", f"/api/admin/relay-servers/{claude.id}/models")
    await page.read("runtimeNodes.runtimeRebalance.plan", "/api/admin/runtime-rebalance")
    await page.read(
        "runtimeNodes.runtimeNodes.evacuate",
        f"/api/admin/runtime-nodes/{node.id}/evacuate",
        "POST",
        params={"dry_run": True},
        json={"provider": None, "cross_backend": True},
    )
    await page.read(
        "runtimeNodes.runtimeBotUsage",
        "/api/admin/relay-servers/bot-usage",
        params={"relay_id": str(claude.id), "days": 7},
    )
    page.settle(
        "RuntimeNode",
        "Capability",
        "SeatState",
        "SeatQuota",
        "RelayOut",
        "QuotaObservation.windows.five_hour",
        "RelayModels",
        "RebalancePool",
        "RebalanceItem",
        "EvacuateItem.target",
        "RuntimeBotUsage",
        # 只列这次真有的结论。
        absent={
            "EvacuateReport.counts": {"queued", "no_candidate", "skipped", "denied", "failed"},
        },
    )


async def test_bot_pages(client: httpx.AsyncClient, db_session: AsyncSession) -> None:
    bot, _, _ = await seed_bot(db_session)
    member = User(login_name="bob", display_name="Bob", email="bob@example.com", role="member")
    db_session.add(member)
    db_session.add(
        Task(
            bot_id=bot.id,
            kind="chat",
            payload={},
            status="running",
            started_at=datetime.now(UTC),
            user_id=member.id,
        )
    )
    await db_session.commit()
    owner = await db_session.get(User, bot.created_by)
    await login_existing(client, db_session, owner)
    page, one = Pages(client), f"/api/admin/bots/{bot.id}"
    await page.read(
        "admin.bots.addMember", f"{one}/members", "POST", json={"user_id": str(member.id)}
    )
    await page.read(
        "admin.bots.setAllowedUsers",
        f"{one}/allowed-users",
        "PUT",
        json={"user_ids": [str(member.id)]},
    )
    await page.read(
        "admin.bots.setApprovers", f"{one}/approvers", "PUT", json={"user_ids": [str(member.id)]}
    )
    await page.read("admin.bots.list", "/api/admin/bots", params={"scope": "all"})
    await page.read("admin.bots.get", one)
    await page.read("admin.bots.members", f"{one}/members")
    await page.read("admin.bots.allowedUsers", f"{one}/allowed-users")
    await page.read("admin.bots.approvers", f"{one}/approvers")
    await page.read("admin.bots.activeTasks", f"{one}/active-tasks")
    await page.read("admin.bots.usedModels", "/api/admin/bots/models")
    # 环境变量原文只给 AI 委员会看。
    await login_as(client, db_session, role="ai_committee")
    await page.read("admin.bots.get", one)
    page.settle(
        "BotOut",
        "BotOut.active_tasks",
        "BotPermissions",
        "BotMemberOut",
        "AllowedUserOut",
        "BotActiveTaskOut",
        absent={},
    )


async def _goal(session: AsyncSession) -> tuple[WorkTask, User]:
    """一件 AI 员工牵头、在等子任务的事：问过人、派过人、有步骤做完、有步骤没人在做、有后续安排。"""
    lead, helper, alice, goal, turn = await _setup(session)
    alice.avatar_url = "https://example.com/a.png"
    earlier = datetime.now(UTC) - timedelta(hours=1)
    decision = GroupObserveDecision(
        bot_id=lead.id,
        chat_id="oc_1",
        mode="on",
        outcome="dispatched",
        probability=0.9,
        state={"recent_messages": [{"sender": "李雷", "sender_kind": "human", "text": "退货率?"}]},
        dispatch={"plan": {"action": "create"}},
    )
    session.add(decision)
    await session.flush()
    goal.decision_id, goal.dispatcher_bot_id = decision.id, lead.id
    goal.artifacts = [{"title": "周报", "url": "https://example.com/report"}]
    to_alice = {"type": "human", "id": str(alice.id)}
    for args in (
        {
            "title": "改测试库状态",
            "brief": "编号见附件",
            "assignee": to_alice,
            "proposal": PLAN | {"bot_id": str(helper.id)},
        },
        {
            "title": "盘点样品",
            "brief": "要到现场",
            "assignee": to_alice,
            "human_only": "要到现场盘点",
            "human_reason": "offline",
        },
    ):
        await _use(session, goal, lead, turn, "create_task", args)
    asked = {
        "question": "周报用哪个口径？",
        "context": "两种都有人用",
        "to_user_id": str(alice.id),
        "options": ["按下单", "按签收"],
        "must": "risky",
        "must_why": "两种口径的数差一倍",
    }
    made = await _use(session, goal, lead, turn, "ask_human", asked)
    assert "code" in made, made
    await _use(session, goal, lead, turn, "wait_for", {})

    def step(title: str, status: str, **values: Any) -> WorkTask:
        values = {"assignee_bot_id": helper.id, "principal_user_id": alice.id, **values}
        return WorkTask(
            title=title,
            status=status,
            parent_id=goal.id,
            root_id=goal.id,
            depth=1,
            requester_bot_id=lead.id,
            **values,
        )

    session.add(step("对齐接口文档", "done", summary="对齐了", closed_at=earlier))
    session.add(
        step(
            "问：先出哪个渠道？",
            "done",
            brief="[问题]\n先后",
            assignee_bot_id=None,
            assignee_user_id=alice.id,
            summary="先出线上",
            closed_at=earlier,
        )
    )
    idle = step("查退货率", "in_progress", claimed_at=earlier)
    session.add(idle)
    await session.flush()
    session.add(
        WorkTaskRun(
            work_task_id=idle.id,
            bot_id=helper.id,
            trigger="subtask",
            chat_task_id=turn.id,
            session_key="work:idle",
            status="done",
            started_at=earlier,
            ended_at=earlier,
        )
    )
    for kind, text, detail in (
        ("plan", "", {"steps": ["发给大家看"]}),
        ("progress", "数据已经取齐", {}),
        (
            "aftercare",
            "待办：alice 配好告警群",
            {"kind": "todo", "to_id": str(alice.id), "to_name": "alice", "text": "配好告警群"},
        ),
    ):
        session.add(
            WorkTaskEvent(
                work_task_id=goal.id,
                kind=kind,
                actor_type="bot",
                actor_id=str(lead.id),
                human_text=text,
                agent_detail=detail,
            )
        )
    await session.commit()
    return goal, alice


async def test_task_pages(client: httpx.AsyncClient, db_session: AsyncSession) -> None:
    goal, alice = await _goal(db_session)
    await login_existing(client, db_session, alice)
    page, tasks = Pages(client), "/api/admin/work-tasks"
    one = f"{tasks}/{goal.code}"
    await page.read("workTasks.workTasks.list", tasks)
    await page.read("workTasks.workTasks.list", tasks, params={"view": "needs_me"})
    listed = await page.read("workTasks.workTasks.list", tasks, params={"q": "查退货率"})
    await page.read("workTasks.workTasks.get", f"{tasks}/{listed['items'][0]['code']}")
    await page.read("workTasks.workTasks.watch", f"{one}/watch", "POST", json={"on": True})
    await page.read("workTasks.workTasks.get", one)
    await page.read("workTasks.workTasks.get", one, params={"events_limit": 2})
    await page.read("workTasks.workTasks.get", one, params={"after_event": 1})
    await page.read("workTasks.workTasks.events", f"{one}/events", params={"before": 10**9})
    await page.read("workTasks.workTasks.stats", f"{tasks}/stats")
    # 步骤数只有列表给；现在开工没开成、方案里带业务系统写操作的，这里没有。
    counted = {"steps", "steps_done", "decisions", "decisions_open"}
    page.settle(
        "workTasks.workTasks.list.items[]",
        "WorkTask",
        "WorkTaskAsk.proposal",
        "WorkTaskOption",
        "WorkTaskOverview.asks[]",
        "WorkTaskOverview.decisions[]",
        "WorkTaskOverview.aftercare[]",
        "WorkTaskOverview.latest",
        "WorkTaskStep",
        "WorkTaskStalled",
        "WorkTaskHandover.cards[]",
        "WorkTaskLeft",
        "WorkTaskEvent",
        "WorkTaskRun",
        "WorkTaskDetail.agent.decision",
        "WorkTaskStats.backlog[]",
        absent={
            "WorkTask": counted,
            "WorkTaskDetail": counted | {"start_error"},
            "WorkTaskAsk.proposal": {"writes"},
            "WorkTaskAsk.guide": {"why"},
            "WorkTaskOverview.asks[].guide": {"why"},
            "WorkTaskOverview.asks[].proposal": {"writes"},
        },
    )


ITEMS = {
    "items": [
        {"question": "退款呢？", "options": ["退", "不退"], "must": "risky", "must_why": "涉及钱"},
        {
            "question": "先出哪个？",
            "options": ["网页", "应用"],
            "must": "risky",
            "must_why": "要排期",
        },
    ]
}
# 只有特定情况才带的字段（小改动直接合并、改过又重新问、几个仓库一起发等），这几张普通的卡上没有。
MERGE_EXTRAS = {
    *("light", "lines", "files", "patch", "release", "held", "migrations", "changed"),
    *("report_note", "waived", "disputed", "into", "accepted", "merged", "more"),
    *("changes", "untested"),
}
RELEASE_EXTRAS = {
    *("tag", "report_url", "plan", "evidence", "workflow", "more"),
    *("last", "broken", "retest", "migrate"),
    *("changes", "untested"),
}


@pytest.mark.parametrize(
    ("asked", "kind", "extras"),
    [
        (MERGE_CARD, "WorkTaskAskMerge", MERGE_EXTRAS),
        (RELEASE_CARD, "WorkTaskAskRelease", RELEASE_EXTRAS),
        (ITEMS, "WorkTaskAskItem", set()),
    ],
    ids=["merge", "release", "several-questions"],
)
async def test_task_page_waiting_for_a_decision(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    asked: dict[str, Any],
    kind: str,
    extras: set[str],
) -> None:
    merged = mcp_client.ToolResult(True, "merged")
    lead, bob, _, turn, goal, _ = await _setup_ship(db_session, monkeypatch, merged)
    question = await _ask(db_session, goal, lead, turn, bob, asked)
    await login_existing(client, db_session, bob)
    page = Pages(client)
    await page.read("workTasks.workTasks.get", f"/api/admin/work-tasks/{question.code}")
    assert sorted(set(page.contract.problems)) == []
    assert kind in page.contract.declared
    assert page.contract.never_returned().get(kind, set()) == extras


NOTE = {"path": "客户/李四", "body": "见 [[合同]]", "summary": "老客户", "version": 0}
READS = (
    ("overview", ""),
    ("board", "/board"),
    ("jobs", "/jobs"),
    ("followups", "/followups"),
    ("recentApprovals", "/approvals/recent"),
    ("notes", "/notes"),
    ("settings", "/settings"),
    ("accessLog", "/access-log"),
)


@pytest.mark.usefixtures("assistant_master")
async def test_assistant_pages(client: httpx.AsyncClient, db_session: AsyncSession) -> None:
    bot, owner = await owner_with_key(db_session)
    await seed_board(db_session, bot)
    ended = await spawned(db_session, bot, title="不查了", brief="已经知道了")
    await jobs.cancel(db_session, bot.id, ended.id)
    db_session.add(
        BusinessSystem(
            key="orders",
            name="订单系统",
            allowed_bot_ids=[],
            token_delivery="proxy",
            openapi_url="https://orders.example.com/openapi.json",
        )
    )
    await gaps.report(
        db_session, bot.id, kind="business_system", key="orders", need="查订单", followup_seqs=[1]
    )
    await db_session.commit()
    await login_existing(client, db_session, owner)
    page = Pages(client)
    await page.read(
        "myAssistant.myAssistant.requestGap",
        f"{URL}/gaps/G001/request",
        "POST",
        json={"reason": "查客户订单状态"},
    )
    for name, method, url, body in (
        ("addFollowup", "POST", "followups", {"category": "decide", "title": "定场地"}),
        ("supplementFollowup", "POST", "followups/F003/feedback", {"text": "周五前要定"}),
        ("closeFollowup", "POST", "followups/F003/close", {"reason": "talked"}),
        ("savePage", "PUT", "notes/page", NOTE),
        ("page", "POST", "notes/read", {"path": "客户/李四"}),
        ("pageLinks", "POST", "notes/links", {"path": "客户/李四"}),
    ):
        await page.read(f"myAssistant.myAssistant.{name}", f"{URL}/{url}", method, json=body)
    for name, url in READS:
        await page.read(f"myAssistant.myAssistant.{name}", f"{URL}{url}")
    # 数据密钥销毁之后内容都读不出来：每条要带上 locked，页面才知道写「内容已不可用」。
    await keys.destroy_key(db_session, owner.id)
    await db_session.commit()
    sealed.forget()
    for name, url in READS:
        await page.read(f"myAssistant.myAssistant.{name}", f"{URL}{url}")
    # 总表另有 has_notes 和 idle_days，不带待跟进列表里的这几个（页面在总表上也不读它们）。
    page.settle(
        "AssistantOverview",
        "BoardItem",
        "BoardGap",
        "GapRequest",
        "PendingApproval",
        "SettledApproval",
        "AssistantJob",
        "Followup",
        "NoteEntry",
        "NotePage",
        "NoteLinks",
        "AssistantPrefs",
        "AccessEntry",
        absent={"BoardItem": {"notes", "due_today", "close_code"}},
    )
