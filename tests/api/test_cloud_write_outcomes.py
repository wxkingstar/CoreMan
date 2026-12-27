"""云服务写操作的几个关口：读到现状后判低风险、批准后自己执行、确认卡发出之后，以及执行时断网。"""

from __future__ import annotations

import asyncio
import time
import urllib.parse
from collections.abc import Callable, Iterator
from typing import Any

import httpx
import pytest
import respx
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.assistants.approvals import service as approvals_service
from coreman.core.bus import tasks
from coreman.core.cloud_proxy import policy, resume, service
from coreman.core.cloud_proxy.risk_policy import CloudProxyPolicy
from coreman.core.db.models import Bot, Task, User
from coreman.core.db.models.cloud_proxy import CloudPendingApproval
from coreman.runtime.worker import cloud_write_cards
from coreman.runtime.worker.approval_resume import ApprovalResumeHandler
from tests.api import test_assistant_cloud_write_confirm as card
from tests.api import test_assistant_proxied_writes as unattended
from tests.api import test_cloud_proxy as proxy
from tests.api import test_tower_callback as callback
from tests.api.test_cloud_proxy import tower  # noqa: F401 pytest 夹具
from tests.fakes.fake_relay import FakeRelay
from tests.integration.approval_helpers import install_tower
from tests.integration.credential_helpers import DEMO_RELAY_SESSION, owner, seed_chat_session
from tests.integration.worker_helpers import build_ctx

SLB, LOW, HIGH = proxy.SLB, proxy.LOW, proxy.HIGH
SLB_HOST = unattended.SLB_HOST
ALIDNS = "/api/runtime/cloud/aliyun/alidns"
MSE = "/api/runtime/cloud/aliyun/mse"
TEST_NS = "00000000-0000-4000-8000-000000000001"
POLICY = CloudProxyPolicy.model_validate(
    {
        "alidns": {"managed_zones": ["example.com"]},
        "mse": {
            "endpoint": "mse.cn-hangzhou.aliyuncs.com",
            "instance_id": "mse-example-instance",
            "namespaces": {TEST_NS: "test"},
            "low_risk_envs": ["test"],
        },
        "slb": {"acls": {proxy.ACL: "test"}},
    }
)


@pytest.fixture
def aliyun(monkeypatch: pytest.MonkeyPatch) -> Iterator[respx.MockRouter]:
    with respx.MockRouter(assert_all_called=False) as router:
        monkeypatch.setattr(
            service, "transport_factory", lambda url: httpx.MockTransport(router.async_handler)
        )
        yield router


def answers(replies: dict[str, httpx.Response]) -> Callable[[httpx.Request], httpx.Response]:
    """按 Action 应答的阿里云；没准备的 Action 直接失败。"""

    def reply(request: httpx.Request) -> httpx.Response:
        return replies[dict(urllib.parse.parse_qsl(request.content.decode()))["Action"]]

    return reply


def sent(router: respx.MockRouter) -> list[dict[str, str]]:
    return [dict(urllib.parse.parse_qsl(c.request.content.decode())) for c in router.calls]


# 读到现状之后的判定 -----------------------------------------------------------------------------

RECORD = proxy.form(
    {
        "Action": "AddDomainRecord",
        "DomainName": "example.com",
        "RR": "app",
        "Type": "A",
        "Value": "10.0.0.1",
    }
)


def history(count: int) -> dict[str, Any]:
    """最近 `count` 次人工改解析的记录。"""
    stamp = int(time.time() * 1000)
    logs = [{"ActionTimestamp": stamp, "Message": "修改记录"} for _ in range(count)]
    return {"RecordLogs": {"RecordLog": logs}}


@pytest.fixture
async def employee(
    app: Any, db_session: AsyncSession, aliyun: respx.MockRouter
) -> tuple[Task, dict[str, str]]:
    proxy.configure(app, risk_policy=POLICY)
    bot, member, task = await proxy.turn(db_session)
    return task, proxy.bearer(app, bot, member, task)


async def test_a_plain_dns_record_goes_through_after_reading_the_history(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    aliyun: respx.MockRouter,
    employee: Any,
) -> None:
    aliyun.post("https://alidns.aliyuncs.com/").mock(
        side_effect=answers(
            {
                "DescribeRecordLogs": httpx.Response(200, json=history(2)),
                "AddDomainRecord": httpx.Response(200, json={"RecordId": "9"}),
            }
        )
    )
    r = await client.post(ALIDNS, content=RECORD, headers=employee[1])
    assert r.status_code == 200 and r.json() == {"RecordId": "9"}, r.text
    read, write = sent(aliyun)
    assert (read["Action"], read["DomainName"]) == ("DescribeRecordLogs", "example.com")
    assert (write["Action"], write["RR"], write["Value"]) == ("AddDomainRecord", "app", "10.0.0.1")
    [row] = await proxy.calls(db_session)
    assert (row.action, row.risk, row.outcome) == ("AddDomainRecord", "write_low", "ok")


@pytest.mark.parametrize(
    ("status", "changes", "reason"),
    [
        (200, 3, "最近 1 小时内已有"),
        # 报错的应答哪怕正文像样也不能当成现状。
        (500, 0, "无法判定风险"),
        (200, None, "无法判定风险"),
    ],
)
async def test_a_dns_record_needs_approval_when_the_history_says_so_or_is_unreadable(
    client: httpx.AsyncClient,
    aliyun: respx.MockRouter,
    employee: Any,
    status: int,
    changes: int | None,
    reason: str,
) -> None:
    reply = (
        httpx.Response(status, text="<html>")
        if changes is None
        else httpx.Response(status, json=history(changes))
    )
    aliyun.post("https://alidns.aliyuncs.com/").mock(
        side_effect=answers({"DescribeRecordLogs": reply})
    )
    r = await client.post(ALIDNS, content=RECORD, headers=employee[1])
    assert r.status_code == 428, r.text
    assert reason in r.json()["risk_reasons"][0]
    assert [form["Action"] for form in sent(aliyun)] == ["DescribeRecordLogs"]


@pytest.mark.parametrize(("current", "status"), [("a: 1", 200), ("a: 1\nb: 2", 428)])
async def test_a_test_config_update_is_judged_against_the_live_content(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    aliyun: respx.MockRouter,
    employee: Any,
    current: str,
    status: int,
) -> None:
    aliyun.post("https://mse.cn-hangzhou.aliyuncs.com/").mock(
        side_effect=answers(
            {
                "GetNacosConfig": httpx.Response(
                    200, json={"Configuration": {"Content": current, "Type": "yaml"}}
                ),
                "UpdateNacosConfig": httpx.Response(200, json={"Success": True}),
            }
        )
    )
    document = {"NamespaceId": TEST_NS, "Group": "g", "DataId": "d.yaml"}
    body = proxy.form({"Action": "UpdateNacosConfig", **document, "Content": "a: 2"})
    r = await client.post(MSE, content=body, headers=employee[1])
    assert r.status_code == status, r.text
    read, *writes = sent(aliyun)
    assert read["Action"] == "GetNacosConfig" and document.items() <= read.items()
    [row] = await proxy.calls(db_session)
    if status == 200:
        assert [(form["Action"], form["Content"]) for form in writes] == [
            ("UpdateNacosConfig", "a: 2")
        ]
        assert (row.risk, row.outcome) == ("write_low", "ok")
    else:
        assert writes == [] and r.json()["risk_reasons"] == ["删除了现有的键：b"]
        assert (row.risk, row.outcome) == ("write_high", "approval_required")


# 批准之后 AI 员工自己执行 -----------------------------------------------------------------------


async def approvable(app: Any, session: AsyncSession) -> tuple[Bot, User, Task, dict[str, str]]:
    """能提审批、批准后能续接的一轮对话。"""
    bot, user, task, _ = await owner(session, platform="wecom")
    await seed_chat_session(session, bot, task)
    task.status = "running"
    await session.commit()
    return bot, user, task, capability(app, bot, user, task)


def capability(app: Any, bot: Bot, user: User, task: Task) -> dict[str, str]:
    cap = policy.Capability(
        task_id=task.id,
        bot_id=bot.id,
        user_id=user.id,
        origin_kind="chat",
        session_key=task.session_key,
        relay_session_id=DEMO_RELAY_SESSION,
        event_id=task.inbound_event_id,
        cron_job_id=None,
    )
    token = policy.issue_capability(app.state.cipher, cap, ttl_seconds=1800)
    return {"Authorization": f"Bearer {token}"}


async def another_turn(session: AsyncSession, bot: Bot) -> Task:
    task = Task(bot_id=bot.id, kind="chat", payload={}, status="running", session_key="s2")
    session.add(task)
    await session.commit()
    return task


async def submitted(client: httpx.AsyncClient, headers: dict[str, str]) -> str:
    r = await client.post(SLB, content=HIGH, headers=headers)
    assert r.status_code == 428, r.text
    return str(r.json()["external_id"])


async def approved(client: httpx.AsyncClient, external_id: str) -> None:
    r = await callback.post(client, callback.payload(external_id), secret="cb")
    assert r.status_code == 200 and r.json() == {"ok": True, "resumed": True}, r.text


async def pending_states(session: AsyncSession, *external_ids: str) -> list[tuple[str, str | None]]:
    rows = [
        await session.get_one(CloudPendingApproval, key, populate_existing=True)
        for key in external_ids
    ]
    found = [(row.status, row.approval_id) for row in rows]
    await session.commit()
    return found


async def test_an_approved_write_the_agent_already_ran_is_not_resumed_again(
    client: httpx.AsyncClient,
    app: Any,
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    aliyun: respx.MockRouter,
    tower: Any,  # noqa: F811
) -> None:
    """批准的回调先到、续接已经排上，这一轮里的 AI 员工又自己取了令牌执行：续接不能再来一遍。"""
    proxy.configure(app, tower[1])
    aliyun.post(SLB_HOST).mock(return_value=httpx.Response(200, json={"RequestId": "r1"}))
    bot, user, task, mine = await approvable(app, db_session)
    theirs = capability(app, bot, user, await another_turn(db_session, bot))
    first, second = await submitted(client, mine), await submitted(client, theirs)
    await approved(client, first)
    assert await pending_states(db_session, first, second) == [
        ("approved", "apv-1"),
        ("pending", None),
    ]

    r = await client.post(SLB, content=HIGH, headers={**mine, "X-Tower-Approval": "twa_abc"})
    assert r.status_code == 200, r.text
    # 收掉的是这一张；别的任务里同样的请求还等着自己的审批。
    assert await pending_states(db_session, first, second) == [
        ("executed", "apv-1"),
        ("pending", None),
    ]

    await tasks.finish(db_session, task.id, status="succeeded")
    await db_session.commit()
    queued = await tasks.claim(db_session, lane="normal", instance_id="worker-test")
    await db_session.commit()
    assert queued is not None and queued.kind == resume.RESUME_KIND
    relay = FakeRelay("normal")
    await ApprovalResumeHandler().run(
        build_ctx(db_engine, queued, relay_client_factory=lambda _r: relay.client())
    )
    done = await db_session.get_one(Task, queued.id, populate_existing=True)
    assert (done.status, done.error_code) == ("cancelled", "approval_resume_inactive")
    assert relay.requests == [] and len(sent(aliyun)) == 1


async def test_running_another_turns_approval_settles_that_one(
    client: httpx.AsyncClient,
    app: Any,
    db_session: AsyncSession,
    aliyun: respx.MockRouter,
    tower: Any,  # noqa: F811
) -> None:
    """续接的那一轮拿着原来那张单的令牌执行：收掉的是令牌对应的单，不是自己新挂的那张。"""
    proxy.configure(app, tower[1])
    aliyun.post(SLB_HOST).mock(return_value=httpx.Response(200, json={"RequestId": "r1"}))
    bot, user, _, original = await approvable(app, db_session)
    later = capability(app, bot, user, await another_turn(db_session, bot))
    first, second = await submitted(client, original), await submitted(client, later)
    await approved(client, first)
    r = await client.post(SLB, content=HIGH, headers={**later, "X-Tower-Approval": "twa_abc"})
    assert r.status_code == 200, r.text
    assert await pending_states(db_session, first, second) == [
        ("executed", "apv-1"),
        ("pending", None),
    ]


# 个人助理的确认卡 -------------------------------------------------------------------------------


@pytest.fixture
def on_card(app: Any, assistant_master: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """代理配置齐全；处理卡片点击的 worker 读的设置与接口的是同一份。"""
    unattended.configure(app)
    monkeypatch.setattr(cloud_write_cards, "get_settings", lambda: app.state.settings)


def entry(address: str) -> bytes:
    return unattended.slb_form(address)


@pytest.mark.usefixtures("on_card")
async def test_nothing_joins_a_card_that_was_already_sent(
    client: httpx.AsyncClient,
    app: Any,
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    aliyun: respx.MockRouter,
) -> None:
    """卡片发出后这一轮的后台进程还在写：所有者确认的只能是他在卡上看到的那一个。"""
    aliyun.post(SLB_HOST).mock(return_value=httpx.Response(200, json={"RequestId": "r-ok"}))
    bot, user, task, state = await card.staged_and_sent(client, app, db_session)
    r = await card.post(client, app, bot, user, task, entry("8.8.4.4"))
    assert r.status_code == 403 and r.json()["error"] == "confirmation_closed", r.text
    pressed = await card.press(db_session, bot, task, state.id)
    assert await card.run_click(db_session, db_engine, pressed) == "cloud_write_done"
    [form] = card.writes(aliyun)
    assert "8.8.8.8" in form["AclEntrys"] and "8.8.4.4" not in form["AclEntrys"]


@pytest.mark.usefixtures("on_card")
async def test_nothing_joins_a_batch_dropped_with_its_turn(
    client: httpx.AsyncClient, app: Any, db_session: AsyncSession, aliyun: respx.MockRouter
) -> None:
    """没正常结束的一轮不发卡、整批作废：再暂存就是告诉 AI「等所有者确认」，却永远没有卡。"""
    bot, user, task = await card.owner_present(db_session)
    assert (await card.post(client, app, bot, user, task, LOW)).status_code == 202
    assert not await card.release(app, task, send=False)
    # 原样重发作废的那一个也一样，不能当成「已经在卡上」。
    for body in (entry("8.8.4.4"), LOW):
        r = await card.post(client, app, bot, user, task, body)
        assert r.status_code == 403 and r.json()["error"] == "confirmation_closed", r.text
    assert sent(aliyun) == []


@pytest.mark.usefixtures("on_card")
async def test_a_card_holds_at_most_twenty_writes(
    client: httpx.AsyncClient, app: Any, db_session: AsyncSession, aliyun: respx.MockRouter
) -> None:
    bot, user, task = await card.owner_present(db_session)
    for n in range(1, 21):
        r = await card.post(client, app, bot, user, task, entry(f"8.8.8.{n}"))
        assert (r.status_code, r.json().get("pending")) == (202, n), r.text
    r = await card.post(client, app, bot, user, task, entry("8.8.8.21"))
    assert r.status_code == 403 and r.json()["error"] == "confirmation_batch_full", r.text
    assert "一次最多确认 20 个" in r.json()["message"]
    # 已经在卡上的那一个再发一次不算新的。
    again = await card.post(client, app, bot, user, task, entry("8.8.8.1"))
    assert again.status_code == 202 and again.json()["duplicate"] is True
    assert await card.release(app, task)
    shown = card.card_text(await card.sent_card(db_session))
    assert "20. [" in shown and "21. [" not in shown and "8.8.8.21" not in shown
    assert sent(aliyun) == []


# 执行时阿里云没有应答 ---------------------------------------------------------------------------


@pytest.fixture(params=["connection_lost", "no_answer"])
def received(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, aliyun: respx.MockRouter
) -> list[dict[str, str]]:
    """阿里云收下了请求，随后断线，或一直不应答（撞上代理自己的总时限）；返回它收到的请求。"""
    monkeypatch.setattr(service, "TIMEOUT_SECONDS", 0.2)
    forms: list[dict[str, str]] = []

    async def reply(http: httpx.Request) -> httpx.Response:
        forms.append(dict(urllib.parse.parse_qsl(http.content.decode())))
        if request.param == "no_answer":
            await asyncio.Event().wait()
        raise httpx.ReadError("connection lost", request=http)

    aliyun.post(SLB_HOST).mock(side_effect=reply)
    return forms


@pytest.mark.usefixtures("on_card")
async def test_a_confirmed_write_with_no_answer_stops_the_batch_and_says_it_may_have_landed(
    client: httpx.AsyncClient,
    app: Any,
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    received: list[dict[str, str]],
) -> None:
    bot, _, task, state = await card.staged_and_sent(client, app, db_session, entry("8.8.4.4"), LOW)
    pressed = await card.press(db_session, bot, task, state.id)
    assert await card.run_click(db_session, db_engine, pressed) == "cloud_write_failed"
    [form] = received
    assert "8.8.4.4" in form["AclEntrys"]
    assert (await card.cloud_calls(db_session))[-1] == ("write_low", "confirmed_unreachable", None)
    shown = await card.last_update(db_session)
    assert "❓ 1. slb" in shown and "可能已经生效" in shown and "❌" not in shown
    assert "⏸ 2. slb" in shown and "未执行" in shown
    note = await card.resumed(db_session, state)
    assert note is not None and "请求可能已经到达阿里云" in note and "不要自行重试" in note
    # 不知道有没有生效：再点一次也不会重做。
    again = await card.press(db_session, bot, task, state.id)
    assert await card.run_click(db_session, db_engine, again) == "expired"
    assert len(received) == 1


@pytest.mark.usefixtures("on_card")
async def test_an_approved_write_with_no_answer_is_reported_as_possibly_done(
    client: httpx.AsyncClient,
    app: Any,
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    received: list[dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tower_api = install_tower(monkeypatch)
    _, row = await unattended._cloud_staged(client, app, db_session)
    status, job = await unattended.approve_and_run(app, db_engine, db_session, row)
    assert status == "failed" and len(received) == 1
    [done] = await unattended.approvals(db_session)
    assert done.error_code == "aliyun_unreachable"
    told = approvals_service.result_text(done)
    assert "结果未知" in told and "可能已经生效" in told
    assert [r[1:] for r in tower_api.reported] == [("failed", "aliyun_unreachable")]
    [audited] = [c for c in await unattended.cloud_calls(db_session) if c.task_id == job.id]
    assert (audited.risk, audited.outcome, audited.status_code) == (
        "write_low",
        "unreachable",
        None,
    )
