"""企微入站的兜底：外部应用的密文编号认不出人时照常回答；会话列表的序号过时不候。"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import select, update

from coreman.core.chat.identity import resolve_speaker
from coreman.core.chat.openuserid import SECRET_AAD, OpenUseridResolver
from coreman.core.crypto import Cipher
from coreman.core.db.models import (
    ChatSession,
    InteractionState,
    PlatformApp,
    Task,
    User,
    UserIdentity,
)
from coreman.core.db.session import make_session_factory
from coreman.core.i18n.messages import msg
from coreman.core.platforms import wecom
from coreman.runtime.worker.chat_handler import ChatTaskHandler
from tests.fakes.fake_relay import FakeRelay
from tests.fakes.fake_wecom_api import FakeWeComApi
from tests.integration.test_chat_handler import chat_task, run, stream_of
from tests.integration.test_session_switch import _log
from tests.integration.worker_helpers import MASTER, build_ctx, seed_bot

SEALED_ID = "wo" + "B" * 40
CONVERT = "/cgi-bin/batch/openuserid_to_userid"


@pytest.fixture(autouse=True)
def _fresh_token_cache() -> Iterator[None]:
    """企微令牌缓存是进程级的，用例之间清干净。"""
    wecom.clear_token_cache()
    yield
    wecom.clear_token_cache()


class FlakyWeComApi(FakeWeComApi):
    """换编号的接口可以按需出错：`fault` 是要抛的网络错误，或企微返回的错误码。"""

    fault: httpx.HTTPError | int | None = None

    def _handle(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == CONVERT and self.fault is not None:
            self.convert_calls += 1
            if isinstance(self.fault, int):
                return httpx.Response(200, json={"errcode": self.fault, "errmsg": "busy"})
            raise self.fault
        return super()._handle(request)


async def member(session, *, status="active") -> User:
    user = User(login_name="zhangsan", display_name="张三", status=status)
    session.add(user)
    await session.flush()
    session.add(UserIdentity(user_id=user.id, platform="wecom", platform_user_id="zs"))
    await session.commit()
    return user


async def login_app(session, *, secret: str | None = None) -> PlatformApp:
    app = PlatformApp(
        platform="wecom",
        name="demo-app",
        capabilities=["login"],
        corp_id="corp1",
        secret_enc=secret or Cipher(MASTER).encrypt("s3cret", SECRET_AAD),
    )
    session.add(app)
    await session.commit()
    return app


def resolver_of(engine, api, clock=None) -> OpenUseridResolver:
    return OpenUseridResolver(
        make_session_factory(engine),
        Cipher(MASTER),
        http=api.client(),
        **({"clock": clock} if clock else {}),
    )


async def sealed_id_of(session) -> str | None:
    return await session.scalar(select(UserIdentity.open_id))


FAULTS = [
    pytest.param(httpx.ConnectError("down"), id="network"),
    pytest.param(-1, id="api_error"),
]


@pytest.mark.parametrize("fault", [*FAULTS, pytest.param("secret", id="unreadable_secret")])
async def test_a_message_is_still_answered_when_its_sender_cannot_be_identified(
    db_engine, db_session, fault
):
    """认人这一步出错只当不认识，这一轮照常回答，不能让人收不到回复。"""
    bot, _, _ = await seed_bot(db_session)
    await member(db_session)
    await login_app(db_session, secret="not-a-ciphertext" if fault == "secret" else None)
    api = FlakyWeComApi({SEALED_ID: "zs"})
    api.fault = None if fault == "secret" else fault
    task = await chat_task(db_session, bot, "你好", sender=SEALED_ID)
    relay = FakeRelay("normal")
    ctx = build_ctx(
        db_engine,
        task,
        relay_client_factory=lambda _r: relay.client(),
        openuserid=resolver_of(db_engine, api),
    )
    await ChatTaskHandler().run(ctx)
    await ctx.chat_logs.drain(5)
    done = await db_session.get(Task, task.id, populate_existing=True)
    assert done.status == "succeeded", (done.error_code, done.error_message)
    assert len(relay.requests) == 1
    assert "你好，世界" in (await stream_of(db_session, task.id)).final_text
    assert await sealed_id_of(db_session) is None


@pytest.mark.parametrize("fault", FAULTS)
async def test_a_failed_lookup_is_not_repeated_until_it_cools_down(db_engine, db_session, fault):
    user = await member(db_session)
    await login_app(db_session)
    api = FlakyWeComApi({SEALED_ID: "zs"})
    api.fault = fault
    now = [1000.0]
    resolver = resolver_of(db_engine, api, clock=lambda: now[0])

    async def speaker():
        return await resolve_speaker(
            db_session, platform="wecom", platform_user_id=SEALED_ID, resolver=resolver
        )

    assert not (await speaker()).known and api.convert_calls == 1
    # 接口已经恢复，但刚失败过：几分钟内不再去问。
    api.fault = None
    now[0] += 299
    assert not (await speaker()).known and api.convert_calls == 1
    now[0] += 2
    assert (await speaker()).user_id == user.id and api.convert_calls == 2
    # 认出来就记在他名下，换个进程也不用再问。
    assert await sealed_id_of(db_session) == SEALED_ID


async def test_an_unreadable_app_secret_is_retried_after_it_is_saved_again(db_engine, db_session):
    user = await member(db_session)
    app = await login_app(db_session, secret="not-a-ciphertext")
    api = FlakyWeComApi({SEALED_ID: "zs"})
    now = [1000.0]
    resolver = resolver_of(db_engine, api, clock=lambda: now[0])
    assert await resolver.resolve(SEALED_ID) is None
    assert api.token_calls == 0 and api.convert_calls == 0
    app.secret_enc = Cipher(MASTER).encrypt("s3cret", SECRET_AAD)
    await db_session.commit()
    now[0] += 301
    speaker = await resolve_speaker(
        db_session, platform="wecom", platform_user_id=SEALED_ID, resolver=resolver
    )
    assert speaker.user_id == user.id


async def test_a_disabled_member_is_not_recognised_through_the_external_app(db_engine, db_session):
    """离职停用的人第一次从外部应用来：解得出编号也不认，更不把编号记到他名下。"""
    await member(db_session, status="disabled")
    await login_app(db_session)
    api = FlakyWeComApi({SEALED_ID: "zs"})
    speaker = await resolve_speaker(
        db_session,
        platform="wecom",
        platform_user_id=SEALED_ID,
        resolver=resolver_of(db_engine, api),
    )
    await db_session.commit()
    assert api.convert_calls == 1
    assert not speaker.known and (speaker.login_name, speaker.display_name) == (None, None)
    assert await sealed_id_of(db_session) is None


@pytest.mark.parametrize(
    ("waited", "switched"),
    [(timedelta(minutes=4), True), (timedelta(minutes=5, seconds=1), False)],
    ids=["within", "expired"],
)
async def test_a_session_number_only_counts_for_five_minutes(
    db_engine, db_session, waited, switched
):
    """列表发出五分钟后再回一个数字，多半是在回答别的问题：当普通消息，不换会话。"""
    bot, relay, _ = await seed_bot(db_session)
    now = datetime.now(UTC)
    old, newer = uuid.uuid4(), uuid.uuid4()
    db_session.add_all(
        [
            _log(bot, rs=old, at=now - timedelta(hours=2), text="上午的话题", relay_id=relay.id),
            _log(bot, rs=newer, at=now - timedelta(hours=1), text="刚才的话题", relay_id=relay.id),
        ]
    )
    await db_session.commit()
    fake = FakeRelay("normal")
    await run(db_engine, await chat_task(db_session, bot, "sessions"), fake)
    # 时间过去了 `waited`：到期时刻相应离现在更近。
    await db_session.execute(
        update(InteractionState).values(expires_at=InteractionState.expires_at - waited)
    )
    await db_session.commit()

    task = await chat_task(db_session, bot, "2")
    await run(db_engine, task, fake)
    text = (await stream_of(db_session, task.id)).final_text
    current = await db_session.get(ChatSession, (bot.id, "zs"), populate_existing=True)
    if switched:
        assert text == msg("session_switched", index=2, preview="上午的话题")
        assert fake.requests == [] and current.relay_session_id == old
        # 选过一次就作废：接着再发的数字是普通消息，留在刚切过去的会话里。
        await run(db_engine, await chat_task(db_session, bot, "1"), fake)
        assert [r["session_id"] for r in fake.requests] == [str(old)]
    else:
        assert len(fake.requests) == 1 and fake.requests[0]["session_id"] != str(old)
        assert current.relay_session_id != old and "上午的话题" not in text
