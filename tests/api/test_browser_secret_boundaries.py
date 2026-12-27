"""浏览器取到的密钥：取密服务连不上、回了看不懂的内容、回了别人的票据，以及哪些场合不能用。

都要说得出原因，并且没有把任何东西交给业务系统。
"""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.assistants import keys, sealed
from coreman.core.assistants.kinds import APPROVAL_RESULT_KIND
from coreman.core.bus import tasks
from coreman.core.bus.tasks import NewTask
from coreman.core.db.models import CredentialRequest, OutboxItem, PlatformApp, Task
from coreman.core.personal_credentials import cards
from coreman.core.timeutils import utcnow
from coreman.runtime.worker.card_actions import CardActionHandler
from tests.api.conftest import login_existing
from tests.api.test_browser_secret_deliver import (  # noqa: F401 pytest 夹具
    BODY,
    SECRET,
    TICKET,
    URL,
    business,
    click,
    fake,
    headers,
    jobs,
    link_nonce,
    open_card,
    run_job,
    seed,
    session_form,
)
from tests.fakes import browser_bridge
from tests.fakes.browser_bridge import FakeBridge
from tests.integration.assistant_helpers import into_assistant
from tests.integration.credential_helpers import cap_for, cron_cap
from tests.integration.test_chat_handler import chat_task
from tests.integration.worker_helpers import build_ctx

Answer = Callable[[httpx.Request], httpx.Response]


class OddBridge(FakeBridge):
    """指定的那种请求按 `answers` 里写的回，其余照常。"""

    def __init__(self) -> None:
        super().__init__()
        self.answers: dict[str, Answer] = {}

    def handle(self, request: httpx.Request) -> httpx.Response:
        if request.method in self.answers:
            self.requests.append((request.method, request.url.path, dict(request.headers)))
            return self.answers[request.method](request)
        return super().handle(request)

    def meta(self, **changes: Any) -> dict[str, Any]:
        """这张票据的说明（不含密钥），改掉几项。"""
        shown = {k: v for k, v in self.tickets[TICKET].items() if k != "value"} | changes
        return {k: v for k, v in shown.items() if v is not None}


@pytest.fixture
def odd(monkeypatch: pytest.MonkeyPatch) -> OddBridge:
    found = OddBridge()
    found.add(TICKET, SECRET)
    browser_bridge.install(monkeypatch, found)
    return found


def unreachable(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("connection refused", request=request)


def ok(data: Any) -> Answer:
    return lambda _: httpx.Response(200, json={"code": 0, "data": data})


async def nothing_opened(session: AsyncSession) -> None:
    assert await session.scalar(select(CredentialRequest)) is None
    assert await session.scalar(select(OutboxItem)) is None


# ---- 取密服务那边不对劲 ------------------------------------------------------


@pytest.mark.parametrize(
    ("case", "said"),
    [
        ("unreachable", "连不上取密服务（ConnectError）"),
        ("not_json", "取密服务的响应格式不对"),
        ("not_an_object", "取密服务的响应格式不对"),
        ("error_in_body", "取密服务的响应格式不对"),
        ("another_ticket", "取密服务的响应格式不对"),
        ("no_expiry", "取密服务的响应格式不对"),
        ("expiry_without_zone", "取密服务的响应格式不对"),
        ("no_length", "取密服务的响应格式不对"),
    ],
)
async def test_asking_says_what_is_wrong_with_the_secret_service(
    client: Any,
    app: Any,
    db_session: AsyncSession,
    business: Any,  # noqa: F811
    odd: OddBridge,
    case: str,
    said: str,
) -> None:
    answers: dict[str, Answer] = {
        "unreachable": unreachable,
        "not_json": lambda _: httpx.Response(200, text="<html>gateway</html>"),
        "not_an_object": lambda _: httpx.Response(200, json=["x"]),
        "error_in_body": lambda _: httpx.Response(200, json={"code": 7, "data": odd.meta()}),
        "another_ticket": ok(odd.meta(id="bsec_another0001")),
        "no_expiry": ok(odd.meta(expires_at=None)),
        "expiry_without_zone": ok(odd.meta(expires_at="2126-01-01T00:00:00")),
        "no_length": ok(odd.meta(length=None)),
    }
    odd.answers["GET"] = answers[case]
    bot, user, task = await seed(db_session, app)
    r = await client.post(URL, json=BODY, headers=headers(app, cap_for(bot, user, task)))
    assert r.status_code == 503, r.text
    assert "browser_secret_unavailable" in r.text and said in r.text
    await nothing_opened(db_session)


@pytest.mark.parametrize(
    "case", ["unreachable", "another_ticket", "no_value", "empty_value", "broke_down"]
)
async def test_a_failed_redemption_is_not_sent_and_says_so(
    client: Any,
    app: Any,
    db_session: AsyncSession,
    db_engine: Any,
    business: Any,  # noqa: F811
    odd: OddBridge,
    case: str,
) -> None:
    def broke_down(_: httpx.Request) -> httpx.Response:
        raise RuntimeError("bug")

    bot, user, task, row, _ = await open_card(client, app, db_session, platform="wecom")
    await login_existing(client, db_session, user)
    nonce = link_nonce((await session_form(db_session)).payload["markdown"])
    url = f"/api/me/credential-requests/{row.id}/confirm"
    assert (await client.post(url, json={"nonce": nonce})).status_code == 200
    answers: dict[str, Answer] = {
        "unreachable": unreachable,
        "another_ticket": ok(odd.meta(id="bsec_another0001") | {"value": "another-secret-1"}),
        "no_value": ok(odd.meta()),
        "empty_value": ok(odd.meta() | {"value": ""}),
        "broke_down": broke_down,
    }
    odd.answers["POST"] = answers[case]
    [job] = await jobs(db_session, discard=False)
    await run_job(db_session, db_engine, job)
    assert business.received == []
    await db_session.refresh(row)
    outcome = row.deliver["outcome"]
    assert outcome["maybe_sent"] is False and "没有提交" in outcome["brief"]
    said = await db_session.scalar(
        select(OutboxItem).where(OutboxItem.dedupe_key == f"credential-request:{row.id}:delivered")
    )
    assert said is not None and said.payload["markdown"].startswith("没有提交")
    if case == "broke_down":
        assert "平台准备请求时出错" in said.payload["markdown"]
    else:
        assert outcome["error"] == "browser_secret_unavailable"
        assert "取密服务暂时不可用" in said.payload["markdown"]
        told = cards.delivered_resume_text(row.deliver, "帮我设置")
        assert "secret.capture" in told and "不要重做" not in told
    # 票据可能还在取密服务那里：排上作废。
    [discard] = await jobs(db_session, discard=True)
    await run_job(db_session, db_engine, discard)
    assert odd.calls("DELETE") == [browser_bridge.PREFIX + TICKET]


@pytest.mark.parametrize(
    ("change", "said"),
    [
        # 取密服务自己没拦住别人的票据，平台再核对一遍。
        ({"owner": "someone"}, "不是当前对话的本人取到的"),
        ({"owner": None}, "不是当前对话的本人取到的"),
        ({"expires_at": "2026-01-01T00:00:00+00:00"}, "已过期"),
    ],
    ids=["someone_elses", "nobodys", "already_expired"],
)
async def test_a_ticket_that_cannot_be_used_opens_no_card(
    client: Any,
    app: Any,
    db_session: AsyncSession,
    business: Any,  # noqa: F811
    odd: OddBridge,
    change: dict[str, Any],
    said: str,
) -> None:
    odd.answers["GET"] = ok(odd.meta(**change))
    bot, user, task = await seed(db_session, app)
    r = await client.post(URL, json=BODY, headers=headers(app, cap_for(bot, user, task)))
    assert r.status_code == 422 and "browser_secret_gone" in r.text and said in r.text, r.text
    await nothing_opened(db_session)


# ---- 哪些场合不能用 ----------------------------------------------------------


async def test_a_scheduled_run_cannot_use_a_browser_secret(
    client: Any,
    app: Any,
    db_session: AsyncSession,
    business: Any,  # noqa: F811
    odd: OddBridge,
) -> None:
    bot, user, task = await seed(db_session, app)
    r = await client.post(URL, json=BODY, headers=headers(app, cron_cap(bot, user, task)))
    assert r.status_code == 422 and "定时任务里不能使用" in r.text
    assert odd.requests == []
    await nothing_opened(db_session)


@pytest.mark.usefixtures("assistant_master")
async def test_an_assistant_turn_without_its_owner_cannot_use_a_browser_secret(
    client: Any,
    app: Any,
    db_session: AsyncSession,
    business: Any,  # noqa: F811
    odd: OddBridge,
) -> None:
    bot, user, task = await seed(db_session, app)
    await into_assistant(db_session, bot, user)
    await keys.ensure_key(db_session, sealed.master(), user.id)
    turn = await tasks.enqueue(
        db_session,
        NewTask(
            bot_id=bot.id,
            kind=APPROVAL_RESULT_KIND,
            user_id=user.id,
            session_key=task.session_key,
            inbound_event_id=task.inbound_event_id,
            payload={"message": task.payload["message"]},
        ),
    )
    assert turn is not None
    turn.status = "running"
    await db_session.commit()
    r = await client.post(URL, json=BODY, headers=headers(app, cap_for(bot, user, turn)))
    # 告诉它该怎么办：等所有者回来亲自吩咐。
    assert r.status_code == 422 and "要等他在私聊里让你做" in r.text, r.text
    assert odd.requests == []
    await nothing_opened(db_session)


async def test_wecom_without_web_login_cannot_send_the_confirm_page(
    client: Any,
    app: Any,
    db_session: AsyncSession,
    business: Any,  # noqa: F811
    odd: OddBridge,
) -> None:
    bot, user, task = await seed(db_session, app, platform="wecom")
    login = await db_session.scalar(select(PlatformApp).where(PlatformApp.platform == "wecom"))
    assert login is not None
    login.enabled = False
    await db_session.commit()
    r = await client.post(URL, json=BODY, headers=headers(app, cap_for(bot, user, task)))
    assert r.status_code == 409 and "企业微信网页登录未配置" in r.text, r.text
    await nothing_opened(db_session)


@pytest.mark.parametrize("where", ["group", "private"])
async def test_a_group_only_learns_that_a_card_went_to_the_private_chat(
    client: Any,
    app: Any,
    db_session: AsyncSession,
    business: Any,  # noqa: F811
    odd: OddBridge,
    where: str,
) -> None:
    bot, user, task = await seed(db_session, app)
    if where == "group":
        await tasks.finish(db_session, task.id, status="succeeded")
        task = await chat_task(
            db_session, bot, "帮我设置", sender="owner_pid", chat_type="group", chat_id="oc_group"
        )
    r = await client.post(URL, json=BODY, headers=headers(app, cap_for(bot, user, task)))
    assert r.status_code == 202, r.text
    sent = list(await db_session.scalars(select(OutboxItem).order_by(OutboxItem.id)))
    # 确认卡只进私聊；群里只有一句提示，看不出是什么密钥、要交给谁。
    assert [item.target["chat_id"] for item in sent if "card" in item.payload] == ["oc_private"]
    others = [(item.target["chat_id"], item.payload) for item in sent if "card" not in item.payload]
    if where == "private":
        assert others == []
    else:
        assert others == [("oc_group", {"markdown": "已私信你一张确认卡，请在私聊里确认。"})]


# ---- 点确认时刚好过期 --------------------------------------------------------


@pytest.mark.parametrize("platform", ["feishu", "wecom"])
async def test_confirming_just_after_expiry_voids_the_ticket(
    client: Any,
    app: Any,
    db_session: AsyncSession,
    db_engine: Any,
    business: Any,  # noqa: F811
    odd: OddBridge,
    platform: str,
) -> None:
    bot, user, task, row, _ = await open_card(client, app, db_session, platform=platform)
    form = await session_form(db_session)
    # 看护还没来得及收，本人就点了。
    row.expires_at = utcnow() - timedelta(seconds=1)
    if platform == "feishu":
        form.status, form.payload = "sent", {**form.payload, "_feishu_message_id": "om_form"}
        await db_session.commit()
        job = await click(db_session, app, bot, row, "confirm")
        await CardActionHandler().run(build_ctx(db_engine, job))
        done = await db_session.get(Task, job.id, populate_existing=True)
        assert done is not None and done.result == {"card": "expired"}
        card = await db_session.scalar(select(OutboxItem).where(OutboxItem.kind == "card_update"))
        assert card is not None and "过期" in json.dumps(card.payload["card"], ensure_ascii=False)
    else:
        await db_session.commit()
        await login_existing(client, db_session, user)
        r = await client.post(
            f"/api/me/credential-requests/{row.id}/confirm",
            json={"nonce": link_nonce(form.payload["markdown"])},
        )
        assert r.status_code == 410 and "确认卡已过期" in r.text
    await db_session.refresh(row)
    assert row.status == "expired"
    # 不兑换、不投递，票据作废。
    assert await jobs(db_session, discard=False) == []
    [discard] = await jobs(db_session, discard=True)
    await run_job(db_session, db_engine, discard)
    assert odd.calls("DELETE") == [browser_bridge.PREFIX + TICKET] and not odd.calls("POST")
    assert business.received == []
