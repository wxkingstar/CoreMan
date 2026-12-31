"""仓库放行：合并卡、发布卡问谁，谁能点同意。

合并之前归驱动这件事的人；合并和上线按仓库登记（`repo_gates`）放行：面向外部用户的仓库
由研发放行，内部系统的仓库由系统负责人放行。名单里任何一位点同意都算数，顺序只决定默认
先问谁；没人答时提醒的也是卡上问的那位。没登记的仓库按 `*` 那一条（默认放行人）放行；
没有 `*` 时照旧由调度员填问谁。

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
# 没登记的仓库用这一条的放行人。
DEFAULT = "*"
# `WorkTask.owners` 里主需求负责人（requirement）之外的几位，写成列表；连主的最多几位。
MORE_OWNERS = "requirement_more"
OWNERS_MAX = 5
# 登记了合并后手工生效（`RepoGate.by_hand`）的仓库，合并之后怎么办，写给调度员。
BY_HAND = (
    "登记的是合并后手工生效：没有发布流程，不发发布卡，也不记批准发布。还没生效的，"
    "派有权限的人照 PR 写的步骤执行（标题和说明写具体动作，不写发布、上线）；"
    "已经有人执行过的不用再派，也不要请他补点同意。"
    "核对生效后用 record_stage 记 released：url 填这个仓库合并的 PR，"
    "note 写谁执行的、在哪个环境、怎么核对的"
)


def normalize(raw: str) -> str:
    """`<组织>/<仓库>`（小写、去 .git）；也认仓库链接、PR 链接和默认那一条 `*`。认不出返回空。"""
    if str(raw or "").strip() == DEFAULT:
        return DEFAULT
    match = _REPO.match(str(raw or "").strip())
    if match is None:
        return ""
    return f"{match.group(1)}/{match.group(2)}".lower()


async def lookup(session: AsyncSession, raw: str) -> RepoGate | None:
    """这个仓库的登记；没登记时用默认那一条（`*`），也没有就 None。"""
    repo = normalize(raw)
    if not repo or repo == DEFAULT:
        return None
    return await session.get(RepoGate, repo) or await session.get(RepoGate, DEFAULT)


def requirement_owners(root: WorkTask | None) -> list[str]:
    """需求负责人，主的在前：几位都能直接交代调度员、拍板合并之前的事、验收；没写问谁时问主的。"""
    owners = (root.owners if root else None) or {}
    found = [owners.get("requirement") or {}, *(owners.get(MORE_OWNERS) or [])]
    return list(dict.fromkeys(str(one["id"]) for one in found if one.get("id")))


def _tech_owner(root: WorkTask | None) -> str:
    return str((((root.owners if root else None) or {}).get("tech") or {}).get("id") or "")


def _preferred(root: WorkTask | None, kind: str) -> list[str]:
    """这件事里优先问的人，按先后：外部仓库是技术负责人，内部系统是驱动这件事的人。"""
    if kind == "external":
        return [_tech_owner(root)]
    if root is None or root.owners:
        return requirement_owners(root)
    # 群里调度出来的事没有负责人：发起人就是驱动的人。
    return [str(root.requester_user_id or "")]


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
    listed = {str(uid): uid for uid in active}
    first = next((listed[uid] for uid in _preferred(root, gate.kind) if uid in listed), active[0])
    return users[first], {
        "repo": gate.repo,
        **({"default": True} if gate.repo == DEFAULT else {}),
        "kind": gate.kind,
        "approvers": [str(uid) for uid in active],
    }


Asked = tuple[User, dict[str, Any]]


def _for_all(found: list[Asked]) -> tuple[User, list[str]] | None:
    """几个仓库各自该问的人里，每个仓库都能放行的第一位，和每个仓库都能放行的全部人；没有返回
    None。"""
    lists = [info["approvers"] for _, info in found]
    both = [uid for uid in lists[0] if all(uid in other for other in lists[1:])]
    user = next((user for user, _ in found if str(user.id) in both), None)
    return (user, both) if user is not None else None


async def together(
    session: AsyncSession, root: WorkTask | None, gates: list[RepoGate | None], names: list[str]
) -> Asked | None:
    """一张卡上的几个仓库问谁：先按各自的登记定该问的人，取每个仓库都能放行的第一位。都没登记
    返回 None（问谁由调度员填）。没有这样的人，或有的登记了、有的没登记，抛 ValueError 写明分成
    哪几张卡：不为了凑成一张卡，从名单里另找一个本来不该问的人。"""
    from coreman.core.work_tasks.service import name_of

    found = [await resolve(session, root, gate) if gate is not None else None for gate in gates]
    if not any(found):
        return None
    groups: list[tuple[list[str], list[Asked]]] = []
    alone: list[str] = []
    for name, asked in zip(names, found, strict=True):
        if asked is None:
            alone.append(name)
            continue
        fits = next((group for group in groups if _for_all([*group[1], asked])), None)
        if fits is None:
            groups.append(([name], [asked]))
        else:
            fits[0].append(name)
            fits[1].append(asked)
    picked = [(of, asks, who) for of, asks in groups if (who := _for_all(asks))]
    if len(picked) == 1 and not alone:
        _, asks, (user, both) = picked[0]
        if len(asks) == 1:
            return asks[0]
        return user, {"repos": names, "approvers": both}
    cards = [f"{'、'.join(of)} 一张（问{name_of(who[0])}）" for of, _, who in picked]
    if alone:
        cards.append(f"{'、'.join(alone)} 一张（没登记放行人，to_user_id 填要问的人）")
    raise ValueError(
        f"这几个仓库的放行人不一样，不能放在一张卡里，分开问：{'；'.join(cards)}。"
        "有先后的，被依赖的先问"
    )


def approvers(ask: dict[str, Any] | None) -> list[str]:
    """这张卡按仓库登记能点同意的人；不是按登记问的卡返回空。"""
    found = ((ask or {}).get("gate") or {}).get("approvers") or []
    return [str(uid) for uid in found]


def may_approve(ask: dict[str, Any] | None, user_id: uuid.UUID | str) -> bool:
    return str(user_id) in approvers(ask)


def deciders(root: WorkTask | None) -> list[str]:
    """合并之前能拍板的人：需求负责人（可能几位）和技术负责人，谁答都算数。"""
    return [uid for uid in dict.fromkeys([*requirement_owners(root), _tech_owner(root)]) if uid]


def may_decide(ask: dict[str, Any] | None, user_id: uuid.UUID | str) -> bool:
    """这张卡是合并之前的问题、他是能拍板的人之一（答的算他自己的份，不算代答）。"""
    return str(user_id) in [str(uid) for uid in (ask or {}).get("deciders") or []]
