"""API 调用方的群承接模式：以配置里的服务账号身份，在群的主会话里跑一轮。

调用方为某个 AI 员工配了群承接（`api_client_group_routes`），驱动它时就只走这条路：请求里
不能指定员工，执行身份锁死为配置里的服务账号；不要求飞书身份、私聊过和使用白名单。结果直接
发在群里、进群主会话的上下文。写操作的确认卡也发到群里，由群里有权限的人点，按点卡人身份
执行（见 `writes.card_clicker`）。

调用方可以要求静默（群里什么都不发，结果只经查询接口返回，口径同私聊模式的静默），也可以要求
在这个任务自己的新会话里跑（`new_session`：不进群主会话的上下文，也不排在群里的轮次后面）。

「仅静默」承接是没有群的配置（`chat_id` 为空）：同样以服务账号执行，但只接受 `silent: true`，跑在
任务自己的独立会话里，飞书里什么都不发。这种任务的 `chat_id` 存的就是它的会话键（`api:<id>`）。
见 docs/superpowers/specs/2026-11-25-api-client-group-delivery.md。
"""

from __future__ import annotations

import uuid
from typing import Any

import httpx
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.api_tasks.tokens import TokenError
from coreman.core.bus import tasks
from coreman.core.crypto import Cipher
from coreman.core.db.models import ApiClient, ApiClientGroupRoute, ApiTask, Bot, Task, User
from coreman.core.logging import get_logger
from coreman.core.platforms.feishu import FeishuError
from coreman.core.prompting.system_prompt import Speaker

log = get_logger(__name__)

# 任务载荷里的标记：这一轮（及其续接轮）是群承接模式发起的。
PAYLOAD_KEY = "api_group"
# 任务载荷里的标记：群承接模式的这一轮跑在任务自己的新会话里，不在群主会话里。
NEW_SESSION_KEY = "api_new_session"
# 每个（AI 员工, 群）里群模式发起、还在排队的任务最多这么多条；真人提问不计。
QUEUE_MAX = 5
QUEUE_FULL = "queue_full"
REPLY_TARGET_INVALID = "reply_target_invalid"
SPEAKER_PREFIX = "api-group:"
PREVIEW = 500


def is_group_payload(payload: dict[str, Any] | None) -> bool:
    payload = payload or {}
    return payload.get(PAYLOAD_KEY) is True and bool(payload.get("api_client"))


def is_group_row(row: ApiTask) -> bool:
    return row.client_key is not None and row.target == "chat"


def is_silent_only_row(row: ApiTask) -> bool:
    """「仅静默」承接发起的任务：没有群，`chat_id` 是任务自己的会话键。"""
    from coreman.core.api_tasks.service import client_session_key

    return is_group_row(row) and row.chat_id == client_session_key(row.id)


def service_usable(user: User | None) -> bool:
    return user is not None and user.status == "active" and user.source == "service"


async def routes_for(
    session: AsyncSession, client_key: str, bot_id: uuid.UUID, *, groups_only: bool = False
) -> list[ApiClientGroupRoute]:
    return list(
        await session.scalars(
            select(ApiClientGroupRoute)
            .where(
                ApiClientGroupRoute.client_key == client_key,
                ApiClientGroupRoute.bot_id == bot_id,
                *([ApiClientGroupRoute.chat_id.is_not(None)] if groups_only else []),
            )
            .order_by(ApiClientGroupRoute.created_at, ApiClientGroupRoute.id)
        )
    )


async def route_of(session: AsyncSession, row: ApiTask) -> ApiClientGroupRoute | None:
    """任务发起时用的那条配置，仍在且仍绑同一个服务账号；否则 None。"""
    if not is_group_row(row):
        return None
    route: ApiClientGroupRoute | None = await session.scalar(
        select(ApiClientGroupRoute).where(
            ApiClientGroupRoute.client_key == row.client_key,
            ApiClientGroupRoute.bot_id == row.bot_id,
            ApiClientGroupRoute.chat_id.is_(None)
            if is_silent_only_row(row)
            else ApiClientGroupRoute.chat_id == row.chat_id,
        )
    )
    if route is None or route.service_user_id != row.user_id:
        return None
    return route


def speaker(route: ApiClientGroupRoute, user: User) -> Speaker:
    """群模式这一轮的发言者：服务账号，没有飞书身份（同告警回合，不伪造）。"""
    return Speaker(f"{SPEAKER_PREFIX}{route.id}", user.id, user.login_name, user.display_name)


def trigger_text(client_name: str, prompt: str, images: int = 0) -> str:
    """群里的第一句：在哪个系统里发起、要做什么、附了几张图。"""
    body = prompt if len(prompt) <= PREVIEW else prompt[:PREVIEW] + f"…（共 {len(prompt)} 字）"
    quoted = "\n".join(f"> {line}" if line.strip() else ">" for line in body.splitlines())
    attached = f"（附 {images} 张图片）" if images else ""
    return f"在「{client_name}」里发起{attached}\n{quoted}"


def _pick(
    routes: list[ApiClientGroupRoute], chat_id: str | None, *, silent: bool = True
) -> ApiClientGroupRoute:
    """指定了群就用那个群；没指定时，静默的优先用「仅静默」承接，其余用唯一的那个群。"""
    silent_only = next((route for route in routes if route.chat_id is None), None)
    if chat_id is None and silent and silent_only is not None:
        return silent_only
    routes = [route for route in routes if route.chat_id is not None]
    if not routes and chat_id is None:
        raise TokenError(422, "这个 AI 员工只配了「仅静默」承接，必须传 silent=true")
    if chat_id is None:
        if len(routes) > 1:
            raise TokenError(422, "这个 AI 员工配了多个承接群，请用 chat_id 指定在哪个群发起")
        return routes[0]
    found = next((route for route in routes if route.chat_id == chat_id), None)
    if found is None:
        raise TokenError(404, "调用方没有为这个 AI 员工配置该群的群承接")
    return found


async def queued(session: AsyncSession, bot_id: uuid.UUID, chat_id: str) -> int:
    """这个群里群模式发起、还在排队（不含正在执行）的任务数。"""
    count = await session.scalar(
        select(func.count())
        .select_from(ApiTask)
        .join(Task, Task.id == ApiTask.task_id)
        .where(
            ApiTask.client_key.is_not(None),
            ApiTask.target == "chat",
            ApiTask.bot_id == bot_id,
            ApiTask.chat_id == chat_id,
            Task.status == "queued",
            Task.cancel_requested_at.is_(None),
        )
    )
    return int(count or 0)


async def silent_only_open(
    session: AsyncSession, client_key: str, bot_id: uuid.UUID, user_id: uuid.UUID
) -> int:
    """这个调用方以这个服务账号驱动这个 AI 员工、「仅静默」承接里还没结束的任务数。"""
    count = await session.scalar(
        select(func.count())
        .select_from(ApiTask)
        .join(Task, Task.id == ApiTask.task_id)
        .where(
            ApiTask.client_key == client_key,
            ApiTask.target == "chat",
            ApiTask.bot_id == bot_id,
            ApiTask.user_id == user_id,
            ApiTask.chat_id == func.concat("api:", ApiTask.id),
            Task.status.in_(tasks.OPEN),
            Task.cancel_requested_at.is_(None),
        )
    )
    return int(count or 0)


async def create(
    session: AsyncSession,
    *,
    client: ApiClient,
    bot: Bot,
    routes: list[ApiClientGroupRoute],
    subject: str | None,
    prompt: str,
    request_id: str | None,
    chat_id: str | None,
    images: list[uuid.UUID] | None,
    allowed_writes: list[str] | None = None,
    reply_to_message_id: str | None = None,
    silent: bool = False,
    new_session: bool | None = None,
    requested_model: str | None = None,
    cipher: Cipher | None = None,
) -> tuple[ApiTask, bool]:
    """群模式发起一轮；返回 (任务, 是否新建)。调用方负责提交。

    `allowed_writes` 照样限定能做的写操作（名单外的直接拒绝），名单里的照常发确认卡到群里。
    `silent` 同私聊模式：写操作都登记在调用方静默清单里才静默，否则整个任务回退成普通群模式。
    `new_session` 时会话键是这个任务自己的（同私聊模式的独立会话），群主会话不受影响。
    「仅静默」承接没有群可以回退：写操作有没登记的直接拒绝。
    `reply_to_message_id` 必须是承接群里的消息：飞书的回复接口按原消息所在的会话发，不核对
    就能借它把回复发进 AI 员工所在的别的群。"""
    from coreman.core.api_tasks import service

    if subject is not None:
        raise TokenError(
            422,
            "这个调用方驱动该 AI 员工走群承接模式，执行身份固定为配置的服务账号，请求里不能带 user",
        )
    if silent and reply_to_message_id is not None:
        raise TokenError(422, "静默执行不往群里发消息，不能带 reply_to_message_id")
    route = _pick(routes, chat_id, silent=silent)
    silent_only = route.chat_id is None
    if silent_only and new_session is False:
        raise TokenError(422, "「仅静默」承接固定在独立会话中运行，不能传 new_session=false")
    use_new_session = silent_only or bool(new_session)
    if requested_model is not None and not use_new_session:
        raise TokenError(422, "群承接模式指定 model 时必须传 new_session=true")
    user = await session.get(User, route.service_user_id, populate_existing=True)
    if user is None or not service_usable(user):
        raise TokenError(409, "承接配置的服务账号不存在、已停用或不是服务账号")
    await service.check_bot(session, client.bot_ids, bot, None, "调用方没有授权驱动该 AI 员工")
    unregistered = service.check_silent(client, silent, allowed_writes)
    if silent_only and unregistered is not None:
        raise TokenError(
            422, "这些写操作没有登记进调用方的静默清单，不能静默执行：" + "、".join(unregistered)
        )
    if reply_to_message_id is not None:
        assert cipher is not None
        if await message_chat(bot, cipher, reply_to_message_id) != route.chat_id:
            raise TokenError(
                422,
                "reply_to_message_id 不是承接群里的消息，或 AI 员工读不到这条消息",
                REPLY_TARGET_INVALID,
            )
    # 和私聊模式同一口径：图片按顺序去重后算进幂等指纹和同内容去重。
    wanted = list(dict.fromkeys(images or []))
    fingerprint: tuple[Any, ...] = (
        user.id,
        bot.id,
        prompt,
        wanted,
        silent,
        service.writes_key(allowed_writes),
        reply_to_message_id,
        use_new_session,
        requested_model,
        route.chat_id,
    )
    if request_id is not None:
        replay = await service.client_replay(session, client, request_id, fingerprint)
        if replay is not None:
            return replay, False
    await session.execute(
        select(ApiClient.app_key).where(ApiClient.app_key == client.app_key).with_for_update()
    )
    # 同一个群的排队数跨调用方统计：按（AI 员工, 群）串行数名额，不会被并发挤破。
    await session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
        {"key": f"api-group:{bot.id}:{route.chat_id}"},
    )
    if request_id is not None:
        replay = await service.client_replay(session, client, request_id, fingerprint)
        if replay is not None:
            return replay, False
    same = await service.open_duplicate(session, client, fingerprint)
    # 是哪个群（或「仅静默」）已经算在指纹里。
    if same is not None and is_group_row(same):
        return same, False
    await service.validate_requested_model(session, bot, requested_model)
    if route.chat_id is None:
        limit = service.MAX_OPEN_PER_CLIENT_USER
        if await silent_only_open(session, client.app_key, bot.id, user.id) >= limit:
            raise TokenError(
                429, f"已有 {limit} 个静默任务未结束，这条没有接收，请稍后再发起", QUEUE_FULL
            )
    elif await queued(session, bot.id, route.chat_id) >= QUEUE_MAX:
        raise TokenError(
            429,
            f"这个群里已有 {QUEUE_MAX} 条 API 任务在排队，这条没有接收，请稍后再发起",
            QUEUE_FULL,
        )
    from coreman.core.api_tasks import uploads

    # 上传归属和私聊模式同一口径：(调用方, 执行身份)，这里的执行身份是配置里的服务账号。
    image_ids = await uploads.claim(session, client_key=client.app_key, user_id=user.id, ids=wanted)
    task_id = uuid.uuid4()
    row = ApiTask(
        id=task_id,
        client_key=client.app_key,
        image_ids=image_ids,
        user_id=user.id,
        bot_id=bot.id,
        request_id=request_id,
        prompt=prompt,
        target="chat",
        chat_id=route.chat_id or service.client_session_key(task_id),
        allowed_writes=allowed_writes,
        reply_to_message_id=reply_to_message_id,
        silent=silent and unregistered is None,
        silent_unregistered=unregistered,
        new_session=use_new_session,
        requested_model=requested_model,
    )
    session.add(row)
    await session.flush()
    extra: dict[str, Any] = {"api_client": client.app_key, PAYLOAD_KEY: True}
    if row.silent:
        extra[service.SILENT_KEY] = True
    if use_new_session:
        extra[NEW_SESSION_KEY] = True
    else:
        # 群主会话里有人的轮次在跑就排在后面，不打断人；新会话不用等。
        extra["serialize_session"] = True
    return await service.start_turn(
        session,
        row,
        bot=bot,
        user=user,
        pid="",
        # 静默：群里连「在某系统里发起」这句也不发。
        trigger=None if row.silent else trigger_text(client.name, prompt, len(image_ids)),
        session_key=service.client_session_key(row.id) if use_new_session else row.chat_id,
        extra=extra,
        images=image_ids,
    ), True


async def message_chat(bot: Bot, cipher: Cipher, message_id: str) -> str | None:
    """用 AI 员工的身份读一条飞书消息，返回它所在的群；读不到（不存在、已撤回、不在群里、
    凭证或网络问题）返回 None。"""
    from coreman.core.chat.collaboration_setup import credentials
    from coreman.core.platforms.feishu import FeishuClient

    try:
        config = credentials(bot, cipher)
    except ValueError:
        return None
    client = FeishuClient(config["app_id"], config["app_secret"])
    try:
        body = await client.call("GET", f"/open-apis/im/v1/messages/{message_id}")
    except (FeishuError, httpx.HTTPError) as exc:
        log.info("api_group_reply_target_unreadable", error=type(exc).__name__)
        return None
    finally:
        await client.aclose()
    items = ((body or {}).get("data") or {}).get("items") or []
    item = next(
        (i for i in items if isinstance(i, dict) and i.get("message_id") == message_id), None
    )
    if item is None or item.get("deleted"):
        return None
    chat = item.get("chat_id")
    return chat if isinstance(chat, str) and chat else None


async def upload_owner(
    session: AsyncSession, client: ApiClient, bot_key: str, chat_id: str | None
) -> User:
    """群承接模式上传图片的归属：这个调用方为这个 AI 员工配的（那个群的）服务账号。

    和发起时认领用同一个执行身份，别的员工名下的上传认领不了。"""
    from coreman.core.api_tasks import service

    bot = await service.bot_by_key(session, bot_key)
    routes = await routes_for(session, client.app_key, bot.id)
    # 同时配了群和「仅静默」时，不带 chat_id 算「仅静默」的：给群任务传图要带 chat_id。
    if not routes:
        raise TokenError(422, "调用方没有为这个 AI 员工配置服务账号承接，上传图片请带 user")
    route = _pick(routes, chat_id)
    user = await session.get(User, route.service_user_id)
    if user is None or not service_usable(user):
        raise TokenError(409, "承接配置的服务账号不存在、已停用或不是服务账号")
    return user


async def bot_chats(
    session: AsyncSession, bot_id: uuid.UUID, cipher: Cipher
) -> list[dict[str, str]]:
    """AI 员工所在的飞书群（群名 + chat_id）。取不到（凭证、权限、网络）就返回空，页面仍可手填。"""
    from coreman.core.chat.collaboration_setup import bot_groups

    bot = await session.get(Bot, bot_id)
    if bot is None or bot.platform != "feishu":
        return []
    try:
        return await bot_groups(bot, cipher)
    except (ValueError, FeishuError, httpx.HTTPError) as exc:
        log.warning("group_route_bot_chats_failed", bot_id=str(bot_id), error=type(exc).__name__)
        return []


async def options(
    session: AsyncSession, bot_id: uuid.UUID | None, cipher: Cipher
) -> dict[str, Any]:
    """建配置时可选的群和服务账号：AI 员工所在的群、告警来源的群、在用的服务账号。"""
    from coreman.core.db.models import BotAlertSource

    sources = (
        list(
            await session.scalars(
                select(BotAlertSource)
                .where(BotAlertSource.bot_id == bot_id)
                .order_by(BotAlertSource.created_at)
            )
        )
        if bot_id is not None
        else []
    )
    users = list(
        await session.scalars(
            select(User)
            .where(User.source == "service", User.status == "active")
            .order_by(User.login_name)
        )
    )
    return {
        "bot_chats": await bot_chats(session, bot_id, cipher) if bot_id is not None else [],
        "alert_sources": [
            {"chat_id": s.chat_id, "service_user_id": str(s.service_user_id)} for s in sources
        ],
        "service_users": [
            {"id": str(u.id), "login_name": u.login_name, "display_name": u.display_name}
            for u in users
        ],
    }
