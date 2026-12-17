"""管理员选定的 Git 脚本。发布只存引用，批准后才为独立沙箱组装环境。"""

from __future__ import annotations

import base64
import gzip
import hashlib
import io
import json
import re
import tarfile
import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.assistants import eligibility, runtime, web_access
from coreman.core.crypto import Cipher
from coreman.core.db.models import AssistantRelease, Bot, RelayServer, RuntimeNode, Skill, User
from coreman.core.knowledge import installation, skill_policy
from coreman.core.personal_credentials import policy, store
from coreman.core.relay.agent_client import AgentError, call_agent

ENTRY = re.compile(r"tools/[A-Za-z0-9_][A-Za-z0-9_-]{0,99}\.py")
MAX_ARCHIVE = 4 * 1024 * 1024
ADMIN = "platform_admin"


def guide(archive: bytes) -> bytes:
    """普通回合仅挂载使用说明，完整代码留在审批后的独立沙箱。"""
    buf = io.BytesIO()
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as source:
        doc = source.extractfile("SKILL.md")
        if doc is None:
            raise ValueError("缺少技能说明")
        entry = tarfile.TarInfo("SKILL.md")
        entry.size = source.getmember("SKILL.md").size
        with (
            gzip.GzipFile(fileobj=buf, mode="wb", mtime=0) as stream,
            tarfile.open(fileobj=stream, mode="w") as out,
        ):
            out.addfile(entry, doc)
    return buf.getvalue()


def configured(skill: Skill) -> bool:
    return skill.install_type == "git" and bool(
        skill.env_groups or skill.user_env_vars or skill.selectable_env_groups or skill.data_sources
    )


def bindings(skill: Skill) -> dict[str, str]:
    # 独立别名避免撤销发布后，已绑定的凭证又进入通用助理环境。
    prefix = f"SKILL_{skill.id.hex[:12].upper()}_"
    return {
        k: prefix + k
        for k in skill.user_env_vars
        if not policy.key_problem(k)
        and not k.endswith("_PROXY")
        and not policy.key_problem(prefix + k)
    }


def options(skill: Skill) -> dict[str, Any]:
    aliases = bindings(skill)
    return dict(
        env_groups=skill.env_groups,
        selectable_env_groups=list(skill.selectable_env_groups),
        data_sources=list(skill.data_sources or {}),
        default_data_source=skill.default_data_source,
        user_env_vars=list(aliases),
        bindings=aliases,
        required_vars=[k for k, v in skill.user_env_vars.items() if v.get("required")],
    )


def configuration(skill: Skill, selected: list[str], source: str | None) -> dict[str, Any]:
    groups = skill_policy.selected_groups(skill, selected, source)
    aliases = bindings(skill)
    if any(v.get("required") and k not in aliases for k, v in skill.user_env_vars.items()):
        raise ValueError("不支持的必填凭证名")
    return dict(
        env_groups=groups,
        selected_env_groups=selected,
        data_source=source or skill.default_data_source,
        bindings=aliases,
        user_env_vars=list(aliases),
        entrypoints=[],
    )


def check_env(values: dict[str, str]) -> None:
    skill_policy.env_vars(values)
    if (
        any(policy.key_problem(k) or k.endswith("_PROXY") for k in values)
        or sum(len(k) + len(v.encode()) + 2 for k, v in values.items()) > 96 * 1024
    ):
        raise ValueError("技能环境变量无效")


async def shared(session: AsyncSession, cipher: Cipher, config: dict[str, Any]) -> dict[str, str]:
    values = await installation.preset_values(session, cipher, config["env_groups"])
    check_env(values)
    if values.keys() & config["bindings"].keys():
        raise ValueError("个人配置与预设冲突")
    return values


async def pool(session: AsyncSession, bot_id: uuid.UUID) -> RelayServer | None:
    row = (
        await session.execute(
            select(RelayServer, RuntimeNode)
            .join(RuntimeNode, RuntimeNode.id == RelayServer.runtime_node_id)
            .join(Bot, Bot.relay_server_id == RelayServer.id)
            .where(
                Bot.id == bot_id, RelayServer.assistant_pool, RelayServer.visibility != "private"
            )
        )
    ).first()
    if row:
        relay: RelayServer
        relay, node = row
        if node.capabilities.get(relay.model_provider, {}).get("assistant_skill_run_v1") is True:
            return relay
    return None


async def _target(
    session: AsyncSession, bot: Bot, arguments: dict[str, Any]
) -> tuple[AssistantRelease, RelayServer] | None:
    from coreman.core.assistants import extensions

    if (
        not bot.enabled
        or bot.kind != "assistant"
        or not bot.owner_id
        or await runtime.turn_blocker(session, bot)
    ):
        return None
    owner = await session.get(User, bot.owner_id)
    relay = await pool(session, bot.id)
    domains = await eligibility.setting(session, web_access.DOMAIN_KEY)
    if (
        not relay
        or not owner
        or owner.status != "active"
        or owner.source == "bootstrap"
        or not isinstance(domains, list)
        or not set(arguments["domains"]).issubset(domains)
    ):
        return None
    for row, name in await extensions.active(session, unattended=False):
        if (
            row.skill_config
            and str(row.id) == arguments["release_id"]
            and name == arguments["skill"]
            and arguments["entrypoint"] in row.skill_config["entrypoints"]
        ):
            return row, relay
    return None


async def available(session: AsyncSession, bot: Bot, arguments: dict[str, Any]) -> bool:
    return await _target(session, bot, arguments) is not None


async def execute(
    session: AsyncSession, cipher: Cipher, bot: Bot, arguments: dict[str, Any]
) -> dict[str, Any]:
    failed = {"error": "skill_unavailable_or_changed"}
    target = await _target(session, bot, arguments)
    if not target or not bot.owner_id:
        return failed
    row, relay = target
    try:
        values = await _environment(session, cipher, bot, row)
        # 排队期间只交接引用。节点实际领取时复查授权、配置和凭证绑定。
        scope = {
            "bot_id": str(bot.id),
            "owner_id": str(bot.owner_id),
            "arguments": arguments,
            "fingerprint": _fingerprint(values),
        }
        await session.commit()
        result = await call_agent(relay, cipher, "assistant-skill-run", scope)
    except policy.CredentialError:
        return {"error": "skill_credential_missing"}
    except (ValueError, AgentError):
        return failed
    output = result.get("output")
    if (
        result.get("ok") is not True
        or not isinstance(output, str)
        or any(v and v in output for v in values.values())
    ):
        return {"error": "skill_execution_failed"}
    return {"ok": True, "output": output}


def _fingerprint(values: dict[str, str]) -> str:
    return hashlib.sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()


async def _environment(
    session: AsyncSession, cipher: Cipher, bot: Bot, row: AssistantRelease
) -> dict[str, str]:
    config = row.skill_config
    if not config or not row.skill_id or not bot.owner_id:
        raise ValueError
    skill = await session.get(Skill, row.skill_id)
    if not skill:
        raise ValueError
    values = await shared(session, cipher, config)
    aliases = config["bindings"]
    if aliases:
        saved = await store.injected(
            session, cipher, bot_id=bot.id, user_id=bot.owner_id, keys=list(aliases.values())
        )
        inputs = {key: saved.env[alias] for key, alias in aliases.items() if alias in saved.env}
        try:
            values.update(skill_policy.user_inputs(skill, inputs))
        except ValueError:
            raise policy.CredentialError(
                "skill_credential_missing", "请通过安全表单绑定技能所需的个人凭证"
            ) from None
    check_env(values)
    return values


async def claim(
    session: AsyncSession, cipher: Cipher, node_id: uuid.UUID, provider: str, scope: dict[str, Any]
) -> dict[str, Any] | None:
    from coreman.core.assistants import extensions

    bot = await session.get(Bot, uuid.UUID(scope["bot_id"]))
    if not bot or str(bot.owner_id) != scope["owner_id"]:
        return None
    arguments = scope["arguments"]
    target = await _target(session, bot, arguments)
    if not target:
        return None
    row, relay = target
    if relay.runtime_node_id != node_id or relay.model_provider != provider:
        return None
    archive = await session.scalar(
        select(AssistantRelease.archive).where(
            AssistantRelease.id == row.id, AssistantRelease.published
        )
    )
    if not archive:
        return None
    values = await _environment(session, cipher, bot, row)
    package = cipher.decrypt_bytes(archive, extensions.aad(row.id))
    if (
        _fingerprint(values) != scope["fingerprint"]
        or hashlib.sha256(package).hexdigest() != row.digest
    ):
        return None
    return {
        "type": "assistant-skill-run",
        "release_id": str(row.id),
        "name": arguments["skill"],
        "sha256": row.digest,
        "archive": base64.b64encode(package).decode("ascii"),
        "entrypoint": arguments["entrypoint"],
        "args": arguments["args"],
        "domains": arguments["domains"],
        "env": values,
    }
