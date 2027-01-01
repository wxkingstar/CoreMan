"""开发类以上线为终点（阶段、拍板人、上线证据、以拍板人身份派活），有一个结果就醒，过了截止叫一次。"""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import select

from coreman.core.db.models import Task, WorkTask, WorkTaskEvent
from coreman.core.timeutils import utcnow
from coreman.core.work_tasks import cards, delivery, flow, merge_review, patrol, service
from tests.integration.test_work_task_group_create import BASE, _person
from tests.integration.test_work_task_group_manage import _group
from tests.integration.test_work_task_patrol import _finish_runs, _use

SUBMIT = {"result": "已上线", "output": "完整输出", "digest": "记要", "report": "完整汇报"}


async def _ask_and_answer(db_session, row, lead, turn, person):
    asked = await _use(
        db_session,
        row,
        lead,
        turn,
        "ask_human",
        {
            "question": "分支环境上看着对吗？",
            "options": ["对", "不对"],
            "context": "PR 已过测试环境验证",
            "must": "only_he",
            "to_user_id": str(person.id),
        },
    )
    assert asked.get("code"), asked
    question = await db_session.scalar(select(WorkTask).where(WorkTask.code == asked["code"]))
    question.status, question.ask = "done", None
    service.human_event(db_session, question, person, "answer", "对", {"by": str(person.id)})
    await db_session.flush()
    return question


PR = "https://github.com/o/r/pull/7"
PREVIEW = "https://r-session-1.dev.example.com"
REPORT = "https://files.example.com/review-7.html"
REVIEW = {"report_url": REPORT, "report_commit": "a" * 40, "touches_money": False}


async def _accept(db_session, row, lead, turn, person):
    """需求负责人在分支环境验收通过，记 accepted。"""
    await _ask_and_answer(db_session, row, lead, turn, person)
    done = await _use(
        db_session,
        row,
        lead,
        turn,
        "record_stage",
        {"stage": "accepted", "approver_id": str(person.id)},
    )
    assert done["ok"], done


async def _merge_card(db_session, row, lead, turn, person, *, answer="merge_ok"):
    """问合并：带 PR、分支测试环境和评审报告；person 在卡上作答。"""
    asked = await _use(
        db_session,
        row,
        lead,
        turn,
        "ask_human",
        {
            "question": "同意合并这个 PR 吗？",
            "context": "看 PR 和分支测试环境",
            "to_user_id": str(person.id),
            "pr_url": PR,
            "preview_url": PREVIEW,
            **REVIEW,
        },
    )
    assert asked.get("code"), asked
    question = await db_session.scalar(select(WorkTask).where(WorkTask.code == asked["code"]))
    await service.answer(
        db_session,
        question,
        person,
        ask_id=question.ask["id"],
        option=answer,
        text="" if answer == "merge_ok" else "先别合",
    )
    await db_session.flush()
    return question


async def _release_card(db_session, row, lead, turn, person, *, env="production"):
    """问发布，person 点同意。"""
    asked = await _use(
        db_session,
        row,
        lead,
        turn,
        "ask_human",
        {
            "question": "同意发布吗？",
            "context": "测试环境验证过",
            "to_user_id": str(person.id),
            "release_repo": "https://github.com/o/r",
            "release_env": env,
        },
    )
    assert asked.get("code"), asked
    question = await db_session.scalar(select(WorkTask).where(WorkTask.code == asked["code"]))
    await service.answer(
        db_session, question, person, ask_id=question.ask["id"], option="release_ok"
    )
    await db_session.flush()
    return question


async def test_development_task_ends_only_when_released(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    assert row.goal_kind == "development"
    early = await _use(db_session, row, lead, turn, "submit_result", SUBMIT)
    assert early["error"] == "invalid_arguments" and "上线" in early["message"]

    bad = await _use(db_session, row, lead, turn, "record_stage", {"stage": "pr_open"})
    assert bad["error"] == "invalid_arguments"
    assert (
        await _use(db_session, row, lead, turn, "record_stage", {"stage": "pr_open", "url": PR})
    )["ok"]
    assert delivery.SEGMENTS[delivery.segment(row)] == "测试"
    await _accept(db_session, row, lead, turn, alice)

    # 拍板人必须在这件事里回答过问题。
    nobody = await _use(
        db_session,
        row,
        lead,
        turn,
        "record_stage",
        {"stage": "merge_approved", "approver_id": str(bob.id)},
    )
    assert nobody["error"] == "invalid_arguments"
    # 一般的问题答过也不算：批准合并只认合并卡上的「同意合并」。
    await _ask_and_answer(db_session, row, lead, turn, bob)
    plain = await _use(
        db_session,
        row,
        lead,
        turn,
        "record_stage",
        {"stage": "merge_approved", "approver_id": str(bob.id)},
    )
    assert plain["error"] == "invalid_arguments" and "合并卡" in plain["message"]
    await _merge_card(db_session, row, lead, turn, bob)
    by = {"approver_id": str(bob.id)}
    for args in ({"stage": "merge_approved", **by}, {"stage": "merged"}):
        assert (await _use(db_session, row, lead, turn, "record_stage", args))["ok"], args
    # 批准发布同样只认发布卡：同意合并的那次不算。
    live = {"stage": "release_approved", **by}
    unasked = await _use(db_session, row, lead, turn, "record_stage", live)
    assert unasked["error"] == "invalid_arguments" and "发布卡" in unasked["message"]
    await _release_card(db_session, row, lead, turn, bob)
    assert (await _use(db_session, row, lead, turn, "record_stage", live))["ok"]

    # 上线要证据。
    missing = await _use(db_session, row, lead, turn, "record_stage", {"stage": "released"})
    assert missing["error"] == "invalid_arguments"
    released = await _use(
        db_session,
        row,
        lead,
        turn,
        "record_stage",
        {"stage": "released", "url": "https://ci.example.com/run/1", "version": "1.2.3"},
    )
    assert released["ok"]
    assert row.delivery["version"] == "1.2.3" and row.delivery["merge_approved_by"] == str(bob.id)
    assert delivery.released(row)


async def test_work_is_done_as_the_approver(db_session, monkeypatch: pytest.MonkeyPatch):
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    carol = await _person(db_session, "carol")
    await _ask_and_answer(db_session, row, lead, turn, bob)
    task = {
        "title": "合并并发布",
        "brief": "合并 PR 后发布",
        "assignee": {"type": "bot", "id": str(staff[0].id)},
    }
    refused = await _use(
        db_session, row, lead, turn, "create_task", {**task, "on_behalf_of": str(carol.id)}
    )
    assert refused["error"] == "invalid_arguments"
    made = await _use(
        db_session, row, lead, turn, "create_task", {**task, "on_behalf_of": str(bob.id)}
    )
    child = await db_session.scalar(select(WorkTask).where(WorkTask.code == made["code"]))
    assert child.principal_user_id == bob.id
    # 他只答过问题：记下来，写测试系统时仍要他确认（见 systems_catalog.work_writes.direct）。
    assert await _lent(db_session, child) == str(bob.id)


async def _lent(db_session, child: WorkTask) -> str | None:
    created = await db_session.scalar(
        select(WorkTaskEvent).where(
            WorkTaskEvent.work_task_id == child.id, WorkTaskEvent.kind == "created"
        )
    )
    return created.agent_detail.get("lent")


async def test_wake_on_any_hands_back_the_first_result(db_session, monkeypatch: pytest.MonkeyPatch):
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    codes = []
    for i in range(2):
        made = await _use(
            db_session,
            row,
            lead,
            turn,
            "create_task",
            {
                "title": f"第 {i} 件",
                "brief": "互不依赖",
                "assignee": {"type": "bot", "id": str(staff[i].id)},
            },
        )
        codes.append(made["code"])
    assert (await _use(db_session, row, lead, turn, "wait_for", {"wake_on": "any"}))["ok"]
    await _finish_runs(db_session, row)
    first = await db_session.scalar(select(WorkTask).where(WorkTask.code == codes[0]))
    before = first.status
    first.status, first.summary = "done", "第一件做完了"
    await flow.settle(
        db_session, first, before_ask=None, before_status=before, actor_id=None, base_url=BASE
    )
    await db_session.commit()
    resumed = await db_session.scalar(
        select(Task).where(Task.session_key == f"work:{row.code}").order_by(Task.id.desc())
    )
    assert resumed.payload.get("work_trigger") == "resume"
    assert codes[0] in resumed.payload.get("work_note", "")
    assert codes[1] not in resumed.payload.get("work_note", "")


async def test_overdue_wakes_the_lead_once(db_session, monkeypatch: pytest.MonkeyPatch):
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    due = (utcnow() - timedelta(minutes=5)).isoformat()
    assert (
        await _use(db_session, row, lead, turn, "update_task", {"detail": "定截止", "due_at": due})
    )["ok"]
    await _finish_runs(db_session, row)
    # 球在人手里也叫：过了截止就看一眼。
    row.status, row.waiting_on = "waiting", {"kind": "human"}
    await db_session.commit()
    verdict = await patrol.judge(db_session, row, utcnow())
    assert verdict is not None and verdict.note.startswith(patrol.OVERDUE_HEAD)
    assert await patrol.tick(db_session, utcnow()) == 1
    await db_session.commit()
    await _finish_runs(db_session, row)
    row.status, row.waiting_on = "waiting", {"kind": "human"}
    await db_session.commit()
    assert await patrol.judge(db_session, row, utcnow()) is None


async def test_merge_card_needs_the_pr_and_the_branch_test_environment(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """问合并必须给 PR 链接、分支测试环境和当前提交的评审报告；卡上是三个打开按钮，选项由平台定。"""
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    await _accept(db_session, row, lead, turn, alice)
    base = {"question": "同意合并吗？", "context": "背景", "to_user_id": str(bob.id)}
    no_env = await _use(db_session, row, lead, turn, "ask_human", {**base, "pr_url": PR})
    assert no_env["error"] == "invalid_arguments" and "分支测试环境" in no_env["message"]
    not_pr = await _use(
        db_session,
        row,
        lead,
        turn,
        "ask_human",
        {**base, "pr_url": "https://example.com/x", "preview_url": PREVIEW},
    )
    assert not_pr["error"] == "invalid_arguments" and "GitHub PR" in not_pr["message"]

    async def opened(url, *, http=None):
        return merge_review.PullRequest(
            title="Return intake", head="a" * 40, state="open", merged=False
        )

    monkeypatch.setattr(merge_review, "read", opened)
    no_report = await _use(
        db_session, row, lead, turn, "ask_human", {**base, "pr_url": PR, "preview_url": PREVIEW}
    )
    assert no_report["error"] == "invalid_arguments" and "评审报告" in no_report["message"]
    task_page = await _use(
        db_session,
        row,
        lead,
        turn,
        "ask_human",
        {
            **base,
            "pr_url": PR,
            "preview_url": PREVIEW,
            **REVIEW,
            "report_url": "https://coreman.example.com/work-tasks/T-12?tab=report",
        },
    )
    assert task_page["error"] == "invalid_arguments" and "任务页" in task_page["message"]
    stale = await _use(
        db_session,
        row,
        lead,
        turn,
        "ask_human",
        {**base, "pr_url": PR, "preview_url": PREVIEW, **REVIEW, "report_commit": "c" * 7},
    )
    assert stale["error"] == "invalid_arguments" and "重出报告" in stale["message"]
    asked = await _use(
        db_session,
        row,
        lead,
        turn,
        "ask_human",
        {
            **base,
            "options": ["同意", "不同意"],
            "pr_url": PR,
            "preview_url": PREVIEW,
            "report_url": REPORT,
            "report_commit": "AAAAAAA",
            "touches_money": False,
        },
    )
    question = await db_session.scalar(select(WorkTask).where(WorkTask.code == asked["code"]))
    assert [o["key"] for o in question.ask["options"]] == ["merge_ok", "forward"]
    (passed,) = question.ask["merge"].pop("accepted")
    assert passed["who"] == "alice"
    assert question.ask["merge"] == {
        "pr_url": PR,
        "preview_url": PREVIEW,
        "report_url": REPORT,
        "report_commit": "aaaaaaa",
        "money": "",
        # 没配只读令牌：卡上写明没能核对。
        "migrations_unknown": True,
        "title": "Return intake",
        "head": "a" * 40,
        "base": "",
    }
    shown = str(cards.ask_elements(question, question.ask))
    assert PR in shown and PREVIEW in shown and "打开分支测试环境" in shown and "aaaaaaa" in shown
    assert REPORT in shown and "看评审报告" in shown

    async def merged(url, *, http=None):
        return merge_review.PullRequest(title="x", head="b" * 40, state="closed", merged=True)

    monkeypatch.setattr(merge_review, "read", merged)
    done = await _use(
        db_session,
        row,
        lead,
        turn,
        "ask_human",
        {**base, "pr_url": PR, "preview_url": PREVIEW, **REVIEW},
    )
    # 已经合并的不再发卡：平台记「已合并」，告诉调度员接着推进。
    assert done["skipped"] == "merged" and "已经合并" in done["next"]


async def test_new_commits_after_the_approval_need_a_new_review(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """在哪个提交上点的同意就只认哪个提交；之后有新提交要重新给人看。"""
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    head = {"sha": "a" * 40}

    async def current(url, *, http=None):
        return merge_review.PullRequest(title="t", head=head["sha"], state="open", merged=False)

    monkeypatch.setattr(merge_review, "read", current)
    await _use(db_session, row, lead, turn, "record_stage", {"stage": "pr_open", "url": PR})
    await _accept(db_session, row, lead, turn, alice)
    refused = await _merge_card(db_session, row, lead, turn, bob, answer="other")
    assert refused.status == "done"
    said_no = await _use(
        db_session,
        row,
        lead,
        turn,
        "record_stage",
        {"stage": "merge_approved", "approver_id": str(bob.id)},
    )
    assert said_no["error"] == "invalid_arguments"  # 点的是「其他：先别合」，不算同意

    await _merge_card(db_session, row, lead, turn, bob)
    head["sha"] = "b" * 40
    moved = await _use(
        db_session,
        row,
        lead,
        turn,
        "record_stage",
        {"stage": "merge_approved", "approver_id": str(bob.id)},
    )
    assert moved["error"] == "invalid_arguments" and "新提交" in moved["message"]
    head["sha"] = "a" * 40
    ok = await _use(
        db_session,
        row,
        lead,
        turn,
        "record_stage",
        {"stage": "merge_approved", "approver_id": str(bob.id)},
    )
    assert ok["ok"]
    entry = row.delivery["history"][-1]
    assert entry["preview_url"] == PREVIEW and entry["head"] == "a" * 40
    assert entry["report_url"] == REPORT


async def test_merge_waits_for_the_requirement_owner_to_accept(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """需求负责人在分支环境验收过才能问合并、记批准合并；别人不能替他验收，技术负责人可写明理由免验收。"""
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    assert row.owners["requirement"]["id"] == str(alice.id)
    assert row.owners["tech"]["id"] == str(bob.id)
    await _use(db_session, row, lead, turn, "record_stage", {"stage": "pr_open", "url": PR})
    ask = {
        "question": "同意合并吗？",
        "context": "背景",
        "to_user_id": str(bob.id),
        "pr_url": PR,
        "preview_url": PREVIEW,
        **REVIEW,
    }
    early = await _use(db_session, row, lead, turn, "ask_human", ask)
    assert early["error"] == "invalid_arguments" and "验收" in early["message"]
    # 问的正是需求负责人：合并卡同时算他验收。
    assert (
        await _use(db_session, row, lead, turn, "ask_human", {**ask, "to_user_id": str(alice.id)})
    ).get("code")

    # 合并之前两位负责人谁答都算数：技术负责人点的验收照样算。
    await _ask_and_answer(db_session, row, lead, turn, bob)
    stage = {"stage": "accepted", "approver_id": str(bob.id)}
    nope = await _use(
        db_session,
        row,
        lead,
        turn,
        "record_stage",
        {"stage": "merge_approved", "approver_id": str(bob.id)},
    )
    assert nope["error"] == "invalid_arguments" and "accepted" in nope["message"]
    accepted = await _use(db_session, row, lead, turn, "record_stage", stage)
    assert accepted["ok"] and row.delivery["accepted_by"] == str(bob.id)
    assert delivery.SEGMENTS[delivery.segment(row)] == "批准合并"
    assert (await _use(db_session, row, lead, turn, "ask_human", ask)).get("code")


async def test_acceptance_is_bound_to_the_commit(db_session, monkeypatch: pytest.MonkeyPatch):
    """验收绑定在当时 PR 的提交上：之后有新提交，问合并前要重新验收或技术负责人写理由免验收。"""
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    head = {"sha": "a" * 40}

    async def current(url, *, http=None):
        return merge_review.PullRequest(title="t", head=head["sha"], state="open", merged=False)

    monkeypatch.setattr(merge_review, "read", current)
    await _use(db_session, row, lead, turn, "record_stage", {"stage": "pr_open", "url": PR})
    await _accept(db_session, row, lead, turn, alice)
    assert row.delivery["history"][-1]["head"] == "a" * 40

    head["sha"] = "b" * 40
    ask = {
        "question": "同意合并吗？",
        "context": "背景",
        "to_user_id": str(bob.id),
        "pr_url": PR,
        "preview_url": PREVIEW,
        "report_url": REPORT,
        "report_commit": "b" * 40,
        "touches_money": False,
    }
    stale = await _use(db_session, row, lead, turn, "ask_human", ask)
    assert stale["error"] == "invalid_arguments" and "按当前提交复验" in stale["message"]

    # 新提交是纯技术修复：技术负责人写明理由免验收，按新提交记下后就能问合并。
    await _ask_and_answer(db_session, row, lead, turn, bob)
    waived = await _use(
        db_session,
        row,
        lead,
        turn,
        "record_stage",
        {"stage": "accepted", "approver_id": str(bob.id), "note": "只改了日志，页面没变"},
    )
    assert waived["ok"] and row.delivery["history"][-1]["head"] == "b" * 40
    assert (await _use(db_session, row, lead, turn, "ask_human", ask)).get("code")


async def test_light_lane_merge_approved_without_separate_acceptance(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """平台没配合并时：diff 卡上技术负责人点了同意，调度员记批准合并不用先记验收，平台补记一条。"""
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)

    async def current(url, *, http=None):
        return merge_review.PullRequest(title="t", head="a" * 40, state="open", merged=False)

    async def get(path, *, http=None):
        if path.endswith("files?per_page=4"):
            return [
                {
                    "filename": "web/src/i18n/zh.ts",
                    "status": "modified",
                    "additions": 1,
                    "deletions": 1,
                    "patch": "@@ -1 +1 @@\n-旧\n+新",
                }
            ]
        return None

    monkeypatch.setattr(merge_review, "read", current)
    monkeypatch.setattr(merge_review, "_get", get)
    await _use(db_session, row, lead, turn, "record_stage", {"stage": "pr_open", "url": PR})
    asked = await _use(
        db_session,
        row,
        lead,
        turn,
        "ask_human",
        {
            "question": "同意合并吗？",
            "context": "改文案",
            "to_user_id": str(bob.id),
            "pr_url": PR,
            "light": True,
            "touches_money": False,
        },
    )
    assert asked.get("code"), asked
    question = await db_session.scalar(select(WorkTask).where(WorkTask.code == asked["code"]))
    await service.answer(db_session, question, bob, ask_id=question.ask["id"], option="merge_ok")
    await db_session.flush()
    done = await _use(
        db_session,
        row,
        lead,
        turn,
        "record_stage",
        {"stage": "merge_approved", "approver_id": str(bob.id)},
    )
    assert done["ok"], done
    stages = [h["stage"] for h in row.delivery["history"]]
    assert stages[-2:] == ["accepted", "merge_approved"]
    assert row.delivery["accepted_by"] == str(bob.id)
    assert row.delivery["history"][-1]["lane"] == "light"
