"""索取、提交、续接与过期。飞书卡片与 H5 页面两条提交路径汇入同一个 submit()。

两种索取：`save` 的值存进 personal_credentials，之后本人的每一轮都注入；一次性交付的值
只在请求行上暂存密文，给提交后的那一个续接轮用，续接轮结束或续接不成立时擦掉。
"""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import uuid
from dataclasses import dataclass
from dataclasses import field as dc_field
from datetime import datetime, timedelta
from typing import Any, Literal

from sqlalchemy import delete, exists, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.assistants import sealed
from coreman.core.audit import record_audit
from coreman.core.auth.system_access import SubjectUnavailable, token_subject
from coreman.core.bus import outbox, tasks
from coreman.core.bus.tasks import NewTask
from coreman.core.chat import solo_group
from coreman.core.crypto import Cipher, DecryptError
from coreman.core.db.models import (
    Bot,
    ChatSession,
    CredentialRequest,
    InboundEvent,
    OutboxItem,
    PersonalCredential,
    PlatformApp,
    Task,
    User,
    UserIdentity,
    UserReached,
)
from coreman.core.personal_credentials import browser_secret, cards, deliver, policy, store
from coreman.core.personal_credentials.policy import Capability, CredentialError
from coreman.core.systems_catalog import member
from coreman.core.timeutils import utcnow

PLATFORMS = ("feishu", "wecom")
PAGE_PATH = "/my-credentials/requests/"
RESUME_KIND = "credential_resume"
# 直接投递：在 worker 里调用业务系统（不在提交的事务里做外部请求），再按需续接。
DELIVER_KIND = "credential_deliver"
RETENTION = timedelta(days=90)
AGENT_NOTE = (
    "已向用户发送安全表单。请简短告诉用户去填写，然后结束本轮；"
    "用户提交后会自动续接，届时变量已在环境里。"
)
AGENT_NOTE_CRON = (
    "已向用户发送安全表单。定时任务不会因为用户提交而续接：请在输出里说明本次缺少凭证，"
    "然后结束本轮；用户提交的值从下一次定时运行起生效。"
)
AGENT_NOTE_ONCE = (
    "已向用户发送一次性密钥表单。请简短告诉用户去填写，然后结束本轮；用户提交后会自动续接，"
    "值只在续接的那一轮环境变量里，那一轮结束即删除，不会保存。"
)
AGENT_NOTE_DELIVER = (
    "已向用户发送安全表单。请简短告诉用户去填写，然后结束本轮；用户提交后平台直接把值交给"
    "这个业务系统操作，值不会进入你的环境，然后自动让你继续，续接消息里有调用结果。"
)
AGENT_NOTE_BROWSER = (
    "已在私聊里给用户发了一张确认卡（没有输入框）。请简短告诉用户去确认，然后结束本轮；"
    "用户点确认后平台以他的身份取出这个密钥、直接交给这个业务系统操作，值不会进入你的环境，"
    "然后自动让你继续，续接消息里有调用结果。用户取消或超时不点，这个密钥就作废了。"
)
# 一次性交付续不上时，提交的值当场丢弃。
DISCARDED = "对话已经变化，提交的内容已丢弃，请让 AI 员工重新发起。"


def agent_note(cap: Capability, save: bool, *, deliver: bool = False, browser: bool = False) -> str:
    if browser:
        return AGENT_NOTE_BROWSER
    if cap.origin_kind == "cron":
        return AGENT_NOTE_CRON
    if deliver:
        return AGENT_NOTE_DELIVER
    return AGENT_NOTE if save else AGENT_NOTE_ONCE


def page_url(base_url: str, request_id: uuid.UUID) -> str:
    return base_url.rstrip("/") + PAGE_PATH + str(request_id)


async def login_available(session: AsyncSession, platform: str) -> bool:
    found = await session.scalar(
        select(PlatformApp.id)
        .where(
            PlatformApp.platform == platform,
            PlatformApp.enabled.is_(True),
            PlatformApp.capabilities.any("login"),  # type: ignore[arg-type]
        )
        .limit(1)
    )
    return found is not None


async def bindable_bots(session: AsyncSession, user_id: uuid.UUID) -> list[Bot]:
    """「我的凭证」里能把凭证绑过去的 AI 员工：已启用、本人能对话的；个人助理只有自己的。"""
    from coreman.core.api_tasks.service import allowed_to_use

    bots = await session.scalars(
        select(Bot)
        .where(Bot.enabled.is_(True), Bot.platform.in_(PLATFORMS))
        .order_by(Bot.name, Bot.id)
    )
    return [
        bot
        for bot in bots
        if (bot.kind != "assistant" or bot.owner_id == user_id)
        and await allowed_to_use(session, bot, user_id)
    ]


async def _owner(session: AsyncSession, bot_id: uuid.UUID, user_id: uuid.UUID) -> tuple[Bot, User]:
    bot = await session.get(Bot, bot_id, populate_existing=True)
    user = await session.get(User, user_id, populate_existing=True)
    if bot is None or not bot.enabled or bot.platform not in PLATFORMS:
        raise CredentialError("inactive", "AI 员工已停用")
    if user is None or user.status != "active" or user.source == "bootstrap":
        raise CredentialError("inactive", "账号不可用")
    return bot, user


async def _identity(
    session: AsyncSession, user_id: uuid.UUID, platform: str
) -> UserIdentity | None:
    found = await session.scalars(
        select(UserIdentity)
        .where(UserIdentity.user_id == user_id, UserIdentity.platform == platform)
        .limit(1)
    )
    return found.first()


async def capability_scope(session: AsyncSession, cap: Capability) -> tuple[Bot, User]:
    """令牌只在签发它的那一轮仍在运行时有效。"""
    task = await session.get(Task, cap.task_id, populate_existing=True)
    if (
        task is None
        or task.bot_id != cap.bot_id
        or task.status not in tasks.ACTIVE
        or task.cancel_requested_at is not None
    ):
        raise CredentialError("inactive", "这一轮已经结束，令牌失效")
    return await _owner(session, cap.bot_id, cap.user_id)


@dataclass(frozen=True)
class Opened:
    status: Literal["form_sent", "already_pending"]
    request_id: uuid.UUID
    save: bool
    deliver: bool = False
    browser: bool = False


def is_browser(row: CredentialRequest) -> bool:
    """值来自 agent 在本人浏览器里取到的密钥（票据）：没有表单，本人在确认卡上点确认。"""
    return isinstance(row.deliver, dict) and isinstance(row.deliver.get("source"), dict)


def shown_keys(row: CredentialRequest) -> list[str]:
    """卡片与通知里怎么称呼这份值：表单用变量名，浏览器取到的密钥用它的标签。"""
    if is_browser(row):
        return [f"「{row.deliver['source'].get('label') or '密钥'}」"]  # type: ignore[index]
    return sorted(str(f["key"]) for f in row.fields)


def _delivery(
    cap: Capability, reached: UserReached | None, identity: UserIdentity | None
) -> tuple[str | None, UserIdentity | None]:
    """表单发到哪，以及私聊收件人。

    私聊记录要配上本人的平台身份才算私聊送达（发送前凭它复核收件人）；否则对话发回原会话；
    定时任务没有私聊送达就发不了。第二项非空即私聊。
    """
    if reached is not None and identity is not None:
        return reached.platform_chat_id, identity
    if cap.origin_kind == "chat":
        return cap.chat_id, None
    return None, None


def _target(chat_id: str, user_id: uuid.UUID, recipient: UserIdentity | None) -> dict[str, Any]:
    """出站目标；私聊带上收件人，网关发送前凭它复核。"""
    target: dict[str, Any] = {"chat_id": chat_id}
    if recipient is not None:
        target |= {
            "recipient_user_id": str(user_id),
            "recipient_platform_user_id": recipient.platform_user_id,
        }
    return target


def _same_origin(row: CredentialRequest, cap: Capability) -> bool:
    """只有同一个对话（会话键和 relay 会话都相同）、或同一个定时任务，才能复用已发出的表单。

    续接要回到各自的来源；/reset 之后的新对话不能接手重置前发出的表单。
    """
    if cap.origin_kind == "cron":
        return row.origin_kind == "cron" and row.cron_job_id == cap.cron_job_id
    return (
        row.origin_kind == "chat"
        and row.origin_session_key == cap.session_key
        and row.origin_relay_session_id == cap.relay_session_id
    )


async def open_request(
    session: AsyncSession,
    cipher: Cipher,
    cap: Capability,
    body: Any,
    *,
    base_url: str,
    issuance: Any = None,
    now: datetime | None = None,
) -> Opened:
    """`issuance`（业务系统令牌签发配置）只在直接投递时用：发起时就按本人身份核对目标操作。"""
    bot, user = await capability_scope(session, cap)
    if policy.is_browser_request(body):
        return await _open_browser(
            session, cipher, cap, bot, user, body, base_url=base_url, issuance=issuance, now=now
        )
    parsed = policy.parse_request(body)
    if any(policy.SKILL_BINDING.match(field.key) for field in parsed.fields):
        if bot.kind != "assistant" or bot.owner_id != user.id:
            raise CredentialError("invalid_fields", "技能专属凭证只能由本人绑定到个人助理")
        if not parsed.save:
            raise CredentialError("invalid_fields", "技能专属凭证仅支持保存绑定，请设置 save=true")
    if cap.origin_kind == "cron" and parsed.deliver is not None:
        raise CredentialError("invalid_fields", "定时任务里不能直接投递：请在对话里发起")
    if cap.origin_kind == "cron" and not parsed.save:
        raise CredentialError(
            "invalid_fields",
            "定时任务不会续接，一次性密钥用不上：以后每次运行都要用的凭证请把 save 设为 true",
        )
    # 先核对投递目标再取锁：核对会签发令牌、拉权限码，中途要提交事务。
    to_deliver = (
        await _deliver_target(session, issuance, bot, user, cap, parsed.deliver)
        if parsed.deliver is not None
        else None
    )
    now = now or utcnow()
    keys = sorted(f.key for f in parsed.fields)
    # 同一人同一员工的并发请求在这里排队：后到的等前一个提交，再看见它发出的表单并复用。
    await store.lock(session, bot.id, user.id)
    pending = await session.scalars(
        select(CredentialRequest).where(
            CredentialRequest.bot_id == bot.id,
            CredentialRequest.user_id == user.id,
            CredentialRequest.status == "open",
            CredentialRequest.expires_at > now,
        )
    )
    for existing in pending:
        if (
            sorted(str(f["key"]) for f in existing.fields) == keys
            and existing.save == parsed.save
            and deliver.same_target(existing.deliver, parsed.deliver)
            and _same_origin(existing, cap)
        ):
            return Opened(
                "already_pending", existing.id, existing.save, existing.deliver is not None
            )
    reached = await session.get(UserReached, (bot.id, user.id), populate_existing=True)
    identity = await _identity(session, user.id, bot.platform)
    delivery, recipient = _delivery(cap, reached, identity)
    if delivery is None:
        raise CredentialError(
            "unreachable", "没有可以发送表单的会话：请先在私聊里和 AI 员工说一句话，再重新发起"
        )
    if bot.platform == "wecom" and not await login_available(session, "wecom"):
        raise CredentialError(
            "login_unavailable", "企业微信网页登录未配置，无法发送安全表单，请联系管理员"
        )
    row = CredentialRequest(
        bot_id=bot.id,
        user_id=user.id,
        origin_kind=cap.origin_kind,
        origin_task_id=cap.task_id,
        origin_event_id=cap.event_id,
        origin_chat_id=cap.chat_id,
        origin_chat_type=cap.chat_type,
        origin_session_key=cap.session_key,
        origin_relay_session_id=cap.relay_session_id,
        cron_job_id=cap.cron_job_id,
        delivery_chat_id=delivery,
        fields=[f.model_dump() for f in parsed.fields],
        purpose=parsed.purpose,
        save=parsed.save,
        deliver=to_deliver,
        status="open",
        expires_at=now + policy.REQUEST_TTL,
    )
    shown = deliver.label(to_deliver) if to_deliver is not None else None
    details = deliver.params_text(to_deliver) if to_deliver is not None else None
    session.add(row)
    await session.flush()
    target = _target(delivery, user.id, recipient)
    url = page_url(base_url, row.id)
    payload: dict[str, Any]
    if bot.platform == "feishu":
        mention = (
            identity.open_id
            if identity is not None and recipient is None and cap.chat_type == "group"
            else None
        )
        # 「选已有凭证」只放进私聊里的保存类表单：下拉框里是本人凭证的名字，不能发到群里。
        options, defaults = (
            await store.choices(session, bot_id=bot.id, user_id=user.id, fields=row.fields)
            if parsed.save and recipient is not None
            else ({}, {})
        )
        payload = {
            "card": cards.form_card(
                row.id,
                bot_name=bot.name,
                purpose=parsed.purpose,
                fields=row.fields,
                web_url=url if await login_available(session, "feishu") else None,
                mention_open_id=mention,
                save=parsed.save,
                choices=options,
                defaults=defaults,
                target=shown,
                details=details,
            )
        }
    else:
        payload = {
            "markdown": cards.wecom_link(
                bot_name=bot.name,
                purpose=parsed.purpose,
                fields=row.fields,
                url=url,
                save=parsed.save,
                target=shown,
                details=details,
            )
        }
    item = await outbox.add(
        session,
        bot_id=bot.id,
        platform=bot.platform,
        kind="send",
        dedupe_key=f"credential-request:{row.id}:form",
        target=target,
        payload=payload,
    )
    row.request_outbox_id = item.id if item else None
    if cap.origin_kind == "chat" and delivery != cap.chat_id:
        await outbox.add(
            session,
            bot_id=bot.id,
            platform=bot.platform,
            kind="send",
            dedupe_key=f"credential-request:{row.id}:notice",
            target={"chat_id": cap.chat_id},
            payload={"markdown": cards.GROUP_NOTICE},
        )
    return Opened("form_sent", row.id, row.save, to_deliver is not None)


async def ask_by_platform(
    session: AsyncSession,
    bot: Bot,
    user: User,
    *,
    fields: list[dict[str, Any]],
    purpose: str,
    base_url: str,
    now: datetime,
) -> CredentialRequest | None:
    """平台自己请他存一份凭证（不是哪一轮对话里要的）：由这位飞书员工私信他安全表单，填了就保存。

    同一份还没填、没过期的表单不重复发。发不了私信返回 None。
    """
    identity = await _identity(session, user.id, "feishu")
    if bot.platform != "feishu" or identity is None:
        return None
    keys = sorted(str(field["key"]) for field in fields)
    await store.lock(session, bot.id, user.id)
    pending = await session.scalars(
        select(CredentialRequest).where(
            CredentialRequest.bot_id == bot.id,
            CredentialRequest.user_id == user.id,
            CredentialRequest.status == "open",
            CredentialRequest.expires_at > now,
            CredentialRequest.origin_chat_id == "",
        )
    )
    for existing in pending:
        if sorted(str(field["key"]) for field in existing.fields) == keys:
            return existing
    row = CredentialRequest(
        bot_id=bot.id,
        user_id=user.id,
        origin_kind="chat",
        origin_chat_id="",
        origin_chat_type="single",
        fields=fields,
        purpose=purpose,
        save=True,
        status="open",
        expires_at=now + policy.PLATFORM_REQUEST_TTL,
    )
    session.add(row)
    await session.flush()
    options, defaults = await store.choices(
        session, bot_id=bot.id, user_id=user.id, fields=row.fields
    )
    web = await login_available(session, "feishu")
    item = await outbox.add(
        session,
        bot_id=bot.id,
        platform="feishu",
        kind="send",
        dedupe_key=f"credential-request:{row.id}:form",
        target={"user_id": identity.platform_user_id},
        payload={
            "card": cards.form_card(
                row.id,
                bot_name=bot.name,
                purpose=purpose,
                fields=row.fields,
                web_url=page_url(base_url, row.id) if web else None,
                choices=options,
                defaults=defaults,
                valid=f"{policy.PLATFORM_REQUEST_TTL.days} 天内有效。",
            )
        },
    )
    row.request_outbox_id = item.id if item else None
    return row


async def _open_browser(
    session: AsyncSession,
    cipher: Cipher,
    cap: Capability,
    bot: Bot,
    user: User,
    body: Any,
    *,
    base_url: str,
    issuance: Any,
    now: datetime | None,
) -> Opened:
    """agent 在本人浏览器里取到的密钥：核对票据属于当前对话的本人、核对投递目标，再在私聊里
    发一张确认卡（没有输入框）。本人点确认后才兑换并投递，取消或过期就作废票据。"""
    parsed = policy.parse_browser_request(body)
    secret_id = parsed.source.browser_secret
    if cap.origin_kind != "chat":
        raise CredentialError(
            "invalid_fields", "浏览器取到的密钥只能在对话里交给用户确认：定时任务里不能使用"
        )
    origin = await session.get(Task, cap.task_id)
    if (await origin_limits(session, origin))[1]:
        raise CredentialError(
            "deliver_refused", "本轮所有者不在场，不能使用浏览器取到的密钥：要等他在私聊里让你做"
        )
    # 核对投递目标与查看票据都会签发令牌、访问外部服务，中途要提交事务：都放在取锁之前。
    to_deliver = await _deliver_target(session, issuance, bot, user, cap, parsed.deliver)
    try:
        endpoint, meta = await _find_ticket(session, cipher, bot, user, issuance, cap, secret_id)
    except SubjectUnavailable:
        raise CredentialError(
            "deliver_refused", "当前用户在业务系统里没有可用的身份，无法以他的身份取出密钥"
        ) from None
    except browser_secret.BrowserSecretError as exc:
        raise CredentialError(
            "browser_secret_" + exc.code,
            exc.message
            + (
                "：请重新用 secret.capture 取一次，再用新的票据发起"
                if exc.code == browser_secret.GONE
                else ""
            ),
        ) from None
    if meta.owner != await token_subject(session, user):
        raise CredentialError(
            "browser_secret_gone", "这个密钥不是当前对话的本人取到的：只能交给取密的本人确认"
        )
    # 票据要是 AI 员工经平台签发的令牌取到的（agent 以 agent: 开头）；本人自己在浏览器里取的不收。
    # 令牌里不带机器人 ID，取密服务分不出是哪个员工取的，只能核对到「是平台上的 AI 员工」这一层。
    if not (meta.agent or "").startswith("agent:"):
        raise CredentialError(
            "browser_secret_gone",
            "这张票据不是 AI 员工取到的：只能用你自己在本轮对话里经 secret.capture 取到的票据",
        )
    now = now or utcnow()
    expires_at = min(meta.expires_at, now + policy.REQUEST_TTL)
    if expires_at <= now:
        raise CredentialError(
            "browser_secret_gone", "浏览器取到的密钥已过期：请重新用 secret.capture 取一次"
        )
    await store.lock(session, bot.id, user.id)
    pending = await session.scalars(
        select(CredentialRequest).where(
            CredentialRequest.bot_id == bot.id,
            CredentialRequest.user_id == user.id,
            CredentialRequest.status == "open",
            CredentialRequest.expires_at > now,
        )
    )
    for existing in pending:
        source = (existing.deliver or {}).get("source")
        if isinstance(source, dict) and source.get("browser_secret") == secret_id:
            # 同一张票据只发一张确认卡：同一个对话、同一个去向才复用，否则拒绝，
            # 免得一张票据有两个去处，或别的对话借用这张确认卡续接。
            if _same_origin(existing, cap) and deliver.same_target(
                existing.deliver, parsed.deliver
            ):
                return Opened("already_pending", existing.id, False, True, True)
            raise CredentialError(
                "browser_secret_in_use",
                "这张票据已经在另一张确认卡上等本人确认（来自别的对话或投到别处），不能再用：\n"
                "请重新用 secret.capture 取一次",
            )
    reached = await session.get(UserReached, (bot.id, user.id), populate_existing=True)
    identity = await _identity(session, user.id, bot.platform)
    if reached is None or identity is None:
        raise CredentialError(
            "unreachable",
            "浏览器取到的密钥只在私聊里确认：请先让用户在私聊里和 AI 员工说一句话，再重新发起",
        )
    if bot.platform == "wecom" and not await login_available(session, "wecom"):
        raise CredentialError(
            "login_unavailable", "企业微信网页登录未配置，无法发送确认页面，请联系管理员"
        )
    source = meta.stored() | {"system": endpoint.system.key}
    # 企业微信没有卡片按钮：确认走网页，网页确认要带只在私聊链接里出现的一次性口令。
    # 只凭请求 ID 不够——agent 操控着本人的浏览器，可能带着本人的网页登录态。
    nonce = secrets.token_urlsafe(24) if bot.platform == "wecom" else None
    confirm_gate = {"confirm_nonce": _nonce_hash(nonce)} if nonce else {}
    row = CredentialRequest(
        bot_id=bot.id,
        user_id=user.id,
        origin_kind=cap.origin_kind,
        origin_task_id=cap.task_id,
        origin_event_id=cap.event_id,
        origin_chat_id=cap.chat_id,
        origin_chat_type=cap.chat_type,
        origin_session_key=cap.session_key,
        origin_relay_session_id=cap.relay_session_id,
        cron_job_id=None,
        delivery_chat_id=reached.platform_chat_id,
        fields=[
            {
                "key": policy.BROWSER_SECRET_KEY,
                "label": (meta.label or "浏览器取到的密钥")[:50],
                "secret": True,
                "placeholder": "",
            }
        ],
        purpose=parsed.purpose,
        save=False,
        deliver={**to_deliver, "source": source, **confirm_gate},
        status="open",
        expires_at=expires_at,
    )
    session.add(row)
    await session.flush()
    shown = deliver.label(row.deliver or {})
    details = deliver.params_text(row.deliver or {})
    expires = cards.expiry_text(expires_at, now)
    payload: dict[str, Any]
    if bot.platform == "feishu":
        payload = {
            "card": cards.confirm_card(
                row.id,
                bot_name=bot.name,
                purpose=parsed.purpose,
                source=source,
                target=shown,
                details=details,
                expires=expires,
            )
        }
    else:
        payload = {
            "markdown": cards.wecom_confirm_link(
                bot_name=bot.name,
                purpose=parsed.purpose,
                source=source,
                target=shown,
                details=details,
                url=page_url(base_url, row.id) + f"#confirm={nonce}",
                expires=expires,
            )
        }
    item = await outbox.add(
        session,
        bot_id=bot.id,
        platform=bot.platform,
        kind="send",
        dedupe_key=f"credential-request:{row.id}:form",
        target=_target(reached.platform_chat_id, user.id, identity),
        payload=payload,
    )
    row.request_outbox_id = item.id if item else None
    if reached.platform_chat_id != cap.chat_id:
        await outbox.add(
            session,
            bot_id=bot.id,
            platform=bot.platform,
            kind="send",
            dedupe_key=f"credential-request:{row.id}:notice",
            target={"chat_id": cap.chat_id},
            payload={"markdown": cards.BROWSER_GROUP_NOTICE},
        )
    return Opened("form_sent", row.id, False, True, True)


async def _find_ticket(
    session: AsyncSession,
    cipher: Cipher,
    bot: Bot,
    user: User,
    issuance: Any,
    cap: Capability,
    secret_id: str,
) -> tuple[browser_secret.Endpoint, browser_secret.Metadata]:
    """配了几个取密接口就逐个问，票据在哪个接口上就用哪个；都查不到按票据不存在处理。"""
    subject = await token_subject(session, user)
    caller = browser_secret.Caller(
        issuance=issuance, user=user, subject=subject, bot_id=bot.id, task_id=cap.task_id
    )
    gone: browser_secret.BrowserSecretError | None = None
    for endpoint in await browser_secret.endpoints(session, cipher, bot.id):
        try:
            return endpoint, await browser_secret.metadata(session, endpoint, caller, secret_id)
        except browser_secret.BrowserSecretError as exc:
            if exc.code != browser_secret.GONE:
                raise
            gone = exc
    assert gone is not None  # endpoints() 一个都没有时已经抛出
    raise gone


def _nonce_hash(nonce: str) -> str:
    return hashlib.sha256(nonce.encode()).hexdigest()


def confirm_on_web(row: CredentialRequest) -> bool:
    """网页上能不能点确认：只有带一次性口令发出的企业微信请求可以；飞书只认卡片按钮。"""
    return bool((row.deliver or {}).get("confirm_nonce"))


async def _deliver_target(
    session: AsyncSession,
    issuance: Any,
    bot: Bot,
    user: User,
    cap: Capability,
    spec: policy.DeliverSpec,
) -> dict[str, Any]:
    """发起时按本人身份核对投递目标：系统已授权、平台代理、本人有权限码、操作声明了这个字段、
    其余参数合规。返回存进请求行的投递目标；不行就抛出说明原因的 CredentialError。"""
    if issuance is None:
        raise CredentialError("deliver_refused", "这个部署不支持直接投递")
    origin = await session.get(Task, cap.task_id)
    caller_writes, owner_absent = await origin_limits(session, origin)
    ctx = await member.member_context(
        session,
        issuance,
        bot=bot,
        user=user,
        task_id=cap.task_id,
        caller_writes=caller_writes,
        owner_absent=owner_absent,
    )
    if ctx is None:
        raise CredentialError(
            "deliver_refused", "当前用户在业务系统里没有可用的身份，无法以他的身份直接投递"
        )
    found = await deliver.target(ctx, spec)
    if isinstance(found, dict):
        raise CredentialError(
            "deliver_refused",
            f"不能直接投递（{found.get('error')}）：{found.get('message') or ''}",
        )
    problems = deliver.argument_problems(found, spec)
    if problems:
        raise CredentialError(
            "deliver_refused",
            "deliver 的参数不符合该操作的定义：" + "；".join(problems[:10]),
        )
    return deliver.stored(spec, found, caller_writes=caller_writes, owner_absent=owner_absent)


async def origin_limits(
    session: AsyncSession, origin: Task | None
) -> tuple[frozenset[str] | None, bool]:
    """发起那一轮的写限制：业务系统发起的任务只允许它列出的写；个人助理无人在场的轮次不写。"""
    from coreman.core.api_tasks import writes as api_writes
    from coreman.core.assistants import kinds

    if origin is None:
        return frozenset(), True
    api_row = await api_writes.client_task(session, origin)
    caller_writes = (
        frozenset(api_row.allowed_writes)
        if api_row is not None and api_row.allowed_writes is not None
        else None
    )
    return caller_writes, kinds.unattended(origin.kind)


@dataclass(frozen=True)
class Submitted:
    status: Literal["saved", "duplicate", "expired", "invalid", "declined", "failed"]
    message: str = ""
    keys: tuple[str, ...] = ()


async def submit(
    session: AsyncSession,
    cipher: Cipher,
    request_id: uuid.UUID,
    *,
    actor_id: uuid.UUID,
    values: Any,
    picks: Any = None,
    limit: int = policy.MAX_VALUE,
    now: datetime | None = None,
) -> Submitted:
    """`picks`：{变量名: 本人已有凭证的 ID}，只对保存类表单有效；同一字段填了值就以填的为准。"""
    now = now or utcnow()
    row = await session.get(
        CredentialRequest, request_id, with_for_update=True, populate_existing=True
    )
    if row is None:
        raise CredentialError("not_found", "表单不存在")
    if row.user_id != actor_id:
        raise CredentialError("forbidden", "只有发起人本人可以提交")
    if is_browser(row):
        raise CredentialError("invalid_values", "这张卡片不用填写：请点「确认提交」或「取消」")
    if row.status == "submitted":
        return Submitted("duplicate", "已经提交过了，无需重复提交")
    if row.status != "open":
        return Submitted("expired", "表单已失效，请让 AI 员工重新发起")
    if row.expires_at <= now:
        await _close(session, row, "expired")
        return Submitted("expired", "表单已过期，请让 AI 员工重新发起")
    bot, user = await _owner(session, row.bot_id, row.user_id)
    try:
        chosen = await _picked(session, row, user.id, values, picks) if row.save else {}
        rest = [f for f in row.fields if str(f["key"]) not in chosen]
        cleaned = policy.clean_values(rest, values, limit=limit)
    except CredentialError as exc:
        return Submitted("invalid", exc.message)
    if row.deliver is not None:
        short = [k for k, v in cleaned.items() if len(v) < deliver.MIN_VALUE]
        if short:
            return Submitted("invalid", f"内容至少 {deliver.MIN_VALUE} 个字符")
        return await _submit_delivery(session, cipher, bot, user, row, cleaned, now)
    if row.save:
        keys = await store.save(
            session,
            cipher,
            bot_id=bot.id,
            user_id=user.id,
            fields=row.fields,
            values=cleaned,
            picks=chosen,
        )
        # 个人助理卡在这个凭证上的缺口：值已保存，记为已解决（没有缺口时是空查询）。
        # 凭证缺口报时记级别 0，保存即升到 1。
        from coreman.core.assistants import gaps

        await gaps.resolve_quietly(
            session,
            bot.id,
            "credential",
            dict.fromkeys(keys, 1),
            log_event="assistant_gap_resolve_failed_on_credential",
        )
    else:
        keys = sorted(cleaned)
    await record_audit(
        session,
        action="personal_credential.saved" if row.save else "personal_credential.handed_off",
        actor_id=user.id,
        actor_login=user.login_name,
        target_type="bot",
        target_id=str(bot.id),
        diff={"keys": keys, **({"linked": sorted(chosen)} if chosen else {})},
    )
    resumed: set[tuple[str | None, uuid.UUID | None]] = set()
    tail = await _settle(session, bot, user, row, keys, now, resumed)
    if not row.save:
        # 一次性交付只给自己的续接轮：续不上就不落这份值；也不结算别的表单，
        # 那些表单等的要么是保存的值，要么是给它们自己那一轮的值。
        if row.resume_task_id is not None:
            row.handoff_enc = cipher.encrypt(json.dumps(cleaned), policy.handoff_aad(row.id))
        return Submitted("saved", tail, tuple(keys))
    # 别的对话或定时任务也在等这些键：值已经保存，它们的表单不必再填，各自续接。
    for waiting in await _waiting(session, row, keys, now):
        await _settle(session, bot, user, waiting, keys, now, resumed)
    # 停下等他这些凭证的任务（上面没在原会话续接上的）：以他的身份接着做。
    from coreman.core.work_tasks import wakeups

    await wakeups.credential_saved(session, user, [bot.id], keys)
    return Submitted("saved", tail, tuple(keys))


async def _submit_delivery(
    session: AsyncSession,
    cipher: Cipher,
    bot: Bot,
    user: User,
    row: CredentialRequest,
    cleaned: dict[str, str],
    now: datetime,
) -> Submitted:
    """直接投递的提交：值加密暂存，排投递任务（外部请求不在这个事务里做），续接等投递完再排。

    投递不依赖续接：对话变了也照样投递，结果另行告诉用户。不结算别的表单。
    """
    keys = sorted(cleaned)
    target = deliver.label(row.deliver or {})
    row.status, row.submitted_at, row.updated_at = "submitted", now, now
    task = await tasks.enqueue(
        session,
        NewTask(
            bot_id=bot.id,
            kind=DELIVER_KIND,
            user_id=user.id,
            dedupe_key=f"credential-request:{row.id}:deliver",
            payload={"credential_request_id": str(row.id)},
        ),
    )
    await record_audit(
        session,
        action="personal_credential.handed_off",
        actor_id=user.id,
        actor_login=user.login_name,
        target_type="bot",
        target_id=str(bot.id),
        diff={"keys": keys, "deliver": _call_name(row.deliver or {})},
    )
    if task is None:
        await _update_card(session, bot, row, cards.failed_card(row.id, "提交没有排上，请重试。"))
        return Submitted("saved", "提交没有排上，请让 AI 员工重新发起。", tuple(keys))
    row.resume_task_id = task.id
    row.handoff_enc = cipher.encrypt(json.dumps(cleaned), policy.handoff_aad(row.id))
    await _update_card(
        session, bot, row, cards.delivering_card(row.id, keys, target), tag="delivering"
    )
    return Submitted("saved", f"正在直接提交给{target}，完成后会告诉你结果。", tuple(keys))


async def _browser_row(
    session: AsyncSession, request_id: uuid.UUID, actor_id: uuid.UUID, now: datetime
) -> tuple[CredentialRequest, Submitted | None]:
    """确认卡上点按钮：核对是本人、是浏览器取密的请求、还没处理过也没过期。"""
    row = await session.get(
        CredentialRequest, request_id, with_for_update=True, populate_existing=True
    )
    if row is None:
        raise CredentialError("not_found", "确认卡不存在")
    if row.user_id != actor_id:
        raise CredentialError("forbidden", "只有取密的本人可以确认")
    if not is_browser(row):
        raise CredentialError("invalid_values", "这张表单需要填写后提交")
    if row.status == "submitted":
        return row, Submitted("duplicate", "已经确认过了，无需重复操作")
    if row.status != "open":
        return row, Submitted("expired", "确认卡已失效，需要的话请让 AI 员工重新取一次")
    if row.expires_at <= now:
        await _close(session, row, "expired")
        return row, Submitted(
            "expired", "确认卡已过期（浏览器取到的密钥有效期很短），请让 AI 员工重新取一次"
        )
    return row, None


async def confirm(
    session: AsyncSession,
    request_id: uuid.UUID,
    *,
    actor_id: uuid.UUID,
    nonce: str | None = None,
    via_card: bool = False,
    now: datetime | None = None,
) -> Submitted:
    """本人点了「确认提交」：排投递任务，由它以本人身份兑换票据再投递（外部请求不在这个事务里）。

    `via_card`：飞书卡片按钮的点击（平台回调里带着点击人，agent 伪造不了）。网页确认
    （`via_card=False`）只对企业微信请求开放，且必须带上私聊链接里的一次性口令，用过即失效。
    """
    now = now or utcnow()
    row, done = await _browser_row(session, request_id, actor_id, now)
    if done is not None:
        return done
    if not via_card:
        expected = (row.deliver or {}).get("confirm_nonce")
        if not expected:
            raise CredentialError("forbidden", "请在飞书私聊里的确认卡上点「确认提交」")
        if not nonce or not hmac.compare_digest(_nonce_hash(nonce), expected):
            raise CredentialError(
                "forbidden", "确认口令不对：请从企业微信私聊里的链接打开这个页面再确认"
            )
        row.deliver = {k: v for k, v in (row.deliver or {}).items() if k != "confirm_nonce"}
    bot, user = await _owner(session, row.bot_id, row.user_id)
    stored = row.deliver or {}
    target = deliver.label(stored)
    names = shown_keys(row)
    row.status, row.submitted_at, row.updated_at = "submitted", now, now
    task = await tasks.enqueue(
        session,
        NewTask(
            bot_id=bot.id,
            kind=DELIVER_KIND,
            user_id=user.id,
            dedupe_key=f"credential-request:{row.id}:deliver",
            payload={"credential_request_id": str(row.id)},
        ),
    )
    await record_audit(
        session,
        action="personal_credential.confirmed",
        actor_id=user.id,
        actor_login=user.login_name,
        target_type="bot",
        target_id=str(bot.id),
        diff={
            "keys": [policy.BROWSER_SECRET_KEY],
            "source": "browser_secret",
            "secret_id": stored["source"].get("browser_secret"),
            "deliver": _call_name(stored),
        },
    )
    if task is None:
        message = "确认没有排上，没有提交，浏览器里取到的密钥已作废：请让 AI 员工重新取一次。"
        await _close(session, row, "cancelled", cards.failed_card(row.id, message))
        await _say(session, bot, row, "confirm-failed", message)
        return Submitted("failed", message)
    row.resume_task_id = task.id
    await _update_card(
        session, bot, row, cards.delivering_card(row.id, names, target), tag="delivering"
    )
    return Submitted("saved", f"正在直接提交给{target}，完成后会告诉你结果。", tuple(names))


async def decline(
    session: AsyncSession,
    request_id: uuid.UUID,
    *,
    actor_id: uuid.UUID,
    now: datetime | None = None,
) -> Submitted:
    """本人点了「取消」：不提交，作废票据。"""
    now = now or utcnow()
    row, done = await _browser_row(session, request_id, actor_id, now)
    if done is not None:
        return done
    user = await session.get(User, row.user_id)
    await _close(session, row, "cancelled", cards.declined_card(row.id))
    await record_audit(
        session,
        action="personal_credential.declined",
        actor_id=row.user_id,
        actor_login=user.login_name if user else None,
        target_type="bot",
        target_id=str(row.bot_id),
        diff={
            "keys": [policy.BROWSER_SECRET_KEY],
            "source": "browser_secret",
            "secret_id": (row.deliver or {}).get("source", {}).get("browser_secret"),
            "deliver": _call_name(row.deliver or {}),
        },
    )
    return Submitted("declined", "已取消，没有提交，浏览器里取到的密钥已作废。")


async def _discard_later(session: AsyncSession, row: CredentialRequest) -> None:
    """没用上的票据交给投递任务尽力作废（外部请求不在这个事务里做）。"""
    if not is_browser(row):
        return
    await tasks.enqueue(
        session,
        NewTask(
            bot_id=row.bot_id,
            kind=DELIVER_KIND,
            user_id=row.user_id,
            dedupe_key=f"credential-request:{row.id}:discard",
            payload={"credential_request_id": str(row.id), "discard": True},
        ),
    )


def _call_name(stored: dict[str, Any]) -> str:
    return f"{stored.get('system')}.{stored.get('operation_id')}"


@dataclass(frozen=True)
class Taken:
    """投递任务取到的值：`target` 请求行上记的投递目标，`key` 表单里的字段名，`value` 明文
    （不进 repr）。"""

    target: dict[str, Any]
    key: str
    value: str = dc_field(repr=False)


async def take_for_delivery(
    session: AsyncSession, cipher: Cipher, row: CredentialRequest, *, task_id: int
) -> Taken | None:
    """投递任务取走值：同一事务里擦掉密文并记下「已开始投递」，之后无论成败都不会再投第二次。

    值已不在（被清理任务按超时擦掉、或上次投递中断）时返回 None。
    """
    if row.deliver is None or row.status != "submitted" or row.resume_task_id != task_id:
        return None
    if not row.handoff_enc:
        return None
    try:
        values = json.loads(cipher.decrypt(row.handoff_enc, policy.handoff_aad(row.id)))
    except (DecryptError, ValueError):
        values = None
    row.handoff_enc = None
    row.deliver = {**row.deliver, "sending_at": utcnow().isoformat()}
    if not isinstance(values, dict) or len(values) != 1:
        return None
    [(key, value)] = values.items()
    if not isinstance(value, str):
        return None
    return Taken(dict(row.deliver), str(key), value)


async def delivered(
    session: AsyncSession,
    row: CredentialRequest,
    bot: Bot,
    user: User,
    outcome: dict[str, Any],
) -> bool:
    """记下投递结果（不含值）、更新卡片，再续接来源对话；续不上就单独告诉用户结果。

    返回是否排上了续接。只记一次：已经有结果就什么都不做（投递任务与巡检可能先后来收尾）。
    """
    assert row.deliver is not None
    if "outcome" in row.deliver:
        return False
    row.deliver = {**row.deliver, "outcome": outcome}
    row.updated_at = utcnow()
    if "sending_at" not in row.deliver:
        # 浏览器取到的密钥没走到投递（核对不通过、兑换失败、中途断了）：票据可能还在，作废它。
        await _discard_later(session, row)
    keys = sorted(str(f["key"]) for f in row.fields)
    names = shown_keys(row)
    target = deliver.label(row.deliver)
    await record_audit(
        session,
        action="personal_credential.delivered",
        actor_id=user.id,
        actor_login=user.login_name,
        target_type="bot",
        target_id=str(bot.id),
        diff={
            "keys": keys,
            "system": row.deliver.get("system"),
            "operation_id": row.deliver.get("operation_id"),
            "status": outcome.get("status"),
            "ok": bool(outcome.get("ok")),
            **({"error": outcome["error"]} if outcome.get("error") else {}),
        },
    )
    continuing = bot.enabled and await _resume(session, row, bot, user)
    tail = (
        "AI 员工会继续之前的任务。"
        if continuing
        else "没能继续之前的对话，需要的话请重新发起刚才的请求。"
    )
    await _update_card(
        session, bot, row, cards.delivered_card(row.id, names, target, outcome, tail), tag="done"
    )
    if not continuing or bot.platform == "wecom":
        line = cards.result_line(target, outcome)
        await _say(session, bot, row, "delivered", line + ("" if continuing else tail))
    return continuing


async def lost_delivery(session: AsyncSession, task_id: int, payload: dict[str, Any]) -> None:
    """投递任务失联（巡检收尸）：值已取走的按「结果未知」、还没取走的擦掉并按「没有提交」收尾，
    更新卡片、告诉用户或续接，免得请求一直停在「正在提交」。"""
    try:
        request_id = uuid.UUID(str(payload.get("credential_request_id")))
    except ValueError:
        return
    row = await session.get(
        CredentialRequest, request_id, with_for_update=True, populate_existing=True
    )
    if (
        row is None
        or row.deliver is None
        or row.resume_task_id != task_id
        or "outcome" in row.deliver
    ):
        return
    bot = await session.get(Bot, row.bot_id)
    user = await session.get(User, row.user_id)
    if bot is None or user is None:
        return
    sending = "sending_at" in row.deliver
    row.handoff_enc = None
    await delivered(session, row, bot, user, interrupted_outcome(sending=sending))


def interrupted_outcome(*, sending: bool) -> dict[str, Any]:
    """投递没有正常收尾时的结果：值取走后中断的结果未知，没取走的肯定没发。"""
    return {
        "status": None,
        "ok": False,
        "error": "interrupted" if sending else "not_sent",
        "maybe_sent": sending,
        "brief": "",
        **({"unknown": True} if sending else {"not_sent": True}),
    }


async def _picked(
    session: AsyncSession,
    row: CredentialRequest,
    user_id: uuid.UUID,
    values: Any,
    picks: Any,
) -> dict[str, uuid.UUID]:
    """表单里选了已有凭证、又没填值的字段：核对凭证是本人的，返回 {变量名: 凭证 ID}。"""
    if not picks:
        return {}
    if not isinstance(picks, dict):
        raise CredentialError("invalid_values", "提交内容格式不对")
    typed = values if isinstance(values, dict) else {}
    out: dict[str, uuid.UUID] = {}
    for field in row.fields:
        key = str(field["key"])
        raw, value = picks.get(key), typed.get(key)
        if not raw or (isinstance(value, str) and value.strip()):
            continue
        label = str(field.get("label") or key)
        try:
            credential_id = uuid.UUID(str(raw))
        except ValueError:
            raise CredentialError("invalid_values", f"「{label}」选择的凭证不存在") from None
        found = await session.get(PersonalCredential, credential_id)
        if found is None or found.user_id != user_id or not policy.same_scope(key, found.env_key):
            raise CredentialError("invalid_values", f"「{label}」选择的凭证不存在")
        out[key] = credential_id
    return out


async def _waiting(
    session: AsyncSession, row: CredentialRequest, keys: list[str], now: datetime
) -> list[CredentialRequest]:
    """同一用户、同一 AI 员工下，键全部被刚保存的值覆盖的其他未过期、要保存的请求。"""
    found = await session.scalars(
        select(CredentialRequest)
        .where(
            CredentialRequest.bot_id == row.bot_id,
            CredentialRequest.user_id == row.user_id,
            CredentialRequest.id != row.id,
            CredentialRequest.save.is_(True),
            CredentialRequest.status == "open",
            CredentialRequest.expires_at > now,
        )
        .order_by(CredentialRequest.created_at)
        .with_for_update(skip_locked=True)
        .execution_options(populate_existing=True)
    )
    return [r for r in found if {str(f["key"]) for f in r.fields} <= set(keys)]


async def _settle(
    session: AsyncSession,
    bot: Bot,
    user: User,
    row: CredentialRequest,
    keys: list[str],
    now: datetime,
    resumed: set[tuple[str | None, uuid.UUID | None]],
) -> str:
    """请求已被满足：标记已提交、续接来源对话、把卡片换成结果；返回结果卡与通知的结尾文字。

    `resumed` 记着这一次提交里已经排了续接的对话（会话键 + relay 会话）：一个对话只续接一次，
    同一对话的其余表单照样标记已提交，卡片也说「会继续」，但不再排第二个任务。
    """
    row.status, row.submitted_at, row.updated_at = "submitted", now, now
    conversation = (row.origin_session_key, row.origin_relay_session_id)
    if conversation in resumed:
        continuing = True
    else:
        continuing = await _resume(session, row, bot, user)
        if continuing:
            resumed.add(conversation)
    if continuing:
        tail = "AI 员工会继续之前的任务。"
    elif not row.save:
        tail = DISCARDED
    elif not row.origin_chat_id:
        tail = "平台会接着做。"
    else:
        tail = "下次执行时生效。" if row.origin_kind == "cron" else "下次对话时生效。"
    if row.save:
        card = cards.saved_card(row.id, keys, tail)
    else:
        card = cards.handoff_card(row.id, keys, tail, continuing=continuing)
    await _update_card(session, bot, row, card)
    if bot.platform == "wecom" and not continuing:
        names = "、".join(keys)
        notice = f"已保存 {names}，{tail}" if row.save else f"{names} 没有使用：{tail}"
        await _say(session, bot, row, "saved", notice)
    return tail


async def newer_turn_by_other(session: AsyncSession, row: CredentialRequest) -> bool:
    """来源那一轮之后，同一会话里是否已有别人发起的新请求。

    relay 会话在这期间不会变，会话核对拦不住；自动续接会接到别人的新请求上，
    还带着发起人的凭证。同一个人的新消息不算：续接消息引用了他的原始请求。
    """
    session_key = row.origin_session_key or row.origin_chat_id
    if row.origin_task_id is None or row.origin_event_id is None or not session_key:
        return False
    origin = await session.get(InboundEvent, row.origin_event_id)
    if origin is None:
        return False
    found = await session.scalar(
        select(Task.id)
        .join(InboundEvent, InboundEvent.id == Task.inbound_event_id)
        .where(
            Task.bot_id == row.bot_id,
            Task.session_key == session_key,
            Task.kind == "chat",
            Task.id > row.origin_task_id,
            InboundEvent.sender_platform_user_id.is_distinct_from(origin.sender_platform_user_id),
        )
        .limit(1)
    )
    return found is not None


async def _resume(session: AsyncSession, row: CredentialRequest, bot: Bot, user: User) -> bool:
    if row.origin_kind != "chat" or not row.origin_session_key or row.origin_event_id is None:
        return False
    if await session.get(InboundEvent, row.origin_event_id) is None:
        return False
    # 提问之后对话被重置或切走：续接会落进另一个对话，不排任务，卡片也就不承诺「继续」。
    current = await session.get(
        ChatSession, (bot.id, row.origin_session_key), populate_existing=True
    )
    if current is None or current.relay_session_id != row.origin_relay_session_id:
        return False
    # 提问之后会话里已经转到别人的请求：同样不续接（同一个人的新消息不挡路）。
    if await newer_turn_by_other(session, row):
        return False
    identity = await _identity(session, user.id, bot.platform)
    task = await tasks.enqueue(
        session,
        NewTask(
            bot_id=bot.id,
            kind=RESUME_KIND,
            user_id=user.id,
            session_key=row.origin_session_key,
            inbound_event_id=row.origin_event_id,
            dedupe_key=f"credential-request:{row.id}:resume",
            payload={
                "credential_request_id": str(row.id),
                # 来源那一轮可能还没结束：同一会话串行，等它收尾再续接。
                "serialize_session": True,
                "bot_key": bot.bot_key,
                "platform_user_id": identity.platform_user_id if identity else "",
                **await solo_group.inherited(session, row.origin_task_id),
            },
        ),
    )
    if task is None:
        return False
    row.resume_task_id = task.id
    return True


async def _update_card(
    session: AsyncSession,
    bot: Bot,
    row: CredentialRequest,
    card: dict[str, Any],
    *,
    tag: str | None = None,
) -> None:
    """飞书表单卡换成结果卡；没发出去（没有消息 ID）就不动。"""
    if bot.platform != "feishu" or row.request_outbox_id is None:
        return
    item = await session.get(OutboxItem, row.request_outbox_id)
    mid = (item.payload or {}).get("_feishu_message_id") if item else None
    if item is None or not mid:
        return
    await outbox.add(
        session,
        bot_id=bot.id,
        platform="feishu",
        kind="card_update",
        dedupe_key=f"credential-request:{row.id}:card:{tag or row.status}",
        target={
            "message_id": mid,
            "chat_id": item.target.get("chat_id"),
            "task_id": policy.card_task_id(row.id),
        },
        payload={"card": card},
    )


async def _say(
    session: AsyncSession, bot: Bot, row: CredentialRequest, tag: str, markdown: str
) -> None:
    if not row.delivery_chat_id:
        return
    # 送达会话就是本人私聊时，和发表单一样带上收件人，网关发送前复核。
    reached = await session.get(UserReached, (bot.id, row.user_id), populate_existing=True)
    identity = await _identity(session, row.user_id, bot.platform)
    private = (
        identity
        if reached is not None and reached.platform_chat_id == row.delivery_chat_id
        else None
    )
    await outbox.add(
        session,
        bot_id=bot.id,
        platform=bot.platform,
        kind="send",
        dedupe_key=f"credential-request:{row.id}:{tag}",
        target=_target(row.delivery_chat_id, row.user_id, private),
        payload={"markdown": markdown},
    )


async def _close(
    session: AsyncSession, row: CredentialRequest, status: str, card: dict[str, Any] | None = None
) -> None:
    row.status, row.updated_at = status, utcnow()
    bot = await session.get(Bot, row.bot_id)
    if bot is not None:
        default = cards.browser_expired_card if is_browser(row) else cards.expired_card
        await _update_card(session, bot, row, card or default(row.id))
    # 浏览器取到的密钥没有用上（取消、过期）：作废票据。
    await _discard_later(session, row)


async def cancel(session: AsyncSession, request_id: uuid.UUID, message: str) -> None:
    row = await session.get(
        CredentialRequest, request_id, with_for_update=True, populate_existing=True
    )
    if row is not None and row.status == "open":
        await _close(session, row, "cancelled", cards.failed_card(row.id, message))


async def expire_due(session: AsyncSession, now: datetime) -> int:
    # 一批里是各个机器人的请求：一张表单卡解不开，不能让整批回滚、每轮都卡在这里。
    sealed.tolerate_undecryptable(session)
    rows = (
        await session.scalars(
            select(CredentialRequest)
            .where(CredentialRequest.status == "open", CredentialRequest.expires_at < now)
            .order_by(CredentialRequest.expires_at)
            .limit(200)
            .with_for_update(skip_locked=True)
        )
    ).all()
    for row in rows:
        await _close(session, row, "expired")
    return len(rows)


async def cleanup(session: AsyncSession, now: datetime, *, limit: int = 500) -> int:
    doomed = (
        select(CredentialRequest.id)
        .where(CredentialRequest.status != "open", CredentialRequest.created_at < now - RETENTION)
        .order_by(CredentialRequest.created_at)
        .limit(limit)
        .scalar_subquery()
    )
    result = await session.execute(
        delete(CredentialRequest)
        .where(CredentialRequest.id.in_(doomed))
        .returning(CredentialRequest.id)
    )
    return len(result.all())


async def drop_finished_handoff(
    session: AsyncSession, request_id: uuid.UUID, *, task_id: int
) -> None:
    """续接轮收尾时擦掉一次性交付的值；任务还在排队或运行（例如被放回队列稍后再跑）就先留着。"""
    still_open = exists().where(Task.id == task_id, Task.status.in_(tasks.OPEN))
    await session.execute(
        update(CredentialRequest)
        .where(
            CredentialRequest.id == request_id,
            CredentialRequest.resume_task_id == task_id,
            CredentialRequest.handoff_enc.is_not(None),
            ~still_open,
        )
        .values(handoff_enc=None)
        .execution_options(synchronize_session=False)
    )


async def wipe_handoffs(session: AsyncSession, now: datetime) -> int:
    """兜底：续接任务已结束（或不在了）、或提交已超过最长留存时间的一次性交付值一律擦掉。"""
    live = exists().where(Task.id == CredentialRequest.resume_task_id, Task.status.in_(tasks.OPEN))
    result = await session.execute(
        update(CredentialRequest)
        .where(
            CredentialRequest.handoff_enc.is_not(None),
            (CredentialRequest.submitted_at < now - policy.HANDOFF_MAX_AGE) | ~live,
        )
        .values(handoff_enc=None)
        .returning(CredentialRequest.id)
        .execution_options(synchronize_session=False)
    )
    return len(result.all())
