"""从已登记的技能和系统生成候选，由管理员核对内容后全局发布。"""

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
from coreman.core.auth.system_access import token_subject
from coreman.core.db.models import AssistantRelease, BusinessSystem, Skill, SkillSource, User
from coreman.core.knowledge import mcp_pool
from coreman.core.systems_catalog import mcp_client, service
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
    skill_id: uuid.UUID | None = None
    system_key: str | None = None
    revision: int
    tools: list[ToolRule] = Field(max_length=32, default_factory=list)
    background: StrictBool = False


class Publish(BaseModel, extra="forbid"):
    digest: str = Field(pattern="^[0-9a-f]{64}$")


def summary(row: AssistantRelease) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "digest": row.digest,
        "size": row.size,
        "background": row.background,
        "tools": row.tools,
    }


def system_problem(system: BusinessSystem) -> str | None:
    if not system.enabled or system.token_delivery != "mcp" or not system.mcp_url:
        return "业务系统已停用或未配置 MCP"
    return None


@router.get("")
async def catalog(session: AsyncSession = Depends(get_session)) -> dict[str, Any]:
    published = {
        (r.skill_id, r.system_key): (r, u.status == "active" and u.role in ext.MANAGERS)
        for r, u in await session.execute(
            select(AssistantRelease, User)
            .join(User, User.id == AssistantRelease.set_by)
            .where(AssistantRelease.published)
        )
    }
    pools = await mcp_pool.pooled_ids(session)
    targets = []
    for skill, source in await session.execute(
        select(Skill, SkillSource).join(SkillSource).order_by(Skill.name)
    ):
        current, authorized = published.get((skill.id, None), (None, False))
        if skill.deleted_at and not current:
            continue
        problem = ext.skill_problem(skill, skill.id in pools)
        if skill.install_type == "git" and not source.git_url:
            problem = "技能来源未登记仓库"
        targets.append(
            {
                "skill_id": str(skill.id),
                "system_key": None,
                "name": skill.name,
                "kind": "git" if skill.install_type == "git" else "pool",
                "revision": skill.revision,
                "problem": problem,
                "release": {
                    **summary(current),
                    "valid": not problem
                    and authorized
                    and current.revision == skill.revision
                    and current.source_version == source.version,
                }
                if current
                else None,
            }
        )
    for system in await session.scalars(select(BusinessSystem).order_by(BusinessSystem.key)):
        current, authorized = published.get((None, system.key), (None, False))
        if system.token_delivery != "mcp" and not current:
            continue
        problem = system_problem(system)
        targets.append(
            {
                "skill_id": None,
                "system_key": system.key,
                "name": system.name,
                "kind": "system",
                "problem": problem,
                "revision": system.version,
                "release": {
                    **summary(current),
                    "valid": not problem
                    and authorized
                    and current.digest
                    == ext.system_digest(system, current.tools, current.background),
                }
                if current
                else None,
            }
        )
    return {"code": 0, "data": {"targets": targets}}


async def lock_releases(session: AsyncSession) -> None:
    # 仅涉及管理员发布操作，串行核算所有生效包的总量，避免并发超限。
    await session.execute(text("LOCK TABLE assistant_releases IN SHARE ROW EXCLUSIVE MODE"))


async def validate(
    session: AsyncSession, row: AssistantRelease, *, lock: bool = True
) -> Skill | BusinessSystem:
    for rule in row.tools:
        if rule["access"] == "read" and mcp_client.requires_write(rule):
            raise ApiError(409, 409, f"{rule['name']} 只能发布为写，请重新生成候选")
    if row.skill_id:
        skill = await session.get(Skill, row.skill_id, populate_existing=True, with_for_update=lock)
        if (
            skill
            and skill.revision == row.revision
            and not ext.skill_problem(skill, await mcp_pool.pooled(session, skill.id))
        ):
            source = await session.get(
                SkillSource, skill.source_id, populate_existing=True, with_for_update=lock
            )
            if source and source.version == row.source_version:
                return skill
    elif row.system_key:
        system = await session.get(
            BusinessSystem, row.system_key, populate_existing=True, with_for_update=lock
        )
        if (
            system
            and not system_problem(system)
            and row.digest == ext.system_digest(system, row.tools, row.background)
        ):
            return system
    raise ApiError(409, 409, "目录或授权已变化，请重新生成候选")


async def review_tools(
    session: AsyncSession,
    request: Request,
    actor: User,
    row: AssistantRelease,
    target: Skill | BusinessSystem,
    *,
    recheck: bool = False,
) -> None:
    from coreman.api.routers.systems_catalog import issuance

    try:
        if isinstance(target, Skill):
            reply = await mcp_pool.call(
                session, request.app.state.cipher, target, 1, "tools/list", {}, fresh=True
            )
            listing = reply["result"]
        else:
            if not target.mcp_url:
                raise ValueError
            operator = service.Operator(actor, await token_subject(session, actor))
            token = await service.issue_short_token(
                session, await issuance(request), target, operator
            )
            await session.commit()
            listing = await mcp_client.list_tools(target.mcp_url, token.value)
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
    if (body.skill_id is None) == (body.system_key is None):
        raise ApiError(422, 422, "请选择一个目录项")
    if len({t.name for t in body.tools}) != len(body.tools):
        raise ApiError(422, 422, "工具名不能重复")
    row = AssistantRelease(
        id=uuid.uuid4(),
        skill_id=body.skill_id,
        system_key=body.system_key,
        revision=body.revision,
        background=body.background,
        tools=[t.model_dump() for t in body.tools],
        set_by=actor.id,
        expanded=0,
        size=0,
        published=False,
    )
    files: list[str] = []
    if body.skill_id:
        skill = await session.get(Skill, body.skill_id)
        if not skill or skill.revision != body.revision:
            raise ApiError(409, 409, "技能已变化")
        if problem := ext.skill_problem(skill, await mcp_pool.pooled(session, skill.id)):
            raise ApiError(422, 422, problem)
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
            row.size = len(data)
            row.digest = hashlib.sha256(data).hexdigest()
            row.archive = cipher.encrypt_bytes(data, ext.aad(row.id))
        else:
            await review_tools(session, request, actor, row, skill)
            row.digest = hashlib.sha256(
                json.dumps(
                    [str(skill.id), skill.revision, source.version, row.tools, row.background],
                    sort_keys=True,
                ).encode()
            ).hexdigest()
    else:
        system = await session.get(BusinessSystem, body.system_key)
        if (
            not system
            or system.version != body.revision
            or system_problem(system)
            or not body.tools
        ):
            raise ApiError(422, 422, "请选择有效的 MCP 系统和工具")
        await review_tools(session, request, actor, row, system)
        row.digest = ext.system_digest(system, row.tools, row.background)
    await lock_releases(session)
    await validate(session, row)
    await session.execute(
        delete(AssistantRelease).where(
            AssistantRelease.skill_id == row.skill_id,
            AssistantRelease.system_key == row.system_key,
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
        await review_tools(session, request, actor, row, target, recheck=True)
    await lock_releases(session)
    row = await candidate()
    await validate(session, row)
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
        if (row.skill_id, row.system_key) == (other.skill_id, other.system_key):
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
    await session.delete(row)
    await audited(session, request, actor, "assistant.extensions.revoke", str(row.id), summary(row))
    return {"code": 0, "data": {}}
