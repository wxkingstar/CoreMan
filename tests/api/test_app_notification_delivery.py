"""应用通知从出站箱真正发到企业微信：发对人、发送前复核不误拦、也不放过已经作废的。

只替换企业微信的 HTTP 接口；入队、复核、发送客户端都走真实代码。
"""

import hashlib
import json
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
import respx
from sqlalchemy import delete, select, update

from coreman.core.bus import tasks
from coreman.core.crypto import Cipher
from coreman.core.db.models import (
    Escalation,
    OutboxItem,
    PlatformApp,
    SkillApproval,
    User,
    UserIdentity,
)
from coreman.core.db.session import make_session_factory
from coreman.core.escalations import media_recovery, service
from coreman.core.i18n.messages import msg
from coreman.core.observability.alerts import observe
from coreman.core.platforms.wecom import BASE_URL, clear_token_cache
from coreman.runtime.scheduler.notifications import deliver_one
from tests.api import test_bot_skills as skills
from tests.api import test_escalations as escalations
from tests.api.conftest import login_existing
from tests.api.test_infra_actions import signed
from tests.api.test_infra_notify import setup_recipient
from tests.integration.test_cron_handler import claim
from tests.integration.worker_helpers import MASTER
from tests.unit.test_callback_crypto import encrypted_message

ALERTS = "/api/admin/alert-settings"
NOTIFY = "/api/infra/notify/user"
ESCALATIONS = "/api/infra/escalations"


class WeComApi:
    """假的企业微信：令牌里带着凭证，收到的消息据此认得出是哪个应用发的。"""

    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []
        self.answers: list[dict[str, Any]] = []

    def token(self, request: httpx.Request) -> httpx.Response:
        query = request.url.params
        token = f"{query['corpid']}/{query['corpsecret']}"
        return httpx.Response(200, json={"access_token": token, "expires_in": 7200})

    def message(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        answer = self.answers.pop(0) if self.answers else {"errcode": 0}
        if answer == {"errcode": 0}:
            text = body[body["msgtype"]]["content"]
            self.sent.append(
                {
                    "token": request.url.params["access_token"],
                    "to": body["touser"],
                    "agent": body["agentid"],
                    "type": body["msgtype"],
                    "text": text,
                }
            )
        return httpx.Response(200, json=answer)

    @property
    def texts(self) -> list[str]:
        return [item["text"] for item in self.sent]


@pytest.fixture
def wecom() -> Iterator[WeComApi]:
    api = WeComApi()
    clear_token_cache()
    with respx.mock(base_url=BASE_URL, assert_all_called=False) as router:
        router.get("/cgi-bin/gettoken").mock(side_effect=api.token)
        router.post("/cgi-bin/message/send").mock(side_effect=api.message)
        yield api
    clear_token_cache()


async def drain(db_engine: Any) -> None:
    """把当前能投递的都投递完；失败的会退避到以后，不会在这里打转。"""
    factory = make_session_factory(db_engine)
    while await deliver_one(factory, Cipher(MASTER)):
        pass


async def only_item(session: Any) -> OutboxItem:
    return (
        await session.execute(select(OutboxItem).execution_options(populate_existing=True))
    ).scalar_one()


async def outcomes(session: Any, key: str) -> dict[str, tuple[str, str | None]]:
    """按 target 里的某个字段看每条通知的结局。"""
    rows = await session.scalars(
        select(OutboxItem).order_by(OutboxItem.id).execution_options(populate_existing=True)
    )
    return {str(row.target[key]): (row.status, row.last_error) for row in rows}


# ---- 企业微信应用通知 ---------------------------------------------------------------------


async def notify(client: httpx.AsyncClient, secret: str, **extra: Any) -> None:
    body = {"wework_user_id": "recipient", "content": "**提醒**：请处理", **extra}
    response = await client.post(NOTIFY, json=body, headers=signed(NOTIFY, body, secret))
    assert response.status_code == 200, response.text


@pytest.mark.parametrize("msgtype", ["text", "markdown"])
async def test_wecom_notification_reaches_the_bound_account(
    client, db_session, db_engine, wecom, msgtype
) -> None:
    _, secret, _ = await setup_recipient(client, db_session)
    await notify(client, secret, msgtype=msgtype)
    await drain(db_engine)
    assert wecom.sent == [
        {
            "token": "ww1/synthetic-secret",
            "to": "recipient",
            "agent": 1000001,
            "type": msgtype,
            "text": "**提醒**：请处理",
        }
    ]
    item = await only_item(db_session)
    assert item.status == "sent" and item.sent_at and item.last_error is None


@pytest.mark.parametrize("refused", ["invaliduser", "unlicenseduser"])
async def test_recipient_outside_the_app_scope_is_not_reported_as_sent(
    client, db_session, db_engine, wecom, refused
) -> None:
    _, secret, _ = await setup_recipient(client, db_session)
    await notify(client, secret)
    wecom.answers = [{"errcode": 0, refused: "recipient"}]
    await drain(db_engine)
    item = await only_item(db_session)
    assert wecom.sent == [] and item.status == "pending" and "-3" in item.last_error


@pytest.mark.parametrize("change", [{"corp_id": None}, {"app_id": None}, {"app_id": "cli_test"}])
async def test_incomplete_app_settings_fail_with_a_reason(
    client, db_session, db_engine, wecom, change
) -> None:
    _, secret, _ = await setup_recipient(client, db_session)
    await notify(client, secret)
    await db_session.execute(update(PlatformApp).values(**change))
    await db_session.commit()
    await drain(db_engine)
    item = await only_item(db_session)
    assert wecom.sent == [] and item.status == "pending"
    assert item.last_error == "通知应用配置不完整或平台未支持"


@pytest.mark.parametrize(
    "off,on", [({"enabled": False}, {"enabled": True}), ({"capabilities": ["login"]}, None)]
)
async def test_app_turned_off_after_queueing_stops_sending(
    client, db_session, db_engine, wecom, off, on
) -> None:
    _, secret, _ = await setup_recipient(client, db_session)
    await notify(client, secret)
    await db_session.execute(update(PlatformApp).values(**off))
    await db_session.commit()
    await drain(db_engine)
    item = await only_item(db_session)
    assert wecom.sent == [] and (item.status, item.attempts) == ("pending", 1)
    assert item.last_error == "通知应用已停用或撤销通知能力"
    # 重新打开之后，排队的那条在下一次重试时发出去。
    await db_session.execute(update(PlatformApp).values(**(on or {"capabilities": ["notify"]})))
    item.not_before = datetime.now(UTC) - timedelta(seconds=1)
    await db_session.commit()
    await drain(db_engine)
    assert [message["to"] for message in wecom.sent] == ["recipient"]


async def test_rebound_recipient_gets_nothing_on_either_account(
    client, db_session, db_engine, wecom
) -> None:
    user, secret, _ = await setup_recipient(client, db_session)
    await notify(client, secret)
    # 排队期间换绑：内容是写给原来那个账号的，新旧账号都不能收到。
    await db_session.execute(
        update(UserIdentity)
        .where(UserIdentity.user_id == user.id)
        .values(platform_user_id="recipient-new")
    )
    # 别的平台上恰好同名的账号，不能当成原来的绑定还在。
    db_session.add(UserIdentity(user_id=user.id, platform="feishu", platform_user_id="recipient"))
    await db_session.commit()
    await drain(db_engine)
    item = await only_item(db_session)
    assert wecom.sent == [] and item.status == "pending"
    assert item.last_error == "接收用户绑定已变更"


# ---- 告警 ---------------------------------------------------------------------------------


async def watch_alerts(client: httpx.AsyncClient, session: Any) -> tuple[User, PlatformApp]:
    user, _, _ = await setup_recipient(client, session)
    app = await session.scalar(select(PlatformApp))
    body = {"channels": [{"platform_app_id": str(app.id), "user_id": str(user.id)}]}
    result = await client.put(ALERTS, json=body, headers={"If-Match": '"0"'})
    assert result.status_code == 200, result.text
    return user, app


async def outbox_alert(session: Any, active: bool) -> None:
    assert await observe(session, "outbox", active, "alert_outbox", datetime.now(UTC))
    await session.commit()


async def alert_items(session: Any) -> list[tuple[int, bool, str]]:
    rows = await session.scalars(
        select(OutboxItem).order_by(OutboxItem.id).execution_options(populate_existing=True)
    )
    return [
        (row.target["alert_generation"], row.target["alert_recovered"], row.status) for row in rows
    ]


FIRING = f"{msg('alert_firing')}\n{msg('alert_outbox')}"
RECOVERED = f"{msg('alert_recovered')}\n{msg('alert_outbox')}"


@pytest.mark.parametrize("role", ["platform_admin", "ai_committee"])
async def test_alert_and_its_recovery_reach_the_receiver(
    client, db_session, db_engine, wecom, role
) -> None:
    user, _ = await watch_alerts(client, db_session)
    user.role = role
    await db_session.commit()
    await outbox_alert(db_session, True)
    await drain(db_engine)
    assert wecom.texts == [FIRING] and wecom.sent[0]["to"] == "recipient"
    await outbox_alert(db_session, False)
    await drain(db_engine)
    assert wecom.texts == [FIRING, RECOVERED]
    # 又出一次：新的一次事件照样通知，不会被当成旧的。
    await outbox_alert(db_session, True)
    await drain(db_engine)
    assert wecom.texts == [FIRING, RECOVERED, FIRING]
    assert await alert_items(db_session) == [
        (1, False, "sent"),
        (1, True, "sent"),
        (2, False, "sent"),
    ]


async def test_queued_alert_is_dropped_once_it_recovered(
    client, db_session, db_engine, wecom
) -> None:
    await watch_alerts(client, db_session)
    await outbox_alert(db_session, True)
    await outbox_alert(db_session, False)
    await drain(db_engine)
    # 已经好了还发「正在告警」只会让人白跑一趟。
    assert wecom.texts == [RECOVERED]
    assert await alert_items(db_session) == [(1, False, "skipped"), (1, True, "sent")]


async def test_only_the_current_incident_is_sent(client, db_session, db_engine, wecom) -> None:
    await watch_alerts(client, db_session)
    for active in (True, False, True):
        await outbox_alert(db_session, active)
    await drain(db_engine)
    assert wecom.texts == [FIRING]
    assert await alert_items(db_session) == [
        (1, False, "skipped"),
        (1, True, "skipped"),
        (2, False, "sent"),
    ]


async def test_alert_stops_for_a_receiver_who_is_no_longer_an_admin(
    client, db_session, db_engine, wecom
) -> None:
    user, _ = await watch_alerts(client, db_session)
    await outbox_alert(db_session, True)
    user.role = "member"
    await db_session.commit()
    await drain(db_engine)
    assert wecom.sent == [] and await alert_items(db_session) == [(1, False, "skipped")]


async def test_alert_stops_for_a_receiver_removed_from_the_settings(
    client, db_session, db_engine, wecom
) -> None:
    await watch_alerts(client, db_session)
    await outbox_alert(db_session, True)
    result = await client.put(ALERTS, json={"channels": []}, headers={"If-Match": '"1"'})
    assert result.status_code == 200, result.text
    await drain(db_engine)
    assert wecom.sent == [] and await alert_items(db_session) == [(1, False, "skipped")]


# ---- 求助 ---------------------------------------------------------------------------------

QUESTION = "请确认本月结算口径"


async def ask(client: httpx.AsyncClient, session: Any, question: str = QUESTION) -> Any:
    bot, _, app, _ = await escalations.setup(client, session)
    response = await client.post(
        ESCALATIONS,
        json={"bot_key": bot.bot_key, "to_user_id": "recipient", "question": question},
    )
    assert response.status_code == 200, response.text
    assert response.json()["data"]["status"] == "pending"
    return app


async def current(session: Any) -> Escalation:
    return (
        await session.execute(select(Escalation).execution_options(populate_existing=True))
    ).scalar_one()


async def advance(session: Any, seconds: int, *, polled: bool = True) -> None:
    """提问已经过去 seconds 秒（发起方是否还在等由 polled 决定），看护跑一轮。"""
    row, now = await current(session), datetime.now(UTC)
    row.activated_at = now - timedelta(seconds=seconds)
    row.last_polled_at = now if polled else now - timedelta(seconds=301)
    await session.flush()
    assert await service.tick(session, now) == 1
    await session.commit()


async def reply(client: httpx.AsyncClient, app: Any, content: str = "看到了") -> None:
    query, raw = escalations.callback_body(app, content=content)
    path = f"/api/callbacks/wecom/{app.id}"
    response = await client.post(path, params=query, content=raw)
    assert response.status_code == 200 and response.text == "success", response.text


async def test_waiting_recipient_is_nudged_twice(client, db_session, db_engine, wecom) -> None:
    await ask(client, db_session)
    await drain(db_engine)
    await advance(db_session, 481)
    await drain(db_engine)
    await advance(db_session, 1501)
    await drain(db_engine)
    first, nudge, final = wecom.sent
    assert {m["to"] for m in wecom.sent} == {"recipient"} and "发来求助" in first["text"]
    hint = msg("esc_direct_reply")
    assert nudge["text"] == msg("esc_nudge", question=QUESTION, reply_hint=hint)
    assert final["text"] == msg("esc_nudge_final", question=QUESTION, reply_hint=hint)
    assert set((await outcomes(db_session, "escalation_phase")).values()) == {("sent", None)}


STALE_NUDGE = ("skipped", "催办状态已失效")
OVER = ("skipped", "求助已结束、收到回复或进入下一轮")


@pytest.mark.parametrize("seconds,phase", [(481, "nudge1"), (1501, "nudge2")])
async def test_nudge_waits_for_the_question_itself(
    client, db_session, db_engine, wecom, seconds, phase
) -> None:
    await ask(client, db_session)
    wecom.answers = [{"errcode": 50001, "errmsg": "busy"}]
    await drain(db_engine)
    question = await only_item(db_session)
    question.not_before = datetime.now(UTC) + timedelta(hours=1)
    await advance(db_session, seconds)
    await drain(db_engine)
    # 问题都还没送到，先收到一句「仍在等待你的回复」会让人摸不着头脑。
    assert wecom.sent == []
    assert (await outcomes(db_session, "escalation_phase"))[phase] == STALE_NUDGE


async def test_late_first_nudge_gives_way_to_the_final_one(
    client, db_session, db_engine, wecom
) -> None:
    await ask(client, db_session)
    await drain(db_engine)
    await advance(db_session, 481)
    await advance(db_session, 1501)
    await drain(db_engine)
    results = await outcomes(db_session, "escalation_phase")
    assert results["nudge1"] == STALE_NUDGE and results["nudge2"] == ("sent", None)
    assert len(wecom.sent) == 2 and "5 分钟后将超时" in wecom.texts[1]


async def test_answered_recipient_is_not_nudged(client, db_session, db_engine, wecom) -> None:
    app = await ask(client, db_session)
    await drain(db_engine)
    await advance(db_session, 481)
    await reply(client, app)
    await drain(db_engine)
    assert len(wecom.sent) == 1
    assert (await outcomes(db_session, "escalation_phase"))["nudge1"] == OVER


@pytest.mark.parametrize("then", ["reply", "followup", "abandoned", "deleted"])
async def test_rest_of_a_long_question_is_dropped_when_outdated(
    client, db_session, db_engine, wecom, then
) -> None:
    # 长问题分两条发；第一条到了之后情况变了，第二条就不该再发。
    app = await ask(client, db_session, "口径" * 500)
    assert await deliver_one(make_session_factory(db_engine), Cipher(MASTER))
    row = await current(db_session)
    identity = row.escalation_id
    if then == "abandoned":
        row.last_polled_at = datetime.now(UTC) - timedelta(seconds=301)
        await db_session.commit()
    elif then == "deleted":
        await db_session.execute(delete(Escalation))
        await db_session.commit()
    else:
        await reply(client, app)
        if then == "followup":
            response = await client.post(
                f"{ESCALATIONS}/{identity}/followup", json={"question": "哪个月开始"}
            )
            assert response.status_code == 200, response.text
    await drain(db_engine)
    rest = await db_session.scalar(
        select(OutboxItem)
        .where(OutboxItem.dedupe_key == f"escalation:{identity}:ask:0:1")
        .execution_options(populate_existing=True)
    )
    expected = ("skipped", "求助记录不存在") if then == "deleted" else OVER
    assert (rest.status, rest.last_error) == expected
    assert len(wecom.sent) == (2 if then == "followup" else 1)
    if then == "followup":
        assert "哪个月开始" in wecom.texts[1]


@pytest.mark.parametrize(
    "ending,phase,text",
    [
        ("done", "completed", "esc_completed"),
        ("cancel", "cancelled", "esc_cancelled"),
        ("abandoned", "expired", "esc_expired_empty"),
        ("abandoned_after_reply", "expired", "esc_expired_replied"),
    ],
)
async def test_recipient_is_told_how_the_request_ended(
    client, db_session, db_engine, wecom, ending, phase, text
) -> None:
    app = await ask(client, db_session)
    await drain(db_engine)
    if ending == "done":
        await reply(client, app, "已处理")
    elif ending == "cancel":
        identity = (await current(db_session)).escalation_id
        response = await client.post(f"{ESCALATIONS}/{identity}/cancel")
        assert response.status_code == 200, response.text
    else:
        if ending == "abandoned_after_reply":
            await reply(client, app)
        await advance(db_session, 60, polled=False)
    await drain(db_engine)
    assert (await current(db_session)).status == phase
    assert wecom.texts[1:] == [msg(text)] and wecom.sent[1]["to"] == "recipient"
    assert (await outcomes(db_session, "escalation_phase"))[phase] == ("sent", None)


async def test_ending_notice_must_match_the_actual_ending(
    client, db_session, db_engine, wecom
) -> None:
    await ask(client, db_session)
    await drain(db_engine)
    await advance(db_session, 60, polled=False)
    row = await current(db_session)
    row.status, row.resolution = "completed", "observed"
    await db_session.commit()
    await drain(db_engine)
    # 说「已结束、没收到回复」和实际的「已处理」对不上，宁可不发。
    assert len(wecom.sent) == 1
    assert (await outcomes(db_session, "escalation_phase"))["expired"][0] == "skipped"


async def send_file(client: httpx.AsyncClient, app: Any) -> None:
    now = str(int(datetime.now(UTC).timestamp()))
    encrypted, _ = encrypted_message(
        f"<xml><ToUserName>ww-test</ToUserName><AgentID>{app.app_id}</AgentID>"
        "<FromUserName>recipient</FromUserName><MsgType>file</MsgType><MediaId>media-1</MediaId>"
        f"<MsgId>file-1</MsgId><CreateTime>{now}</CreateTime></xml>".encode()
    )
    signature = hashlib.sha1("".join(sorted(("token", now, "nonce", encrypted))).encode())
    response = await client.post(
        f"/api/callbacks/wecom/{app.id}",
        params={"msg_signature": signature.hexdigest(), "timestamp": now, "nonce": "nonce"},
        content=f"<xml><Encrypt>{encrypted}</Encrypt></xml>",
    )
    assert response.status_code == 200, response.text


@pytest.mark.parametrize("then", ["waiting", "cancelled", "abandoned"])
async def test_failed_attachment_is_reported_while_still_waiting(
    client, db_session, db_engine, wecom, then
) -> None:
    app = await ask(client, db_session)
    await drain(db_engine)
    await send_file(client, app)
    task = await claim(db_session)
    await tasks.finish(db_session, task.id, status="failed", error_code="worker_lost")
    assert await media_recovery.recover(db_session, datetime.now(UTC)) == 1
    row = await current(db_session)
    if then == "abandoned":
        row.last_polled_at = datetime.now(UTC) - timedelta(seconds=301)
    await db_session.commit()
    if then == "cancelled":
        response = await client.post(f"{ESCALATIONS}/{row.escalation_id}/cancel")
        assert response.status_code == 200, response.text
    await drain(db_engine)
    result = (await outcomes(db_session, "escalation_phase"))[f"media_failed_{task.id}"]
    if then == "waiting":
        # 对方以为文件已经交了：不告诉他，两边会一直等下去。
        assert wecom.texts[1:] == [msg("esc_media_interrupted")] and result == ("sent", None)
    else:
        assert msg("esc_media_interrupted") not in wecom.texts
        assert result == ("skipped", "求助已结束")


# ---- 技能审批 -----------------------------------------------------------------------------


async def committee(session: Any, name: str, **values: Any) -> User:
    user = User(login_name=name, display_name=name, source="sync", role="ai_committee")
    for key, value in values.items():
        setattr(user, key, value)
    session.add(user)
    await session.flush()
    session.add(UserIdentity(user_id=user.id, platform="wecom", platform_user_id=f"wx-{name}"))
    return user


async def request_skill(client: httpx.AsyncClient, session: Any) -> tuple[str, list[User]]:
    bot, skill, cipher = await skills.prepare(client, session, internal=True)
    reviewers = [await committee(session, "alice"), await committee(session, "bob")]
    # 已停用的委员、普通成员都没有审批权，不打扰。
    await committee(session, "left", status="disabled")
    await committee(session, "member", role="member")
    # 委员同时绑了别的平台：只按机器人所在平台通知一次。
    session.add(
        UserIdentity(user_id=reviewers[0].id, platform="feishu", platform_user_id="fs-alice")
    )
    session.add(
        PlatformApp(
            platform="wecom",
            name="Notify",
            capabilities=["notify"],
            corp_id="ww1",
            app_id="1000001",
            secret_enc=cipher.encrypt("synthetic-secret", "platform_apps.secret_enc"),
        )
    )
    await session.commit()
    response = await client.post(
        f"/api/admin/bots/{bot.id}/skills/{skill.id}/install",
        json={"selected_env_groups": ["erp"], "user_env_vars": {"API_KEY": "synthetic"}},
    )
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["notifications_queued"] == 2
    return data["approval"]["id"], reviewers


async def test_every_reviewer_hears_about_a_pending_skill(
    client, db_session, db_engine, wecom
) -> None:
    await request_skill(client, db_session)
    await drain(db_engine)
    assert sorted(message["to"] for message in wecom.sent) == ["wx-alice", "wx-bob"]
    for text in wecom.texts:
        assert "机器人：销售" in text and "技能：query" in text and "审批" in text
        assert "synthetic" not in text


async def test_reviewed_skill_no_longer_notifies(client, db_session, db_engine, wecom) -> None:
    approval_id, reviewers = await request_skill(client, db_session)
    await login_existing(client, db_session, reviewers[0])
    response = await client.post(
        f"/api/admin/skill-approvals/{approval_id}/review",
        json={"decision": "approve", "approved_databases": ["erp"]},
        headers={"If-Match": "1"},
    )
    assert response.status_code == 200, response.text
    await drain(db_engine)
    assert (await db_session.scalar(select(SkillApproval.status))) == "approved"
    assert wecom.sent == []
    results = await outcomes(db_session, "platform_user_id")
    assert results == dict.fromkeys(
        ("wx-alice", "wx-bob"), ("skipped", "技能审批已处理或审核权限已变更")
    )


async def test_former_reviewer_is_left_out(client, db_session, db_engine, wecom) -> None:
    _, reviewers = await request_skill(client, db_session)
    reviewers[0].role = "member"
    await db_session.commit()
    await drain(db_engine)
    assert [message["to"] for message in wecom.sent] == ["wx-bob"]
    results = await outcomes(db_session, "platform_user_id")
    assert results["wx-alice"][0] == "skipped" and results["wx-bob"] == ("sent", None)
