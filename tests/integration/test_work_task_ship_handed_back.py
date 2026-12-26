"""点了同意、平台做到一半做不下去：写清原因交回，不重复做，也不再用已经停用的人的身份做。"""

from __future__ import annotations

import json
from dataclasses import replace
from typing import Any

import httpx
import pytest
from sqlalchemy import delete, select

from coreman.core.auth.token_providers import TokenProviderError
from coreman.core.db.models import (
    AuditLog,
    BusinessSystem,
    CredentialRequest,
    PersonalCredential,
    User,
    WorkTask,
)
from coreman.core.personal_credentials import service as credentials
from coreman.core.systems_catalog import mcp_client
from coreman.core.work_tasks import (
    cards,
    delivery,
    github_person,
    merge_review,
    ship,
    ship_steps,
)
from tests.fakes.github import HEAD, MERGED, RUN_URL, TAG
from tests.integration.test_work_task_delivery import PR
from tests.integration.test_work_task_ship import CONFIG, MERGE_CARD, RELEASE_CARD, _click
from tests.integration.test_work_task_ship_github import (
    CIPHER,
    PROD,
    RELEASE_SAND,
    SAND,
    Case,
    _case,
    _config,
    _gateway_case,
    _push,
    _reader,
    _stages,
)
from tests.integration.test_work_task_ship_repos import WEB_REPO, _question, _repos, _tool
from tests.integration.test_work_task_ship_scope import LIVE, _other

OK = mcp_client.ToolResult(True, "started")
# 用例里 call_tool 换成了假的：要走到真的 MCP 客户端时换回它。
CALL_TOOL = mcp_client.call_tool


async def _requests(case: Case) -> list[CredentialRequest]:
    return list(await case.db.scalars(select(CredentialRequest)))


# ---- 平台自己出错、连不上发布服务 --------------------------------------------------------------


async def test_a_step_that_keeps_crashing_is_handed_back(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """每次都是代码出错：隔一会儿再来，连着五次才交回，不会一直写着「平台正在合并」。"""
    case = await _case(db_session, monkeypatch, [SAND])
    handle = case.github.handle
    question = await case.approve(MERGE_CARD, "ship_ok")

    def broken(request: httpx.Request) -> httpx.Response:
        raise RuntimeError("boom")

    monkeypatch.setattr(case.github, "handle", broken)
    assert await case.tick() == 1
    assert await case.tick(30) == 0  # 刚出过错，先不来
    for _ in range(ship.CRASHES_MAX - 2):
        assert await case.tick(60) == 1
    assert question.status == "waiting" and await case.note() == ""

    # 中间好了一次：之前的不算，重新数。
    monkeypatch.setattr(case.github, "handle", handle)
    case.github.pr["mergeable_state"] = "blocked"
    case.github.checks[HEAD] = [{"name": "e2e", "status": "in_progress"}]
    await case.tick(60)
    assert "等 PR 的检查跑完" in question.waiting_on["human_text"]
    monkeypatch.setattr(case.github, "handle", broken)
    for _ in range(ship.CRASHES_MAX - 1):
        assert await case.tick(60) == 1
        assert question.status == "waiting"
    await case.tick(60)
    assert question.status == "done" and "平台处理时一直出错，没有做完" in question.summary
    assert "请管理员看日志" in await case.note()
    assert case.github.writes == [] and await case.tick(600) == 0


@pytest.mark.parametrize(
    ("card", "option", "tool", "failed"),
    [
        (MERGE_CARD, "merge_ok", CONFIG.merge_tool, "合并没成功："),
        (RELEASE_CARD, "release_ok", CONFIG.release_tool, "发布没触发成功："),
    ],
)
@pytest.mark.parametrize(
    ("step", "error"), [("initialize", httpx.ConnectError), ("tools/call", httpx.ReadTimeout)]
)
async def test_unreachable_release_service_is_called_once_and_reported(
    db_session,
    monkeypatch: pytest.MonkeyPatch,
    card: dict[str, Any],
    option: str,
    tool: str,
    failed: str,
    step: str,
    error: type[httpx.TransportError],
):
    """发布服务连不上、调到一半超时：交回调度员写明原因，不当成代码出错反复提交。"""
    case = await _case(db_session, monkeypatch, [], token=None, reply=OK, kind="internal")
    asked: list[dict[str, Any]] = []

    def answer(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        asked.append(body)
        if body["method"] == step:
            raise error("no answer")
        if body["method"] == "initialize":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": {}})
        return httpx.Response(202)

    def make_http(url: str, *, timeout: float = 0) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(answer))

    monkeypatch.setattr(mcp_client, "make_http", make_http)
    monkeypatch.setattr(mcp_client, "call_tool", CALL_TOOL)
    question = await case.approve(card, option)
    await case.tick()
    if step == "tools/call" and option == "merge_ok":
        # 合并可能已经成了：先看 PR，不说没成功，也不再发一次。
        assert question.status == "waiting"
        assert "先看 PR 合上没有" in question.waiting_on["human_text"]
        await case.tick(3600)
        assert question.status == "done" and "到 PR 页面上看一眼" in question.summary
    assert question.status == "done" and question.code in await case.note()
    if step == "initialize":
        assert failed in question.summary and f"（{error.__name__}）" in question.summary
    else:
        assert failed not in question.summary
    assert "平台已以bob的身份" not in question.summary
    await case.tick(3600)
    assert [one["method"] for one in asked].count(step) == 1
    if step == "tools/call":
        assert asked[-1]["params"]["name"] == tool


@pytest.mark.parametrize("template", ['{"repo": ', '["repo"]'])
async def test_a_broken_argument_template_is_reported(
    db_session, monkeypatch: pytest.MonkeyPatch, template: str
):
    """部署方把参数模板写坏了：一个字都不发出去，写明去检查配置。"""
    case = await _case(db_session, monkeypatch, [], token=None, reply=OK, kind="internal")
    _config(monkeypatch, replace(CONFIG, merge_args=template))
    question = await case.approve(MERGE_CARD, "merge_ok")
    await case.tick()
    assert question.status == "done"
    assert "参数模板不是 JSON 对象，请部署方检查配置" in question.summary
    assert case.gateway.calls == []


async def test_one_bad_retry_pattern_does_not_disable_the_rest(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """部署方登记的重发原因里有一条不是合法的正则：跳过它，别的照样认。"""
    case = await _case(db_session, monkeypatch, [SAND])
    _config(monkeypatch, ship.Config(retry_on=("[", "waiting for approval")))
    case.github.pushes = [_push()]
    question = await case.approve(MERGE_CARD, "ship_ok")
    await case.tick()
    case.github.fail(42, "Gate", "waiting for approval by the owner")
    await case.tick(10)
    assert "平台 3 分钟后再发一次" in question.waiting_on["human_text"]


# ---- 以谁的身份 ------------------------------------------------------------------------------


@pytest.mark.parametrize("stage", ["合并", "发布"])
async def test_someone_who_left_after_the_click_is_not_acted_for(
    db_session, monkeypatch: pytest.MonkeyPatch, stage: str
):
    """点完同意、还在等检查或等构建时他停用了：他存的令牌还能用也不再用，写明原因交回。"""
    case = await _case(db_session, monkeypatch, [SAND])
    github = case.github
    checks = github.checks[HEAD] = [{"name": "e2e", "status": "in_progress"}]
    github.pushes = [_push(status="in_progress", conclusion=None)]
    if stage == "合并":
        github.pr["mergeable_state"] = "blocked"
    question = await case.approve(MERGE_CARD, "ship_ok")
    await case.tick()
    assert question.status == "waiting" and github.pr["merged"] is (stage == "发布")
    before = list(github.writes)

    case.bob.status = "disabled"
    await db_session.commit()
    for one in (*checks, *github.pushes):
        one.update(status="completed", conclusion="success")
    github.pr["mergeable_state"] = "clean"
    await case.tick(20)
    assert question.status == "done"
    assert f"bob已停用，平台没法以他的身份{stage}" in question.summary
    assert github.writes == before


async def test_someone_who_left_just_before_the_call_is_not_acted_for(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """经发布服务合并，读 PR 的这几秒里他停用了：不再替他签发令牌、不去合并。"""
    case = await _case(db_session, monkeypatch, [], token=None, reply=OK, kind="internal")
    question = await case.approve(MERGE_CARD, "merge_ok")
    read = merge_review.read

    async def leaving(url: str, *, http: Any = None) -> Any:
        case.bob.status = "disabled"
        await db_session.commit()
        return await read(url, http=http)

    monkeypatch.setattr(merge_review, "read", leaving)
    await case.tick()
    assert case.gateway.calls == [] and case.gateway.subjects == []
    assert question.status == "done" and "bob已停用" in question.summary


@pytest.mark.parametrize(
    ("why", "said"),
    [
        ("no email", "bob没有登记唯一的企业邮箱，平台算不出他的身份，没法替他发布"),
        ("same mailbox name", "bob没有登记唯一的企业邮箱，平台算不出他的身份，没法替他发布"),
        ("issuer", "没能以bob的身份签发令牌（provider_unavailable），请找管理员"),
        ("missing", "平台没配好发布（系统不存在或已停用），请找管理员"),
        ("disabled", "平台没配好发布（系统不存在或已停用），请找管理员"),
        ("not mcp", "平台发布用的系统不是 MCP 系统，请找管理员"),
        ("no address", "平台发布用的系统不是 MCP 系统，请找管理员"),
    ],
)
async def test_no_token_in_his_name_says_who_can_fix_it(
    db_session, monkeypatch: pytest.MonkeyPatch, why: str, said: str
):
    """签不出他在发布服务那边的身份：写明原因和找谁，不去调发布服务，也不当成代码出错。"""
    case = await _case(db_session, monkeypatch, [], token=None, reply=OK, kind="internal")
    question = await case.approve(RELEASE_CARD, "release_ok")
    system = await db_session.get(BusinessSystem, CONFIG.system)
    if why == "no email":
        case.bob.email = None
    elif why == "same mailbox name":
        prefix = str(case.bob.email).split("@")[0]
        db_session.add(
            User(login_name="bob2", display_name="bob2", email=f"{prefix.upper()}@example.com")
        )
    elif why == "issuer":

        async def refuse(*args: Any, **kwargs: Any) -> Any:
            raise TokenProviderError("provider_unavailable")

        monkeypatch.setattr(ship, "issue_short_token", refuse)
    elif why == "missing":
        _config(monkeypatch, replace(CONFIG, system="nowhere"))
    elif why == "disabled":
        system.enabled = False
    elif why == "no address":
        system.mcp_url = None
    else:
        system.token_delivery = "env"
    await db_session.commit()
    await case.tick()
    assert question.status == "done" and f"发布没触发成功：{said}" in question.summary
    assert said in await case.note()
    assert case.gateway.calls == []


# ---- 他的 GitHub 令牌 ------------------------------------------------------------------------


async def test_token_that_can_merge_but_not_release_is_asked_for_again(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """没配发布服务，他的令牌合并得了、触发不了发布：请他换一份，填好接着发，不是交回说没配发布。"""
    case = await _case(db_session, monkeypatch, [SAND])
    github = case.github
    github.pushes = [_push(status="in_progress", conclusion=None)]
    question = await case.approve(MERGE_CARD, "ship_ok")
    await case.tick()
    assert github.pr["merged"]
    github.readonly.add("tok-bob")
    github.pushes[0].update(status="completed", conclusion="success")
    await case.tick(20)
    assert question.status == "waiting" and question.waiting_on["state"] == "token"
    assert "填好平台接着发布" in question.waiting_on["human_text"]
    assert github.sent("/dispatches") == []
    (request,) = await _requests(case)
    assert request.user_id == case.bob.id and "换一份" in request.purpose

    github.tokens["tok-new"] = "bob-gh"
    await credentials.submit(
        db_session,
        CIPHER,
        request.id,
        actor_id=case.bob.id,
        values={github_person.KEY: "tok-new"},
    )
    await db_session.commit()
    await case.tick(15)
    assert len(github.sent("/dispatches")) == 1 and github.used[-1] == "tok-new"
    github.finish(42)
    await case.tick(20)
    assert question.status == "done" and case.row.delivery["stage"] == "released"


@pytest.mark.parametrize(
    ("card", "option", "word"),
    [(MERGE_CARD, "ship_ok", "合并"), (RELEASE_SAND, "release_ok", "发布")],
)
async def test_internal_approver_who_removed_his_token_is_not_asked_for_one(
    db_session, monkeypatch: pytest.MonkeyPatch, card: dict[str, Any], option: str, word: str
):
    """内部系统的放行人点完同意把令牌删了，部署方也没配发布服务：写明没配，不请他填。"""
    case = await _case(db_session, monkeypatch, [SAND], kind="internal")
    question = await case.approve(card, option)
    assert question.status == "waiting"
    await db_session.execute(delete(PersonalCredential))
    await db_session.commit()
    await case.tick()
    assert question.status == "done" and f"平台没配{word}，没有{word}" in question.summary
    assert case.github.writes == [] and await _requests(case) == []


async def test_a_token_that_would_not_help_is_not_asked_for(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """仓库没登记发布步骤，点完同意部署方撤掉了发布服务：他的令牌也发不了，不请他换。"""
    case = await _case(db_session, monkeypatch, [], reply=OK)
    question = await case.approve(RELEASE_CARD, "release_ok")
    _config(monkeypatch, ship.Config())
    await case.tick()
    assert question.status == "done" and "平台没配发布，没有发布" in question.summary
    assert await _requests(case) == []


async def test_a_release_that_may_have_started_is_not_sent_again_by_the_service(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """用他的令牌触发时丢了答复、再看时令牌已经失效：说结果不明，不改走发布服务再发一次。"""
    case = await _case(db_session, monkeypatch, [SAND], reply=OK)
    case.github.pushes = [_push()]
    case.github.lose_reply = True
    question = await case.approve(MERGE_CARD, "ship_ok")
    await case.tick()
    assert len(case.github.runs) == 1 and question.status == "waiting"
    case.github.tokens.clear()
    await case.tick(5)
    assert case.gateway.calls == [] and len(case.github.runs) == 1
    assert question.status == "done" and "结果不明" in question.summary
    assert "到仓库的 Actions 页面确认，没发成再重新问" in await case.note()


# ---- 触发之前、发卡之前查范围 ----------------------------------------------------------------


def _going(*numbers: int) -> dict[str, Any]:
    """查范围的工具说这次会一起上线这几个 PR。"""
    prs = [
        {"number": n, "title": f"改 {n}", "url": f"https://github.com/o/r/pull/{n}"}
        for n in numbers
    ]
    return {"prs": prs, "online": {"tag": "v1"}, "target": {"tag": "v2"}}


async def _planned(db_session, monkeypatch: pytest.MonkeyPatch) -> tuple[Case, dict[str, Any]]:
    """部署方配了查范围的工具，放行人没有 GitHub 令牌：查范围、发布都经发布服务。第二项是两个工具
    各怎么答，放异常就是没调成。"""
    case = await _gateway_case(db_session, monkeypatch)
    # 参数名和发布工具的不一样：查范围时填错模板看得出来。
    plan_args = '{"project": "{owner}/{repo}", "to": "{env}", "version": "{tag}"}'
    _config(monkeypatch, replace(CONFIG, plan_tool="release_plan", plan_args=plan_args))
    answers: dict[str, Any] = {
        "release_plan": mcp_client.ToolResult(True, "{}", _going(5)),
        CONFIG.release_tool: OK,
    }

    async def call(url: str, token: str, name: str, args: Any, **kwargs: Any) -> Any:
        await case.gateway.call(url, token, name, args, **kwargs)
        if isinstance(answers[name], Exception):
            raise answers[name]
        return answers[name]

    monkeypatch.setattr(mcp_client, "call_tool", call)
    return case, answers


def _called(case: Case) -> list[str]:
    return [one["name"] for one in case.gateway.calls]


async def test_what_the_service_would_release_now_is_compared_with_the_card(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """点了同意之后主干上又多了没人同意上线的：触发之前再问一次发布服务，多了就不发、写明是哪个。"""
    case, answers = await _planned(db_session, monkeypatch)
    question = await _question(case, await _tool(case, RELEASE_SAND))
    assert [pr["number"] for pr in question.ask["release"]["plan"]["prs"]] == [5]
    await _other(case, 9, card=LIVE, option="merge_ok")
    answers["release_plan"] = mcp_client.ToolResult(True, "{}", _going(5, 9))
    await _click(db_session, question, case.bob, "release_ok")
    await case.tick()
    assert _called(case) == ["release_plan", "release_plan"]
    assert case.gateway.calls[0]["args"] == case.gateway.calls[1]["args"]
    assert case.gateway.calls[1]["args"] == {"project": "o/r", "to": "sand"}
    assert set(case.gateway.subjects) == {"bob"}
    assert question.status == "done" and "没有发布到 sand（正式环境）" in question.summary
    note = await case.note()
    assert "r#9（T-X9 只同意了合并，没同意上线）" in note and "r#5" not in note


@pytest.mark.parametrize("scope", ["same", "timeout"])
async def test_release_goes_out_when_the_scope_is_the_same_or_unknown(
    db_session, monkeypatch: pytest.MonkeyPatch, scope: str
):
    """触发之前查到的和卡上一样，照发；查范围超时也照发，结果里写明没能核对。查的是卡上写的版本。"""
    case, answers = await _planned(db_session, monkeypatch)
    question = await _question(case, await _tool(case, {**RELEASE_SAND, "release_tag": TAG}))
    if scope == "timeout":
        answers["release_plan"] = mcp_client.McpError("timeout")
    await _click(db_session, question, case.bob, "release_ok")
    await case.tick()
    assert _called(case) == ["release_plan", "release_plan", CONFIG.release_tool]
    assert [one["args"].get("version") for one in case.gateway.calls[:2]] == [TAG, TAG]
    assert question.status == "done" and "触发发布（sand）" in question.summary
    assert ("没能核对这次还带了哪些" in question.summary) is (scope == "timeout")
    assert "卡上没列" not in question.summary


NO_ANSWER = "发布工具没有答复发布范围"


@pytest.mark.parametrize(
    ("reply", "why"),
    [
        (mcp_client.McpError("连不上 MCP 服务（ReadTimeout）"), "连不上 MCP 服务（ReadTimeout）"),
        (None, "bob没有登记唯一的企业邮箱"),
        (mcp_client.ToolResult(True, ""), NO_ANSWER),
        (mcp_client.ToolResult(True, "查好了"), NO_ANSWER),
        (mcp_client.ToolResult(True, "[5]"), NO_ANSWER),
        (mcp_client.ToolResult(True, json.dumps(_going(5))), ""),
    ],
    ids=["timeout", "no identity", "empty", "words", "a list", "json text"],
)
async def test_release_card_is_sent_whatever_the_plan_tool_answers(
    db_session, monkeypatch: pytest.MonkeyPatch, reply: Any, why: str
):
    """查范围只是给他看的：查不到也照样发卡，卡上和给调度员的话都写明为什么；只答了文字的也认。"""
    case, answers = await _planned(db_session, monkeypatch)
    if reply is None:
        case.bob.email = None
        await db_session.commit()
    else:
        answers["release_plan"] = reply
    out = await _tool(case, RELEASE_SAND)
    question = await _question(case, out)
    shown = str(cards.ask_elements(question, question.ask))
    if why:
        assert f"平台没查到这次一起上线的 PR（{why}" in out["release_plan"]
        assert f"没查到这次会一起上线哪些 PR：{why}" in shown
    else:
        assert "卡上已列出这次一起上线的 1 个 PR" in out["release_plan"] and "改 5" in shown
    assert _called(case) == ([] if reply is None else ["release_plan"])


# ---- 记下来的和交回时说的 --------------------------------------------------------------------


async def test_the_audit_says_what_was_merged_and_released(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """事后要查谁把哪个提交发到了哪里：审计里写着任务、仓库、PR、提交、环境、版本和运行记录。"""
    case = await _case(db_session, monkeypatch, [SAND])
    case.github.pushes = [_push()]
    question = await case.approve(MERGE_CARD, "ship_ok")
    await case.tick()
    case.github.finish(42)
    await case.tick(10)
    assert question.status == "done"
    merged, released = await db_session.scalars(
        select(AuditLog)
        .where(AuditLog.action.in_(["work_task.merge", "work_task.release"]))
        .order_by(AuditLog.id)
    )
    assert (merged.action, released.action) == ("work_task.merge", "work_task.release")
    for row in (merged, released):
        assert (row.actor_id, row.actor_login) == (case.bob.id, "bob")
        assert (row.target_type, row.target_id) == ("work_task", str(question.id))
    common = {"code": question.code, "repo": "o/r"}
    assert merged.diff == {**common, "pr_url": PR, "commit": MERGED}
    assert released.diff == {**common, "env": "sand", "version": TAG, "run": f"{RUN_URL}/42"}


@pytest.mark.parametrize("more_to_come", [True, False, "one of two repos"])
async def test_manual_release_is_recorded_only_for_the_last_environment(
    db_session, monkeypatch: pytest.MonkeyPatch, more_to_come: bool | str
):
    """平台没配发布、交回派人去发：后面还有正式环境的，不叫调度员先记「批准发布」；
    几个仓库一起问的，有一个后面还有就不记。"""
    steps = [SAND, PROD] if more_to_come else [SAND]
    card = RELEASE_SAND
    if isinstance(more_to_come, str):
        case, _ = await _repos(db_session, monkeypatch, steps, [], token=None, kind="internal")
        card = {**card, "more": [{"release_repo": WEB_REPO}]}
    else:
        case = await _case(db_session, monkeypatch, steps, token=None, kind="internal")
    question = await _question(case, await _tool(case, card))
    assert ("more" in question.ask["release"]) is isinstance(more_to_come, str)
    await _click(db_session, question, case.bob, "release_ok")
    note = await case.note()
    assert question.status == "done" and "平台没配发布：" in note
    assert "派做这个 PR 的 AI 员工以他的身份发布（on_behalf_of 填他）" in note
    assert ("先用 record_stage 记 release_approved" in note) is (not more_to_come)
    assert "release_approved" not in _stages(case.row)


async def test_failed_checks_are_sent_back_to_the_developer(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    case = await _case(db_session, monkeypatch, [])
    case.github.pr["mergeable_state"] = "blocked"
    failed = {"name": "e2e", "status": "completed", "conclusion": "failure"}
    case.github.checks[HEAD] = [failed]
    question = await case.approve(MERGE_CARD, "merge_ok")
    await case.tick()
    assert question.status == "waiting"  # 后面的检查可能还没建出来，先等一会儿
    await case.tick(ship_steps.SETTLE.total_seconds())
    assert question.status == "done" and "检查没过：e2e" in question.summary
    assert case.github.writes == []
    assert "派做这个 PR 的员工看没过的检查、修好，过了重新问合并" in await case.note()


async def test_a_step_from_a_newer_version_is_handed_back(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """服务退回旧版本，排着的步骤它不认识：不当成合并、发布去做，写明交回。"""
    case = await _case(db_session, monkeypatch, [SAND])
    question = await case.approve(MERGE_CARD, "ship_ok")
    waiting = dict(question.waiting_on)
    question.waiting_on = {**waiting, "steps": [{"do": "announce", "card": {}}], "prs": []}
    await db_session.commit()
    await case.tick()
    assert question.status == "done" and "不认识「announce」这一步" in question.summary
    assert "处理好上面的原因，再接着推" in await case.note()
    assert case.github.writes == []


async def test_a_checked_release_of_an_unregistered_repo_goes_on(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """没登记发布步骤的仓库经发布服务发完、核对过版本：平台不知道是不是正式环境，只说接着推进。"""
    run = {"run": {"id": 42, "url": f"{RUN_URL}/42"}}
    reply = mcp_client.ToolResult(True, "run 42 started", run)
    case = await _case(db_session, monkeypatch, [], token=None, reply=reply, kind="internal")
    _reader(case, monkeypatch)
    row: WorkTask = case.row
    delivery.set_merge(row, PR, MERGED)
    await db_session.commit()
    question = await case.approve(RELEASE_SAND, "release_ok")
    case.github.start("promote.yml")
    await case.tick()
    assert question.status == "waiting" and f"{RUN_URL}/42" in question.waiting_on["human_text"]
    case.github.finish(42)
    await case.tick(20)
    assert question.status == "done" and f"发布到 sand（版本 {TAG}）" in question.summary
    note = await case.note()
    assert "线上版本已核对，包含这次合并：版本不用再派人核对，接着推进" in note
    assert "正式环境" not in note and _stages(row)[-1] == "release_approved"
