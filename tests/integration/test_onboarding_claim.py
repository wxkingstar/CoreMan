import pytest
from sqlalchemy import select

from coreman.core.bots.secrets import CREDENTIALS_AAD, encrypt_json
from coreman.core.contacts.types import DirectoryUser
from coreman.core.db.models import AuditLog, InboundEvent
from coreman.core.db.models.account import User, UserIdentity
from coreman.core.db.models.feishu_apps import FeishuAppRegistration
from coreman.core.db.session import make_session_factory
from coreman.core.onboarding_claim import claim_owner
from coreman.core.platforms.feishu import FeishuError
from coreman.core.settings_store import SettingsStore
from coreman.core.timeutils import utcnow
from tests.integration.worker_helpers import seed_bot


@pytest.fixture
def factory(db_engine):
    return make_session_factory(db_engine)


@pytest.fixture
def store(factory):
    return SettingsStore(factory)


async def _setup(db_session, *, source="bootstrap", owner="ou_owner"):
    admin = User(display_name="admin", login_name="admin", role="platform_admin", source=source)
    db_session.add(admin)
    await db_session.flush()
    bot, _, cipher = await seed_bot(db_session)
    bot.platform = "feishu"
    bot.created_by = admin.id
    bot.credentials_enc = encrypt_json(
        cipher, {"app_id": "cli_a", "app_secret": "secret"}, CREDENTIALS_AAD
    )
    db_session.add(
        FeishuAppRegistration(
            user_id=admin.id,
            bot_id=bot.id,
            purpose="create",
            status="consumed",
            expires_at=utcnow(),
            owner_open_id=owner,
        )
    )
    await db_session.commit()
    return admin, bot, cipher


def _payload(open_id="ou_owner", user_id="u_owner", *, app_id="cli_a", union_id="on_owner"):
    return {
        "sender": {
            "platform_user_id": user_id,
            "open_id": open_id,
            "union_id": union_id,
            "sender_type": "user",
        },
        "raw": {
            "header": {"app_id": app_id, "event_type": "im.message.receive_v1"},
            "event": {
                "sender": {
                    "sender_type": "user",
                    "sender_id": {"open_id": open_id, "union_id": union_id, "user_id": user_id},
                },
                "message": {"chat_id": "oc1", "chat_type": "p2p", "message_id": "om1"},
            },
        },
    }


def _event(bot, open_id="ou_owner", user_id="u_owner", *, kind="message", payload=None):
    return InboundEvent(
        bot_id=bot.id,
        platform="feishu",
        platform_msg_id="om1",
        kind=kind,
        chat_type="single",
        chat_id="oc1",
        sender_platform_user_id=user_id,
        sender_open_id=open_id,
        payload=payload if payload is not None else _payload(open_id, user_id),
        reply_context={},
    )


def _member(user_id="u_owner"):
    return DirectoryUser(
        platform_user_id=user_id,
        name="张三",
        dept_ids=[],
        main_dept_id=None,
        position=None,
        mobile=None,
        email="zhangsan@example.com",
        avatar_url=None,
        active=True,
        profile={"open_id": "ou_owner"},
    )


async def _fetch(bot, user_id):
    return _member(user_id)


async def _claim(
    db_session, bot, cipher, store, factory, *, event=None, chat_type="single", fetch=_fetch
):
    return await claim_owner(
        db_session,
        bot=bot,
        inbound=event or _event(bot),
        chat_type=chat_type,
        store=store,
        cipher=cipher,
        factory=factory,
        fetch=fetch,
    )


async def test_owner_first_private_message_becomes_admin(db_session, store, factory):
    admin, bot, cipher = await _setup(db_session)
    assert await _claim(db_session, bot, cipher, store, factory)
    ident = await db_session.scalar(
        select(UserIdentity).where(UserIdentity.platform_user_id == "u_owner")
    )
    user = await db_session.get(User, ident.user_id, populate_existing=True)
    assert user.role == "platform_admin" and user.source == "sync"
    await db_session.refresh(bot)
    assert bot.created_by == user.id
    audit = await db_session.scalar(
        select(AuditLog).where(AuditLog.action == "user.onboarding_claim")
    )
    assert audit is not None and audit.target_id == str(bot.id)
    # 已认领：身份存在，再来一条不重复认领。
    assert not await _claim(db_session, bot, cipher, store, factory)


async def test_claimed_owner_resolves_as_known_speaker(db_session, store, factory):
    from coreman.core.chat.identity import resolve_feishu_event_speaker

    _, bot, cipher = await _setup(db_session)
    event = _event(bot)
    db_session.add(event)
    await db_session.commit()
    before = await resolve_feishu_event_speaker(db_session, bot=bot, event=event, cipher=cipher)
    assert before.user_id is None
    assert await _claim(db_session, bot, cipher, store, factory, event=event)
    after = await resolve_feishu_event_speaker(db_session, bot=bot, event=event, cipher=cipher)
    assert after.user_id is not None and after.display_name == "张三"


async def test_other_sender_is_ignored(db_session, store, factory):
    _, bot, cipher = await _setup(db_session)
    assert not await _claim(
        db_session, bot, cipher, store, factory, event=_event(bot, open_id="ou_other")
    )


async def _no_member_created(db_session):
    found = await db_session.scalar(
        select(UserIdentity).where(UserIdentity.platform_user_id == "u_owner")
    )
    return found is None


async def test_forged_app_id_is_ignored(db_session, store, factory):
    _, bot, cipher = await _setup(db_session)
    event = _event(bot, payload=_payload(app_id="cli_other"))
    assert not await _claim(db_session, bot, cipher, store, factory, event=event)
    assert await _no_member_created(db_session)


async def test_inconsistent_ids_are_ignored(db_session, store, factory):
    _, bot, cipher = await _setup(db_session)
    # 归一化列声称是扫码人，原始事件里却是别人。
    forged = _event(bot, payload=_payload(open_id="ou_other", user_id="u_other"))
    assert not await _claim(db_session, bot, cipher, store, factory, event=forged)
    # 没有 union_id 的事件核对不了。
    bare = _event(bot, payload=_payload(union_id=""))
    assert not await _claim(db_session, bot, cipher, store, factory, event=bare)
    # 发言者不是人。
    payload = _payload()
    payload["raw"]["event"]["sender"]["sender_type"] = "app"
    assert not await _claim(
        db_session, bot, cipher, store, factory, event=_event(bot, payload=payload)
    )
    assert await _no_member_created(db_session)


async def test_non_message_event_is_ignored(db_session, store, factory):
    _, bot, cipher = await _setup(db_session)
    event = _event(bot, kind="enter_chat")
    assert not await _claim(db_session, bot, cipher, store, factory, event=event)
    assert await _no_member_created(db_session)


async def test_group_chat_is_ignored(db_session, store, factory):
    _, bot, cipher = await _setup(db_session)
    assert not await _claim(db_session, bot, cipher, store, factory, chat_type="group")


async def test_wecom_bot_is_ignored(db_session, store, factory):
    _, bot, cipher = await _setup(db_session)
    bot.platform = "wecom"
    await db_session.commit()
    assert not await _claim(db_session, bot, cipher, store, factory)


async def test_after_onboarding_completed_is_ignored(db_session, store, factory):
    _, bot, cipher = await _setup(db_session)
    await store.set("onboarding_completed_at", "2026-12-01T00:00:00+00:00")
    assert not await _claim(db_session, bot, cipher, store, factory)


async def test_bot_not_created_by_bootstrap_is_ignored(db_session, store, factory):
    _, bot, cipher = await _setup(db_session, source="manual")
    assert not await _claim(db_session, bot, cipher, store, factory)


async def test_lookup_failure_does_not_raise(db_session, store, factory):
    _, bot, cipher = await _setup(db_session)

    async def missing(bot, user_id):
        return None

    async def broken(bot, user_id):
        raise FeishuError(99991672, "no permission")

    async def slow(bot, user_id):
        raise TimeoutError

    for fetch in (missing, broken, slow):
        assert not await _claim(db_session, bot, cipher, store, factory, fetch=fetch)
    assert (
        await db_session.scalar(
            select(UserIdentity).where(UserIdentity.platform_user_id == "u_owner")
        )
    ) is None
