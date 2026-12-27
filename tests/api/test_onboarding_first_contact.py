"""首次上手的最后一步：第一条回复算不算送达，以及扫码人首次私聊时真的去飞书查他是谁。"""

import asyncio
import json

import httpx
from sqlalchemy import select

from coreman.core import onboarding_claim
from coreman.core.bus import outbox
from coreman.core.db.models import FeishuDelivery, User, UserIdentity
from coreman.core.db.session import make_session_factory
from coreman.core.settings_store import SettingsStore
from tests.api.test_onboarding import _feishu_turn, _status
from tests.integration.test_onboarding_claim import _event, _setup


async def test_reply_sent_as_plain_text_completes_the_first_message(admin_client, db_session):
    bot, task_id = await _feishu_turn(db_session)
    db_session.add(FeishuDelivery(task_id=task_id, failures=6, fallback=True, last_error="x"))

    async def text_reply(key, task):
        item = await outbox.add(
            db_session,
            bot_id=bot.id,
            platform="feishu",
            kind="send",
            dedupe_key=key,
            target={"chat_id": "oc1"},
            payload={"markdown": "answer", "_typing_task_id": task},
        )
        await db_session.commit()
        return item.id

    async def step():
        return (await _status(admin_client))["steps"]["first_message"]

    # 别的回合改发的文本送到了，不算这一轮的。
    await outbox.mark_sent(db_session, await text_reply("other", task_id + 1))
    mine = await text_reply("final", task_id)
    # 回答长时拆成几条：有一条送到，用户就收到回复了。
    await outbox.fail(db_session, await text_reply("rest", task_id), "timeout")
    assert not (await step())["done"]
    await outbox.mark_sent(db_session, mine)
    await db_session.commit()
    done = await step()
    assert done["done"]
    assert done["last"]["delivery"] == {"state": "delivered", "error": None}


async def _claim(db_session, db_engine, bot, cipher):
    """与线上一样不传 `fetch`：用这个员工自己的应用去飞书查人。"""
    factory = make_session_factory(db_engine)
    return await onboarding_claim.claim_owner(
        db_session,
        bot=bot,
        inbound=_event(bot),
        chat_type="single",
        store=SettingsStore(factory),
        cipher=cipher,
        factory=factory,
    )


async def test_owner_is_looked_up_with_the_bots_own_app(db_session, db_engine, monkeypatch):
    seen = []

    async def feishu(self, request):
        seen.append((request.method, request.url.host, request.url.path))
        if request.url.path == "/open-apis/auth/v3/tenant_access_token/internal":
            if json.loads(request.content) != {"app_id": "cli_a", "app_secret": "secret"}:
                return httpx.Response(200, json={"code": 10014, "msg": "app secret invalid"})
            return httpx.Response(
                200, json={"code": 0, "tenant_access_token": "t-demo", "expire": 7200}
            )
        assert request.headers["Authorization"] == "Bearer t-demo"
        assert request.url.params["user_id_type"] == "user_id"
        user = {
            "user_id": "u_owner",
            "open_id": "ou_owner",
            "union_id": "on_owner",
            "name": "张三",
            "enterprise_email": "zhangsan@example.com",
            "department_ids": [],
            "status": {"is_frozen": False, "is_resigned": False},
        }
        return httpx.Response(200, json={"code": 0, "data": {"user": user}})

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", feishu)
    _, bot, cipher = await _setup(db_session)
    assert await _claim(db_session, db_engine, bot, cipher)
    # 这轮对话后面失败回滚，认领也得留下。
    await db_session.rollback()
    owner = await db_session.scalar(
        select(User)
        .join(UserIdentity, UserIdentity.user_id == User.id)
        .where(UserIdentity.platform_user_id == "u_owner")
    )
    assert owner.role == "platform_admin" and owner.display_name == "张三"
    assert owner.email == "zhangsan@example.com"
    await db_session.refresh(bot)
    assert bot.created_by == owner.id
    assert seen == [
        ("POST", "open.feishu.cn", "/open-apis/auth/v3/tenant_access_token/internal"),
        ("GET", "open.feishu.cn", "/open-apis/contact/v3/users/u_owner"),
    ]


async def test_owner_lookup_that_hangs_does_not_hold_up_the_chat(
    db_session, db_engine, monkeypatch
):
    async def hang(self, request):
        await asyncio.Event().wait()

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", hang)
    monkeypatch.setattr(onboarding_claim, "LOOKUP_TIMEOUT", 0.05)
    _, bot, cipher = await _setup(db_session)
    async with asyncio.timeout(5):
        assert not await _claim(db_session, db_engine, bot, cipher)
    assert await db_session.scalar(select(UserIdentity)) is None
