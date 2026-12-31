"""平台替人合并、发布时停下来在等谁（见 `ship`）：告诉人，每天的「等你处理」汇总里也列。

- 发布流程因为在等别人确认才没成的，平台隔一会儿再发（见 `ship_steps.track`，记在 `memo.blocked`）：
  在等什么、等谁都从运行的报错和批注里取原文，对得上平台用户的列给他，对不上的列给放行人；
- 点了同意的人还没填 GitHub 令牌，或发布服务要他本人在那边再确认一次的，列给他自己。

只告诉人，不代替任何人确认。
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.api_tasks.service import feishu_user_id
from coreman.core.bus import outbox
from coreman.core.chat.liveness import escape_markdown
from coreman.core.db.models import User, WorkTask
from coreman.core.work_tasks import delivery, gate, github_person, progress
from coreman.core.work_tasks.ship_steps import parse_time


async def tell(
    session: AsyncSession,
    row: WorkTask,
    text: str,
    *,
    key: str,
    base_url: str,
    to: uuid.UUID | None = None,
) -> None:
    """另发一条说清楚：进展卡原地更新不提醒人。群里发起的事发在群里（`to` 在群里的 @ 他）；不在群里
    的私聊 `to`。`text` 是 markdown，外面来的字先转义；同一个 `key` 只发一次。"""
    from coreman.core.work_tasks import cards

    if not base_url:
        return
    root = await delivery.root_of(session, row)
    sent_by = progress.sender_id(root) if progress.group_root(root) else None
    named = (
        await cards.group_mention(session, root, sent_by, to)
        if sent_by is not None and to
        else None
    )
    dedupe_key = f"work-task:{row.id}:ship-wait:{key}"
    if sent_by is not None and (named is not None or to is None):
        card = await progress.current_card(session, root)
        message_id = (card.payload or {}).get("_feishu_message_id") if card is not None else None
        await outbox.add(
            session,
            bot_id=sent_by,
            platform="feishu",
            kind="send",
            dedupe_key=dedupe_key,
            target={"chat_id": root.chat_id, **({"message_id": message_id} if message_id else {})},
            payload={
                "markdown": text,
                **({"_mention_user_id": named[1][0]} if named is not None else {}),
            },
        )
        return
    pid = await feishu_user_id(session, to) if to else None
    bot = await cards.sender(session, row, to=to) if pid else None
    if bot is None:
        return
    await outbox.add(
        session,
        bot_id=bot.id,
        platform="feishu",
        kind="send",
        dedupe_key=dedupe_key,
        target={"user_id": pid},
        payload={"card": cards.result_card(row, text, base_url, rich=True)},
    )


async def blocked_first(session: AsyncSession, row: WorkTask, base_url: str) -> None:
    """第一次被拦住：在群里说一次在等什么、等谁。`row.waiting_on` 已经写好。"""
    waiting = dict(row.waiting_on or {})
    memo = dict(waiting.get("memo") or {})
    blocked = memo.get("blocked")
    if not blocked or blocked.get("told"):
        return
    memo["blocked"] = {**blocked, "told": True}
    row.waiting_on = {**waiting, "memo": memo}
    env = str((waiting["steps"][0].get("card") or {}).get("env") or "")
    where = f"（[运行记录]({blocked['url']})）" if blocked.get("url") else ""
    await tell(
        session,
        row,
        f"{env} 的发布被拦住了，在等：{escape_markdown(blocked['text'])}{where}\n"
        "确认之后不用再点同意，平台每隔几分钟到十几分钟自动再发一次。",
        key=f"blocked:{waiting.get('queued_at')}:{env}",
        base_url=base_url,
    )


@dataclass(frozen=True)
class Wait:
    """停在谁手上：要他做什么、写在汇总卡上的话、从什么时候起、运行记录。"""

    user_id: uuid.UUID
    verb: str
    text: str
    since: datetime
    url: str = ""
    # 卡在哪个原因上：同一个人、同一个编号的，处理一次就都接着走。没有编号的是空。
    cause: str = ""
    # 这个原因牵涉哪些仓库。
    repos: tuple[str, ...] = ()


async def waits(session: AsyncSession, row: WorkTask) -> list[Wait]:
    """平台正在做的这一件停在谁手上；没停着的是空的。"""
    waiting = row.waiting_on or {}
    if not progress.shipping(row) or "paused" in waiting:
        return []
    memo, approver = waiting.get("memo") or {}, uuid.UUID(str(waiting["user_id"]))
    said = str(waiting.get("human_text") or row.title)
    if waiting.get("state") == "token":
        return await _token(session, row, approver, said)
    if raw := memo.get("confirm_at"):
        since = parse_time(raw) or row.updated_at
        return [Wait(approver, "等你去发布服务确认", said, since)]
    if blocked := memo.get("blocked"):
        since = parse_time(blocked.get("since")) or row.updated_at
        env = str((waiting["steps"][0].get("card") or {}).get("env") or "")
        text, url = f"{env} 的发布在等：{blocked['text']}", str(blocked.get("url") or "")
        found = await named(session, str(blocked.get("full") or blocked["text"]))
        if found:
            return [Wait(user_id, "等你确认", text, since, url) for user_id in found]
        return [Wait(approver, "请找人确认", text, since, url)]
    return []


# 没有能用的 GitHub 令牌：填一次，他名下停在这里的都接着走（`ship._filled` 只看这个人有没有更新的
# 令牌，不分任务、不分员工）。
TOKEN = "github_token"


async def _token(session: AsyncSession, row: WorkTask, user_id: uuid.UUID, said: str) -> list[Wait]:
    """等他填令牌的。没存过、存的都失效了的，是同一个原因；存的还有效、只是对这个仓库没有权限的，
    填好别的仓库的也放行不了它，按仓库单独算。"""
    waiting = row.waiting_on or {}
    asked = parse_time(waiting.get("token_since")) or row.updated_at
    since = parse_time(waiting.get("token_from")) or asked
    stored = await github_person.newest(session, user_id)
    if stored is not None and stored > asked:
        return []  # 他刚填好，平台马上接着做
    # 现在做的这一步是哪个仓库的；几个仓库一起核对的，说不准是哪一个不行。
    step = waiting["steps"][0]
    cards = [step["card"]] if step.get("card") else [s["card"] for s in waiting["steps"]]
    repos = tuple(
        dict.fromkeys(
            repo
            for card in cards
            if (repo := gate.normalize(str(card.get("pr_url") or card.get("repo_url") or "")))
        )
    )
    if stored is None or waiting.get("token_expired"):
        return [Wait(user_id, "等你填 GitHub 令牌", said, since, cause=TOKEN, repos=repos)]
    cause = f"{TOKEN}:{repos[0]}" if len(repos) == 1 else ""
    return [Wait(user_id, "等你给 GitHub 令牌补权限", said, since, cause=cause, repos=repos)]


async def named(session: AsyncSession, text: str) -> list[uuid.UUID]:
    """原文里点到名、对得上平台用户的人：按 GitHub 账号、名字对；同一个名字有几个人的说不准是谁，
    不算。"""
    users = (
        await session.execute(
            select(User.id, User.github_login, User.display_name).where(User.status == "active")
        )
    ).all()
    by_name: dict[str, set[uuid.UUID]] = {}
    for user_id, login, display in users:
        for name in (login, display):
            if name and len(name.strip()) > 1:
                by_name.setdefault(name.strip().lower(), set()).add(user_id)
    found = [
        next(iter(ids)) for name, ids in by_name.items() if len(ids) == 1 and _mentions(text, name)
    ]
    return list(dict.fromkeys(found))


def _mentions(text: str, name: str) -> bool:
    """英文、数字的名字要整个对上：不把 `ann` 认进 `planned`。"""
    left = r"(?<![A-Za-z0-9_-])" if name[0].isascii() else ""
    right = r"(?![A-Za-z0-9_-])" if name[-1].isascii() else ""
    return re.search(f"{left}{re.escape(name)}{right}", text, re.IGNORECASE) is not None
