"""求助怎么收场：告诉收到过问题的人、催办、没人等了就结束并放行后面的、旧消息不算答案。

企业微信只在接口这一层换成假的：同事收到了哪几条消息，看的是真正发出去的请求。
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
import respx
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models import Escalation, OutboxItem, User, UserIdentity
from coreman.core.db.session import make_session_factory
from coreman.core.escalations import service
from coreman.runtime.scheduler.notifications import deliver_one
from tests.api.test_escalations import setup
from tests.unit.test_callback_crypto import encrypted_message

BASE = "/api/infra/escalations"
WECOM = "https://qyapi.weixin.qq.com/cgi-bin"


class Desk:
    """一位 AI 员工、几位同事，加上企业微信那一头。"""

    def __init__(self, client: Any, session: AsyncSession, engine: Any, seeded: Any) -> None:
        self.client, self.session = client, session
        self.factory = make_session_factory(engine)
        self.bot, self.recipient, self.app, self.cipher = seeded
        self.received: list[tuple[str, str]] = []
        self._replies = 0

    def wecom(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        self.received.append((body["touser"], body["text"]["content"]))
        return httpx.Response(200, json={"errcode": 0})

    async def ask(self, question: str, *to: str) -> dict[str, Any]:
        targets = [{"to_user_id": person} for person in to or ("recipient",)]
        body = {"bot_key": self.bot.bot_key, "targets": targets, "question": question}
        response = await self.client.post(BASE, json=body)
        assert response.status_code == 200, response.text
        return response.json()["data"]  # type: ignore[no-any-return]

    async def poll(self, asked: dict[str, Any]) -> dict[str, Any]:
        response = await self.client.get(f"{BASE}/{asked['escalation_id']}")
        assert response.status_code == 200, response.text
        return response.json()["data"]  # type: ignore[no-any-return]

    async def row(self, asked: dict[str, Any]) -> Escalation:
        found = await self.session.scalar(
            select(Escalation)
            .where(Escalation.escalation_id == asked["escalation_id"])
            .execution_options(populate_existing=True)
        )
        assert found is not None
        # 不占着这一行的快照：接口和看护都在各自的会话里改它。
        await self.session.commit()
        return found

    async def shift(self, asked: dict[str, Any], **values: Any) -> None:
        """把这条求助的时刻拨到想要的位置。"""
        await self.session.execute(
            update(Escalation)
            .where(Escalation.escalation_id == asked["escalation_id"])
            .values(**values)
        )
        await self.session.commit()

    async def deliver(self) -> list[tuple[str, str]]:
        """把排着的通知都发出去，返回这一次同事收到的。"""
        before = len(self.received)
        while await deliver_one(self.factory, self.cipher):
            pass
        return self.received[before:]

    async def tick(self) -> None:
        async with self.factory() as session:
            await service.tick(session, datetime.now(UTC))
            await session.commit()

    async def reply(self, text: str, at: datetime | None = None, sender: str = "recipient") -> None:
        """同事在应用里回了一句，企业微信回调过来；`at` 是他发这句话的时间（企微只给到秒）。"""
        self._replies += 1
        now = str(int(datetime.now(UTC).timestamp()))
        created = int((at or datetime.now(UTC)).timestamp())
        plain = (
            f"<xml><ToUserName>ww-test</ToUserName><AgentID>{self.app.app_id}</AgentID>"
            f"<FromUserName>{sender}</FromUserName><MsgType>text</MsgType>"
            f"<Content>{text}</Content><MsgId>m{self._replies}</MsgId>"
            f"<CreateTime>{created}</CreateTime></xml>"
        )
        encrypted, _ = encrypted_message(plain.encode())
        signature = hashlib.sha1(
            "".join(sorted(("token", now, "nonce", encrypted))).encode()
        ).hexdigest()
        response = await self.client.post(
            f"/api/callbacks/wecom/{self.app.id}",
            params={"msg_signature": signature, "timestamp": now, "nonce": "nonce"},
            content=f"<xml><Encrypt>{encrypted}</Encrypt></xml>",
        )
        assert response.status_code == 200, response.text


@pytest.fixture
async def desk(client: Any, db_session: AsyncSession, db_engine: Any) -> Any:
    found = Desk(client, db_session, db_engine, await setup(client, db_session))
    other = User(login_name="other", display_name="另一位同事")
    db_session.add(other)
    await db_session.flush()
    db_session.add(UserIdentity(user_id=other.id, platform="wecom", platform_user_id="other"))
    await db_session.commit()
    return found


@pytest.fixture(autouse=True)
def wecom_api(desk: Desk) -> Iterator[None]:
    with respx.mock(assert_all_called=False) as api:
        token = {"errcode": 0, "access_token": "t", "expires_in": 7200}
        api.get(f"{WECOM}/gettoken").mock(return_value=httpx.Response(200, json=token))
        api.post(f"{WECOM}/message/send").mock(side_effect=desk.wecom)
        yield


# ---- 结束时告诉收到过问题的人 ------------------------------------------------


async def test_colleagues_who_got_the_question_are_told_once_someone_else_answered(
    desk: Desk,
) -> None:
    await desk.ask("谁知道退货怎么走", "recipient", "other")
    assert {person for person, _ in await desk.deliver()} == {"recipient", "other"}
    await desk.reply("我来答")
    # 只告诉没答的那位不用再回；已经答了的不打扰。
    assert await desk.deliver() == [("other", "这条求助已取消，无需继续回复。")]


async def test_nobody_is_told_about_a_question_they_never_saw(desk: Desk) -> None:
    asked = await desk.ask("谁知道退货怎么走", "recipient")
    assert (await desk.client.post(f"{BASE}/{asked['group_id']}/cancel")).status_code == 200
    assert await desk.deliver() == []
    keys = set(await desk.session.scalars(select(OutboxItem.dedupe_key)))
    assert keys == {f"escalation:{asked['escalation_id']}:ask:0:0"}


@pytest.mark.parametrize(
    ("answered", "said"),
    [
        (True, "这条求助已结束。已保存你的回复。"),
        (False, "这条求助已结束。暂未收到回复，如有需要会重新联系。"),
    ],
)
async def test_the_closing_note_says_whether_an_answer_was_kept(
    desk: Desk, answered: bool, said: str
) -> None:
    asked = await desk.ask("库存还有多少")
    await desk.deliver()
    if answered:
        await desk.reply("还有三件")
    await desk.shift(asked, expires_at=datetime.now(UTC) - timedelta(seconds=1))
    assert (await desk.poll(asked))["status"] == "expired"
    assert await desk.deliver() == [("recipient", said)]


async def test_the_colleague_is_thanked_when_the_agent_is_done(desk: Desk) -> None:
    asked = await desk.ask("库存还有多少")
    await desk.deliver()
    await desk.reply("还有三件")
    done = await desk.client.post(f"{BASE}/{asked['group_id']}/resolve", json={})
    assert done.status_code == 200
    assert await desk.deliver() == [("recipient", "✅ 这条求助已处理，感谢你的帮助。")]


# ---- 旧消息不算这次的答案 ----------------------------------------------------


async def test_messages_sent_before_the_question_arrived_are_not_answers(desk: Desk) -> None:
    asked = await desk.ask("第二件事怎么办")
    await desk.deliver()
    now = datetime.now(UTC)
    # 90 秒前轮到这一问，30 秒前问题才送到他手里。
    await desk.shift(asked, activated_at=now - timedelta(seconds=90))
    await desk.session.execute(update(OutboxItem).values(sent_at=now - timedelta(seconds=30)))
    await desk.session.commit()
    # 上一件事迟到的回复，和问题还在路上时发的话。
    await desk.reply("第一件事选甲", now - timedelta(seconds=120))
    await desk.reply("稍等", now - timedelta(seconds=60))
    waiting = await desk.poll(asked)
    assert waiting["status"] == "pending" and waiting["replies"] == []
    await desk.reply("第二件事选乙", now - timedelta(seconds=10))
    answered = await desk.poll(asked)
    assert answered["status"] == "replied"
    assert [r["content"] for r in answered["replies"]] == ["第二件事选乙"]


async def test_an_answer_within_the_second_the_question_arrived_still_counts(desk: Desk) -> None:
    asked = await desk.ask("第二件事怎么办")
    await desk.deliver()
    # 企业微信的消息时间只到秒：同一秒里秒回的，时间看起来比送达还早。
    second = datetime.now(UTC).replace(microsecond=0) - timedelta(seconds=20)
    await desk.shift(asked, activated_at=second + timedelta(milliseconds=300))
    arrived = second + timedelta(milliseconds=600)
    await desk.session.execute(update(OutboxItem).values(sent_at=arrived))
    await desk.session.commit()
    await desk.reply("选乙", second + timedelta(milliseconds=900))
    assert [r["content"] for r in (await desk.poll(asked))["replies"]] == ["选乙"]


# ---- 催办 --------------------------------------------------------------------


async def test_a_silent_colleague_is_reminded_twice_and_no_more(desk: Desk) -> None:
    asked = await desk.ask("请确认收货地址")
    await desk.deliver()

    async def after(seconds: int) -> list[tuple[str, str]]:
        """激活后过了这么久时看护一轮，同事新收到了什么。"""
        await desk.shift(asked, activated_at=datetime.now(UTC) - timedelta(seconds=seconds))
        await desk.tick()
        return await desk.deliver()

    assert await after(470) == []
    [(_, first)] = await after(481)
    assert "仍在等待你的回复" in first and "请确认收货地址" in first
    assert await after(1490) == []
    [(person, last)] = await after(1501)
    assert person == "recipient" and "5 分钟后将超时" in last and "请确认收货地址" in last
    assert await after(1600) == []
    assert (await desk.poll(asked))["status"] == "pending"


async def test_a_colleague_who_already_answered_is_not_reminded(desk: Desk) -> None:
    asked = await desk.ask("请确认收货地址")
    await desk.deliver()
    await desk.reply("哪个地址")
    url = f"{BASE}/{asked['escalation_id']}/followup"
    assert (await desk.client.post(url, json={"question": "收货的那个"})).status_code == 200
    [(_, followup)] = await desk.deliver()
    assert "收货的那个" in followup
    # 又在等他了，但他已经搭过话：不能再拿最初的问题催。
    now = datetime.now(UTC)
    for seconds in (481, 1501):
        await desk.shift(asked, activated_at=now - timedelta(seconds=seconds))
        await desk.tick()
        assert await desk.deliver() == []
    assert (await desk.row(asked)).status == "pending"


# ---- 没人在等、送不到、积压太多 ----------------------------------------------


async def test_a_question_someone_keeps_asking_about_stays_open(desk: Desk) -> None:
    asked = await desk.ask("第一件事")
    await desk.deliver()
    await desk.shift(asked, last_polled_at=datetime.now(UTC) - timedelta(seconds=290))
    assert (await desk.poll(asked))["status"] == "pending"
    # 刚来查过一次，就重新算起：又过了 20 秒，离上次来查还远不到五分钟。
    async with desk.factory() as session:
        await service.tick(session, datetime.now(UTC) + timedelta(seconds=20))
        await session.commit()
    assert (await desk.row(asked)).status == "pending" and await desk.deliver() == []


@pytest.mark.parametrize("gone", ["asker_vanished", "time_is_up"])
async def test_the_watch_ends_a_dead_question_and_asks_the_next_one(desk: Desk, gone: str) -> None:
    first, second = await desk.ask("第一件事"), await desk.ask("第二件事")
    assert (first["status"], second["status"]) == ("pending", "queued")
    [(_, question)] = await desk.deliver()
    assert "第一件事" in question
    now = datetime.now(UTC)
    # 还有人在等的时候不动它。
    await desk.shift(first, last_polled_at=now - timedelta(seconds=280))
    await desk.tick()
    assert (await desk.row(first)).status == "pending" and await desk.deliver() == []
    if gone == "asker_vanished":
        # AI 进程中途没了：再也没人来查这一单。
        await desk.shift(first, last_polled_at=now - timedelta(seconds=301))
    else:
        await desk.shift(first, last_polled_at=now, expires_at=now)
    await desk.tick()
    ended = await desk.row(first)
    assert (ended.status, ended.resolution) == ("expired", "expired")
    assert (await desk.row(second)).status == "pending"
    told = [text for _, text in await desk.deliver()]
    assert told[0] == "这条求助已结束。暂未收到回复，如有需要会重新联系。"
    assert len(told) == 2 and "第二件事" in told[1]


async def test_a_queued_question_nobody_waits_for_is_never_asked(desk: Desk) -> None:
    first = await desk.ask("第一件事")
    abandoned, third = await desk.ask("没人等了的事"), await desk.ask("第三件事")
    await desk.deliver()
    await desk.shift(abandoned, last_polled_at=datetime.now(UTC) - timedelta(seconds=301))
    assert (await desk.client.post(f"{BASE}/{first['group_id']}/cancel")).status_code == 200
    skipped = await desk.row(abandoned)
    assert (skipped.status, skipped.activated_at) == ("expired", None)
    assert (await desk.row(third)).status == "pending"
    texts = [text for _, text in await desk.deliver()]
    assert any("第三件事" in text for text in texts)
    assert not any("没人等了的事" in text for text in texts)


async def test_a_followup_that_cannot_reach_the_colleague_ends_the_question(desk: Desk) -> None:
    asked = await desk.ask("库存还有多少")
    await desk.deliver()
    await desk.reply("你问的是哪个仓")
    # 他换了平台账号：追问按原来的账号送不出去。
    await desk.session.execute(
        update(UserIdentity)
        .where(UserIdentity.user_id == desk.recipient.id)
        .values(platform_user_id="recipient-rebound")
    )
    await desk.session.commit()
    waiting = await desk.ask("第二件事", "recipient-rebound")
    assert waiting["status"] == "queued"
    response = await desk.client.post(
        f"{BASE}/{asked['escalation_id']}/followup", json={"question": "一号仓"}
    )
    assert response.status_code == 200 and response.json()["data"]["status"] == "cancelled"
    found = await desk.poll(asked)
    assert found["status"] == "cancelled" and found["delivery_failed"] is True
    assert found["failure_reason"] == service.NOTIFICATION_UNAVAILABLE
    # 这一件不再打扰他；后面排着的那件马上轮到。
    [(person, text)] = await desk.deliver()
    assert person == "recipient-rebound" and "第二件事" in text


async def test_one_person_can_only_have_fifty_open_questions(desk: Desk) -> None:
    first = await desk.ask("第一件事")
    template = await desk.row(first)
    copied = {
        column.key: getattr(template, column.key)
        for column in Escalation.__table__.columns
        if column.key not in ("id", "escalation_id", "group_id", "status")
    }

    def another(n: int, status: str) -> Escalation:
        return Escalation(**copied, escalation_id=f"e{n}", group_id=f"g{n}", status=status)

    # 连同第一件事一共 49 件没结束的；已经结束的不算。
    desk.session.add_all([another(n, "queued") for n in range(48)])
    desk.session.add_all([another(n, "completed") for n in range(100, 110)])
    await desk.session.commit()
    assert (await desk.ask("第五十件"))["status"] == "queued"
    count = select(func.count()).select_from(Escalation)
    before = await desk.session.scalar(count)
    body = {"bot_key": desk.bot.bot_key, "to_user_id": "recipient", "question": "第五十一件"}
    refused = await desk.client.post(BASE, json=body)
    assert refused.status_code == 429 and "待处理求助过多" in refused.text
    assert await desk.session.scalar(count) == before
    # 只限这一位，问别人不受影响。
    assert (await desk.ask("第五十一件", "other"))["status"] == "pending"
