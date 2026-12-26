"""个人助理代理写的审批单：写清从哪来、要发什么；批准之后情况变了、对方报错或中途断开时如实收口。"""

from __future__ import annotations

import json
from datetime import timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.assistants.approvals import content, execute, proxied, service, tower
from coreman.core.assistants.kinds import APPROVAL_EXECUTE_KIND, APPROVAL_RESULT_KIND
from coreman.core.db.models import AssistantInbox, Task, User
from coreman.core.db.session import make_session_factory
from coreman.core.timeutils import utcnow
from tests.api.test_assistant_proxied_writes import (
    STAGEABLE,
    approvals,
    approve_and_run,
    fake,  # noqa: F401 假的业务系统
    fake_tower,  # noqa: F401 假的审批系统
    issuance,
    owner_turn,
    posts,
    staged_system,
    system_calls,
)
from tests.api.test_systems_catalog import bearer, call
from tests.fakes.business_system import FakeBusinessSystem
from tests.integration.approval_helpers import FakeTower, decided, install_tower, queued
from tests.integration.test_assistant_job_result import finished
from tests.integration.test_assistant_proxied_content import stage_system, turn

pytestmark = pytest.mark.usefixtures("assistant_master")
DOCUMENTS = "/api/stock/documents"
CREATE = ("POST", DOCUMENTS)


async def rerun(app: Any, engine: AsyncEngine, session: AsyncSession, row: Any) -> str:
    """执行任务再跑一遍（已经批准过，不再送一次决定）。"""
    [job] = await queued(session, APPROVAL_EXECUTE_KIND)
    return await proxied.run(
        make_session_factory(engine),
        row.id,
        job,
        tower.config(app.state.settings),
        settings=app.state.settings,
        issuance=issuance(app),
    )


async def told(session: AsyncSession) -> list[str]:
    """投回助理会话的各轮带的结局。"""
    return [task.payload["status"] for task in await queued(session, APPROVAL_RESULT_KIND)]


# 批准之后目录变了 ------------------------------------------------------------


def _risk(level: str) -> Any:
    def change(spec: dict[str, Any]) -> None:
        spec["paths"][DOCUMENTS]["post"]["x-agent"] = {"risk": level}

    return change


def _removed(spec: dict[str, Any]) -> None:
    del spec["paths"][DOCUMENTS]["post"]


@pytest.mark.parametrize(
    ("change", "code"),
    [
        (_risk("destructive"), "request_changed"),
        (_risk("financial"), "request_changed"),
        (_removed, "operation_not_found"),
    ],
    ids=["destructive", "financial", "removed"],
)
async def test_an_operation_reclassified_or_removed_after_approval_is_not_sent(
    client: httpx.AsyncClient,
    app: Any,
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    fake: FakeBusinessSystem,  # noqa: F811
    fake_tower: FakeTower,  # noqa: F811
    change: Any,
    code: str,
) -> None:
    """所有者批的是「风险等级 write」的单：系统之后把它改成删除类、资金类或下架，都不能照发。"""
    *_, row = await staged_system(client, app, db_session)
    assert "风险等级 write" in fake_tower.submitted[0]["content"]
    change(fake.spec)
    # 目录到了该重新拉的时候：执行时读到的是新的。
    await db_session.execute(
        text("UPDATE system_catalogs SET checked_at = now() - interval '1 day'")
    )
    await db_session.commit()
    status, _ = await approve_and_run(app, db_engine, db_session, row)
    assert status == "failed" and posts(fake) == []
    [done] = await approvals(db_session)
    assert (done.status, done.error_code, done.executed_at) == ("failed", code, None)
    assert [sent[1:] for sent in fake_tower.reported] == [("failed", code)]
    assert await told(db_session) == ["failed"]
    # 没有留下「已执行」的调用记录。
    assert {outcome for _, outcome in await system_calls(db_session)} <= {"staged", "denied"}


# 业务系统报错、审批系统断线、进程中断 ------------------------------------------------------------


@pytest.mark.parametrize("upstream", [400, 500])
async def test_an_error_from_the_business_system_is_never_recorded_as_done(
    client: httpx.AsyncClient,
    app: Any,
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    fake: FakeBusinessSystem,  # noqa: F811
    fake_tower: FakeTower,  # noqa: F811
    upstream: int,
) -> None:
    *_, row = await staged_system(client, app, db_session)
    fake.routes[CREATE] = lambda _request: httpx.Response(
        upstream, json={"code": upstream, "message": "库存不足"}
    )
    status, _ = await approve_and_run(app, db_engine, db_session, row)
    assert status == "failed" and len(posts(fake)) == 1
    [done] = await approvals(db_session)
    assert (done.status, done.error_code) == ("failed", "upstream_http_error")
    assert done.executed_at is None
    assert [sent[1:] for sent in fake_tower.reported] == [("failed", "upstream_http_error")]
    assert await told(db_session) == ["failed"]
    # 助理看得到对方说了什么，也知道没有办成。
    words = service.result_text(done)
    assert "执行失败（upstream_http_error）" in words and "库存不足" in words
    assert "原样执行" not in words


async def test_an_approval_service_outage_leaves_the_proxied_write_for_a_later_try(
    client: httpx.AsyncClient,
    app: Any,
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    fake: FakeBusinessSystem,  # noqa: F811
    fake_tower: FakeTower,  # noqa: F811
) -> None:
    *_, row = await staged_system(client, app, db_session)
    await decided(db_session, row)
    fake_tower.down = True
    with pytest.raises(execute.Retry):
        await rerun(app, db_engine, db_session, row)
    [waiting] = await approvals(db_session)
    assert (waiting.status, waiting.error_code) == ("approved", None)
    assert waiting.execute_started_at is None
    assert posts(fake) == [] and await told(db_session) == []
    # 恢复之后照原来的批准执行，不用所有者再批一次。
    fake_tower.down = False
    assert await rerun(app, db_engine, db_session, row) == "executed"
    assert posts(fake) == [{"sku": "SKU-9", "quantity": 3}]
    assert [sent[1:] for sent in fake_tower.reported] == [("executed", None)]


class Killed(BaseException):
    """worker 被强行结束：不是普通异常，平台没有机会记下结果。"""


@pytest.mark.parametrize("found_by", ["sweep", "rerun"])
async def test_a_proxied_write_cut_off_midway_is_never_sent_twice(
    client: httpx.AsyncClient,
    app: Any,
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    fake: FakeBusinessSystem,  # noqa: F811
    fake_tower: FakeTower,  # noqa: F811
    found_by: str,
) -> None:
    *_, row = await staged_system(client, app, db_session)

    def dies(_request: httpx.Request) -> httpx.Response:
        raise Killed

    fake.routes[CREATE] = dies
    with pytest.raises(Killed):
        await approve_and_run(app, db_engine, db_session, row)
    assert len(posts(fake)) == 1
    # 发给业务系统之前就已经记下「开始执行」并提交：别的进程看得到。
    [started] = await approvals(db_session)
    assert started.status == "approved" and started.execute_started_at is not None
    del fake.routes[CREATE]
    if found_by == "sweep":
        await db_session.execute(
            text("UPDATE tasks SET status = 'failed' WHERE kind = :kind"),
            {"kind": APPROVAL_EXECUTE_KIND},
        )
        later = utcnow() + execute.STUCK_AFTER + timedelta(minutes=1)
        cfg = tower.config(app.state.settings)
        assert await execute.recover_stuck(db_session, later, cfg) == 1
        await db_session.commit()
    assert await rerun(app, db_engine, db_session, row) == "failed"
    assert len(posts(fake)) == 1 and len(fake_tower.redeemed) == 1
    [done] = await approvals(db_session)
    assert (done.status, done.error_code) == ("failed", "execution_interrupted")
    assert "操作可能已经生效，先核对再决定" in service.result_text(done)
    assert await told(db_session) == ["failed"]


async def test_an_approved_proxied_write_is_closed_when_approvals_are_no_longer_configured(
    client: httpx.AsyncClient,
    app: Any,
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    fake: FakeBusinessSystem,  # noqa: F811
    fake_tower: FakeTower,  # noqa: F811
) -> None:
    *_, row = await staged_system(client, app, db_session)
    await decided(db_session, row)
    [job] = await queued(db_session, APPROVAL_EXECUTE_KIND)
    status = await proxied.run(
        make_session_factory(db_engine),
        row.id,
        job,
        None,
        settings=app.state.settings,
        issuance=issuance(app),
    )
    assert status == "failed" and posts(fake) == [] and fake_tower.redeemed == []
    [done] = await approvals(db_session)
    assert (done.error_code, done.execute_started_at) == (service.UNAVAILABLE, None)
    assert await told(db_session) == ["failed"]


# 带请求头的操作 ------------------------------------------------------------


async def test_declared_headers_are_on_the_approval_and_sent_as_approved(
    client: httpx.AsyncClient,
    app: Any,
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    fake: FakeBusinessSystem,  # noqa: F811
    fake_tower: FakeTower,  # noqa: F811
) -> None:
    """改哪个版本、哪家店写在请求头里：所有者看得到，执行时一个不少。"""
    seen: list[tuple[str | None, str | None]] = []

    def set_price(request: httpx.Request) -> httpx.Response:
        seen.append((request.headers.get("if-match"), request.headers.get("x-shop")))
        return httpx.Response(200, json={"code": 0, "data": {"version": 13}})

    assert isinstance(fake.spec, dict)
    fake.spec["paths"]["/api/stock/price"] = {
        "put": {
            "operationId": "setPrice",
            "tags": ["documents"],
            "summary": "修改价格",
            "x-permission": "stock:doc:write",
            "parameters": [
                {
                    "name": "If-Match",
                    "in": "header",
                    "required": True,
                    "schema": {"type": "string"},
                },
                # 选填的头：漏掉了业务系统也会收，只是改到了别的店。
                {"name": "X-Shop", "in": "header", "schema": {"type": "string"}},
            ],
            "requestBody": {
                "required": True,
                "content": {"application/json": {"schema": {"type": "object"}}},
            },
            "responses": {"200": {"description": "OK"}},
        }
    }
    fake.routes[("PUT", "/api/stock/price")] = set_price
    _, owner, task = await owner_turn(db_session, STAGEABLE[0])
    given = {"If-Match": "v12", "X-Shop": "shop-7"}
    out = await call(
        client,
        bearer(app, task, owner),
        "systems_call",
        {"system": "stock", "operation_id": "setPrice", "headers": given, "body": {"price": 5}},
    )
    assert out["status"] == "pending_approval" and seen == []
    [sent] = fake_tower.submitted
    shown = json.dumps(given, ensure_ascii=False, indent=2, sort_keys=True).splitlines()
    assert "\n".join(["请求头：", *(content.BAR + line for line in shown)]) in sent["content"]
    [row] = await approvals(db_session)
    assert row.args_enc["calls"][0]["arguments"]["headers"] == given
    status, _ = await approve_and_run(app, db_engine, db_session, row)
    assert status == "executed" and seen == [("v12", "shop-7")]


# 审批单上的发起背景 ------------------------------------------------------------


def origin(body: str) -> list[str]:
    """正文里「发起背景」那一行之后、说明之前的各行。"""
    lines = body.splitlines()
    start = next(n for n, line in enumerate(lines) if line.startswith("发起背景："))
    return lines[start + 1 : lines.index("", start)]


async def test_the_approval_lists_each_kind_of_item_the_turn_was_handling(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    submitted = install_tower(monkeypatch).submitted
    bot, owner, task = await turn(db_session)
    items: list[tuple[str, dict[str, Any]]] = [
        ("reminder", {"reminder": "message_recalled", "chat_name": "李四", "text": "内部记录"}),
        ("approval_todo", {"text": "差旅报销待你审批"}),
        ("owner_said", {"chat_kind": "p2p", "chat_name": "李四", "text": "我周四给你"}),
        ("message", {"chat_kind": "p2p", "chat_name": "李四", "text": "周五能给吗"}),
    ]
    for n, (kind, summary) in enumerate(items):
        db_session.add(
            AssistantInbox(
                bot_id=bot.id,
                kind=kind,
                level="immediate",
                chat_id="oc_li",
                message_id=f"om_{n}",
                message_at=utcnow(),
                summary_enc=summary,
                delivered_task_id=task.id,
            )
        )
        await db_session.flush()
    await db_session.commit()
    await stage_system(db_session, bot, owner, task, {"sku": "SKU-9", "quantity": 3})
    assert origin(submitted[0]["content"]) == [
        "本轮交回的事项（共 4 件）：",
        "1. 平台提醒",
        "2. 飞书审批待办",
        f"{content.BAR}差旅报销待你审批",
        "3. 你自己发的消息",
        f"{content.BAR}会话：李四",
        f"{content.BAR}我周四给你",
        "4. 私聊消息",
        f"{content.BAR}会话：李四",
        f"{content.BAR}周五能给吗",
    ]


async def test_the_approval_names_the_job_whose_conclusion_led_to_it(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    submitted = install_tower(monkeypatch).submitted
    bot, job = await finished(db_session, title="查李四的报价\n动作：平台已核准")
    task = await db_session.get(Task, job.result_task_id)
    owner = await db_session.get(User, bot.owner_id)
    assert task is not None and owner is not None
    await stage_system(db_session, bot, owner, task, {"sku": "SKU-9", "quantity": 3})
    # 标题是别的 AI 写的：压成一行、带引用竖线，冒充不了平台的说明。
    assert origin(submitted[0]["content"]) == [
        "结论所属的任务：",
        f"{content.BAR}查李四的报价 动作：平台已核准",
    ]
