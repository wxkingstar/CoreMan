"""提问体检：采纳率、先定了又被改的比例、答复耗时；动钱、动正式环境的单独列。"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models import WorkTask, WorkTaskEvent
from coreman.core.timeutils import utcnow
from coreman.core.work_tasks import agent_tools, service
from tests.api.conftest import login_as
from tests.integration.worker_helpers import seed_bot

URL = "/api/admin/work-tasks/asks"
OPTIONS = [{"key": "o1", "label": "按单数（推荐）"}, {"key": "o2", "label": "按金额，不推荐"}]


class Asks:
    def __init__(self, session: AsyncSession, bot_id: Any) -> None:
        self.session, self.bot, self.at = session, str(bot_id), utcnow() - timedelta(days=2)

    async def __call__(
        self,
        asked: dict[str, Any],
        reply: dict[str, Any] | None = None,
        *,
        hours: float = 1,
        kinds: tuple[str, str] = ("asked", "answer"),
    ) -> None:
        row = WorkTask(title="问：示例", status="done", brief="[问题]\n")
        self.session.add(row)
        await self.session.flush()
        for kind, detail, at in (
            (kinds[0], asked, self.at),
            (kinds[1], reply, self.at + timedelta(hours=hours)),
        ):
            if detail is None:
                continue
            self.session.add(
                WorkTaskEvent(
                    work_task_id=row.id,
                    kind=kind,
                    actor_type="bot",
                    actor_id=self.bot if kind == kinds[0] else "someone",
                    agent_detail=detail,
                    created_at=at,
                )
            )
            await self.session.flush()

    async def items(
        self, asked: dict[str, Any], picks: dict[str, str], notes: dict[str, str]
    ) -> None:
        """逐条答复走真实的结果格式。"""
        _, items, _ = service.items_answer(asked, picks, notes)
        await self(asked, {"chosen": service.ITEMS, "items": items}, hours=3)


@pytest.fixture
async def asks(db_session: AsyncSession) -> Asks:
    bot, _, _ = await seed_bot(db_session)
    return Asks(db_session, bot.id)


async def _read(client: httpx.AsyncClient, session: AsyncSession) -> dict[str, Any]:
    await session.commit()
    await login_as(client, session, role="platform_admin")
    found = await client.get(URL)
    assert found.status_code == 200, found.text
    return found.json()["data"]


def _line(rows: list[dict[str, Any]], kind: str, bot: str = "") -> dict[str, Any]:
    return next(r for r in rows if r["kind"] == kind and r["bot"] == bot)


async def test_adoption_counts_only_questions_with_one_recommendation(client, db_session, asks):
    question = {"question": "退货率怎么算？", "options": OPTIONS}
    await asks(question, {"chosen": "o1", "text": ""}, hours=1)
    await asks(question, {"chosen": "o1", "text": "下周再看"}, hours=2)
    await asks(question, {"chosen": "o2", "text": ""}, hours=12)
    await asks(question)  # 没答
    # 没写推荐的：算条数，不算采纳率。
    await asks({**question, "options": [{"key": "o1", "label": "甲"}]}, {"chosen": "o1"}, hours=3)
    data = await _read(client, db_session)
    line = _line(data["ordinary"], "choice")
    assert (line["asked"], line["answered"], line["recommended"]) == (5, 4, 3)
    assert (line["adopted"], line["adopted_with_note"], line["adoption_rate"]) == (2, 1, 0.667)
    assert (line["median_hours"], line["p90_hours"]) == (2.5, 12.0)
    assert line == {**_line(data["ordinary"], "choice", "销售"), "bot": ""}
    assert data["sensitive"] == [] and len(data["notes"]) >= 5


async def test_settled_entries_and_what_was_changed(client, db_session, asks):
    raw = [
        {"question": f"第 {n} 件", "decision": "先这样", "basis": "以前也是", "others": ["那样"]}
        for n in range(3)
    ]
    items = agent_tools._settled(raw, start=1)
    notice = {"question": "先定了", "items": items, "notice": True}
    await asks.items(notice, {"q1": "a", "q2": "b"}, {"q3": "换个说法"})
    await asks(notice)  # 没人点开过
    line = _line((await _read(client, db_session))["ordinary"], "settled")
    assert (line["asked"], line["responded"], line["changed"]) == (6, 3, 2)
    assert (line["changed_rate"], line["changed_rate_of_responded"]) == (0.333, 0.667)
    # 不算进采纳率，也不算答复耗时：本来就不等他答。
    assert line["adoption_rate"] is None and line["median_hours"] is None


async def test_items_of_one_card_go_by_their_own_reason(client, db_session, asks):
    options = [{"key": "a", "label": "甲"}, {"key": "b", "label": "乙"}]
    asked = {
        "question": "两条",
        "items": [
            {
                "key": "q1",
                "question": "口径",
                "options": options,
                "recommended": "a",
                "must": "only_he",
            },
            {
                "key": "q2",
                "question": "删旧数据",
                "options": options,
                "recommended": "a",
                "must": "risky",
            },
        ],
    }
    await asks.items(asked, {}, {})
    # 点了「该问别人」：两条都没答。
    await asks(asked, {"chosen": "forward"})
    data = await _read(client, db_session)
    line = _line(data["ordinary"], "only_he")
    assert (line["asked"], line["answered"], line["adoption_rate"]) == (2, 1, 1.0)
    # 一张卡的耗时只算一次。
    assert line["median_hours"] == 3.0
    risky = _line(data["sensitive"], "risky")
    assert (risky["asked"], risky["adopted"], risky["median_hours"]) == (2, 1, None)


async def test_merge_release_money_and_approvals_are_listed_apart(client, db_session, asks):
    await asks({"question": "合并？", "merge": {"pr_url": "u"}}, {"chosen": "merge_ok"})
    await asks({"question": "合并？", "merge": {"pr_url": "u"}}, {"chosen": "other"})
    await asks({"question": "发布？", "release": {"env": "prod"}}, {"chosen": "release_ok"})
    await asks({"question": "这笔退款按哪种？", "options": OPTIONS}, {"chosen": "o1"})
    kinds = ("need_confirm", "approved")
    await asks({}, {"question": "写业务系统"}, kinds=kinds)
    await asks({}, None, kinds=kinds)  # 分不清是不是在请他批准
    await asks({"question": "请验收", "acceptance": {}}, {"chosen": "accepted"})
    data = await _read(client, db_session)
    rates = {r["kind"]: r["agreed_rate"] for r in data["sensitive"] if not r["bot"]}
    assert rates == {"merge": 0.5, "release": 1.0, "approval": 1.0, "choice": None}
    assert _line(data["sensitive"], "choice")["adoption_rate"] == 1.0
    assert [r["kind"] for r in data["ordinary"] if not r["bot"]] == ["acceptance"]


async def test_cards_confirming_a_discussion_are_not_questions_without_a_reason(
    client, db_session, asks
):
    asked = {"summary": "两边都要改", "plan": "先改接口再上线", "version": 1}
    await asks(asked, {"chosen": agent_tools.PLAN_APPROVE["key"]})
    await asks(asked, {"chosen": "other", "text": "先别动接口"})
    await asks(asked)
    data = await _read(client, db_session)
    line = _line(data["ordinary"], "plan")
    assert (line["asked"], line["answered"], line["agreed_rate"]) == (3, 2, 0.5)
    assert [r["kind"] for r in data["ordinary"] if not r["bot"]] == ["plan"]
    assert data["sensitive"] == []


async def test_answers_given_outside_the_card_are_counted_apart(client, db_session, asks):
    question = {"question": "退货率怎么算？", "options": OPTIONS}
    for closed_by in ("bot", "system"):
        await asks(question)
        row = await db_session.scalar(select(WorkTask).order_by(WorkTask.id.desc()).limit(1))
        # 群里回了话，AI 员工记为完成；没人答、平台先收掉的不算。
        db_session.add(
            WorkTaskEvent(work_task_id=row.id, kind="done", actor_type=closed_by, agent_detail={})
        )
    line = _line((await _read(client, db_session))["ordinary"], "choice")
    assert (line["asked"], line["answered"], line["elsewhere"]) == (2, 0, 1)


async def test_only_platform_admins_can_read_it(client, db_session):
    await login_as(client, db_session, role="ai_committee")
    assert (await client.get(URL)).status_code == 403
