"""展示自动开放的个人身份 MCP，管理 Git 技能和账号池 MCP 的全局发布。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import uuid
from typing import Any, Literal

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, Field, StrictBool
from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.api.deps import get_session, via_bot_token
from coreman.api.errors import ApiError, not_found
from coreman.api.permissions import require_roles
from coreman.api.routers.skill_catalog import audited
from coreman.api.security import verify_csrf
from coreman.core.assistants import extensions as ext
from coreman.core.assistants import managed_skills as managed
from coreman.core.db.models import AssistantRelease, BusinessSystem, Skill, SkillSource, User
from coreman.core.knowledge import mcp_pool
from coreman.core.systems_catalog import mcp_client
from coreman.core.timeutils import utcnow

_roles = require_roles(*ext.MANAGERS)


async def _manager(request: Request, user: User = Depends(_roles)) -> User:
    if via_bot_token(request):
        raise ApiError(403, 403, "机器人令牌不能管理全局发布")
    return user


router = APIRouter(
    prefix="/api/admin/assistants/extensions",
    tags=["assistants"],
    dependencies=[Depends(verify_csrf), Depends(_manager)],
)


class ToolRule(BaseModel, extra="forbid"):
    name: str = Field(min_length=1, max_length=128, pattern=r"^[^\s\p{Cc}\p{Cf}]+$")
    access: Literal["read", "write"]


class Prepare(BaseModel, extra="forbid"):
    skill_id: uuid.UUID
    system_key: None = None  # 兼容旧管理台提交技能时附带的空字段。
    revision: int
    tools: list[ToolRule] = Field(max_length=32, default_factory=list)
    background: StrictBool = False
    selected_env_groups: list[str] = Field(default_factory=list, max_length=100)
    data_source: str | None = None


class Publish(BaseModel, extra="forbid"):
    digest: str = Field(pattern="^[0-9a-f]{64}$")
    entrypoints: list[str] = Field(default_factory=list, max_length=100)
    allow_shared: StrictBool = False


def summary(row: AssistantRelease) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "digest": row.digest,
        "size": row.size,
        "background": row.background,
        "tools": row.tools,
        **({"config": row.skill_config} if row.skill_config else {}),
    }


def system_problem(system: BusinessSystem) -> str | None:
    if not system.enabled:
        return "业务系统已停用"
    if not system.mcp_url:
        return "未配置 MCP 地址"
    return None


@router.get("")
async def catalog(
    actor: User = Depends(_manager), session: AsyncSession = Depends(get_session)
) -> dict[str, Any]:
    published = {
        r.skill_id: (
            r,
            u.status == "active"
            and u.role in ext.MANAGERS
            and (not r.skill_config or u.role == managed.ADMIN),
        )
        for r, u in await session.execute(
            select(AssistantRelease, User)
            .join(User, User.id == AssistantRelease.set_by)
            .where(AssistantRelease.published, AssistantRelease.skill_id.is_not(None))
        )
    }
    pools = await mcp_pool.pooled_ids(session)
    targets = []
    for skill, source in await session.execute(
        select(Skill, SkillSource).join(SkillSource).order_by(Skill.name)
    ):
        current, authorized = published.get(skill.id, (None, False))
        if skill.deleted_at and not current:
            continue
        if skill.install_type == "mcp" and skill.mcp_sso:
            targets.append(
                {
                    "skill_id": str(skill.id),
                    "system_key": None,
                    "name": skill.name,
                    "kind": "system",
                    "revision": skill.revision,
                    "problem": None if skill.enabled and not skill.deleted_at else "技能已停用",
                    "release": None,
                }
            )
            continue
        problem = ext.skill_problem(skill, skill.id in pools)
        if skill.install_type == "git" and not source.git_url:
            problem = "技能来源未登记仓库"
        valid = not problem and authorized
        configured = managed.configured(skill)
        if configured and actor.role != managed.ADMIN:
            problem = "仅平台管理员可以发布带配置的技能"
        targets.append(
            {
                **({"config": managed.options(skill)} if configured else {}),
                "skill_id": str(skill.id),
                "system_key": None,
                "name": skill.name,
                "kind": "git" if skill.install_type == "git" else "pool",
                "revision": skill.revision,
                "problem": problem,
                "can_revoke": not (current and current.skill_config) or actor.role == managed.ADMIN,
                "release": {
                    **summary(current),
                    "valid": valid
                    and bool(current.skill_config) == configured
                    and current.revision == skill.revision
                    and current.source_version == source.version,
                }
                if current
                else None,
            }
        )
    for system in await session.scalars(
        select(BusinessSystem)
        .where(
            BusinessSystem.token_delivery == "mcp", BusinessSystem.managed_mcp_skill_id.is_(None)
        )
        .order_by(BusinessSystem.key)
    ):
        targets.append(
            {
                "skill_id": None,
                "system_key": system.key,
                "name": system.name,
                "kind": "system",
                "problem": system_problem(system),
                "revision": system.version,
                "release": None,
            }
        )
    return {"code": 0, "data": {"targets": targets}}


async def lock_releases(session: AsyncSession) -> None:
    # 仅涉及管理员发布操作，串行核算所有生效包的总量，避免并发超限。
    await session.execute(text("LOCK TABLE assistant_releases IN SHARE ROW EXCLUSIVE MODE"))


async def validate(session: AsyncSession, row: AssistantRelease, *, lock: bool = True) -> Skill:
    if row.skill_id is None:
        raise ApiError(409, 409, "业务系统 MCP 自动开放，旧候选已失效")
    for rule in row.tools:
        if rule["access"] == "read" and mcp_client.requires_write(rule):
            raise ApiError(409, 409, f"{rule['name']} 只能发布为写，请重新生成候选")
    skill = await session.get(Skill, row.skill_id, populate_existing=True, with_for_update=lock)
    if (
        skill
        and skill.revision == row.revision
        and managed.configured(skill) == bool(row.skill_config)
        and not ext.skill_problem(skill, await mcp_pool.pooled(session, skill.id))
    ):
        source = await session.get(
            SkillSource, skill.source_id, populate_existing=True, with_for_update=lock
        )
        if source and source.version == row.source_version:
            return skill
    raise ApiError(409, 409, "目录或授权已变化，请重新生成候选")


async def review_tools(
    session: AsyncSession,
    request: Request,
    row: AssistantRelease,
    target: Skill,
    *,
    recheck: bool = False,
) -> None:
    try:
        reply = await mcp_pool.call(
            session, request.app.state.cipher, target, 1, "tools/list", {}, fresh=True
        )
        listing = reply["result"]
        for rule in row.tools:
            tool = mcp_client.tool_definition(listing, rule["name"])
            hints = tool.get("annotations") or {}
            if rule["access"] == "read" and mcp_client.requires_write(hints):
                status = 409 if recheck else 422
                raise ApiError(
                    status,
                    status,
                    f"上游声明会修改数据的工具只能发布为写，请修改 {rule['name']} 的权限",
                )
            digest = mcp_client.tool_digest(listing, rule["name"])
            if recheck:
                if digest != rule["schema_digest"]:
                    raise ApiError(409, 409, f"{rule['name']} 工具定义已变化，请重新生成候选")
                continue
            schema = tool["inputSchema"]
            mcp_client.check_schema(schema)
            rule["inputSchema"] = schema
            rule["schema_digest"] = digest
            for key in ("readOnlyHint", "destructiveHint"):
                value = hints.get(key)
                rule[key] = value if isinstance(value, bool) else None
    except ApiError:
        raise
    except Exception:
        raise ApiError(422, 422, "请检查上游授权、工具名、输入参数定义") from None


@router.post("/prepare")
async def prepare(
    body: Prepare,
    request: Request,
    actor: User = Depends(_manager),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    if len({t.name for t in body.tools}) != len(body.tools):
        raise ApiError(422, 422, "工具名不能重复")
    row = AssistantRelease(
        id=uuid.uuid4(),
        skill_id=body.skill_id,
        revision=body.revision,
        background=body.background,
        tools=[t.model_dump() for t in body.tools],
        set_by=actor.id,
        expanded=0,
        size=0,
        published=False,
    )
    files: list[str] = []
    skill = await session.get(Skill, body.skill_id)
    if not skill or skill.revision != body.revision:
        raise ApiError(409, 409, "技能已变化")
    if problem := ext.skill_problem(skill, await mcp_pool.pooled(session, skill.id)):
        raise ApiError(422, 422, problem)
    if managed.configured(skill):
        if actor.role != managed.ADMIN:
            raise ApiError(403, 403, "仅平台管理员可以发布带配置的技能")
        if body.background:
            raise ApiError(422, 422, "带配置的技能仅支持本人在场时使用")
        try:
            row.skill_config = managed.configuration(
                skill, body.selected_env_groups, body.data_source
            )
            await managed.shared(session, request.app.state.cipher, row.skill_config)
        except ValueError:
            raise ApiError(
                422, 422, "请检查技能环境预设、个人变量名及数据源是否有效或冲突"
            ) from None
    elif body.selected_env_groups or body.data_source is not None:
        raise ApiError(422, 422, "技能不支持选择配置")
    if bool(body.tools) != (skill.install_type == "mcp"):
        raise ApiError(422, 422, "只有 MCP 需要指定工具")
    source = await session.get(SkillSource, skill.source_id)
    if source is None:
        raise not_found("技能来源不存在")
    row.source_version = source.version
    if skill.install_type == "git":
        cipher = request.app.state.cipher
        try:
            repo = ext.repository(skill, source, cipher)
            name = skill.name
            await session.commit()
            data, row.expanded, files = await asyncio.to_thread(ext.build_package, name, repo)
        except Exception:
            raise ApiError(422, 422, "登记来源不可用或技能包内容不符合要求") from None
        if row.skill_config:
            entries = [f for f in files if managed.ENTRY.fullmatch(f)]
            if not entries or len(data) > managed.MAX_ARCHIVE:
                raise ApiError(
                    422, 422, "带配置的技能需要 tools/ 下的 Python 入口，压缩包上限 4 MiB"
                )
            guide = await asyncio.to_thread(managed.guide, data)
            row.skill_config = {
                **row.skill_config,
                "entrypoints": entries,
                "guide_size": len(guide),
                "guide_digest": hashlib.sha256(guide).hexdigest(),
            }
        row.size = len(data)
        row.digest = hashlib.sha256(data).hexdigest()
        row.archive = cipher.encrypt_bytes(data, ext.aad(row.id))
    else:
        await review_tools(session, request, row, skill)
        row.digest = hashlib.sha256(
            json.dumps(
                [str(skill.id), skill.revision, source.version, row.tools, row.background],
                sort_keys=True,
            ).encode()
        ).hexdigest()
    await lock_releases(session)
    await validate(session, row)
    await session.execute(
        delete(AssistantRelease).where(
            AssistantRelease.skill_id == row.skill_id,
            ~AssistantRelease.published,
        )
    )
    session.add(row)
    await audited(
        session, request, actor, "assistant.extensions.prepare", str(row.id), summary(row)
    )
    return {"code": 0, "data": {**summary(row), "files": files}}


@router.get("/{release_id}/archive")
async def review_archive(
    release_id: uuid.UUID,
    request: Request,
    actor: User = Depends(_manager),
    session: AsyncSession = Depends(get_session),
) -> Response:
    """只供生成候选的管理员核对将发布的同一份字节。"""
    result = (
        await session.execute(
            select(AssistantRelease.archive, AssistantRelease.digest).where(
                AssistantRelease.id == release_id,
                ~AssistantRelease.published,
                AssistantRelease.set_by == actor.id,
            )
        )
    ).first()
    if not result or not result[0]:
        raise not_found("候选包不可用")
    data = request.app.state.cipher.decrypt_bytes(result[0], ext.aad(release_id))
    if hashlib.sha256(data).hexdigest() != result[1]:
        raise ApiError(409, 409, "候选包校验失败")
    return Response(
        data,
        media_type="application/gzip",
        headers={
            "Content-Disposition": f'attachment; filename="review-{release_id}.tar.gz"',
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.put("/{release_id}")
async def publish(
    release_id: uuid.UUID,
    body: Publish,
    request: Request,
    actor: User = Depends(_manager),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    async def candidate() -> AssistantRelease:
        row = await session.get(AssistantRelease, release_id, populate_existing=True)
        if row is None or row.published or row.set_by != actor.id or row.digest != body.digest:
            raise ApiError(409, 409, "候选已失效或摘要不匹配")
        return row

    # 拉取上游清单会提交事务。先核对读工具，再持锁重读候选，避免发布期间被替换。
    row = await candidate()
    if any(rule["access"] == "read" for rule in row.tools):
        target = await validate(session, row, lock=False)
        await review_tools(session, request, row, target, recheck=True)
    await lock_releases(session)
    row = await candidate()
    await validate(session, row)
    if config := row.skill_config:
        if actor.role != managed.ADMIN:
            raise ApiError(403, 403, "仅平台管理员可以发布带配置的技能")
        if bool(config["env_groups"]) != body.allow_shared:
            raise ApiError(422, 422, "请明确确认共享所选环境预设")
        if (
            not body.entrypoints
            or len(set(body.entrypoints)) != len(body.entrypoints)
            or not set(body.entrypoints) <= set(config["entrypoints"])
        ):
            raise ApiError(422, 422, "请从已预览的包内选择脚本入口")
        try:
            await managed.shared(session, request.app.state.cipher, config)
        except ValueError:
            raise ApiError(409, 409, "环境预设已不可用") from None
        row.skill_config = {**config, "entrypoints": body.entrypoints}
    elif body.entrypoints or body.allow_shared:
        raise ApiError(422, 422, "技能不支持脚本授权")
    if row.size:
        names = (
            await session.scalars(
                select(Skill.name)
                .join(AssistantRelease, Skill.id == AssistantRelease.skill_id)
                .where(
                    AssistantRelease.size > 0,
                    (AssistantRelease.id == release_id)
                    | (AssistantRelease.published & (AssistantRelease.skill_id != row.skill_id)),
                )
            )
        ).all()
        if len(names) != len({name.lower() for name in names}):
            raise ApiError(409, 409, "全局技能名称不能仅大小写不同")
    total, expanded, count = row.size, row.expanded, int(bool(row.size))
    for other in await session.scalars(select(AssistantRelease).where(AssistantRelease.published)):
        if row.skill_id == other.skill_id:
            await session.delete(other)
        elif other.size:
            count += 1
            total += other.size
            expanded += other.expanded
    if count > ext.MAX_SKILLS or max(total, expanded) > ext.MAX_TOTAL:
        raise ApiError(409, 409, "全局技能包数量或总大小超过上限")
    await session.flush()
    row.published = True
    row.set_by = actor.id
    row.set_at = utcnow()
    await audited(
        session, request, actor, "assistant.extensions.publish", str(row.id), summary(row)
    )
    return {"code": 0, "data": summary(row)}


@router.delete("/{release_id}")
async def revoke(
    release_id: uuid.UUID,
    request: Request,
    actor: User = Depends(_manager),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    await lock_releases(session)
    row = await session.get(AssistantRelease, release_id)
    if not row:
        raise not_found("发布不存在")
    if row.skill_config and actor.role != managed.ADMIN:
        raise ApiError(403, 403, "仅平台管理员可以撤销带配置的技能")
    await session.delete(row)
    await audited(session, request, actor, "assistant.extensions.revoke", str(row.id), summary(row))
    return {"code": 0, "data": {}}
