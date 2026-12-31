"""点一次同意，平台用他自己的 GitHub 令牌合并、等构建、发布、核对，做完把结果交回。"""

from __future__ import annotations

import asyncio
import base64
import hmac
import json
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from sqlalchemy import delete, select

from coreman.core.crypto import Cipher
from coreman.core.db.models import (
    AuditLog,
    CredentialRequest,
    GithubWebhookEvent,
    OutboxItem,
    PersonalCredential,
    RepoGate,
    Task,
    User,
    WorkTask,
)
from coreman.core.db.session import make_session_factory
from coreman.core.personal_credentials import service as credentials
from coreman.core.personal_credentials import store
from coreman.core.systems_catalog import mcp_client
from coreman.core.systems_catalog.service import Issuance
from coreman.core.timeutils import utcnow
from coreman.core.work_tasks import (
    cards,
    github_hooks,
    github_person,
    merge_review,
    patrol,
    pr_watch,
    progress,
    ship,
    view,
)
from coreman.core.work_tasks.service import WorkTaskError
from coreman.runtime.scheduler import service
from coreman.runtime.worker.chat import work
from tests.fakes.github import HEAD, MERGED, RUN_URL, TAG, GitHub
from tests.integration.test_work_task_delivery import PR
from tests.integration.test_work_task_group_create import BASE
from tests.integration.test_work_task_patrol import _use
from tests.integration.test_work_task_reach import BLIND, _dispatcher
from tests.integration.test_work_task_ship import (
    CONFIG,
    MERGE_CARD,
    PERSONAL,
    RELEASE_CARD,
    Gateway,
    _ask,
    _click,
    _factory,
    _resumed,
    _setup,
)
from tests.integration.worker_helpers import MASTER

# 这里看的是合并、发布本身：上线前的复测关掉（见 test_work_task_retest）。
OFF = {"verify": False}
SAND = {"env": "sand", "workflow": "promote.yml", "inputs": {"tag": "{tag}"}, **OFF}
PROD = {
    "env": "prod",
    "workflow": "prod.yml",
    "inputs": {"tag": "{tag}", "dry-run": "false"},
    **OFF,
}
CIPHER = Cipher(MASTER)
ISSUANCE = Issuance(cipher=CIPHER, issuer="coreman", external_key=None, providers={})
FIELD = {"key": github_person.KEY, "label": "GitHub 令牌", "secret": True}


@dataclass
class Case:
    db: Any
    row: WorkTask
    lead: Any
    turn: Any
    bob: User
    alice: User
    github: GitHub
    gateway: Gateway
    at: datetime

    async def tick(self, seconds: float = 0) -> int:
        """过 `seconds` 秒，平台看一轮。"""
        self.at += timedelta(seconds=seconds)
        async with self.github.client as http:
            done = await ship.tick(_factory(self.db), self.at, ISSUANCE, base_url=BASE, http=http)
        await self.db.refresh(self.row)
        return done

    async def ask(self, args: dict[str, Any]) -> WorkTask:
        question = await _ask(self.db, self.row, self.lead, self.turn, self.bob, args)
        assert question is not None
        return question

    async def approve(self, args: dict[str, Any], option: str) -> WorkTask:
        question = await self.ask(args)
        await _click(self.db, question, self.bob, option)
        return question

    async def note(self) -> str:
        """交回调度员时写的话；还没交回是空。"""
        resumed = await _resumed(self.db, self.row)
        return str(resumed.payload["work_note"]) if resumed is not None else ""

    async def token(self, value: str = "tok-bob") -> None:
        await store.save(
            self.db,
            CIPHER,
            bot_id=self.lead.id,
            user_id=self.bob.id,
            fields=[FIELD],
            values={github_person.KEY: value},
        )
        await self.db.commit()


def _config(monkeypatch: pytest.MonkeyPatch, config: ship.Config) -> None:
    monkeypatch.setattr(ship, "config", lambda: config)


async def _case(
    db_session,
    monkeypatch: pytest.MonkeyPatch,
    releases: list[dict[str, Any]],
    *,
    token: str | None = "tok-bob",
    reply: mcp_client.ToolResult | None = None,
    kind: str = "external",
) -> Case:
    lead, bob, alice, turn, row, gateway = await _setup(
        db_session, monkeypatch, reply or mcp_client.ToolResult(True, "merged")
    )
    if reply is None:
        _config(monkeypatch, ship.Config())
    db_session.add(RepoGate(repo="o/r", kind=kind, approvers=[bob.id], releases=releases))
    case = Case(db_session, row, lead, turn, bob, alice, GitHub(), gateway, utcnow())
    if token:
        await case.token(token)
    await db_session.commit()
    return case


def _push(**state: Any) -> dict[str, Any]:
    """主干上这次合并触发的构建，默认已经过了。"""
    return {
        "id": 1,
        "name": "image",
        "head_sha": MERGED,
        "status": "completed",
        "conclusion": "success",
        **state,
    }


def _stages(row: WorkTask) -> list[str]:
    return [h["stage"] for h in row.delivery["history"]]


async def test_one_approval_merges_builds_and_ships(db_session, monkeypatch: pytest.MonkeyPatch):
    """只有一个环境的仓库：合并和上线点一次同意，平台一路做到核对过线上版本、记已上线。"""
    case = await _case(db_session, monkeypatch, [SAND])
    github = case.github
    question = await case.ask(MERGE_CARD)
    assert [(o["key"], o["label"]) for o in question.ask["options"]][:2] == [
        ("ship_ok", "同意，合并并上线（正式环境）"),
        ("merge_ok", "只合并，先不上线"),
    ]
    shown = str(cards.ask_elements(question, question.ask))
    assert (
        "**你点了之后**：平台以你的身份合并，构建好就上线到 sand（正式环境）" in shown
        and "令牌" not in shown
    )
    await _click(db_session, question, case.bob, "ship_ok")
    assert question.waiting_on["human_text"] == "平台正在以bob的身份合并，合并后接着发布到 sand"

    # 合并完，主干还在构建：停下等，不交回调度员。
    github.pushes = [_push(status="in_progress", conclusion=None)]
    assert await case.tick() == 1
    assert github.sent("/merge") == [{"sha": HEAD, "merge_method": "merge"}]
    assert _stages(case.row)[-3:] == ["merge_approved", "merged", "release_approved"]
    assert question.status == "waiting" and "等主干构建" in question.waiting_on["human_text"]
    assert await case.note() == "" and github.sent("/dispatches") == []
    assert await case.tick(5) == 0  # 没到点不看

    # 构建好了：触发发布，跟到跑完。
    github.pushes[0].update(status="completed", conclusion="success")
    await case.tick(20)
    assert github.sent("/dispatches") == [{"ref": "main", "inputs": {}, "return_run_details": True}]
    assert f"{RUN_URL}/42" in question.waiting_on["human_text"]
    shown = await progress.render(db_session, case.row, BASE)
    assert "⏳ bob 同意了" in str(shown.card) and "等人处理" not in str(shown.card)
    await case.tick(10)
    assert question.status == "waiting"
    github.finish(42)
    await case.tick(20)
    assert question.status == "done"
    # 这个仓库还没有发布记录，算不出来多带了哪些。
    line = f"平台已以bob的身份发布到 sand（版本 {TAG}）；没能核对这次还带了哪些"
    assert line in await case.note()
    assert case.row.delivery["stage"] == "released" and case.row.delivery["version"] == TAG
    entry = case.row.delivery["deployments"][-1]
    assert (entry["env"], entry["run_id"], entry["merge_sha"]) == ("sand", 42, MERGED)
    note = await case.note()
    assert f"平台已以bob的身份合并（提交 {MERGED[:7]}）" in note and "正常就交付" in note
    # 每一步都是他的令牌做的，平台的凭据没用上。
    assert set(github.used) == {"tok-bob"} and case.gateway.calls == []
    actions = await db_session.scalars(
        select(AuditLog.action)
        .where(AuditLog.actor_id == case.bob.id, AuditLog.action.like("work_task.%"))
        .order_by(AuditLog.id)
    )
    assert list(actions)[-2:] == ["work_task.merge", "work_task.release"]
    assert await case.tick(60) == 0


async def test_each_environment_needs_its_own_approval(db_session, monkeypatch: pytest.MonkeyPatch):
    """登记了两个环境：合并卡管到第一个环境，第二个环境另发一张卡，版本用第一个环境发过的。"""
    case = await _case(db_session, monkeypatch, [SAND, PROD])
    github = case.github
    question = await case.ask(MERGE_CARD)
    assert question.ask["options"][0]["label"] == "同意，合并并发布到 sand"
    await _click(db_session, question, case.bob, "ship_ok")
    github.pushes = [_push()]
    await case.tick()
    github.finish(42)
    await case.tick(10)
    # 发到 sand 不算上线：交回调度员去回归，再问下一个环境。
    assert question.status == "done" and _stages(case.row)[-1] == "merged"
    note = await case.note()
    assert "派评审员在 sand 环境回归" in note and "release_env=prod" in note

    refused = await _use(
        db_session,
        case.row,
        case.lead,
        case.turn,
        "ask_human",
        {
            "question": "发吗？",
            "context": "c",
            "release_repo": "https://github.com/o/r",
            "release_env": "production",
        },
    )
    assert refused["error"] == "invalid_arguments" and "sand、prod" in refused["message"]

    release = {"release_repo": "https://github.com/o/r", "release_env": "prod"}
    question = await case.ask(release)
    assert question.ask["release"]["tag"] == TAG  # 在 sand 验证过的那个版本
    await _click(db_session, question, case.bob, "release_ok")
    assert _stages(case.row)[-1] == "release_approved"
    await case.tick(10)
    assert github.writes[-1][1].endswith("/prod.yml/dispatches")
    assert github.writes[-1][2]["inputs"] == {"tag": TAG, "dry-run": "false"}
    github.finish(43)
    await case.tick(10)
    assert case.row.delivery["stage"] == "released" and question.status == "done"


async def test_merge_only_leaves_the_release_for_later(db_session, monkeypatch: pytest.MonkeyPatch):
    case = await _case(db_session, monkeypatch, [SAND])
    question = await case.approve(MERGE_CARD, "merge_ok")
    await case.tick()
    assert question.status == "done" and case.github.sent("/dispatches") == []
    assert _stages(case.row)[-1] == "merged"
    assert "release_env=sand 的发布卡问" in await case.note()


async def test_first_environment_on_its_own_card_is_not_live(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """先只合并、再单独问第一个环境：发到它不算上线；再问同一个环境不发卡，只说接着做什么。"""
    case = await _case(db_session, monkeypatch, [SAND, PROD])
    await case.approve(MERGE_CARD, "merge_ok")
    await case.tick()
    case.github.pushes = [_push()]
    release = {"release_repo": "https://github.com/o/r", "release_env": "sand"}
    question = await case.approve(release, "release_ok")
    await case.tick(10)
    case.github.finish(42)
    await case.tick(10)
    assert question.status == "done" and "发布到 sand" in question.summary
    assert _stages(case.row)[-1] == "merged"

    args = {"question": "发吗？", "context": "c", **release}
    again = await _use(db_session, case.row, case.lead, case.turn, "ask_human", args)
    assert again["skipped"] == "deployed" and "release_env=prod" in again["next"]
    assert _stages(case.row)[-1] == "merged"


@pytest.mark.parametrize("other_is_live", [False, True])
async def test_task_is_live_only_when_every_repo_is(
    db_session, monkeypatch: pytest.MonkeyPatch, other_is_live: bool
):
    """一件事改了两个仓库：都上线了才记已上线，还差的写明是哪个。"""
    case = await _case(db_session, monkeypatch, [SAND])
    url, sha = "https://github.com/o/web/pull/3", "d" * 40
    db_session.add(
        RepoGate(repo="o/web", kind="external", approvers=[case.bob.id], releases=[SAND])
    )
    data = dict(case.row.delivery)
    data["history"] = [{"stage": "pr_open", "url": url}, *data["history"]]
    if other_is_live:
        data["merges"] = {"o/web": {"sha": sha, "pr_url": url}}
        entry = {"env": "sand", "conclusion": "success", "repo": "o/web", "merge_sha": sha}
        data["deployments"] = [entry]
    case.row.delivery = data
    await db_session.commit()
    case.github.pushes = [_push()]
    await case.approve(MERGE_CARD, "ship_ok")
    await case.tick()
    case.github.finish(42)
    await case.tick(10)
    note = await case.note()
    assert ("还有 o/web 没有" in note) is not other_is_live
    assert (_stages(case.row)[-1] == "released") is other_is_live


@pytest.mark.parametrize("change", ["cancelled", "taken over"])
async def test_work_that_changed_hands_is_left_alone(
    db_session, monkeypatch: pytest.MonkeyPatch, change: str
):
    """等 GitHub 答复时这件被取消了、或别的进程接走了：不写回去。"""
    case = await _case(db_session, monkeypatch, [SAND])
    question = await case.approve(MERGE_CARD, "ship_ok")
    step = ship._step

    async def meanwhile(job: Any) -> Any:
        result = await step(job)
        if change == "cancelled":
            question.status, question.waiting_on = "cancelled", None
        else:
            later = (case.at + timedelta(minutes=6)).isoformat()
            question.waiting_on = {**question.waiting_on, "claimed_at": later}
        await db_session.commit()
        return result

    monkeypatch.setattr(ship, "_step", meanwhile)
    await case.tick()
    if change == "cancelled":
        assert question.status == "cancelled" and question.waiting_on is None
    else:
        assert question.waiting_on["steps"][0]["do"] == "merge"
    assert _stages(case.row)[-1] == "merge_approved"


async def test_approval_still_counts_when_the_platform_could_not_do_it(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """平台正在做的不列给员工，免得再做一遍；没做成交回后列出来，派去补做不用再请他点。"""
    case = await _case(db_session, monkeypatch, [SAND])
    question = await case.approve(MERGE_CARD, "ship_ok")
    assert await ship.cleared(db_session, case.row, case.bob) == []
    case.github.pr["mergeable_state"] = "dirty"
    await case.tick()
    assert question.status == "done" and "有冲突" in question.summary
    assert "解决冲突" in await case.note()
    assert await ship.cleared(db_session, case.row, case.bob) == [
        f"bob已在合并卡上同意合并 {PR}（提交 {HEAD[:7]}）",
        "bob已在合并卡上同意把 https://github.com/o/r 发布到 sand",
    ]


async def test_own_token_is_enough_to_merge_an_unregistered_repo(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """仓库没登记发布步骤、部署方也没配发布服务：他存了令牌，平台照样替他合并。"""
    case = await _case(db_session, monkeypatch, [])
    question = await case.approve(MERGE_CARD, "merge_ok")
    await case.tick()
    assert question.status == "done" and case.github.pr["merged"]


async def test_missing_token_is_asked_for_and_the_work_goes_on(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """他没存令牌：私信请他填一次，填好接着合并，不用再点一次同意。"""
    case = await _case(db_session, monkeypatch, [SAND], token=None)
    question = await case.approve(MERGE_CARD, "ship_ok")
    await case.tick()
    assert case.github.writes == [] and question.waiting_on["state"] == "token"
    request = await db_session.scalar(select(CredentialRequest))
    assert request.user_id == case.bob.id and request.fields[0]["key"] == github_person.KEY
    sent = await db_session.scalar(
        select(OutboxItem).where(OutboxItem.dedupe_key == f"credential-request:{request.id}:form")
    )
    assert sent.target == {"user_id": "ou_bob"}
    assert "点同意时，平台也用它以你的身份合并、发布" in str(sent.payload)
    # 群里写明在等谁做什么。
    shown = str((await progress.render(db_session, case.row, BASE)).card)
    assert "🟡 bob 同意了" in shown and "等bob填 GitHub 令牌" in shown

    await case.tick(15)
    assert question.waiting_on["state"] == "token"
    done = await credentials.submit(
        db_session,
        CIPHER,
        request.id,
        actor_id=case.bob.id,
        values={github_person.KEY: "tok-bob"},
    )
    assert "平台会接着做" in done.message
    await db_session.commit()
    await case.tick(15)
    assert case.github.pr["merged"] and question.waiting_on["steps"][0]["do"] != "merge"
    assert len(list(await db_session.scalars(select(CredentialRequest)))) == 1


@pytest.mark.parametrize("reachable", ["by another", "", "network"])
async def test_the_token_form_that_never_arrived_is_sent_by_someone_else(
    db_session, monkeypatch: pytest.MonkeyPatch, reachable: str
):
    """发表单的员工对他不可见：换发得到他的再发一份，填了接着合并；谁都发不到就马上交回，写明让他
    自己去存，不写着「表单已私信」等上三天。"""
    case = await _case(db_session, monkeypatch, [SAND], token=None)
    other = await _dispatcher(db_session, "小通") if reachable else None
    await db_session.commit()
    question = await case.approve(MERGE_CARD, "ship_ok")
    await case.tick()
    first = await db_session.scalar(select(CredentialRequest))
    form = await db_session.get(OutboxItem, first.request_outbox_id)
    form.status, form.last_error = "failed", BLIND if reachable != "network" else "timeout"
    await db_session.commit()
    await case.tick(15)
    await db_session.refresh(first)
    assert first.status == "expired"
    if reachable != "by another":
        assert question.status == "done" and "没法私信他" in question.summary
        assert github_person.KEY in await case.note()
        return
    again = await db_session.scalar(
        select(CredentialRequest).where(CredentialRequest.status == "open")
    )
    assert again.bot_id == other.id and question.waiting_on["asked"] == 1
    await credentials.submit(
        db_session,
        CIPHER,
        again.id,
        actor_id=case.bob.id,
        values={github_person.KEY: "tok-bob"},
    )
    await db_session.commit()
    await case.tick(15)
    assert case.github.pr["merged"]


async def test_token_never_filled_is_handed_back(db_session, monkeypatch: pytest.MonkeyPatch):
    case = await _case(db_session, monkeypatch, [SAND], token=None)
    question = await case.approve(MERGE_CARD, "ship_ok")
    await case.tick()
    request = await db_session.scalar(select(CredentialRequest))
    request.status = "expired"
    await db_session.commit()
    await case.tick(15)
    assert question.status == "done" and "一直没填 GitHub 令牌，没有合并" in question.summary
    assert "重新问合并" in await case.note()


async def test_a_token_without_access_is_replaced(db_session, monkeypatch: pytest.MonkeyPatch):
    """存的令牌失效了：请他换一份；连着三份都不行才交回。"""
    case = await _case(db_session, monkeypatch, [SAND], token="tok-stale")
    question = await case.approve(MERGE_CARD, "ship_ok")
    for n in range(3):
        await case.tick(15)
        request = await db_session.scalar(
            select(CredentialRequest).where(CredentialRequest.status == "open")
        )
        assert "换一份" in request.purpose
        await credentials.submit(
            db_session,
            CIPHER,
            request.id,
            actor_id=case.bob.id,
            values={github_person.KEY: f"tok-bad-{n}"},
        )
        await db_session.commit()
    await case.tick(15)
    assert question.status == "done" and "令牌没有权限，没有合并" in question.summary


async def test_token_without_access_falls_back_to_the_gateway(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """他的令牌做不了、部署方配了 MCP 系统：照旧经它合并、发布，不用他补令牌。"""
    case = await _case(
        db_session,
        monkeypatch,
        [SAND],
        token="tok-stale",
        reply=mcp_client.ToolResult(True, "run 42 started", {"run": {"id": 42, "url": "u"}}),
    )
    question = await case.approve(MERGE_CARD, "ship_ok")
    await case.tick()
    assert [c["name"] for c in case.gateway.calls] == [CONFIG.merge_tool, CONFIG.release_tool]
    assert set(case.gateway.subjects) == {"bob"}
    await case.tick(20)
    # 看不到运行：照实说触发了，核对交给调度员。
    assert question.status == "done" and "触发发布（sand）：run 42 started" in question.summary
    assert "先不发布" not in await case.note()


async def test_gateway_that_refuses_him_asks_for_his_token(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    case = await _case(
        db_session,
        monkeypatch,
        [SAND],
        token=None,
        reply=mcp_client.ToolResult(False, "没有这个仓库的 merge 授权"),
    )
    question = await case.approve(MERGE_CARD, "ship_ok")
    await case.tick()
    assert question.waiting_on["state"] == "token"


NO_GRANT = mcp_client.ToolResult(False, "无权限：没有 o/r 的授权，照这个申请：access(o/r)")
RELEASE_SAND = {"release_repo": "https://github.com/o/r", "release_env": "sand"}


@pytest.mark.parametrize(
    ("card", "option", "word"),
    [(MERGE_CARD, "ship_ok", "合并"), (RELEASE_SAND, "release_ok", "发布")],
)
@pytest.mark.parametrize(
    ("why", "said", "fix"),
    [
        (NO_GRANT, NO_GRANT.text, "以bob的身份（on_behalf_of 填他）按上面的说明向发布服务申请权限"),
        (PERSONAL, "发布服务没接这个仓库，bob也没有 GitHub 令牌", "处理好上面的原因"),
        ("bob没有登记唯一的企业邮箱", "bob没有登记唯一的企业邮箱", "处理好上面的原因"),
    ],
)
async def test_internal_system_approver_is_never_asked_for_a_token(
    db_session,
    monkeypatch: pytest.MonkeyPatch,
    card: dict[str, Any],
    option: str,
    word: str,
    why: mcp_client.ToolResult | str,
    said: str,
    fix: str,
):
    """内部系统的放行人多半没有 GitHub 账号：发布服务没替他做时写明原因交回，不请他填令牌。"""
    reply = why if isinstance(why, mcp_client.ToolResult) else PERSONAL
    case = await _case(db_session, monkeypatch, [SAND], token=None, reply=reply, kind="internal")
    if isinstance(why, str):

        async def refuse(*args: Any, **kwargs: Any) -> str:
            return why

        monkeypatch.setattr(ship, "_token", refuse)
    question = await case.approve(card, option)
    await case.tick()
    assert question.status == "done" and f"没有{word}：" in question.summary
    assert said in question.summary
    note = await case.note()
    assert fix in note and "重新问" in note and "沿用这次的同意" in note
    assert ("不要请他填 GitHub 令牌" in note) is (why is NO_GRANT)
    assert list(await db_session.scalars(select(CredentialRequest))) == []


@pytest.mark.parametrize("why", [NO_GRANT, PERSONAL])
async def test_internal_release_without_registered_steps_never_needs_his_token(
    db_session, monkeypatch: pytest.MonkeyPatch, why: mcp_client.ToolResult
):
    """内部系统没登记发布步骤：也不派员工去用他并没有的 GitHub 令牌发布。"""
    case = await _case(db_session, monkeypatch, [], token=None, reply=why, kind="internal")
    question = await case.approve(RELEASE_CARD, "release_ok")
    await case.tick()
    assert question.status == "done" and "没有发布：" in question.summary
    assert "个人凭证里的" not in await case.note()


async def test_internal_system_without_a_release_service_is_done_by_an_employee(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """部署方没配发布服务、放行人也没有令牌：平台做不了，照旧交回派员工去做，不请他填。"""
    case = await _case(db_session, monkeypatch, [SAND], token=None, kind="internal")
    question = await case.approve(MERGE_CARD, "ship_ok")
    assert question.status == "done" and "平台没配合并" in await case.note()
    assert list(await db_session.scalars(select(CredentialRequest))) == []


async def test_internal_system_approver_with_a_dead_token_may_replace_it(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """他自己存过令牌、失效了，发布服务也不行：他有 GitHub 账号，请他换一份。"""
    case = await _case(
        db_session, monkeypatch, [SAND], token="tok-stale", reply=NO_GRANT, kind="internal"
    )
    question = await case.approve(MERGE_CARD, "ship_ok")
    await case.tick()
    assert question.waiting_on["state"] == "token"
    assert "换一份" in (await db_session.scalar(select(CredentialRequest))).purpose


def _reader(case: Case, monkeypatch: pytest.MonkeyPatch) -> None:
    """平台配了自己的只读令牌。"""
    case.github.tokens["tok-read"] = "platform"
    case.github.readonly.add("tok-read")
    monkeypatch.setattr(merge_review, "token", lambda: "tok-read")


async def test_gateway_merges_only_after_the_checks_finish(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """发布服务的合并工具不等检查：平台先等跑完再调；刚调就又有检查开始跑的，也等完再来。"""
    done = mcp_client.ToolResult(True, "merged")
    case = await _case(db_session, monkeypatch, [], token=None, reply=done, kind="internal")
    _reader(case, monkeypatch)
    # 只读令牌看到的「不让合并」不算数：发布服务合得了。
    case.github.pr["mergeable_state"] = "blocked"
    checks = case.github.checks[HEAD] = [{"name": "verify", "status": "in_progress"}]
    question = await case.approve(MERGE_CARD, "merge_ok")
    await case.tick()
    assert case.gateway.calls == [] and "等 PR 的检查跑完" in question.waiting_on["human_text"]

    checks[0].update(status="completed", conclusion="success")
    call = mcp_client.call_tool

    async def one_more(*args: Any, **kwargs: Any) -> mcp_client.ToolResult:
        checks.append({"name": "lint", "status": "queued"})
        await call(*args, **kwargs)
        return mcp_client.ToolResult(False, "检查还没跑完：lint")

    monkeypatch.setattr(mcp_client, "call_tool", one_more)
    case.gateway.result = mcp_client.ToolResult(False, "")
    await case.tick(20)
    assert len(case.gateway.calls) == 1 and question.status == "waiting"
    assert "等 PR 的检查跑完" in question.waiting_on["human_text"]

    checks[1].update(status="completed", conclusion="success")
    monkeypatch.setattr(mcp_client, "call_tool", call)
    case.gateway.result = done
    await case.tick(20)
    assert question.status == "done" and "平台已以bob的身份合并" in question.summary


async def test_gateway_is_not_asked_to_merge_a_conflict(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    reply = mcp_client.ToolResult(True, "merged")
    case = await _case(db_session, monkeypatch, [], token=None, reply=reply, kind="internal")
    _reader(case, monkeypatch)
    case.github.pr["mergeable"] = False
    question = await case.approve(MERGE_CARD, "merge_ok")
    await case.tick()
    assert case.gateway.calls == [] and "有冲突，没有合并" in question.summary
    assert "解决冲突" in await case.note()


UNCONFIRMED = mcp_client.ToolResult(True, "已发给本人确认", {"executed": False, "id": "c1"})


async def test_gateway_that_waits_for_his_own_confirmation(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """发布服务要他本人在那边再确认一次：没确认前不算合并、不算发布，写明在等他；确认了接着做。"""
    case = await _case(
        db_session, monkeypatch, [SAND], token=None, reply=UNCONFIRMED, kind="internal"
    )
    _reader(case, monkeypatch)
    case.github.pushes = [_push(status="in_progress", conclusion=None)]
    question = await case.approve(MERGE_CARD, "ship_ok")

    async def shown() -> str:
        return str((await progress.render(db_session, case.row, BASE)).card)

    await case.tick()
    assert question.status == "waiting" and _stages(case.row)[-1] == "merge_approved"
    card = await shown()
    assert "🟡 bob 同意了" in card and "等bob确认" in card and "等人处理" in card
    assert await case.tick(5) == 0  # 没到点不催

    # 确认了，合并好；发布又要确认一次。
    case.gateway.result = mcp_client.ToolResult(True, "merged", {"executed": True})
    await case.tick(30)
    assert _stages(case.row)[-2:] == ["merged", "release_approved"]
    assert "等主干构建" in question.waiting_on["human_text"] and "⏳ bob 同意了" in await shown()
    case.gateway.result = UNCONFIRMED
    case.github.pushes[0].update(status="completed", conclusion="success")
    await case.tick(20)
    assert "确认后平台接着发布" in question.waiting_on["human_text"]

    # 确认了，发布触发：跟到跑完，不当成断在半路，也不再写在等他。
    case.github.start("promote.yml")
    case.gateway.result = mcp_client.ToolResult(True, "run 42 started", {"run": {"id": 42}})
    await case.tick(30)
    assert question.status == "waiting" and "⏳ bob 同意了" in await shown()
    case.github.finish(42)
    await case.tick(20)
    assert question.status == "done" and case.row.delivery["stage"] == "released"
    names = [c["name"] for c in case.gateway.calls]
    assert names == [CONFIG.merge_tool] * 2 + [CONFIG.release_tool] * 2
    assert case.gateway.calls[0] == case.gateway.calls[1]


SHIP_KEY = "k" * 32


def _agreed(gateway: Gateway) -> list[dict[str, Any] | None]:
    """平台每次调用带去的「本人点过同意」：签名对不上这次的令牌就是错的；没带是 None。"""
    out: list[dict[str, Any] | None] = []
    for call, headers in zip(gateway.calls, gateway.headers, strict=True):
        if not headers:
            out.append(None)
            continue
        version, body, mac = headers["X-CoreMan-Approval"].split(".")
        signed = f"cm-approval-v1:{body}:{call['token']}".encode()
        assert version == "v1" and mac == hmac.digest(SHIP_KEY.encode(), signed, "sha256").hex()
        out.append(json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4))))
    return out


async def _gateway_case(db_session, monkeypatch: pytest.MonkeyPatch, key: str = SHIP_KEY) -> Case:
    """放行人没有 GitHub 令牌，平台经发布服务合并、发布。"""
    done = mcp_client.ToolResult(True, "done", {"executed": True})
    case = await _case(db_session, monkeypatch, [SAND], token=None, reply=done, kind="internal")
    _config(monkeypatch, replace(CONFIG, key=key))
    return case


async def test_one_click_is_all_the_gateway_needs(db_session, monkeypatch: pytest.MonkeyPatch):
    """他点一次「合并并上线」：合并、发布两次调用都带着他点过的同意，写明具体同意了什么。"""
    case = await _gateway_case(db_session, monkeypatch)
    question = await case.approve(MERGE_CARD, "ship_ok")
    at = int(datetime.fromisoformat(question.waiting_on["queued_at"]).timestamp())
    await case.tick()
    said = {"task": question.code, "at": at, "repo": "o/r"}
    assert _agreed(case.gateway) == [
        {**said, "action": "merge", "number": 7, "head": HEAD, "base": "main"},
        {**said, "action": "release", "env": "sand", "tag": "", "rollback": False},
    ]


PLAN_PR = {"number": 3, "title": "t", "url": "u"}


@pytest.mark.parametrize(
    ("found", "rollback"),
    [
        ({"prs": [PLAN_PR]}, False),
        ({"rolled_back_commits": 1, "rolled_back_prs": [PLAN_PR]}, True),
        ({"rolled_back_commits": 2}, True),  # 直接推到主干的，没有对应的 PR
    ],
)
async def test_release_agreed_to_as_a_rollback_says_so(
    db_session, monkeypatch: pytest.MonkeyPatch, found: dict[str, Any], rollback: bool
):
    """卡上写明了是回滚、他还是点了同意，才算同意回滚。"""
    case = await _gateway_case(db_session, monkeypatch)
    question = await case.ask({**RELEASE_SAND, "release_tag": TAG})
    release = {**question.ask["release"], "plan": ship.plan_of(found)}
    question.ask = {**question.ask, "release": release}
    assert ("会撤下" in str(cards.ask_elements(question, question.ask))) is rollback
    await _click(db_session, question, case.bob, "release_ok", "feishu")
    await case.tick()
    said = _agreed(case.gateway)[0]
    assert said is not None and (said["tag"], said["rollback"]) == (TAG, rollback)


@pytest.mark.parametrize("channel", ["api", "github"])
async def test_approval_not_given_on_the_card_is_confirmed_at_the_gateway(
    db_session, monkeypatch: pytest.MonkeyPatch, channel: str
):
    """令牌可能在 Agent 手里、GitHub 上批准的没看过卡片：不带同意，照旧由他到发布服务那边确认。"""

    async def none(*_: Any, **__: Any) -> list[str]:
        return []

    monkeypatch.setattr(merge_review, "migrations", none)  # 核对过没有表结构改动，不用非得点卡
    case = await _gateway_case(db_session, monkeypatch)
    question = await case.ask(MERGE_CARD)
    await _click(db_session, question, case.bob, "ship_ok", channel)
    await case.tick()
    assert _agreed(case.gateway) == [None, None]


async def test_without_a_shared_key_nothing_changes(db_session, monkeypatch: pytest.MonkeyPatch):
    case = await _gateway_case(db_session, monkeypatch, key="")
    await case.approve(MERGE_CARD, "ship_ok")
    await case.tick()
    assert _agreed(case.gateway) == [None, None]


async def test_agreed_commit_is_the_one_being_merged(db_session, monkeypatch: pytest.MonkeyPatch):
    """他点同意之后只同步了主干：还算他同意的，写明的是现在要合的那个提交。"""
    case = await _gateway_case(db_session, monkeypatch)
    await case.approve(MERGE_CARD, "merge_ok")
    later = merge_review.PullRequest("t", "c" * 40, "open", False, base="main", default="main")

    async def read(url: str, *, http: Any = None) -> merge_review.PullRequest:
        return later

    async def synced(*args: Any, **kwargs: Any) -> merge_review.Delta:
        return merge_review.Delta(True, "只同步了主干", "")

    monkeypatch.setattr(merge_review, "read", read)
    monkeypatch.setattr(merge_review, "delta", synced)
    await case.tick()
    said = _agreed(case.gateway)[0]
    assert said is not None and said["head"] == later.head


@pytest.mark.parametrize("unknown", ["pr", "card"])
async def test_unsure_which_commit_he_agreed_to(
    db_session, monkeypatch: pytest.MonkeyPatch, unknown: str
):
    """读不到 PR 现在是哪个提交，或者卡上没记是哪个提交：说不准他同意的是不是它，不带。"""
    case = await _gateway_case(db_session, monkeypatch)
    question = await case.ask(MERGE_CARD)
    if unknown == "card":
        known = ("head", "report_commit")
        merge = {k: v for k, v in question.ask["merge"].items() if k not in known}
        question.ask = {**question.ask, "merge": merge}
    await _click(db_session, question, case.bob, "merge_ok", "feishu")
    if unknown == "pr":

        async def unreadable(url: str, *, http: Any = None) -> None:
            return None

        monkeypatch.setattr(merge_review, "read", unreadable)
    await case.tick()
    assert _agreed(case.gateway) == [None]


async def test_confirmation_that_never_comes_is_handed_back(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """他一直没到发布服务那边确认：交回写明；任务暂停的时间不算。"""
    case = await _case(
        db_session, monkeypatch, [SAND], token=None, reply=UNCONFIRMED, kind="internal"
    )
    question = await case.approve(MERGE_CARD, "ship_ok")
    await case.tick()
    await _pause(case, True)
    await case.tick(3600)
    await _pause(case, False)
    await case.tick(15)
    await case.tick(ship.CONFIRM_WAIT.total_seconds() - 1)
    assert question.status == "waiting"
    await case.tick(30)
    assert question.status == "done"
    assert "bob一直没到发布服务那边确认，没有合并" in question.summary
    assert "不用改什么，重新问合并：这次要发卡请他重新点" in await case.note()
    assert await ship.cleared(db_session, case.row, case.bob) == []


DECLINED = mcp_client.ToolResult(
    False, "无权限：用户拒绝了这次操作（确认单 #7：先等测试（周五）），没有执行。不要重试"
)


@pytest.mark.parametrize("kind", ["internal", "external"])
@pytest.mark.parametrize(
    ("card", "option", "word"),
    [(MERGE_CARD, "ship_ok", "合并"), (RELEASE_SAND, "release_ok", "发布")],
)
async def test_declining_at_the_gateway_takes_the_approval_back(
    db_session,
    monkeypatch: pytest.MonkeyPatch,
    card: dict[str, Any],
    option: str,
    word: str,
    kind: str,
):
    """他在发布服务那边拒绝了：写明原因交回，不当成没有权限；也不再照这次的同意派人去做。"""
    case = await _case(db_session, monkeypatch, [SAND], token=None, reply=DECLINED, kind=kind)
    question = await case.approve(card, option)
    await case.tick()
    assert question.status == "done"
    said = f"bob在发布服务那边拒绝了，没有{word}：确认单 #7：先等测试（周五）"
    assert question.summary.endswith(f"{said}（平台不会自动重试）")
    note = await case.note()
    assert "处理好他拒绝的原因" in note and "申请权限" not in note
    assert await ship.cleared(db_session, case.row, case.bob) == []
    assert list(await db_session.scalars(select(CredentialRequest))) == []


@pytest.mark.parametrize(
    ("card", "option", "said"),
    [(MERGE_CARD, "ship_ok", "合并没成功"), (RELEASE_SAND, "release_ok", "发布没触发成功")],
)
@pytest.mark.parametrize(
    "why",
    [
        "无权限：确认之后情况变了，确认单 #7 作废，没有执行",
        "无权限：同样的操作刚执行过，结果未知。先查实际状态，不要重试",
        "无权限：一小时内已经发起了 20 次写操作，到上限了，没有执行",
        "无权限：管理员暂停了写操作，没有执行",
    ],
)
async def test_gateway_that_did_not_run_it_is_not_a_missing_grant(
    db_session,
    monkeypatch: pytest.MonkeyPatch,
    card: dict[str, Any],
    option: str,
    said: str,
    why: str,
):
    """发布服务有权限、只是这次没执行：照原因交回，不请他填令牌，也不叫员工去申请权限。"""
    reply = mcp_client.ToolResult(False, why)
    case = await _case(db_session, monkeypatch, [SAND], token=None, reply=reply)
    question = await case.approve(card, option)
    await case.tick()
    assert question.status == "done" and f"{said}：{why}" in question.summary
    assert "申请权限" not in await case.note()
    assert list(await db_session.scalars(select(CredentialRequest))) == []


async def test_two_rounds_at_once_never_take_the_same_work(
    db_session, db_engine, monkeypatch: pytest.MonkeyPatch
):
    """几路同时推进：一路在等他确认合并时，另一路照常做发布；一件只归一路。"""
    reply = mcp_client.ToolResult(True, "ok")
    case = await _case(db_session, monkeypatch, [], token=None, reply=reply)
    merge = await case.approve(MERGE_CARD, "merge_ok")
    release = await case.approve(RELEASE_CARD, "release_ok")
    call, asked, confirmed = mcp_client.call_tool, asyncio.Event(), asyncio.Event()

    async def slow(url: str, token: str, name: str, *args: Any, **kwargs: Any) -> Any:
        if name == CONFIG.merge_tool:
            asked.set()
            await confirmed.wait()
        return await call(url, token, name, *args, **kwargs)

    monkeypatch.setattr(mcp_client, "call_tool", slow)

    async def one_round() -> int:
        factory = make_session_factory(db_engine)
        async with case.github.client as http:
            return await ship.tick(factory, case.at, ISSUANCE, base_url=BASE, http=http)

    first = asyncio.create_task(one_round())
    await asyncio.wait_for(asked.wait(), 10)
    assert await one_round() == 1
    await db_session.refresh(release)
    await db_session.refresh(merge)
    assert (release.status, merge.status) == ("done", "waiting")
    confirmed.set()
    assert await first == 1
    await db_session.refresh(merge)
    assert merge.status == "done"
    assert sorted(c["name"] for c in case.gateway.calls) == [CONFIG.release_tool, CONFIG.merge_tool]


async def test_work_done_between_looking_and_claiming_is_left_alone(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """两路同时看到同一件：后认领的那一路再看一眼，已经做过这一步的不重复做。"""
    case = await _case(db_session, monkeypatch, [], token=None, reply=UNCONFIRMED)
    question = await case.approve(MERGE_CARD, "merge_ok")
    claim, others = ship._claim, [case.tick]

    async def late(*args: Any) -> bool:
        if others:
            assert await others.pop()() == 1
        return await claim(*args)

    monkeypatch.setattr(ship, "_claim", late)
    assert await case.tick() == 0
    assert len(case.gateway.calls) == 1 and question.status == "waiting"


@pytest.mark.usefixtures("runtime_settings", "db_engine")
async def test_waiting_for_one_person_does_not_hold_up_the_rest(monkeypatch: pytest.MonkeyPatch):
    """要本人再确认的，每次调用会等他几十秒：scheduler 同时推进几件，别人的不用排在后面。"""
    calls, confirmed = 0, asyncio.Event()

    async def tick(*args: Any, **kwargs: Any) -> int:
        nonlocal calls
        calls += 1
        if calls == 1:
            await confirmed.wait()
        return 0

    monkeypatch.setattr(ship, "tick", tick)
    monkeypatch.setattr(service, "WORK_TASK_SHIP_SECONDS", 0.05)
    svc = service.SchedulerService(port=0, tick_seconds=0.2, leader_retry_seconds=0.2)
    running = asyncio.create_task(svc.run())
    try:
        for _ in range(100):
            if calls >= 3:
                break
            await asyncio.sleep(0.05)
        assert calls >= 3
    finally:
        confirmed.set()
        svc.request_stop("test")
        await asyncio.wait_for(running, 10)


async def test_release_is_sent_once_when_the_reply_is_lost(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """触发发布时断了网：先找有没有新的运行，不重复发布。"""
    case = await _case(db_session, monkeypatch, [SAND])
    case.github.pushes = [_push()]
    case.github.lose_reply = True
    question = await case.approve(MERGE_CARD, "ship_ok")
    await case.tick()
    await case.tick(5)
    assert len(case.github.runs) == 1 and question.waiting_on["memo"]["run"] == 42
    case.github.finish(42)
    await case.tick(10)
    assert case.row.delivery["stage"] == "released"


class Killed(BaseException):
    """进程被杀：后面的代码都没机会跑。"""


async def test_release_is_sent_once_when_the_process_dies_after_triggering(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """两个环境共用一个发布流程，GitHub 收到了触发、平台还没存库就被杀：恢复后跟着那次，不再发。"""
    shared = {"workflow": "promote.yml", "inputs": {"env": "{env}"}}
    case = await _case(db_session, monkeypatch, [{**SAND, **shared}, {**PROD, **shared}])
    case.github.pushes = [_push()]
    question = await case.approve(MERGE_CARD, "ship_ok")
    started = case.github.start

    def dying(*args: Any, **kwargs: Any) -> dict[str, Any]:
        started(*args, **kwargs)
        raise Killed

    monkeypatch.setattr(case.github, "start", dying)
    with pytest.raises(Killed):
        await case.tick()
    monkeypatch.setattr(case.github, "start", started)
    await case.tick(301)
    await db_session.refresh(question)
    assert question.waiting_on["memo"]["run"] == 42
    case.github.finish(42)
    await case.tick(10)
    assert (
        len(case.github.sent("/dispatches")) == 1
        and "已以bob的身份发布到 sand" in await case.note()
    )


@pytest.mark.parametrize("service", [True, False], ids=["release service", "token form"])
async def test_token_removed_after_a_lost_reply_does_not_release_again(
    db_session, monkeypatch: pytest.MonkeyPatch, service: bool
):
    """触发后没收到答复，他又删了令牌：不经发布服务再发，也不请他重新填令牌再发，交给人确认。"""
    reply = mcp_client.ToolResult(True, "ok") if service else None
    case = await _case(db_session, monkeypatch, [SAND], reply=reply)
    case.github.lose_reply = True
    question = await case.approve(RELEASE_SAND, "release_ok")
    await case.tick()
    assert len(case.github.runs) == 1
    await db_session.execute(delete(PersonalCredential))
    await db_session.commit()
    for _ in range(3):
        await case.tick(200)
    assert case.gateway.calls == [] and len(case.github.sent("/dispatches")) == 1
    assert question.status == "done" and "结果不明" in await case.note()
    assert await db_session.scalar(select(CredentialRequest)) is None


async def test_pausing_just_before_triggering_does_not_lose_the_release(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """刚记下「要触发」、还没去触发时暂停了：没有触发过，继续后马上照常发一次。"""
    case = await _case(db_session, monkeypatch, [SAND])
    question = await case.approve(RELEASE_SAND, "release_ok")
    save = ship._save

    async def pausing(session: Any, row: WorkTask, job: Any, *args: Any, **kwargs: Any) -> bool:
        again = await save(session, row, job, *args, **kwargs)
        if job.memo.get("sending"):
            case.row.status = "waiting"
            case.row.waiting_on = {"kind": "paused", "human_text": "alice暂停了"}
        return again

    monkeypatch.setattr(ship, "_save", pausing)
    await case.tick()
    assert "任务暂停了" in question.waiting_on["human_text"]
    assert case.github.runs == {} and "已经触发" not in ship.dropped(question)

    monkeypatch.setattr(ship, "_save", save)
    await _pause(case, False)
    await case.tick(20)
    assert question.waiting_on["memo"]["run"] == 42 and len(case.github.runs) == 1


async def test_github_outage_only_delays_the_work(db_session, monkeypatch: pytest.MonkeyPatch):
    case = await _case(db_session, monkeypatch, [SAND])
    question = await case.approve(MERGE_CARD, "ship_ok")
    case.github.down = True
    await case.tick()
    assert question.status == "waiting" and question.waiting_on["errors"] == 1
    assert await case.tick(5) == 0
    case.github.down = False
    await case.tick(10)
    assert case.github.pr["merged"] and "errors" not in question.waiting_on


async def test_lost_machine_and_known_reasons_are_retried(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """构建机掉线、部署方登记的原因：隔一会儿自己再发，不交回、不找人。"""
    case = await _case(db_session, monkeypatch, [SAND])
    _config(monkeypatch, ship.Config(retry_on=("waiting for approval",)))
    github = case.github
    github.pushes = [_push()]
    question = await case.approve(MERGE_CARD, "ship_ok")
    await case.tick()
    github.fail(42, "Deploy", "The self-hosted runner lost communication with the server.")
    await case.tick(10)
    assert "构建机掉线，sand 的发布 1 分钟后重发" in question.waiting_on["human_text"]
    await case.tick(60)
    github.fail(43, "Verify", "waiting for approval by the owner")
    await case.tick(10)
    assert "平台 3 分钟后再发一次" in question.waiting_on["human_text"]
    await case.tick(180)
    github.finish(44)
    await case.tick(10)
    assert question.status == "done" and case.row.delivery["stage"] == "released"
    assert len(github.sent("/dispatches")) == 3


async def test_real_failure_is_handed_back_once(db_session, monkeypatch: pytest.MonkeyPatch):
    """真的没发成：写明没过的步骤和报错交回，记一条；之后 GitHub 的通知不再重复叫人。"""
    case = await _case(db_session, monkeypatch, [SAND])
    case.github.pushes = [_push()]
    question = await case.approve(MERGE_CARD, "ship_ok")
    await case.tick()
    case.github.fail(42, "Wait for rollout", "health check failed")
    await case.tick(10)
    assert question.status == "done"
    assert question.summary.count("已合并，sand 发布没成功") == 1
    note = await case.note()
    assert "deploy（Wait for rollout）：health check failed" in note
    assert "PR 已经合并，不用再问合并" in note and "release_env=sand" in note
    entry = case.row.delivery["deployments"][-1]
    assert entry["conclusion"] == "failure" and entry["run_id"] == 42
    before = len(case.row.delivery["deployments"])
    await _deliver(case, monkeypatch, 42, "failure")
    assert len(case.row.delivery["deployments"]) == before
    assert "github_wake" not in case.row.delivery


async def test_rerun_that_succeeds_later_is_still_reported(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """没成、交回之后有人在 GitHub 上重跑成功了：同一个编号也照常记、叫醒调度员。"""
    case = await _case(db_session, monkeypatch, [SAND])
    case.github.pushes = [_push()]
    await case.approve(MERGE_CARD, "ship_ok")
    await case.tick()
    case.github.fail(42, "Wait for rollout", "health check failed")
    await case.tick(10)
    case.github.rerun(42)
    case.github.finish(42)
    await _deliver(case, monkeypatch, 42, "success")
    entry = case.row.delivery["deployments"][-1]
    assert (entry["env"], entry["conclusion"], entry["merge_sha"]) == ("sand", "success", MERGED)
    assert "sand 环境发布成功" in str(case.row.delivery["github_wake"])


async def test_rerun_while_waiting_to_resend_is_followed(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """等着重发时有人在 GitHub 上重跑了没成的那次：跟着它，不另发一次。"""
    case = await _case(db_session, monkeypatch, [SAND])
    _config(monkeypatch, ship.Config(retry_on=("waiting for approval",)))
    case.github.pushes = [_push()]
    question = await case.approve(MERGE_CARD, "ship_ok")
    await case.tick()
    case.github.fail(42, "Gate", "waiting for approval by the owner")
    await case.tick(10)
    case.github.rerun(42)
    await case.tick(180)
    assert question.waiting_on["memo"]["run"] == 42
    case.github.finish(42)
    await case.tick(10)
    assert question.status == "done" and case.row.delivery["stage"] == "released"
    assert len(case.github.sent("/dispatches")) == 1


async def _pause(case: Case, paused: bool) -> None:
    """和进展卡上点「暂停」「继续推进」一样：整件事停在 paused，或接着做。"""
    case.row.status = "waiting" if paused else "in_progress"
    case.row.waiting_on = {"kind": "paused", "human_text": "alice暂停了"} if paused else None
    await case.db.commit()


async def test_pausing_the_goal_stops_the_platform_too(db_session, monkeypatch: pytest.MonkeyPatch):
    """整件事暂停：不合并、不触发发布，卡上写明停着；继续推进后从原来的地方接着做。"""
    case = await _case(db_session, monkeypatch, [SAND])
    github = case.github
    question = await case.approve(MERGE_CARD, "ship_ok")
    await _pause(case, True)
    await case.tick()
    assert github.writes == [] and "任务暂停了" in question.waiting_on["human_text"]

    await _pause(case, False)
    github.pushes = [_push(status="in_progress", conclusion=None)]
    await case.tick(15)
    assert github.pr["merged"] and question.waiting_on["human_text"].startswith("已合并，等主干")

    # 停了两个小时才继续：停着的时间不算进等构建的时间。
    await _pause(case, True)
    await case.tick(20)
    github.pushes[0].update(status="completed", conclusion="cancelled")
    github.pushes.insert(0, _push(id=2, head_sha="d" * 40, status="in_progress", conclusion=None))
    await case.tick(7200)
    assert github.sent("/dispatches") == [] and question.status == "waiting"
    await _pause(case, False)
    await case.tick(15)
    assert question.status == "waiting" and github.sent("/dispatches") == []
    github.pushes[0].update(status="completed", conclusion="success")
    await case.tick(20)
    assert len(github.sent("/dispatches")) == 1

    # 已经触发的停不了：写明它会自己跑完，结果等继续后再交回。
    await _pause(case, True)
    github.finish(42)
    await case.tick(20)
    assert f"会自己跑完：{RUN_URL}/42" in question.waiting_on["human_text"]
    assert question.status == "waiting"
    await _pause(case, False)
    await case.tick(15)
    assert question.status == "done" and case.row.delivery["stage"] == "released"


async def test_github_news_does_not_let_a_paused_merge_through(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """点了同意、接着暂停：来了 GitHub 动静也还是暂停，平台不合并、不触发发布。"""
    case = await _case(db_session, monkeypatch, [SAND])
    question = await case.approve(MERGE_CARD, "ship_ok")
    await _pause(case, True)
    news = {"at": case.at.isoformat(), "note": f"PR {PR} 现在和默认分支冲突了"}
    case.row.delivery = {**(case.row.delivery or {}), "github_wake": [news]}
    await case.db.commit()

    await github_hooks.tick(case.db, case.at, github_hooks.Config())
    await case.db.commit()
    await case.tick()
    assert case.github.writes == [] and "任务暂停了" in question.waiting_on["human_text"]


@pytest.mark.parametrize("bump", ["overdue", "mention"])
async def test_overdue_or_a_mention_does_not_let_a_paused_merge_through(
    db_session, monkeypatch: pytest.MonkeyPatch, bump: str
):
    """点了同意、接着暂停：过了截止、有人 @ 牵头的员工，也还是暂停，平台不合并、不触发发布。"""
    case = await _case(db_session, monkeypatch, [SAND])
    question = await case.approve(MERGE_CARD, "ship_ok")
    await _pause(case, True)
    if bump == "overdue":
        case.row.due_at = case.at - timedelta(minutes=1)
        await case.db.commit()
        await patrol.tick(case.db, case.at)
        await case.db.commit()
    else:
        turn = Task(
            bot_id=case.lead.id,
            kind="chat",
            session_key=f"work:{case.row.code}",
            status="running",
            payload={},
        )
        case.db.add(turn)
        await case.db.flush()
        intake = SimpleNamespace(
            model=None,
            session_key=turn.session_key,
            bot=case.lead,
            inbound=SimpleNamespace(id=0),
            text="进展如何",
            speaker=SimpleNamespace(user_id=case.alice.id, display_name="alice"),
        )
        ctx = SimpleNamespace(work_choice=None, task=turn, public_base_url=BASE)
        await work.mark_started(case.db, ctx, intake)
        await case.db.commit()
    await case.tick()
    assert case.github.writes == [] and "任务暂停了" in question.waiting_on["human_text"]


async def test_pausing_just_before_the_gateway_releases_does_not_lose_the_release(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """经发布服务发布，刚记下「要触发」、还没真的去调时暂停了：没有触发过，继续后照常发一次。"""
    case = await _gateway_case(db_session, monkeypatch)
    question = await case.approve(RELEASE_SAND, "release_ok")
    save = ship._save

    async def pausing(session: Any, row: WorkTask, job: Any, *args: Any, **kwargs: Any) -> bool:
        again = await save(session, row, job, *args, **kwargs)
        if job.memo.get("mcp") and not case.gateway.calls:
            case.row.status = "waiting"
            case.row.waiting_on = {"kind": "paused", "human_text": "alice暂停了"}
        return again

    monkeypatch.setattr(ship, "_save", pausing)
    await case.tick()
    assert progress.is_paused(case.row) and case.gateway.calls == []
    assert "任务暂停了" in question.waiting_on["human_text"]
    assert "已经触发" not in ship.dropped(question)

    monkeypatch.setattr(ship, "_save", save)
    await _pause(case, False)
    await case.tick(20)
    assert [c["name"] for c in case.gateway.calls] == [CONFIG.release_tool]
    assert "结果不明" not in question.summary


async def test_second_card_for_the_same_release_is_not_done_twice(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """同一个环境问了两张卡：点了一张，另一张再点时说明平台已经在做，不发两次。"""
    case = await _case(db_session, monkeypatch, [SAND, PROD])
    await case.approve(MERGE_CARD, "merge_ok")
    await case.tick()
    case.github.pushes = [_push()]
    release = {"release_repo": "https://github.com/o/r", "release_env": "sand"}
    first = await case.ask(release)
    # 一模一样的不再发一张：给出还没答的那张的链接。卡上内容不一样的才是另一张。
    ask = {"question": "发布吗？", "context": "背景", "to_user_id": str(case.bob.id), **release}
    again = await _use(db_session, case.row, case.lead, case.turn, "ask_human", ask)
    assert again["skipped"] == "already_asked" and again["code"] == first.code
    second = await case.ask({**release, "report_url": "https://files.example.com/other.html"})
    await _click(db_session, first, case.bob, "release_ok")
    with pytest.raises(WorkTaskError) as refused:
        await _click(db_session, second, case.bob, "release_ok")
    assert refused.value.status == 409 and first.code in refused.value.message
    await db_session.rollback()
    await case.tick(5)
    assert len(case.github.sent("/dispatches")) == 1


async def test_unregistered_repo_does_not_ask_for_a_token_it_cannot_use(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """仓库没登记发布步骤、MCP 系统又签不出他的身份：直接写明原因，不请他填用不上的令牌。"""
    case = await _case(
        db_session, monkeypatch, [], token=None, reply=mcp_client.ToolResult(True, "ok")
    )
    question = await case.approve(RELEASE_CARD, "release_ok")

    async def refuse(*args: Any, **kwargs: Any) -> str:
        return "bob没有登记唯一的企业邮箱"

    monkeypatch.setattr(ship, "_token", refuse)
    await case.tick()
    assert question.status == "done" and "没有登记唯一的企业邮箱" in question.summary
    assert list(await db_session.scalars(select(CredentialRequest))) == []


async def test_permission_added_to_the_old_token_is_noticed(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """他没填表单，只在 GitHub 上给原来的令牌补了权限：平台自己再试，不再发一张表单。"""
    case = await _case(db_session, monkeypatch, [SAND])
    case.github.readonly = {"tok-bob"}
    question = await case.approve(MERGE_CARD, "ship_ok")
    await case.tick()
    assert (
        "补好权限，平台会自动再试" in (await db_session.scalar(select(CredentialRequest))).purpose
    )
    for _ in range(ship.TOKEN_ASKS_MAX + 1):  # 试多少次都不算他没填
        await case.tick(120)
    said = question.waiting_on["human_text"]
    assert question.waiting_on["state"] == "token" and "等bob填 GitHub 令牌" in said
    case.github.readonly.clear()
    case.github.pushes = [_push()]
    await case.tick(120)
    assert case.github.pr["merged"] and question.waiting_on["memo"]["run"] == 42
    assert "正在把 r 发布到 sand" in question.waiting_on["human_text"]
    assert len(list(await db_session.scalars(select(CredentialRequest)))) == 1


async def test_other_open_pr_in_the_same_repo_keeps_the_goal_open(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """同一个仓库还有一个没合并的 PR：发完这个不算整件事已上线。"""
    case = await _case(db_session, monkeypatch, [SAND])
    second = "https://github.com/o/r/pull/8"
    history = [{"stage": "pr_open", "url": second}, *case.row.delivery["history"]]
    case.row.delivery = {**case.row.delivery, "history": history}
    await db_session.commit()
    case.github.open_prs, case.github.pushes = {8}, [_push()]
    await case.approve(MERGE_CARD, "ship_ok")
    await case.tick()
    case.github.finish(42)
    await case.tick(10)
    assert f"还有 {second} 没有" in await case.note()
    assert _stages(case.row)[-1] == "release_approved"


async def test_pr_into_another_branch_is_only_merged(db_session, monkeypatch: pytest.MonkeyPatch):
    """不是合进默认分支的 PR：发布流程发不到它，卡上写明、只能选合并。"""
    case = await _case(db_session, monkeypatch, [SAND])

    async def read(url: str, **_: Any) -> merge_review.PullRequest:
        return merge_review.PullRequest("t", HEAD, "open", False, base="feature-x", default="main")

    monkeypatch.setattr(merge_review, "read", read)
    question = await case.ask(MERGE_CARD)
    assert "ship_ok" not in [o["key"] for o in question.ask["options"]]
    assert "合进 feature-x，不是主干" in str(cards.ask_elements(question, question.ask))


async def test_dispatcher_closing_what_the_platform_is_doing(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """平台正在做的不能替它记完成；取消可以，写明做到哪、什么停不下来。"""
    case = await _case(db_session, monkeypatch, [SAND])
    case.github.pushes = [_push(status="in_progress", conclusion=None)]
    question = await case.approve(MERGE_CARD, "ship_ok")
    await case.tick()
    args = {"code": question.code, "result": "好了", "reason": "不发了"}
    refused = await _use(db_session, case.row, case.lead, case.turn, "resolve_task", args)
    assert (
        refused["error"] == "invalid_arguments" and "平台做完会把结果交回你" in refused["message"]
    )
    done = await _use(db_session, case.row, case.lead, case.turn, "cancel_task", args)
    assert "平台已以bob的身份合并" in done["platform"]
    assert "没做的不做了：发布到 sand" in done["platform"]
    await db_session.commit()
    await case.tick(20)
    assert question.status == "cancelled" and case.github.sent("/dispatches") == []


async def test_cancelling_after_the_release_started_says_it_keeps_running(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    case = await _case(db_session, monkeypatch, [SAND])
    case.github.pushes = [_push()]
    question = await case.approve(MERGE_CARD, "ship_ok")
    await case.tick()
    args = {"code": question.code, "reason": "不发了"}
    done = await _use(db_session, case.row, case.lead, case.turn, "cancel_task", args)
    assert "已经触发，取消不了" in done["platform"] and f"{RUN_URL}/42" in done["platform"]


async def test_a_slow_round_does_not_make_the_next_claim_look_old(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """前面几件花了好几分钟：认领时间按认领那一刻记，别的进程不会当成过期的接走。"""
    case = await _case(db_session, monkeypatch, [SAND])
    question = await case.approve(MERGE_CARD, "ship_ok")
    clock = iter([0.0, 400.0])
    monkeypatch.setattr(ship, "time", SimpleNamespace(monotonic=lambda: next(clock)))
    seen: list[str] = []

    async def look(job: Any) -> Any:
        seen.append(question.waiting_on["claimed_at"])
        return ship.Later(20)

    monkeypatch.setattr(ship, "_step", look)
    await case.tick()
    assert seen == [(case.at + timedelta(seconds=400)).isoformat()]


async def _while_reading(db_engine: Any, case: Case, run: Any) -> None:
    """`run` 向 GitHub 读 PR 的那一刻，平台刚好合并完、写了库：读到的还是合并之前的样子。"""

    async def answer(request: httpx.Request) -> httpx.Response:
        before = {**case.github.pr, "mergeable": False, "mergeable_state": "dirty"}
        async with case.github.client as http:
            await ship.tick(
                make_session_factory(db_engine), case.at, ISSUANCE, base_url=BASE, http=http
            )
        return httpx.Response(200, json=before)

    async with make_session_factory(db_engine)() as session:
        async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as http:
            await run(session, http)
        await session.commit()
    await case.db.refresh(case.row)


@pytest.mark.parametrize("loop", ["pr_watch", "mergeable"])
async def test_background_checks_do_not_undo_the_merge(
    db_engine, db_session, monkeypatch: pytest.MonkeyPatch, loop: str
):
    """轮询 PR、查冲突时等 GitHub 答复，平台这期间合并完了：不拿旧的盖掉刚记的合并。"""
    case = await _case(db_session, monkeypatch, [SAND])
    case.github.pushes = [_push(status="in_progress", conclusion=None)]
    await case.approve(MERGE_CARD, "ship_ok")
    case.row.delivery = {
        **case.row.delivery,
        "mergeable_check": {"since": case.at.isoformat(), "base": "f" * 40},
    }
    await db_session.commit()

    async def run(session: Any, http: httpx.AsyncClient) -> None:
        if loop == "pr_watch":
            await pr_watch.tick(session, case.at, "t", http)
        else:
            config = github_hooks.Config(token="t", deploy={}, base_url=BASE)
            await github_hooks.tick(session, case.at, config, http)

    await _while_reading(db_engine, case, run)
    assert _stages(case.row)[-2:] == ["merged", "release_approved"]
    assert case.row.delivery["merges"]["o/r"]["sha"] == MERGED
    # 读到的「有冲突」是合并之前的：不照它叫人去解决。
    assert "conflict_heads" not in case.row.delivery


async def _deliver(
    case: Case, monkeypatch: pytest.MonkeyPatch, run_id: int, conclusion: str
) -> None:
    """GitHub 通知：一次发布 workflow 跑完了。"""
    monkeypatch.setattr(github_hooks, "enabled", lambda: True)
    payload = {
        "action": "completed",
        "repository": {"full_name": "O/R"},
        "workflow_run": {
            "id": run_id,
            "name": "sand-deploy",
            "status": "completed",
            "conclusion": conclusion,
            "event": "workflow_dispatch",
            "head_sha": MERGED,
            "html_url": f"{RUN_URL}/{run_id}",
            "run_attempt": case.github.runs[run_id]["run_attempt"],
        },
    }
    await _hook(case, "workflow_run", payload)


async def _hook(case: Case, event: str, payload: dict[str, Any]) -> None:
    trimmed = github_hooks.trim(event, payload)
    assert trimmed is not None
    case.db.add(GithubWebhookEvent(delivery_id=f"d-{event}-{utcnow().timestamp()}", **trimmed))
    await case.db.flush()
    config = github_hooks.Config(token="tok-bob", deploy={"*": {"sand": "sand-*"}}, base_url=BASE)
    async with case.github.client as http:
        await github_hooks.tick(case.db, case.at, config, http)
    await case.db.commit()
    await case.db.refresh(case.row)


async def test_github_events_do_not_repeat_what_the_platform_is_doing(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """平台正在合并、发布：GitHub 的通知只记阶段，不另外叫调度员、不记两遍。"""
    case = await _case(db_session, monkeypatch, [SAND])
    question = await case.approve(MERGE_CARD, "ship_ok")
    merged = {
        "action": "closed",
        "repository": {"full_name": "O/R"},
        "pull_request": {
            "number": 7,
            "html_url": PR,
            "state": "closed",
            "merged": True,
            "merge_commit_sha": MERGED,
            "head": {"sha": HEAD},
        },
    }
    await _hook(case, "pull_request", merged)
    assert _stages(case.row)[-1] == "merged" and case.row.delivery["merge_sha"] == MERGED
    assert "github_wake" not in case.row.delivery and await case.note() == ""

    case.github.pr.update(state="closed", merged=True, merge_commit_sha=MERGED)
    case.github.pushes = [_push()]
    await case.tick()
    assert _stages(case.row).count("merged") == 1
    case.github.finish(42)
    await _deliver(case, monkeypatch, 42, "success")
    assert "deployments" not in case.row.delivery
    await case.tick(10)
    assert question.status == "done" and len(case.row.delivery["deployments"]) == 1


async def test_asking_again_while_the_platform_is_working_is_refused(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    case = await _case(db_session, monkeypatch, [SAND])
    question = await case.approve(MERGE_CARD, "ship_ok")
    release = {"release_repo": "https://github.com/o/r", "release_env": "sand"}
    for args in (MERGE_CARD, release):
        refused = await _use(
            db_session,
            case.row,
            case.lead,
            case.turn,
            "ask_human",
            {"question": "同意吗？", "context": "c", **args},
        )
        assert refused["error"] == "invalid_arguments"
        assert question.code in refused["message"] and "不用再问" in refused["message"]


async def test_environment_already_on_the_merge_is_not_released_again(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """别人已经发过包含这次合并的版本：不重复发布，直接记已上线。"""
    case = await _case(db_session, monkeypatch, [SAND])
    case.github.pushes = [_push()]
    case.github.start("promote.yml")
    case.github.finish(42)
    question = await case.approve(MERGE_CARD, "ship_ok")
    await case.tick()
    assert case.github.sent("/dispatches") == []
    assert question.status == "done" and "线上已经包含这次合并" in question.summary
    assert case.row.delivery["stage"] == "released"


async def test_release_he_agreed_to_despite_the_record_is_really_sent(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """发布记录说已经包含、卡上写明查到其实没有，他点了同意：不能又因为那条记录不发。"""
    case = await _case(db_session, monkeypatch, [PROD])
    await case.approve(MERGE_CARD, "merge_ok")
    await case.tick()
    case.github.start("prod.yml")
    case.github.finish(42)
    case.github.pushes = [_push()]
    release = {"release_repo": "https://github.com/o/r", "release_env": "prod"}
    await case.approve(release | {"release_evidence": "页面上还没有新按钮"}, "release_ok")
    await case.tick(5)
    assert len(case.github.sent("/dispatches")) == 1


async def test_unverified_release_is_not_called_live(db_session, monkeypatch: pytest.MonkeyPatch):
    """流程跑完了、但没有对得上的发布记录：不记已上线，交回写明派人核对。"""
    case = await _case(db_session, monkeypatch, [SAND])
    case.github.pushes = [_push()]
    question = await case.approve(MERGE_CARD, "ship_ok")
    await case.tick()
    case.github.finish(42)
    case.github.deployments.clear()
    await case.tick(10)
    assert question.status == "done" and "没找到对应的发布记录" in question.summary
    assert _stages(case.row)[-1] == "release_approved" and "派人核对" in await case.note()


async def test_task_page_shows_what_the_platform_is_doing(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    case = await _case(db_session, monkeypatch, [SAND])
    case.github.pushes = [_push(status="in_progress", conclusion=None)]
    question = await case.approve(MERGE_CARD, "ship_ok")
    await case.tick()
    tree = await view.subtree(db_session, case.row)
    names = {str(case.bob.id): "bob"}
    page = await view.overview(db_session, case.row, tree[1:], tree, [], names, case.bob)
    assert page["state"] == "running" and page["asks"] == []
    step = next(s for s in page["doing"] if s["code"] == question.code)
    assert step["note"] == "已合并，等主干构建跑完就发布"


# ---- 不知道发没发出去 ----

# `_setup` 会换掉它。
REAL_CALL = mcp_client.call_tool


async def _not_resent(case: Case, question: WorkTask) -> None:
    """卡片结果写结果不明；重新问同一个发布，不沿用上次的同意，要他重新点。"""
    note = await case.note()
    assert question.status == "done" and "结果不明" in question.summary
    assert "没有发布" not in note and "没触发成功" not in note
    assert await ship.cleared(case.db, case.row, case.bob) == []
    assert not (case.row.delivery or {}).get("deployments")
    again = await _use(
        case.db,
        case.row,
        case.lead,
        case.turn,
        "ask_human",
        {"question": "发吗？", "context": "c", "to_user_id": str(case.bob.id), **RELEASE_SAND},
    )
    assert again.get("code") and "skipped" not in again, again
    assert "先到 GitHub 的 Actions 页面核对" in note and "这次要发卡请他重新点" in note


async def test_unknown_release_is_never_sent_again_without_a_new_click(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """分不清平台发的是哪一次、结果不明：调度员重新问，不能沿用上次的同意直接再发一次。"""
    shared = {"workflow": "promote.yml", "inputs": {"env": "{env}"}}
    case = await _case(db_session, monkeypatch, [{**SAND, **shared}, {**PROD, **shared}])
    case.github.lose_reply = True
    question = await case.approve(RELEASE_SAND, "release_ok")
    await case.tick()
    case.github.start("promote.yml")
    await case.tick(10)
    assert "结果不明" in question.summary
    await _not_resent(case, question)
    await case.tick(10)
    assert len(case.github.sent("/dispatches")) == 1


async def _outage(case: Case) -> None:
    case.github.down = True
    for _ in range(ship.ERRORS_MAX):
        await case.tick(300)


async def test_long_outage_after_triggering_is_not_called_unreleased(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """触发后没收到答复，GitHub 接着两小时连不上：可能已经发了，不写没有发布，也不自动再发。"""
    case = await _case(db_session, monkeypatch, [SAND])
    case.github.lose_reply = True
    question = await case.approve(RELEASE_SAND, "release_ok")
    await case.tick()
    assert len(case.github.runs) == 1
    await _outage(case)
    await _not_resent(case, question)
    case.github.down = False
    await case.tick(600)
    assert len(case.github.sent("/dispatches")) == 1


async def test_long_outage_before_triggering_is_told_as_it_is(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """还没触发 GitHub 就连不上了：确实没有发布，照实说。"""
    case = await _case(db_session, monkeypatch, [SAND])
    question = await case.approve(RELEASE_SAND, "release_ok")
    await _outage(case)
    assert question.status == "done" and "GitHub 一直用不了，没有发布" in question.summary
    assert "结果不明" not in await case.note()


async def test_long_outage_while_following_a_run_says_it_was_triggered(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """已经在跟的那次看不到了：写看不到结果，不记成发布失败，重新问要他重新点。"""
    case = await _case(db_session, monkeypatch, [SAND])
    question = await case.approve(RELEASE_SAND, "release_ok")
    await case.tick()
    assert question.waiting_on["memo"]["run"] == 42
    await _outage(case)
    assert "看不到发布结果" in question.summary and "没有发布" not in question.summary
    assert "这次要发卡请他重新点" in await case.note()
    assert (case.row.delivery or {}).get("deployments") in (None, [])


async def test_connection_that_never_opened_is_triggered_later(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """触发时连接都没建起来：肯定没发，隔一会儿再触发，不当成结果不明。"""
    case = await _case(db_session, monkeypatch, [SAND])
    start = case.github.start

    def refused(*args: Any, **kwargs: Any) -> dict[str, Any]:
        raise httpx.ConnectError("down")

    monkeypatch.setattr(case.github, "start", refused)
    question = await case.approve(RELEASE_SAND, "release_ok")
    await case.tick()
    assert not {"tried", "sending"} & set(question.waiting_on["memo"])
    monkeypatch.setattr(case.github, "start", start)
    await case.tick(180)
    assert question.waiting_on["memo"]["run"] == 42 and len(case.github.runs) == 1


async def test_person_removed_after_a_lost_reply_is_not_called_unreleased(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    case = await _case(db_session, monkeypatch, [SAND])
    case.github.lose_reply = True
    question = await case.approve(RELEASE_SAND, "release_ok")
    await case.tick()
    case.bob.status = "disabled"
    await db_session.commit()
    await case.tick(10)
    assert "结果不明" in question.summary and len(case.github.sent("/dispatches")) == 1


def _gateway_breaks(monkeypatch: pytest.MonkeyPatch, error: httpx.HTTPError) -> list[str]:
    """发布服务握手正常，到真正调工具那一步断了；返回调过哪几次工具。"""
    calls: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if body["method"] == "tools/call":
            calls.append(body["params"]["name"])
            raise error
        return httpx.Response(200, json={"id": body.get("id"), "result": {}})

    monkeypatch.setattr(mcp_client, "call_tool", REAL_CALL)
    monkeypatch.setattr(
        mcp_client,
        "make_http",
        lambda *_, **__: httpx.AsyncClient(transport=httpx.MockTransport(handle)),
    )
    return calls


async def test_release_service_that_timed_out_is_not_called_untriggered(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """经发布服务触发时请求超时：可能已经发了，写结果不明，不自动再发，也不请他填令牌。"""
    case = await _gateway_case(db_session, monkeypatch)
    calls = _gateway_breaks(monkeypatch, httpx.ReadTimeout("slow"))
    question = await case.approve(RELEASE_SAND, "release_ok")
    await case.tick()
    await _not_resent(case, question)
    await case.tick(600)
    assert len(calls) == 1
    assert await db_session.scalar(select(CredentialRequest)) is None


async def test_release_service_that_was_never_reached_is_told_as_it_is(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    case = await _gateway_case(db_session, monkeypatch)
    _gateway_breaks(monkeypatch, httpx.ConnectError("down"))
    question = await case.approve(RELEASE_SAND, "release_ok")
    await case.tick()
    assert (
        "没触发成功：连不上 MCP 服务（ConnectError）" in question.summary
        and "结果不明" not in question.summary
    )


async def test_merge_service_that_timed_out_is_checked_on_the_pr(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """经服务合并时请求超时、其实合上了：看过 PR 再说，不说合并没成功，也不再合一次。"""
    case = await _gateway_case(db_session, monkeypatch)
    calls = _gateway_breaks(monkeypatch, httpx.ReadTimeout("slow"))
    question = await case.approve(MERGE_CARD, "merge_ok")
    await case.tick()
    assert question.status == "waiting"

    async def merged(url: str, **_: Any) -> merge_review.PullRequest:
        return merge_review.PullRequest("t", HEAD, "closed", True, base="main", merge_commit=MERGED)

    monkeypatch.setattr(merge_review, "read", merged)
    await case.tick(10)
    assert question.status == "done" and "PR 已经合并了" in question.summary
    assert len(calls) == 1


async def test_long_outage_during_the_merge_is_not_called_unmerged(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """合并请求发出去没收到答复，GitHub 接着一直连不上：不写没有合并。"""
    case = await _case(db_session, monkeypatch, [SAND])

    def lost(*args: Any) -> Any:
        raise httpx.ReadTimeout("lost")

    monkeypatch.setattr(case.github, "_merge", lost)
    question = await case.approve(MERGE_CARD, "merge_ok")
    await case.tick()
    await _outage(case)
    assert question.status == "done"
    assert "不知道合上没有" in question.summary and "没有合并" not in question.summary
