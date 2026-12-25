"""只能由人动手的事：先归一类原因，再写一句；要合并或发布代码的不能派给人自己做。

原因存成一句话（`ask["human_only"]`、安排里的 `human_only`），开头就是类别，早先自由写的照样显示。
"""

from __future__ import annotations

import re
import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models import User, WorkTask, WorkTaskEvent
from coreman.core.work_tasks import approval

AI_FAILED = "ai_failed"
REASONS = {
    "offline": "线下动作",
    "account": "要本人账号或权限",
    "external": "公司外的系统",
    AI_FAILED: "AI 试过做不了",
}
TRIED_MAX = 100
_STR = {"type": "string"}
# 和 human_only 一起写的参数：create_task、交付后的待办、report_stuck 都一样。
SCHEMAS: dict[str, Any] = {
    "human_only": {"type": "string", "description": "为什么只能由人动手，一句话"},
    "human_reason": {
        "type": "string",
        "enum": list(REASONS),
        "description": "、".join(f"{key}={name}" for key, name in REASONS.items()),
    },
    "tried_by": {"type": "string", "description": "human_reason=ai_failed 时：哪位 AI 员工试过"},
    "tried_error": {"type": "string", "description": "human_reason=ai_failed 时：报了什么错"},
}
HOW = (
    f"human_only（≤{approval.HUMAN_ONLY_MAX} 字，为什么 AI 员工做不了），并在 human_reason 选一类："
    + "、".join(f"{key}={name}" for key, name in REASONS.items())
    + "；选 ai_failed 的还要写 tried_by（谁试过）和 tried_error（报什么错），"
    "没让 AI 员工试过的不能选它"
)


def reason(item: dict[str, Any], only: str, label: str = "") -> str:
    """核对过长短的 `only` 前面加上类别；没归类、说 AI 试过却没写谁试的都退回去改。"""
    if not only:
        return ""
    kind = item.get("human_reason")
    if kind not in REASONS:
        raise approval.Invalid(
            f"{label}human_reason 要选一类："
            + "、".join(f"{key}（{name}）" for key, name in REASONS.items())
        )
    if kind != AI_FAILED:
        return f"{REASONS[kind]}：{only}"
    tried = {key: " ".join(str(item.get(key) or "").split()) for key in ("tried_by", "tried_error")}
    if not all(tried.values()):
        raise approval.Invalid(
            f"{label}说 AI 试过做不了，要写 tried_by（哪位 AI 员工试过）和"
            " tried_error（报什么错）；"
            "还没试过的先派给合适的 AI 员工试"
        )
    if any(len(value) > TRIED_MAX for value in tried.values()):
        raise approval.Invalid(f"{label}tried_by、tried_error 每项最多 {TRIED_MAX} 字")
    return f"{REASONS[kind]}：{only}（{tried['tried_by']}试过，报错：{tried['tried_error']}）"


async def offered(session: AsyncSession, root: WorkTask, raw: Any) -> User | None:
    """这件事里点过「交给 AI 试试」的同事：可以用他的身份派给 AI 员工做。"""
    clicked = await session.scalar(
        select(WorkTaskEvent.id)
        .join(WorkTask, WorkTask.id == WorkTaskEvent.work_task_id)
        .where(
            WorkTask.root_id == root.id,
            WorkTaskEvent.kind == "accept_try_ai",
            WorkTaskEvent.actor_id == str(raw),
        )
        .limit(1)
    )
    user = await session.get(User, uuid.UUID(str(raw))) if clicked is not None else None
    return user if user is not None and user.status == "active" else None


_SHIP = r"(?:合并|合入|发布|部署|上线|发版|发到|推到)"
# 说的是做过的、不用做的：背景里常写「代码已经合并」「昨天上线了」。
_NOT_NOW = re.compile(
    rf"已经?(?:被|都|全部)?(?:(?:修|改|做|测)好)?了?[并且]?{_SHIP}(?!的)"
    rf"|{_SHIP}.*了$"
    rf"|(?:不用|不要|不需要|无需|不必)[再去]?{_SHIP}"
)
# 同一句里又在请人做的，不算只是背景。
_ASKED = re.compile(
    rf"(?<!申)请(?!求)|帮(?!助)|麻烦|(?<!已)(?<!已经)把|(?<!不)需要|可以|然后|接着|再|该(?={_SHIP})"
)
# 合并、发布后面跟着的是什么、去哪里。
_WHAT = (
    r"\s*(?:[到进入至上]\s*)?(?:PRs?\b|#\d+|[这那][个次批]|代码|改动|版本|分支|环境"
    r"|正式|生产|线上|预发|仿真|主干|主线"
    r"|\b(?:main|master|develop|prod|production|staging|sand)\b|[的和、\s])*"
)
# 只是交代先后、请人核对的：发布前先做什么、做好才能发布、之后由平台发布、确认发布跑完。
# 只去掉这几个字，同一句里另外要他合并、发布的照样看得到。
_ORDER = re.compile(
    rf"{_SHIP}{_WHAT}(?:之前|以前|(?<![当目])前)(?![端台面置的一二两三几\d])"
    rf"|(?:(?<=[好完过后成齐])|(?<=[好完过后成齐]了))才(?:能|可以|可){_SHIP}{_WHAT}"
    rf"|(?:^|(?<=[后让由等好完]))平台(?:再|会|才|就|来|去|自动|接着|能|可以)*{_SHIP}{_WHAT}"
    rf"|(?:确认|核对|核实)(?:(?!{_SHIP}|后|并|再|然后|无误|通过).){{0,20}}{_SHIP}{_WHAT}"
    r"(?:已经?|都|是否|有没有)*(?:跑完|跑好|跑通|完成|成功|结束)了?",
    re.I | re.A,
)


def ships(text: str) -> bool:
    """这段话是不是要人去合并或发布代码：先去掉只是交代背景、先后的，再按 `approval` 的规则看。"""
    parts = [_ORDER.sub("", part.strip()) for part in re.split(r"[，。；、,;\n]", text)]
    return approval.ships_code(
        "\n".join(p for p in parts if not _NOT_NOW.search(p) or _ASKED.search(p))
    )


def refuse_shipping(texts: list[str], *, hand_back: bool = False, label: str = "") -> None:
    """要合并或发布代码的不能派给人自己做：只认合并卡、发布卡，点「已完成」不算同意。
    `hand_back`：这是调度员牵头的子任务，交回去由它问；不然自己发卡问。"""
    if ships("\n".join(texts)):
        raise approval.Invalid(
            f"{label}派给人做的事里有合并或发布代码："
            + (approval.HAND_BACK if hand_back else approval.ASK_CARD)
            + "。他只做其中一步（例如先执行表结构改动）、合并发布由平台做的，标题和说明只写他那一步"
        )
