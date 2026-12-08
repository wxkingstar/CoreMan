"""仓库放行：合并卡、发布卡问谁，谁能点同意。

合并之前归驱动这件事的人；合并和上线按仓库登记（`repo_gates`）放行：面向外部用户的仓库
由研发放行，内部系统的仓库由系统负责人放行。名单里任何一位点同意都算数，顺序只决定默认
先问谁、没人答时提醒谁。没登记的仓库照旧由调度员填问谁。

见 docs/superpowers/specs/2026-12-09-merge-gate-by-repo-design.md。
"""

from __future__ import annotations

import re
import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models import RepoGate, User, WorkTask

_REPO = re.compile(r"^(?:https://github\.com/)?([\w.-]+)/([\w.-]+?)(?:\.git)?(?:/.*)?$")
REPO_NAME = re.compile(r"^[\w.-]+/[\w.-]+$")


def normalize(raw: str) -> str:
    """`<组织>/<仓库>`（小写、去 .git）；也认仓库链接和 PR 链接。认不出返回空。"""
    match = _REPO.match(str(raw or "").strip())
    if match is None:
        return ""
    return f"{match.group(1)}/{match.group(2)}".lower()


async def lookup(session: AsyncSession, raw: str) -> RepoGate | None:
    repo = normalize(raw)
    return await session.get(RepoGate, repo) if repo else None


def _owner(root: WorkTask | None, role: str) -> str:
    return str((((root.owners if root else None) or {}).get(role) or {}).get("id") or "")


def _preferred(root: WorkTask | None, kind: str) -> str:
    """这件事里优先问的人：外部仓库是技术负责人，内部系统是驱动这件事的人。"""
    if kind == "external":
        return _owner(root, "tech")
    owner = _owner(root, "requirement")
    if owner or root is None or root.owners:
        return owner
    # 群里调度出来的事没有负责人：发起人就是驱动的人。
    return str(root.requester_user_id or "")


async def resolve(
    session: AsyncSession, root: WorkTask | None, gate: RepoGate
) -> tuple[User, dict[str, Any]] | None:
    """这张卡问谁，以及写进 ask 的放行信息；名单里没有在职的人时返回 None（当作没登记）。"""
    ids = list(dict.fromkeys(gate.approvers or []))
    if not ids:
        return None
    users = {
        user.id: user
        for user in await session.scalars(
            select(User).where(User.id.in_(ids), User.status == "active")
        )
    }
    active = [uid for uid in ids if uid in users]
    if not active:
        return None
    preferred = _preferred(root, gate.kind)
    first = next((uid for uid in active if str(uid) == preferred), active[0])
    return users[first], {
        "repo": gate.repo,
        "kind": gate.kind,
        "approvers": [str(uid) for uid in active],
    }


def approvers(ask: dict[str, Any] | None) -> list[str]:
    """这张卡按仓库登记能点同意的人；不是按登记问的卡返回空。"""
    found = ((ask or {}).get("gate") or {}).get("approvers") or []
    return [str(uid) for uid in found]


def may_approve(ask: dict[str, Any] | None, user_id: uuid.UUID | str) -> bool:
    return str(user_id) in approvers(ask)


def next_approver(ask: dict[str, Any] | None) -> str | None:
    """没人答时提醒名单里被问的人的下一位；只有一位、或不是按登记问的卡返回 None。"""
    names = approvers(ask)
    asked = str((ask or {}).get("to_user_id") or "")
    if len(names) < 2 or asked not in names:
        return None
    return names[(names.index(asked) + 1) % len(names)]
