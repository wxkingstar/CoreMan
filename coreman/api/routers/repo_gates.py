"""仓库放行登记（repo_gates）：这个仓库的合并、上线由谁点同意。

仅 ai_committee / platform_admin 可用。名单里任何一位点同意都算数，顺序决定默认先问谁、
没人答时提醒谁；没登记的仓库照旧由调度员决定问谁。还可以按先后登记发布步骤（哪个环境跑哪个
workflow 文件）：登记了的，放行人点同意后平台自己合并、发布。
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.api.deps import client_ip, get_session
from coreman.api.errors import ApiError, not_found
from coreman.api.permissions import require_roles
from coreman.api.security import verify_csrf
from coreman.core.audit import diff_dict, record_audit
from coreman.core.db.models import RepoGate, User
from coreman.core.work_tasks import gate

router = APIRouter(
    prefix="/api/admin/repo-gates", tags=["repo-gates"], dependencies=[Depends(verify_csrf)]
)
# B008：同 teams，require_roles(...) 不能写进参数默认值里，挪成模块级单例。
_MANAGERS = require_roles("ai_committee", "platform_admin")


_Inputs = dict[
    Annotated[str, Field(pattern=r"^[\w-]{1,60}$")], Annotated[str, Field(max_length=200)]
]


class RepoReleaseIn(BaseModel):
    """发到一个环境：在默认分支上触发这个 workflow 文件。输入的值里可以写 {tag}（要发的版本）和
    {env}；填完是空的不传。`migrate_inputs`：这次带表结构改动、放行人点了同意时再加上的输入。
    `verify`：只登记了一个环境的仓库，合并后先派 AI 在测试环境复测、通过了才上线（默认）；没有测试
    环境的关掉。"""

    model_config = ConfigDict(extra="forbid")
    env: str = Field(pattern=r"^[\w.-]{1,40}$")
    workflow: str = Field(pattern=r"^[\w.-]{1,100}\.ya?ml$")
    inputs: _Inputs = Field(default_factory=dict, max_length=10)
    migrate_inputs: _Inputs = Field(default_factory=dict, max_length=10)
    verify: bool = True

    def saved(self) -> dict[str, Any]:
        """存进登记的样子：没填执行表结构改动用的输入、照默认复测的就不写。"""
        skip = {
            *(() if self.migrate_inputs else ("migrate_inputs",)),
            *(("verify",) if self.verify else ()),
        }
        return self.model_dump(exclude=skip)


class RepoGateIn(BaseModel):
    kind: Literal["external", "internal"]
    approvers: list[uuid.UUID] = Field(min_length=1)
    note: str = Field(default="", max_length=200)
    # 按先后登记的发布步骤；不传就保持原来的（旧版命令行整条覆盖时不会清掉）。
    releases: list[RepoReleaseIn] | None = Field(default=None, max_length=5)
    # 上线后要不要做线上验收；同样不传就保持原来的。
    watch_live: bool | None = None
    # 没有发布流程、合并后手工生效；同样不传就保持原来的。
    by_hand: bool | None = None

    @field_validator("approvers")
    @classmethod
    def _dedupe(cls, value: list[uuid.UUID]) -> list[uuid.UUID]:
        """去重，保留第一次出现的顺序。"""
        return list(dict.fromkeys(value))

    @field_validator("releases")
    @classmethod
    def _one_per_env(cls, value: list[RepoReleaseIn] | None) -> list[RepoReleaseIn] | None:
        envs = [item.env for item in value or []]
        if len(set(envs)) != len(envs):
            raise ValueError("同一个环境只能登记一次")
        return value


def _snapshot(row: RepoGate) -> dict[str, Any]:
    return {
        "kind": row.kind,
        "approvers": [str(uid) for uid in row.approvers or []],
        "note": row.note,
        "releases": row.releases or [],
        "watch_live": bool(row.watch_live),
        "by_hand": bool(row.by_hand),
    }


async def _out(session: AsyncSession, rows: list[RepoGate]) -> list[dict[str, Any]]:
    ids = {uid for row in rows for uid in row.approvers or []}
    users = (
        {user.id: user for user in await session.scalars(select(User).where(User.id.in_(ids)))}
        if ids
        else {}
    )
    return [
        {
            "repo": row.repo,
            "kind": row.kind,
            # 按登记的顺序；停用的人照样列出来（active=false），用户行已不在的只剩 id。
            "approvers": [
                {
                    "id": str(uid),
                    "name": users[uid].display_name if uid in users else "",
                    "active": uid in users and users[uid].status == "active",
                }
                for uid in row.approvers or []
            ],
            "note": row.note,
            "releases": row.releases or [],
            "watch_live": bool(row.watch_live),
            "by_hand": bool(row.by_hand),
            "updated_by": str(row.updated_by) if row.updated_by else None,
            "updated_at": row.updated_at.isoformat() if row.updated_at else None,
        }
        for row in rows
    ]


def _repo(raw: str) -> str:
    repo = gate.normalize(raw)
    if not repo:
        raise ApiError(422, 422, "仓库要写成 <组织>/<仓库>，或贴仓库链接")
    return repo


@router.get("")
async def list_repo_gates(
    _: User = Depends(_MANAGERS), session: AsyncSession = Depends(get_session)
) -> dict[str, Any]:
    rows = list(await session.scalars(select(RepoGate).order_by(RepoGate.repo)))
    return {"code": 0, "data": await _out(session, rows)}


@router.put("/{repo:path}")
async def upsert_repo_gate(
    repo: str,
    body: RepoGateIn,
    request: Request,
    actor: User = Depends(_MANAGERS),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    name = _repo(repo)
    known = set(await session.scalars(select(User.id).where(User.id.in_(body.approvers))))
    if len(known) != len(body.approvers):
        raise ApiError(422, 422, "放行人里有不存在的用户")
    if name == gate.DEFAULT and body.releases:
        raise ApiError(422, 422, "默认那一条管的是没登记的仓库，不能登记发布步骤")
    if name == gate.DEFAULT and body.watch_live:
        raise ApiError(422, 422, "默认那一条管的是没登记的仓库，线上验收要在具体的仓库上打开")
    if name == gate.DEFAULT and body.by_hand:
        raise ApiError(422, 422, "默认那一条管的是没登记的仓库，手工生效要在具体的仓库上登记")
    row = await session.get(RepoGate, name)
    before = _snapshot(row) if row is not None else {}
    steps = body.releases if body.releases is not None else before.get("releases")
    if steps and (body.by_hand if body.by_hand is not None else before.get("by_hand")):
        raise ApiError(
            422, 422, "合并后手工生效的仓库不能登记发布步骤：先清掉发布步骤，或关掉手工生效"
        )
    if row is None:
        row = RepoGate(repo=name)
        session.add(row)
    row.kind = body.kind
    row.approvers = body.approvers
    row.note = body.note
    if body.releases is not None:
        row.releases = [item.saved() for item in body.releases]
    if body.watch_live is not None:
        row.watch_live = body.watch_live
    if body.by_hand is not None:
        row.by_hand = body.by_hand
    row.updated_by = actor.id
    row.updated_at = datetime.now(UTC)
    await record_audit(
        session,
        action="repo_gate.update" if before else "repo_gate.create",
        actor_id=actor.id,
        actor_login=actor.login_name,
        target_type="repo_gate",
        target_id=name,
        diff=diff_dict(before, _snapshot(row)),
        ip=client_ip(request),
    )
    await session.commit()
    return {"code": 0, "data": (await _out(session, [row]))[0]}


@router.delete("/{repo:path}")
async def delete_repo_gate(
    repo: str,
    request: Request,
    actor: User = Depends(_MANAGERS),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    name = _repo(repo)
    row = await session.get(RepoGate, name)
    if row is None:
        raise not_found("这个仓库没有登记")
    snapshot = _snapshot(row)
    await session.delete(row)
    await record_audit(
        session,
        action="repo_gate.delete",
        actor_id=actor.id,
        actor_login=actor.login_name,
        target_type="repo_gate",
        target_id=name,
        diff=diff_dict(snapshot, {}),
        ip=client_ip(request),
    )
    await session.commit()
    return {"code": 0, "data": None}
