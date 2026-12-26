"""平台自己合并、发布的前后：正在合并时 PR 上的动静先留着，合完再说；别人发布没成的写明没过的
步骤；存坏了的令牌跳过，用他别的那条。"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import select

from coreman.core.crypto import Cipher
from coreman.core.db.models import Bot, CredentialRequest, WorkTask
from coreman.core.personal_credentials import service as credentials
from coreman.core.personal_credentials import store
from coreman.core.timeutils import utcnow
from coreman.core.work_tasks import execute, github_hooks, github_person
from tests.integration.test_work_task_delivery import PR
from tests.integration.test_work_task_github_hooks import MERGE_SHA, _event, _run, _turns
from tests.integration.test_work_task_group_create import BASE
from tests.integration.test_work_task_patrol import _finish_runs
from tests.integration.test_work_task_pr_news import maker, rests
from tests.integration.test_work_task_pr_talk import _quiet_down
from tests.integration.test_work_task_ship import MERGE_CARD, _click
from tests.integration.test_work_task_ship_github import CIPHER, FIELD, SAND, Case, _case
from tests.integration.test_work_task_waits import (
    _lead,
    _webhook_on,  # noqa: F401 整个文件都当作开了 webhook
)

MINUTE = timedelta(minutes=1)
# 换过的旧密钥：用它加密的现在解不开。
OLD_CIPHER = Cipher(b"\x01" * 32)
REPOSITORY = {"full_name": "O/R", "default_branch": "main"}


async def _tick(case: Case, after: timedelta) -> int:
    """GitHub 的通知处理一轮；平台自己手上的合并不动。"""
    cfg = github_hooks.Config(token="tok-bob", base_url=BASE)
    async with case.github.client as http:
        count = await github_hooks.tick(case.db, utcnow() + after, cfg, http)
    await case.db.commit()
    await case.db.refresh(case.row)
    return count


async def _comes(case: Case, news: str) -> None:
    """PR 上来了新动静：有人评论，或默认分支动了、和它冲突了。"""
    if news == "comment":
        comment = {
            "id": 11,
            "body": "这里少了判空",
            "user": {"login": "alice-gh", "type": "User"},
            "created_at": utcnow().isoformat(),
        }
        issue = {"number": 7, "pull_request": {"html_url": PR}}
        payload: dict[str, Any] = {"action": "created", "issue": issue, "comment": comment}
        await _event(case.db, "issue_comment", {**payload, "repository": REPOSITORY})
    else:
        case.github.pr.update(mergeable=False, mergeable_state="dirty")
        push = {"ref": "refs/heads/main", "after": "e" * 40, "repository": REPOSITORY}
        await _event(case.db, "push", push)
    await case.db.commit()


async def _notes(case: Case, row: WorkTask) -> list[str]:
    return [turn.payload["work_note"] for turn in await _turns(case.db, row)]


async def _staff(case: Case) -> Bot:
    """调度员之外的一位员工。"""
    others = select(Bot).where(Bot.id != case.lead.id).order_by(Bot.bot_key)
    return (await case.db.scalars(others)).first()


@pytest.mark.parametrize("news", ["comment", "conflict"])
async def test_news_on_the_pr_waits_until_the_platform_has_merged_it(
    db_session, monkeypatch: pytest.MonkeyPatch, news: str
):
    """放行人刚点完同意：这时叫员工起来改这个 PR、推新提交，正在做的合并就作废了，要重新点。"""
    case = await _case(db_session, monkeypatch, [SAND])
    case.alice.github_login = "alice-gh"
    await _quiet_down(case)
    question = await case.approve(MERGE_CARD, "merge_ok")
    assert question.waiting_on["kind"] == "ship"
    await _comes(case, news)
    for minutes in (2, 4):
        assert await _tick(case, minutes * MINUTE) == 0
    assert await _notes(case, case.row) == []

    # 平台做完了（冲突的合不上，交回）：那句话还在，照常告诉它。
    await case.tick()
    assert question.status == "done"
    await _finish_runs(case.db, case.row)
    await _tick(case, 6 * MINUTE)
    (note,) = await _notes(case, case.row)
    assert ("这里少了判空" if news == "comment" else "冲突") in note and PR in note


async def test_news_already_waiting_for_the_employee_is_held_while_merging(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """评论来时做它的员工正忙，存着；它忙完时放行人已经点了同意：等平台合完再叫它。"""
    case = await _case(db_session, monkeypatch, [SAND])
    case.alice.github_login = "alice-gh"
    case.staff = await _staff(case)
    child = await maker(case, PR)
    question = await case.ask(MERGE_CARD)
    await _quiet_down(case)
    await execute.start(
        db_session,
        child,
        bot=case.staff,
        trigger="patrol",
        triggered_by={"patrol": True},
        note="接着做",
        silent=True,
    )
    await _comes(case, "comment")
    await _tick(case, 2 * MINUTE)
    (note,) = await _notes(case, child)
    assert "这里少了判空" not in note

    await _click(db_session, question, case.bob, "merge_ok")
    assert question.waiting_on["kind"] == "ship"
    await rests(case, child)
    for minutes in (4, 6):
        assert await _tick(case, minutes * MINUTE) == 0
    assert await _notes(case, child) == []

    await case.tick()
    assert question.status == "done" and case.github.pr["merged"]
    assert await _tick(case, 8 * MINUTE) == 1
    (note,) = await _notes(case, child)
    assert "这里少了判空" in note


# ---- 别人自己发的没成 --------------------------------------------------------------------------


async def test_a_failed_release_says_which_step_failed(db_session, monkeypatch: pytest.MonkeyPatch):
    """有人自己在 GitHub 上发、没发成：说明里写着哪个 job 的哪一步没过，不用再派人去翻日志。"""
    s = await _lead(db_session, monkeypatch)
    s.row.delivery = {**s.row.delivery, "stage": "merged", "merge_sha": MERGE_SHA}
    jobs = [
        {"name": "build", "conclusion": "success", "steps": [_step("Push image", "success")]},
        {
            "name": "deploy",
            "conclusion": "failure",
            "steps": [_step("Checkout", "success"), _step("Wait for rollout", "timed_out")],
        },
        {"name": "smoke", "conclusion": "cancelled", "steps": []},
    ]

    def reply(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/actions/runs/41/jobs"):
            return httpx.Response(200, json={"jobs": jobs})
        return httpx.Response(404)

    run = _run(41, "ship", "completed", "failure", MERGE_SHA)
    await _event(s.db, "workflow_run", run)
    cfg = github_hooks.Config(token="t0ken", deploy={"*": {"prod": "ship"}})
    async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as http:
        assert await github_hooks.tick(s.db, utcnow(), cfg, http) == 1
    await s.db.commit()
    await s.db.refresh(s.row)
    failed = ["deploy（失败的步骤：Wait for rollout）", "smoke"]
    (note,) = [turn.payload["work_note"] for turn in await _turns(s.db, s.row)]
    assert "prod 环境发布没成功" in note and f"没过的：{'；'.join(failed)}。" in note
    assert s.row.delivery["deployments"][-1]["failed"] == failed


def _step(name: str, conclusion: str) -> dict[str, str]:
    return {"name": name, "conclusion": conclusion}


# ---- 令牌 --------------------------------------------------------------------------


async def _store(case: Case, bot: Bot, cipher: Cipher, value: str) -> None:
    """bob 的一条 GitHub 令牌，绑给 `bot`。"""
    await store.save(
        case.db,
        cipher,
        bot_id=bot.id,
        user_id=case.bob.id,
        fields=[FIELD],
        values={github_person.KEY: value},
    )
    await case.db.commit()


async def test_a_token_that_cannot_be_read_does_not_block_his_other_one(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """换过加密密钥，先前存的一条解不开：跳过它，用他绑给别的员工的那条照常合并。"""
    case = await _case(db_session, monkeypatch, [SAND], token=None)
    await _store(case, case.lead, OLD_CIPHER, "tok-old")
    await _store(case, await _staff(case), CIPHER, "tok-bob")
    # 绑给发卡调度员的那条本来排最前，正是坏的。
    found = await github_person.tokens(db_session, CIPHER, case.bob.id, case.lead.id)
    assert [token.value for token in found] == ["tok-bob"]

    question = await case.approve(MERGE_CARD, "merge_ok")
    await case.tick()
    assert question.status == "done" and "以bob的身份合并" in question.summary
    assert case.github.pr["merged"] and set(case.github.used) == {"tok-bob"}


async def test_only_an_unreadable_token_is_the_same_as_none(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """他名下只有解不开的那条：请他重新填一次，填好接着合并，不用再点同意。"""
    case = await _case(db_session, monkeypatch, [SAND], token=None)
    await _store(case, case.lead, OLD_CIPHER, "tok-old")
    question = await case.approve(MERGE_CARD, "merge_ok")
    await case.tick()
    assert question.status == "waiting" and question.waiting_on["state"] == "token"
    assert "等bob填 GitHub 令牌" in question.waiting_on["human_text"]
    assert case.github.writes == []

    request = await db_session.scalar(select(CredentialRequest))
    await credentials.submit(
        db_session,
        CIPHER,
        request.id,
        actor_id=case.bob.id,
        values={github_person.KEY: "tok-bob"},
    )
    await db_session.commit()
    await case.tick(15)
    assert question.status == "done" and case.github.pr["merged"]
