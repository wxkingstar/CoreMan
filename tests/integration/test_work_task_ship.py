"""合并卡、发布卡点了同意由平台以点的人的身份合并、发布；报告之后只同步主干、只改测试不用重评。"""

from __future__ import annotations

import re
from contextlib import asynccontextmanager
from dataclasses import replace
from typing import Any

import pytest
from sqlalchemy import select

from coreman.core.db.models import BusinessSystem, Task, WorkTask, WorkTaskEvent
from coreman.core.systems_catalog import mcp_client
from coreman.core.systems_catalog.service import Issuance
from coreman.core.timeutils import utcnow
from coreman.core.work_tasks import agent_tools, cards, merge_review, service, ship, waits
from coreman.core.work_tasks.service import WorkTaskError
from tests.integration.test_work_task_delivery import PR, PREVIEW, REPORT, REVIEW
from tests.integration.test_work_task_group_create import BASE
from tests.integration.test_work_task_group_manage import _group
from tests.integration.test_work_task_patrol import _finish_runs, _use

MCP_URL = "https://mcp.example.com/mcp"
CONFIG = ship.Config(
    system="gateway",
    merge_tool="pr_merge",
    merge_args='{"repo": "{repo}", "number": "{number}"}',
    release_tool="deploy",
    release_args='{"repo": "{repo}", "env": "{env}", "tag": "{tag}"}',
)


class FakeToken:
    value = "tok-for-test"


class Gateway:
    """记下平台以谁的身份、调了哪个工具、什么参数。"""

    def __init__(self, result: mcp_client.ToolResult) -> None:
        self.result = result
        self.calls: list[dict[str, Any]] = []
        self.headers: list[dict[str, str]] = []
        self.subjects: list[str] = []

    async def issue(self, session, issuance, system, operator, **kwargs):
        self.subjects.append(operator.user.login_name)
        return FakeToken()

    async def call(self, url, token, name, arguments, *, http=None, headers=None):
        self.calls.append({"url": url, "token": token, "name": name, "args": arguments})
        self.headers.append(headers or {})
        return self.result


def _factory(db_session):
    @asynccontextmanager
    async def session():
        yield db_session

    return session


ISSUANCE = Issuance(cipher=None, issuer="coreman", external_key=None, providers={})  # type: ignore[arg-type]


async def _setup(db_session, monkeypatch, result: mcp_client.ToolResult, *, merged_after=True):
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    db_session.add(
        BusinessSystem(key="gateway", name="资源网关", token_delivery="mcp", mcp_url=MCP_URL)
    )
    await db_session.commit()
    monkeypatch.setattr(ship, "config", lambda: CONFIG)
    gateway = Gateway(result)
    monkeypatch.setattr(ship, "issue_short_token", gateway.issue)
    monkeypatch.setattr(mcp_client, "call_tool", gateway.call)
    state = {"merged": False}

    async def read(url, *, http=None):
        if state["merged"]:
            return merge_review.PullRequest(
                "t", "a" * 40, "closed", True, base="main", merge_commit="c" * 40
            )
        return merge_review.PullRequest("t", "a" * 40, "open", False, base="main")

    async def call(url, token, name, arguments, *, http=None, headers=None):
        out = await gateway.call(url, token, name, arguments, http=http, headers=headers)
        did = out.ok and out.data.get("executed") is not False
        state["merged"] = merged_after and did and name == CONFIG.merge_tool
        return out

    monkeypatch.setattr(merge_review, "read", read)
    monkeypatch.setattr(mcp_client, "call_tool", call)
    await _use(db_session, row, lead, turn, "record_stage", {"stage": "pr_open", "url": PR})
    # 需求方已在分支环境验收过：之后才能问合并。
    data = dict(row.delivery)
    data["history"] = [*data["history"], {"stage": "accepted", "approver_id": str(alice.id)}]
    row.delivery = data
    await db_session.commit()
    return lead, bob, alice, turn, row, gateway


async def _ask(db_session, row, lead, turn, person, args: dict[str, Any]) -> WorkTask:
    asked = await _use(
        db_session,
        row,
        lead,
        turn,
        "ask_human",
        {"question": "同意吗？", "context": "看过再定", "to_user_id": str(person.id), **args},
    )
    assert asked.get("code"), asked
    assert (await _use(db_session, row, lead, turn, "wait_for", {}))["ok"]
    await _finish_runs(db_session, row)
    await db_session.commit()
    return await db_session.scalar(select(WorkTask).where(WorkTask.code == asked["code"]))


async def _click(db_session, question: WorkTask, person, option: str, channel: Any = "web") -> None:
    before_ask, before = question.ask, question.status
    await service.answer(
        db_session, question, person, ask_id=question.ask["id"], option=option, channel=channel
    )
    from coreman.core.work_tasks import flow

    await flow.settle(
        db_session,
        question,
        before_ask=before_ask,
        before_status=before,
        actor_id=person.id,
        base_url=BASE,
    )
    await db_session.commit()


async def _resumed(db_session, row: WorkTask) -> Task | None:
    return await db_session.scalar(
        select(Task)
        .where(Task.session_key == f"work:{row.code}", Task.status == "queued")
        .order_by(Task.id.desc())
    )


MERGE_CARD = {"pr_url": PR, "preview_url": PREVIEW, **REVIEW}
RELEASE_CARD = {"release_repo": "https://github.com/o/r", "release_env": "production"}


async def test_platform_merges_as_the_person_who_clicked(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    lead, bob, alice, turn, row, gateway = await _setup(
        db_session, monkeypatch, mcp_client.ToolResult(True, "merged")
    )
    question = await _ask(db_session, row, lead, turn, bob, MERGE_CARD)
    await _click(db_session, question, bob, "merge_ok")

    # 点完：平台记批准合并，问题停在「平台正在合并」，还不交回调度员。
    assert question.status == "waiting" and question.waiting_on["kind"] == "ship"
    assert row.delivery["stage"] == "merge_approved"
    assert row.delivery["history"][-1]["approver_id"] == str(bob.id)
    assert await _resumed(db_session, row) is None

    assert await ship.tick(_factory(db_session), utcnow(), ISSUANCE, base_url=BASE) == 1
    await db_session.refresh(question)
    await db_session.refresh(row)
    assert gateway.subjects == ["bob"]
    assert gateway.calls == [
        {
            "url": MCP_URL,
            "token": "tok-for-test",
            "name": "pr_merge",
            "args": {"repo": "r", "number": 7},
        }
    ]
    assert question.status == "done" and "以bob的身份合并（提交 ccccccc）" in question.summary
    assert row.delivery["stage"] == "merged"
    resumed = await _resumed(db_session, row)
    assert resumed is not None and resumed.payload["work_trigger"] == "resume"
    assert "提交 ccccccc" in resumed.payload["work_note"]
    # 要等测试环境的，登记 events，不要隔一会儿来看。
    assert waits.AFTER_MERGE in resumed.payload["work_note"]
    # 做完了不会再做一遍。
    assert await ship.tick(_factory(db_session), utcnow(), ISSUANCE, base_url=BASE) == 0
    assert len(gateway.calls) == 1


@pytest.mark.parametrize("kind", ["one pr", "no steps"])
def test_work_queued_before_an_upgrade_is_still_recognised(kind: str):
    """升级时正在做的：以前只记了一个 PR、或还没有步骤清单，照样认得出在合并哪个。"""
    card = {"pr_url": PR}
    old = {"kind": "ship", "action": "merge", "state": "queued"}
    if kind == "one pr":
        old |= {"pr_url": PR, "steps": [{"do": "merge", "card": card}], "memo": {"tries": 1}}
    else:
        old |= {"merge": card}
    now = ship._state(old)
    assert now["prs"] == [PR] and now["steps"] == [{"do": "merge", "card": card}]
    assert now["memo"] == ({"tries": 1} if kind == "one pr" else {})
    assert ship._state(now) == now


async def test_merge_failure_is_handed_back_not_retried(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    lead, bob, alice, turn, row, gateway = await _setup(
        db_session, monkeypatch, mcp_client.ToolResult(False, "有冲突，先解决")
    )
    question = await _ask(db_session, row, lead, turn, bob, MERGE_CARD)
    await _click(db_session, question, bob, "merge_ok")
    await ship.tick(_factory(db_session), utcnow(), ISSUANCE, base_url=BASE)
    await db_session.refresh(question)
    await db_session.refresh(row)
    assert question.status == "done"
    assert "合并没成功：有冲突，先解决" in question.summary and "不会自动重试" in question.summary
    assert row.delivery["stage"] == "merge_approved"
    resumed = await _resumed(db_session, row)
    assert resumed is not None and "有冲突" in resumed.payload["work_note"]
    assert waits.AFTER_MERGE not in resumed.payload["work_note"]
    event = await db_session.scalar(
        select(WorkTaskEvent)
        .where(WorkTaskEvent.work_task_id == question.id, WorkTaskEvent.kind == "ship")
        .order_by(WorkTaskEvent.id.desc())
    )
    assert event.agent_detail["ok"] is False
    await ship.tick(_factory(db_session), utcnow(), ISSUANCE, base_url=BASE)
    assert len(gateway.calls) == 1


async def test_new_commits_needing_review_block_the_merge(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    lead, bob, alice, turn, row, gateway = await _setup(
        db_session, monkeypatch, mcp_client.ToolResult(True, "merged")
    )
    question = await _ask(db_session, row, lead, turn, bob, MERGE_CARD)
    await _click(db_session, question, bob, "merge_ok")

    async def moved(url, *, http=None):
        return merge_review.PullRequest("t", "b" * 40, "open", False, base="main")

    monkeypatch.setattr(merge_review, "read", moved)
    await ship.tick(_factory(db_session), utcnow(), ISSUANCE, base_url=BASE)
    await db_session.refresh(question)
    assert gateway.calls == []
    assert "没有合并" in question.summary and "新提交" in question.summary


@pytest.mark.parametrize(
    ("into", "base", "why"),
    [
        ("", "release/9", "PR 的目标分支改成了 release/9（确认时是 main）"),
        ("release/9", "main", "PR 的目标分支改成了 main（确认时是 release/9）"),
        ("release/9", "release/9", ""),
    ],
)
async def test_pr_moved_to_another_branch_needs_a_new_approval(into: str, base: str, why: str):
    """他同意的是合进那个分支：点完以后改了目标分支的，不能照着合。"""
    pr = merge_review.PullRequest("t", "a" * 40, "open", False, base=base, default="main")
    card = {"pr_url": PR, "head": "a" * 40, **({"into": into} if into else {})}
    assert (await merge_review.check_head(card, pr=pr) or "").startswith(why)
    assert bool(await merge_review.check_head(card, pr=pr)) is bool(why)


async def test_only_the_asked_person_or_tech_owner_can_approve(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    lead, bob, alice, turn, row, gateway = await _setup(
        db_session, monkeypatch, mcp_client.ToolResult(True, "merged")
    )
    question = await _ask(db_session, row, lead, turn, bob, MERGE_CARD)
    alice.role = "platform_admin"
    with pytest.raises(WorkTaskError) as refused:
        await service.answer(
            db_session, question, alice, ask_id=question.ask["id"], option="merge_ok"
        )
    assert refused.value.status == 403


async def test_without_a_ship_backend_the_dispatcher_is_told(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    lead, bob, alice, turn, row, gateway = await _setup(
        db_session, monkeypatch, mcp_client.ToolResult(True, "merged")
    )
    monkeypatch.setattr(ship, "config", lambda: ship.Config())
    question = await _ask(db_session, row, lead, turn, bob, MERGE_CARD)
    await _click(db_session, question, bob, "merge_ok")
    assert question.status == "done"
    assert row.delivery["stage"] == "pr_open"  # 照旧由调度员记批准
    resumed = await _resumed(db_session, row)
    assert resumed is not None and "平台没配合并" in resumed.payload["work_note"]


PERSONAL = mcp_client.ToolResult(
    False, "这个仓库由研发本人用自己的 GitHub 个人 token 合并、上线，不经 MCP"
)


async def test_repo_outside_the_gateway_asks_for_his_own_token(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """发布服务没接这个仓库、他也没存 GitHub 令牌：私信请他填一次，不派员工去合并。"""
    lead, bob, alice, turn, row, gateway = await _setup(db_session, monkeypatch, PERSONAL)
    question = await _ask(db_session, row, lead, turn, bob, MERGE_CARD)
    await _click(db_session, question, bob, "merge_ok")
    await ship.tick(_factory(db_session), utcnow(), ISSUANCE, base_url=BASE)
    await db_session.refresh(question)
    assert question.status == "waiting" and question.waiting_on["state"] == "token"
    assert "等bob填 GitHub 令牌" in question.waiting_on["human_text"]
    assert await _resumed(db_session, row) is None


async def test_release_of_an_unregistered_repo_is_handed_back_to_dispatch(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """发布服务没接、也没登记发布步骤：平台不知道怎么发。批准照样算数，交回写明派员工用他本人的凭证。"""
    lead, bob, alice, turn, row, gateway = await _setup(db_session, monkeypatch, PERSONAL)
    question = await _ask(db_session, row, lead, turn, bob, RELEASE_CARD)
    await _click(db_session, question, bob, "release_ok")
    await ship.tick(_factory(db_session), utcnow(), ISSUANCE, base_url=BASE)
    await db_session.refresh(question)
    await db_session.refresh(row)
    assert question.status == "done" and "不会自动重试" not in question.summary
    assert row.delivery["stage"] == "release_approved"
    resumed = await _resumed(db_session, row)
    assert resumed is not None and "不要为这个仓库申请 GitHub 授权" in resumed.payload["work_note"]
    event = await db_session.scalar(
        select(WorkTaskEvent)
        .where(WorkTaskEvent.work_task_id == question.id, WorkTaskEvent.kind == "ship")
        .order_by(WorkTaskEvent.id.desc())
    )
    assert event.agent_detail["personal_token"] is True
    assert "以bob的身份、用他本人个人凭证里的 GitHub token 发布" in event.agent_detail["result"]


async def test_release_card_triggers_the_deploy(db_session, monkeypatch: pytest.MonkeyPatch):
    lead, bob, alice, turn, row, gateway = await _setup(
        db_session, monkeypatch, mcp_client.ToolResult(True, "run 42 started", {"run_id": 42})
    )
    bad = await _use(
        db_session,
        row,
        lead,
        turn,
        "ask_human",
        {"question": "发吗？", "context": "c", "release_repo": "https://example.com/x"},
    )
    assert bad["error"] == "invalid_arguments"
    question = await _ask(
        db_session,
        row,
        lead,
        turn,
        bob,
        {
            "release_repo": "https://github.com/o/r",
            "release_env": "production",
            "report_url": REPORT,
        },
    )
    assert [o["key"] for o in question.ask["options"]] == ["release_ok", "forward"]
    shown = str(cards.ask_elements(question, question.ask))
    assert "o/r" in shown and "production" in shown and "看测试报告" in shown
    await _click(db_session, question, bob, "release_ok")
    assert row.delivery["stage"] == "release_approved"
    await ship.tick(_factory(db_session), utcnow(), ISSUANCE, base_url=BASE)
    await db_session.refresh(question)
    assert gateway.calls[-1]["name"] == "deploy"
    assert gateway.calls[-1]["args"] == {"repo": "r", "env": "production"}
    assert "触发发布（production）：run 42 started" in question.summary


@pytest.mark.parametrize("action", ["merge", "release"])
async def test_work_cut_off_by_an_upgrade_is_picked_up(
    db_session, monkeypatch: pytest.MonkeyPatch, action: str
):
    """升级时正做到一半（旧格式的记录）：合并接着做；发布不知道触发没触发，写明结果不明。"""
    lead, bob, alice, turn, row, gateway = await _setup(
        db_session, monkeypatch, mcp_client.ToolResult(True, "merged")
    )
    card, option = (MERGE_CARD, "merge_ok") if action == "merge" else (RELEASE_CARD, "release_ok")
    question = await _ask(db_session, row, lead, turn, bob, card)
    ask = question.ask
    await _click(db_session, question, bob, option)
    question.waiting_on = {
        "kind": "ship",
        "action": action,
        "state": "running",
        "user_id": str(bob.id),
        "ask_id": ask["id"],
        "human_text": "平台正在处理",
        "queued_at": utcnow().isoformat(),
        "started_at": utcnow().isoformat(),
        action: ask[action],
    }
    await db_session.commit()
    await ship.tick(_factory(db_session), utcnow(), ISSUANCE, base_url=BASE)
    await db_session.refresh(question)
    assert question.status == "done"
    if action == "merge":
        assert len(gateway.calls) == 1 and "以bob的身份合并" in question.summary
    else:
        assert gateway.calls == [] and "结果不明" in question.summary


async def test_release_cut_off_while_calling_the_gateway_is_not_sent_twice(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """调发布工具时进程没了：不知道触发没触发，不再发一次，写明到哪里确认。"""
    lead, bob, alice, turn, row, gateway = await _setup(
        db_session, monkeypatch, mcp_client.ToolResult(True, "run 42 started")
    )
    question = await _ask(db_session, row, lead, turn, bob, RELEASE_CARD)
    await _click(db_session, question, bob, "release_ok")

    async def killed(*args: Any, **kwargs: Any) -> mcp_client.ToolResult:
        gateway.calls.append({"name": "deploy"})
        raise KeyboardInterrupt

    monkeypatch.setattr(mcp_client, "call_tool", killed)
    at = utcnow()
    with pytest.raises(KeyboardInterrupt):
        await ship.tick(_factory(db_session), at, ISSUANCE, base_url=BASE)
    assert await ship.tick(_factory(db_session), at, ISSUANCE, base_url=BASE) == 0
    later = at + ship.STALE
    assert await ship.tick(_factory(db_session), later, ISSUANCE, base_url=BASE) == 1
    await db_session.refresh(question)
    assert len(gateway.calls) == 1
    assert question.status == "done" and "结果不明" in question.summary


def _compare(files: list[dict[str, Any]], status: str = "ahead") -> dict[str, Any]:
    return {"status": status, "files": files}


def _patch(name: str, body: str, start: int = 1) -> dict[str, Any]:
    return {
        "filename": name,
        "status": "modified",
        "patch": f"@@ -{start},2 +{start},3 @@ def f():\n{body}",
    }


async def _fake_github(monkeypatch, answers: dict[str, Any]) -> None:
    async def get(path, *, http=None):
        for key, value in answers.items():
            if path.endswith(key):
                return value
        return None

    monkeypatch.setattr(merge_review, "_get", get)


async def test_sync_or_test_only_commits_keep_the_report(monkeypatch: pytest.MonkeyPatch):
    reviewed, head = "a" * 40, "b" * 40
    # 只改了测试。
    await _fake_github(
        monkeypatch, {f"{reviewed}...{head}": _compare([_patch("tests/test_x.py", "+x")])}
    )
    only_tests = await merge_review.delta(PR, reviewed, head, base="main")
    assert only_tests.ok and only_tests.note == "只改了测试"

    # 同步了主干：PR 自己对非测试文件的改动没变（行号变了不算）。
    own = _patch("app/x.py", "+fix")
    await _fake_github(
        monkeypatch,
        {
            f"{reviewed}...{head}": _compare([_patch("app/y.py", "+main"), own]),
            f"main...{reviewed}": _compare([own]),
            f"main...{head}": _compare([_patch("app/x.py", "+fix", start=40)]),
        },
    )
    synced = await merge_review.delta(PR, reviewed, head, base="main")
    assert synced.ok and synced.note == "只同步了主干"

    # 解决冲突时改了非测试文件：要重新评审，给出对比链接。
    await _fake_github(
        monkeypatch,
        {
            f"{reviewed}...{head}": _compare([own]),
            f"main...{reviewed}": _compare([own]),
            f"main...{head}": _compare([_patch("app/x.py", "+fix differently")]),
        },
    )
    changed = await merge_review.delta(PR, reviewed, head, base="main")
    assert not changed.ok and "app/x.py" in changed.note
    assert changed.compare_url == f"https://github.com/o/r/compare/{'a' * 12}...{'b' * 12}"

    # 强推改写：要重新评审。
    await _fake_github(monkeypatch, {f"{reviewed}...{head}": _compare([], status="diverged")})
    assert not (await merge_review.delta(PR, reviewed, head, base="main")).ok


async def test_merge_card_says_the_report_is_still_valid(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    lead, bob, alice, turn, row, gateway = await _setup(
        db_session, monkeypatch, mcp_client.ToolResult(True, "merged")
    )

    async def ahead(url, *, http=None):
        return merge_review.PullRequest("t", "b" * 40, "open", False, base="main")

    monkeypatch.setattr(merge_review, "read", ahead)
    await _fake_github(
        monkeypatch,
        {f"{'a' * 40}...{'b' * 40}": _compare([_patch("web/src/x.spec.ts", "+y")])},
    )
    question = await _ask(db_session, row, lead, turn, bob, MERGE_CARD)
    assert question.ask["merge"]["report_note"] == "报告基于 aaaaaaa，之后只改了测试"
    assert "之后只改了测试" in str(cards.ask_elements(question, question.ask))


async def test_merge_card_to_the_requirement_owner_counts_as_acceptance(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    lead, bob, alice, turn, row, gateway = await _setup(
        db_session, monkeypatch, mcp_client.ToolResult(True, "merged")
    )
    # 还没验收：问别人合并不行，问需求负责人（alice）可以，他点同意先记验收再记批准合并。
    data = dict(row.delivery)
    data["history"] = [h for h in data["history"] if h.get("stage") != "accepted"]
    row.delivery = data
    await db_session.commit()
    refused = await _use(
        db_session,
        row,
        lead,
        turn,
        "ask_human",
        {"question": "同意吗？", "context": "看过再定", "to_user_id": str(bob.id), **MERGE_CARD},
    )
    assert refused["error"] == "invalid_arguments" and "验收" in refused["message"]

    question = await _ask(db_session, row, lead, turn, alice, MERGE_CARD)
    await _click(db_session, question, alice, "merge_ok")
    stages = [h["stage"] for h in row.delivery["history"]]
    assert stages[-2:] == ["accepted", "merge_approved"]


async def test_approving_a_merge_card_without_acceptance_says_who_to_ask(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """发卡之后验收作废了：点同意的人看到的是该找谁，不是写给员工看的阶段名和参数。"""
    lead, bob, alice, turn, row, gateway = await _setup(
        db_session, monkeypatch, mcp_client.ToolResult(True, "merged")
    )
    question = await _ask(db_session, row, lead, turn, bob, MERGE_CARD)
    history = row.delivery["history"]
    kept = [h for h in history if h.get("stage") != "accepted"]
    # 没有验收记录，和验收的是旧提交，都一样。
    for past in (kept, [*kept, {"stage": "accepted", "head": "d" * 40}]):
        row.delivery = {**row.delivery, "history": past}
        await db_session.commit()
        with pytest.raises(WorkTaskError) as refused:
            await _click(db_session, question, bob, "merge_ok")
        assert refused.value.status == 409 and "请他先验收" in refused.value.message
        assert not re.search(r"[a-z]+_[a-z]+|waived", refused.value.message)
    assert gateway.calls == []


def _files(*items: tuple[str, int, str]) -> list[dict[str, Any]]:
    """PR 改动的文件列表：（文件名，改了几行，补丁）。"""
    return [
        {
            "filename": name,
            "status": "modified",
            "additions": lines,
            "deletions": 0,
            "patch": f"@@ -1,1 +1,1 @@\n{body}",
        }
        for name, lines, body in items
    ]


COPY_CHANGE = _files(("web/src/i18n/zh.ts", 2, "-  save: '保存',\n+  save: '保存修改',"))
LIGHT_CARD = {"pr_url": PR, "light": True, "touches_money": False}


async def test_light_lane_rules_are_judged_from_the_real_diff(monkeypatch: pytest.MonkeyPatch):
    """平台按 GitHub 上的 diff 判定轻量通道：行数、文件数、碰了敏感路径都不行。"""
    await _fake_github(monkeypatch, {"files?per_page=4": COPY_CHANGE})
    diff = await merge_review.light_diff(PR)
    assert diff.lines == 2 and diff.files == ["web/src/i18n/zh.ts"]
    assert "保存修改" in diff.patch

    cases = {
        "超过 20 行": _files(("app/x.py", 21, "+x")),
        "超过 3 个文件": _files(*[(f"app/{i}.py", 1, "+x") for i in range(4)]),
        "migrations": _files(("app/migrations/0001_x.py", 1, "+x")),
        "auth": _files(("app/auth/login.py", 1, "+x")),
        "package.json": _files(("web/package.json", 1, "+x")),
    }
    for reason, files in cases.items():
        await _fake_github(monkeypatch, {"files?per_page=4": files})
        with pytest.raises(ValueError, match=reason):
            await merge_review.light_diff(PR)
    # 文件名里带 author 不算鉴权。
    await _fake_github(monkeypatch, {"files?per_page=4": _files(("app/author.py", 1, "+x"))})
    assert (await merge_review.light_diff(PR)).lines == 1
    # 读不到 PR 改动（没配令牌）不能走轻量通道。
    await _fake_github(monkeypatch, {})
    with pytest.raises(ValueError, match="读不到"):
        await merge_review.light_diff(PR)


async def test_light_lane_tech_lead_alone_approves_and_platform_merges(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """轻量通道：没有需求方验收、预览和报告，技术负责人看 diff 点一次同意就记验收、批准并合并。"""
    lead, bob, alice, turn, row, gateway = await _setup(
        db_session, monkeypatch, mcp_client.ToolResult(True, "merged")
    )
    data = dict(row.delivery)
    data["history"] = [h for h in data["history"] if h.get("stage") != "accepted"]
    row.delivery = data
    await db_session.commit()
    await _fake_github(monkeypatch, {"files?per_page=4": COPY_CHANGE})

    # diff 卡只能问技术负责人（bob），问需求负责人不行。
    refused = await _use(
        db_session,
        row,
        lead,
        turn,
        "ask_human",
        {"question": "同意吗？", "context": "改文案", "to_user_id": str(alice.id), **LIGHT_CARD},
    )
    assert refused["error"] == "invalid_arguments" and "技术负责人" in refused["message"]

    question = await _ask(db_session, row, lead, turn, bob, LIGHT_CARD)
    merge = question.ask["merge"]
    assert merge["light"] and merge["lines"] == 2 and "preview_url" not in merge
    assert [o["key"] for o in question.ask["options"]][:2] == ["merge_ok", "full_flow"]
    shown = str(cards.ask_elements(question, question.ask))
    assert "保存修改" in shown and "轻量通道" in shown

    await _click(db_session, question, bob, "merge_ok")
    history = row.delivery["history"]
    assert [h["stage"] for h in history[-2:]] == ["accepted", "merge_approved"]
    assert history[-2]["approver_id"] == str(bob.id) and "轻量通道" in history[-2]["note"]
    assert history[-1]["lane"] == "light"

    assert await ship.tick(_factory(db_session), utcnow(), ISSUANCE, base_url=BASE) == 1
    await db_session.refresh(row)
    assert gateway.subjects == ["bob"] and row.delivery["stage"] == "merged"


async def test_light_lane_too_big_is_refused(db_session, monkeypatch: pytest.MonkeyPatch):
    lead, bob, alice, turn, row, gateway = await _setup(
        db_session, monkeypatch, mcp_client.ToolResult(True, "merged")
    )
    await _fake_github(monkeypatch, {"files?per_page=4": _files(("app/x.py", 30, "+x"))})
    refused = await _use(
        db_session,
        row,
        lead,
        turn,
        "ask_human",
        {"question": "同意吗？", "context": "改文案", "to_user_id": str(bob.id), **LIGHT_CARD},
    )
    assert refused["error"] == "invalid_arguments"
    assert "超过 20 行" in refused["message"] and "完整流程" in refused["message"]


async def test_light_lane_new_commits_only_count_if_the_diff_is_the_same(
    monkeypatch: pytest.MonkeyPatch,
):
    await _fake_github(monkeypatch, {"files?per_page=4": COPY_CHANGE})
    diff = await merge_review.light_diff(PR)
    card = {"pr_url": PR, "head": "a" * 40, "light": True, "digest": diff.digest}

    async def ahead(url, *, http=None):
        return merge_review.PullRequest("t", "b" * 40, "open", False, base="main")

    monkeypatch.setattr(merge_review, "read", ahead)
    # 只同步了主干：PR 的 diff 没变（行号变了也不算）。
    synced = _files(("web/src/i18n/zh.ts", 2, "-  save: '保存',\n+  save: '保存修改',"))
    synced[0]["patch"] = synced[0]["patch"].replace("@@ -1,1 +1,1 @@", "@@ -9,1 +9,1 @@")
    await _fake_github(monkeypatch, {"files?per_page=4": synced})
    assert await merge_review.check_head(card) is None
    # 改了代码：要按新 diff 重新问。
    await _fake_github(
        monkeypatch, {"files?per_page=4": _files(("web/src/i18n/zh.ts", 2, "+  save: '存',"))}
    )
    moved = await merge_review.check_head(card)
    assert moved is not None and "diff 变了" in moved


PLAN = {
    "repo": "r",
    "env": "production",
    "target": {"tag": "abc123def456-9", "sha": "abc123def456" + "0" * 28, "source": "tag"},
    "online": {"tag": "0123456789ab-8", "sha": "0123456789ab" + "0" * 28},
    "new_commits": 3,
    "prs": [
        {
            "number": 7,
            "title": "改退货页面",
            "merged_by": "alice",
            "url": "https://github.com/o/r/pull/7",
        },
        {
            "number": 9,
            "title": "[急] <b>修</b> *价格*",
            "merged_by": "bob",
            "url": "https://github.com/o/r/pull/9",
        },
    ],
}


async def test_release_card_lists_the_prs_going_live(db_session, monkeypatch: pytest.MonkeyPatch):
    """发布卡发出前平台以被问的人的身份查这次一起上线哪些 PR，列在卡上。"""
    lead, bob, alice, turn, row, gateway = await _setup(
        db_session, monkeypatch, mcp_client.ToolResult(True, "{}", PLAN)
    )
    monkeypatch.setattr(
        ship,
        "config",
        lambda: replace(CONFIG, plan_tool="release_plan", plan_args=CONFIG.release_args),
    )
    asked = await agent_tools.invoke(
        db_session,
        row,
        lead,
        "ask_human",
        {
            "question": "发吗？",
            "context": "看过再定",
            "to_user_id": str(bob.id),
            "release_repo": "https://github.com/o/r",
            "release_env": "production",
            "release_tag": "abc123def456-9",
        },
        chat_task_id=turn.id,
        base_url=BASE,
        issuance=ISSUANCE,
    )
    assert asked["release_plan"] == "卡上已列出这次一起上线的 2 个 PR"
    assert gateway.calls[-1]["name"] == "release_plan"
    assert gateway.calls[-1]["args"] == {"repo": "r", "env": "production", "tag": "abc123def456-9"}
    assert gateway.subjects[-1] == bob.login_name
    question = await db_session.scalar(select(WorkTask).where(WorkTask.code == asked["code"]))
    plan = question.ask["release"]["plan"]
    assert plan["count"] == 2 and plan["online"] == "0123456789ab-8"
    shown = str(cards.ask_elements(question, question.ask))
    assert "这次会一起上线 2 个 PR" in shown
    assert "[#7](https://github.com/o/r/pull/7) 改退货页面（alice）" in shown
    # 别人写的标题不当 markdown：链接、标签、加粗的记号都换掉。
    assert "【急】 ‹b›修‹/b› ＊价格＊" in shown


async def test_release_card_says_when_the_plan_is_unavailable(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    lead, bob, alice, turn, row, gateway = await _setup(
        db_session, monkeypatch, mcp_client.ToolResult(False, "无权限：没有 deploy_prod 授权")
    )
    monkeypatch.setattr(
        ship,
        "config",
        lambda: replace(CONFIG, plan_tool="release_plan", plan_args=CONFIG.release_args),
    )
    asked = await agent_tools.invoke(
        db_session,
        row,
        lead,
        "ask_human",
        {
            "question": "发吗？",
            "context": "看过再定",
            "to_user_id": str(bob.id),
            "release_repo": "https://github.com/o/r",
            "release_env": "production",
        },
        chat_task_id=turn.id,
        base_url=BASE,
        issuance=ISSUANCE,
    )
    assert asked.get("code"), asked
    assert "没查到" in asked["release_plan"]
    question = await db_session.scalar(select(WorkTask).where(WorkTask.code == asked["code"]))
    shown = str(cards.ask_elements(question, question.ask))
    assert "没查到这次会一起上线哪些 PR：无权限" in shown


def test_plan_shows_rollbacks_and_same_version():
    back = ship.plan_of({"rolled_back_prs": [{"number": 3, "title": "x", "url": ""}]})
    assert "**注意：这是回滚**，会撤下 1 个 PR" in cards.plan_text(back)
    assert "- #3 x" in cards.plan_text(back)
    # 会撤下的提交查不到 PR：一样写明；同时还会带上新的，照样列出来。
    bare = cards.plan_text(ship.plan_of({"rolled_back_commits": 2}))
    assert "**注意：会撤下线上已有的 2 个提交**" in bare and "和线上一样" not in bare
    both = cards.plan_text(
        ship.plan_of({"rolled_back_commits": 2, "prs": [{"number": 4, "title": "y"}]})
    )
    assert "会撤下线上已有的 2 个提交" in both and "- #4 y" in both
    same = ship.plan_of({"same_as_online": True})
    assert "没有，要发的版本和线上一样" in cards.plan_text(same)
    unknown = ship.plan_of({"online_unknown": "还没有发布记录"})
    assert cards.plan_text(unknown).endswith("列不出这次会一起上线哪些 PR：还没有发布记录</font>")
    many = ship.plan_of({"prs": [{"number": n, "title": "t"} for n in range(1, 40)]})
    assert "还有 9 个没列出" in cards.plan_text(many)


def test_plan_on_a_merge_card_and_changes_without_a_pr():
    prs, back = [{"number": 5, "title": "新"}], [{"number": 3, "title": "旧"}]
    both = cards.plan_text(ship.plan_of({"prs": prs, "rolled_back_prs": back}))
    # 有增有减：两边都列，不说成回滚。
    assert "这是回滚" not in both and "线上有的、要发的版本里没有**，会撤下 1 个 PR" in both
    assert "- #3 旧" in both and "**这次会一起上线 1 个 PR**" in both and "- #5 新" in both
    plan = ship.plan_of({"prs": prs, "other_commits": ["abc1234", "def5678"], "incomplete": True})
    beside = cards.plan_text(plan, besides=True)
    assert "**除了这次的改动，还会一起上线 1 个 PR**" in beside
    assert (
        "另有 2 个提交看不出是哪个 PR 的：`abc1234`、`def5678`" in beside and "没有列全" in beside
    )
    assert "没有别的一起上线" in cards.plan_text(ship.plan_of({}), besides=True)
    only = cards.plan_text(ship.plan_of({"other_commits": ["abc1234"]}), besides=True)
    assert only.startswith("另有 1 个提交")
