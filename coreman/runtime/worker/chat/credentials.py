"""个人凭证：本人触发的轮次注入本人在这个 AI 员工里保存的凭证，并下发向本人索取的本轮令牌。

对话轮按已验证的发言者算（私聊、群聊都一样，只给当前发言者自己的）；机器人之间协作、
同事答复后的续接这些轮次不注入；定时任务按执行人算。一次性交付的值只注入它自己的续接轮。
凭证值进 env，从不进提示词。
"""

from __future__ import annotations

import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models import Bot, CredentialRequest, User
from coreman.core.personal_credentials import policy, service, store
from coreman.runtime.worker.chat.models import Intake
from coreman.runtime.worker.context import TaskContext

API_PATH = "/api/runtime/credentials/requests"
_COLLABORATION_KEYS = ("collaboration_id", "collaboration_phase", "human_collaboration_id")
_NONE: frozenset[str] = frozenset()


def _strip(env: dict[str, str]) -> dict[str, str]:
    return {key: value for key, value in env.items() if not key.startswith(policy.ENV_PREFIX)}


def _names(names: tuple[str, ...]) -> str:
    return "、".join(f"`${name}`" for name in names)


def status(
    names: tuple[str, ...],
    *,
    once: tuple[str, ...] = (),
    once_lost: bool = False,
) -> str:
    """本轮块里的个人凭证状态。

    `once`：本轮注入的一次性密钥；`once_lost`：这是一次性交付的续接轮，但值已经不在了。
    """
    have = (
        "- 个人凭证：当前发言者已在本 AI 员工保存（环境变量，只给名字）" + _names(names) + "。"
        if names
        else "- 个人凭证：当前发言者在本 AI 员工还没有保存个人凭证。"
    )
    if once:
        have += (
            "本轮有用户刚提交的一次性密钥：" + _names(once) + "。只在本轮的环境里，"
            "本轮结束即删除，下一轮不会再有；本轮没能用上就重新索取。"
        )
    elif once_lost:
        have += "用户提交的一次性密钥已不可用（例如等待续接太久已被删除）；仍然需要就重新索取。"
    return have


# 发言者身份未知、或账号不可用（停用、引导管理员）时的本轮状态：规则照挂，稳定段不随人变。
UNAVAILABLE = "- 个人凭证：本轮发言者身份未验证或账号不可用，不能索取或使用个人凭证。"
# 个人助理里平台自己发起的一轮：所有者不在场，凭证不注入、也不发索取用的令牌。
OWNER_ABSENT = (
    "- 个人凭证：本轮由平台发起、所有者不在场，不能索取或使用个人凭证；"
    "需要时把要做的事告诉所有者，由他在私聊里让你做。"
)
# 个人助理调度来的一轮：提问人不在场，已保存的照常可用，但发不了表单、索取不了新的。
STORED_ONLY = (
    "- 个人凭证：本轮由提问人的个人助理代为发起，提问人不在场，不能向他索取凭证。"
    "{have}缺凭证时按本轮说明返回 blocked，并写出需要的环境变量名。"
)


def guidance(origin_kind: str) -> str:
    """个人凭证的索取方法与规则（system prompt）；已保存哪些、本轮有没有一次性密钥见 `status`。"""
    if origin_kind == "cron":
        # 定时任务没有会话可续：提交后不会再唤醒本轮，新值要等下一次定时运行。
        keep = "定时任务里 `save` 必须为 true：一次性密钥没有续接轮可用。\n"
        after = (
            "调用成功后在输出里说明本次缺少凭证、已向用户发送安全表单，然后结束本轮；"
            "这是定时任务，用户提交后不会续接本轮，新值从下一次定时运行起生效。\n"
        )
    else:
        keep = (
            "`save` 决定值要不要留下：\n"
            "- `true`：本人自己的账号、密码、API Key，以后还要代他使用。"
            "保存后本人之后的每一轮都会注入，本人可以在「我的凭证」里查看和删除。\n"
            "- `false`（默认）：一次性密钥，例如要你写进服务器、配置文件、密钥库或 CI 变量的值。"
            "只注入提交后续接的那一轮，那一轮结束即删除，不会保存。拿不准时用 false。\n"
        )
        after = (
            "调用成功后简短告诉用户「已发送安全表单，请填写」，"
            "然后结束本轮；用户提交后系统会自动让你继续，届时变量已经在环境里。\n"
            "要把密码或密钥交给业务系统的某个操作（systems_describe 里带 `secret_fields`，"
            "systems_call 会拒绝它）时，索取请求加上 `deliver`，值不会进你的环境，"
            "由平台以用户本人的身份直接提交给那个操作：\n"
            "```bash\n"
            'curl -sS -X POST "$COREMAN_CREDENTIAL_URL" '
            '-H "Authorization: Bearer $COREMAN_CREDENTIAL_TOKEN" '
            "-H 'Content-Type: application/json' "
            """-d '{"fields":[{"key":"DEMO_SECRET","label":"Demo 系统密码","secret":true}],"""
            """"purpose":"把你的 Demo 系统密码设置好","save":false,"""
            """"deliver":{"system":"demo","operation_id":"setDemoSecret","""
            """"path_params":{"id":"42"},"field":"secret"}}'\n"""
            "```\n"
            "`deliver` 里写操作的其余参数（path_params、query、body），`field` 是接收密钥的那个"
            "body 字段，必须在 `secret_fields` 里；"
            "`fields` 只能有一个 secret 字段，`save` 为 false。"
            "用户提交后续接消息会告诉你调用结果，照结果如实回复。\n"
            "在用户本人的浏览器里用 `secret.capture` 取到的密钥（脚本结果里只有句柄 "
            '`{"$secret":"bsec_…"}`）不要设法读出来，把句柄编号放进 `source` 交给平台，'
            "不写 `fields` 和 `save`，`deliver` 同上：\n"
            "```bash\n"
            'curl -sS -X POST "$COREMAN_CREDENTIAL_URL" '
            '-H "Authorization: Bearer $COREMAN_CREDENTIAL_TOKEN" '
            "-H 'Content-Type: application/json' "
            """-d '{"source":{"browser_secret":"bsec_…"},"purpose":"把你的 Demo 系统密码设置好","""
            """"deliver":{"system":"demo","operation_id":"setDemoSecret","field":"secret"}}'\n"""
            "```\n"
            "平台会在私聊里发一张确认卡，用户每次都要点「确认提交」，平台才以他的身份取出密钥、"
            "直接提交给那个操作；只能这样投递，不能存成个人凭证。只有取密的本人、只在对话里能用。"
            "提示密钥已失效（`browser_secret_gone`，或续接消息这样说）时，重新用 `secret.capture` "
            "取一次再发起。\n"
        )
    return (
        "\n\n# 个人凭证\n"
        "已保存的个人凭证会以环境变量注入当前发言者本人触发的轮次，变量名见本轮块。"
        "\n任务需要当前发言者本人提供账号、密码或密钥而环境变量里没有，"
        "或者调用时提示凭证无效，就向本人索取：\n"
        "```bash\n"
        'curl -sS -X POST "$COREMAN_CREDENTIAL_URL" '
        '-H "Authorization: Bearer $COREMAN_CREDENTIAL_TOKEN" '
        "-H 'Content-Type: application/json' "
        """-d '{"fields":[{"key":"DEMO_API_KEY","label":"Demo 系统 API Key","secret":true}],"""
        """"purpose":"查询你在 Demo 系统里的订单","save":true}'\n"""
        "```\n"
        "`key` 是环境变量名（大写字母、数字、下划线），`label` 是给用户看的名字，"
        "账号这类非机密字段把 `secret` 设为 false。"
        + keep
        + after
        + "规则：不得让用户在聊天里发送密码或密钥；接口地址与令牌只在本轮有效。"
        "一次性密钥只写进用户要求的那个位置：用变量引用写入"
        "（例如 `yq -i '.values.X = strenv(X)' 文件`），不要把值写成命令里的字面量；"
        "核对时只看键是否存在或比对哈希，不要 `cat`、`git diff`、`git show` 含值的内容；"
        "不要另存副本。"
    )


async def _handoff(
    session: AsyncSession, ctx: TaskContext, intake: Intake
) -> CredentialRequest | None:
    """本轮是一次性交付的续接轮时，返回那条请求；其余轮次一律没有。"""
    raw_id = ctx.task.payload.get("credential_request_id")
    if ctx.task.kind != service.RESUME_KIND or not raw_id:
        return None
    row = await session.get(CredentialRequest, uuid.UUID(str(raw_id)), populate_existing=True)
    if (
        row is None
        or row.save
        # 直接投递的值已交给业务系统，续接轮什么都不注入。
        or row.deliver is not None
        or row.resume_task_id != ctx.task.id
        or row.bot_id != intake.bot.id
        or row.user_id != intake.speaker.user_id
    ):
        return None
    return row


async def _apply(
    session: AsyncSession,
    ctx: TaskContext,
    *,
    bot: Bot,
    user_id: uuid.UUID,
    cap: policy.Capability,
    extra: str,
    env: dict[str, str],
    handoff: CredentialRequest | None = None,
) -> tuple[str, dict[str, str], frozenset[str]]:
    env = _strip(env)
    extra += guidance(cap.origin_kind)
    user = await session.get(User, user_id, populate_existing=True)
    if user is None or user.status != "active" or user.source == "bootstrap":
        ctx.turn_notes.append(UNAVAILABLE)
        return extra, env, _NONE
    found = await store.injected(
        session, ctx.cipher, bot_id=bot.id, user_id=user_id, assistant_turn=bot.kind == "assistant"
    )
    env.update(found.env)
    # 一次性交付压过同名的个人凭证：用户这一次给的就是这一次要用的。
    once = (
        store.handed_off(ctx.cipher, handoff, assistant_turn=bot.kind == "assistant")
        if handoff is not None
        else store.Injected({}, _NONE, ())
    )
    env.update(once.env)
    ctx.personal_credentials_injected = bool(found.env or once.env)
    env[policy.ENV_PREFIX + "URL"] = ctx.public_base_url.rstrip("/") + API_PATH
    env[policy.ENV_PREFIX + "TOKEN"] = policy.issue_capability(
        ctx.cipher, cap, ttl_seconds=bot.sse_timeout_seconds + policy.CAPABILITY_GRACE
    )
    ctx.turn_notes.append(
        status(
            tuple(name for name in found.names if name not in once.env),
            once=once.names,
            once_lost=handoff is not None and not once.names,
        )
    )
    return extra, env, found.secret_values | once.secret_values


def withhold(ctx: TaskContext, extra: str, env: dict[str, str]) -> tuple[str, dict[str, str]]:
    """所有者不在场的一轮：规则照挂（同一会话的稳定段不随轮次变），凭证与令牌都不给。"""
    ctx.turn_notes.append(OWNER_ABSENT)
    return extra + guidance("chat"), _strip(env)


async def configure(
    session: AsyncSession,
    ctx: TaskContext,
    intake: Intake,
    extra: str,
    env: dict[str, str],
    *,
    relay_session_id: uuid.UUID,
) -> tuple[str, dict[str, str], frozenset[str]]:
    payload = ctx.task.payload
    user_id = intake.speaker.user_id
    if intake.bot.platform not in service.PLATFORMS or any(
        payload.get(key) for key in _COLLABORATION_KEYS
    ):
        return extra, _strip(env), _NONE
    if user_id is None:
        # 群里身份未知的人说话：规则照挂，system prompt 不因换人而变；本轮块说明用不了。
        ctx.turn_notes.append(UNAVAILABLE)
        return extra + guidance("chat"), _strip(env), _NONE
    cap = policy.Capability(
        task_id=ctx.task.id,
        bot_id=intake.bot.id,
        user_id=user_id,
        origin_kind="chat",
        chat_id=intake.chat_id,
        chat_type=intake.chat_type,
        session_key=intake.session_key,
        relay_session_id=relay_session_id,
        event_id=intake.inbound.id,
        cron_job_id=None,
    )
    return await _apply(
        session,
        ctx,
        bot=intake.bot,
        user_id=user_id,
        cap=cap,
        extra=extra,
        env=env,
        handoff=await _handoff(session, ctx, intake),
    )


async def configure_cron(
    session: AsyncSession,
    ctx: TaskContext,
    *,
    bot: Bot,
    actor_id: uuid.UUID,
    job_id: uuid.UUID,
    extra: str,
    env: dict[str, str],
) -> tuple[str, dict[str, str], frozenset[str]]:
    if bot.platform not in service.PLATFORMS:
        return extra, _strip(env), _NONE
    cap = policy.Capability(
        task_id=ctx.task.id,
        bot_id=bot.id,
        user_id=actor_id,
        origin_kind="cron",
        chat_id=f"cron:{job_id}",
        chat_type="cron",
        session_key=None,
        relay_session_id=None,
        event_id=None,
        cron_job_id=job_id,
    )
    return await _apply(session, ctx, bot=bot, user_id=actor_id, cap=cap, extra=extra, env=env)


def stored_status(names: tuple[str, ...]) -> str:
    """个人助理调度来的一轮的本轮状态：已保存了哪些（只给名字）。"""
    have = (
        "他已在本 AI 员工保存（环境变量，只给名字）" + _names(names) + "，可以直接使用。"
        if names
        else "他在本 AI 员工还没有保存个人凭证。"
    )
    return STORED_ONLY.format(have=have)


async def stored_only(
    session: AsyncSession,
    ctx: TaskContext,
    intake: Intake,
    extra: str,
    env: dict[str, str],
) -> tuple[str, dict[str, str], frozenset[str]]:
    """只注入发言者在这位员工名下已保存的凭证；不下发索取用的地址与令牌，规则也不进提示词。"""
    env = _strip(env)
    user_id = intake.speaker.user_id
    if intake.bot.platform not in service.PLATFORMS or user_id is None:
        return extra, env, _NONE
    found = await store.injected(
        session,
        ctx.cipher,
        bot_id=intake.bot.id,
        user_id=user_id,
        assistant_turn=intake.bot.kind == "assistant",
    )
    env.update(found.env)
    ctx.turn_notes.append(stored_status(found.names))
    ctx.personal_credentials_injected = bool(found.env)
    return extra, env, found.secret_values
