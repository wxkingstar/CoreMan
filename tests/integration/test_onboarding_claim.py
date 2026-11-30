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


def _event(open_id="ou_owner", user_id="u_owner"):
    class E:  # 只用到这两个字段
        sender_open_id = open_id
        sender_platform_user_id = user_id

    return E()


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
        inbound=event or _event(),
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
    payload = {
        "sender": {
            "platform_user_id": "u_owner",
            "open_id": "ou_owner",
            "union_id": "on_owner",
            "sender_type": "user",
        },
        "raw": {
            "header": {"app_id": "cli_a", "event_type": "im.message.receive_v1"},
            "event": {
                "sender": {
                    "sender_type": "user",
                    "sender_id": {
                        "open_id": "ou_owner",
                        "union_id": "on_owner",
                        "user_id": "u_owner",
                    },
                },
                "message": {"chat_id": "oc1", "chat_type": "p2p", "message_id": "om1"},
            },
        },
    }
    event = InboundEvent(
        bot_id=bot.id,
        platform="feishu",
        platform_msg_id="om1",
        kind="message",
        chat_type="single",
        chat_id="oc1",
        sender_platform_user_id="u_owner",
        sender_open_id="ou_owner",
        payload=payload,
        reply_context={},
    )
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
        db_session, bot, cipher, store, factory, event=_event(open_id="ou_other")
    )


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
