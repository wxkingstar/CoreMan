"""原节点断了、文件复制不过来时，换到员工现成的一份工作目录上（见 core/work_tasks/failover.py）。

员工换走过的节点上往往还留着他的旧目录（见 stale_copies）：仓库、凭据和脚本都在，但可能是好几天
前的样子，瘦过身的只剩仓库和凭据。换过去之前：

- `find`：目标上有没有这样一份目录，是不是就是他正在用的那一份（两台节点挂同一块共享盘）；
- `bring_rules`：把工作说明（AGENTS.md / CLAUDE.md）和 docs/ 换成每日备份里的（见 rules_backup）。
  共享盘上的那一份本来就是最新的，不做。

记忆由换机流程用平台存的快照部署（那里更新的文件不动），技能由它重装，代码由员工自己从远端拉，
都不在这里。旧目录里后来删掉的文档不清理。
"""

from __future__ import annotations

import asyncio
import hashlib
from dataclasses import dataclass
from datetime import datetime
from pathlib import PurePosixPath
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.bots import rules_backup, stale_copies
from coreman.core.bots.workspace_transfer import node_call, planned_path
from coreman.core.config import get_settings
from coreman.core.crypto import Cipher
from coreman.core.db.models import Bot, RelayServer, RuntimeNode, WorkspaceCopy
from coreman.core.errors import ApiError
from coreman.core.logging import get_logger
from coreman.core.relay import node_links
from coreman.core.relay.agent_client import AgentError

log = get_logger(__name__)

# 同时恢复这么多个文档：一位员工可能有几百个，每个都要向节点问一次。
DOCS_PARALLEL = 4
# 节点做不了这一个文件（不存在、路径不允许、没有写权限……），不是断开或超时。
REFUSED = "operation_failed"
# 写之前文件已经不是刚才看到的样子：不分大小写的盘上，名字只差大小写的两个文档是同一个文件。
CONFLICT = "conflict"


@dataclass(frozen=True)
class Place:
    """目标节点上这位员工现成的工作目录。"""

    # 就是他正在用的那一份（共享盘），里面都是最新的。
    live: bool
    # 他离开这份目录的时间；说不准的（管理员确认的、节点自己报上来的）是 None。
    left_at: datetime | None = None
    # 整份都在；瘦过身的、不知道还剩什么的为假。
    full: bool = True


async def find(session: AsyncSession, bot: Bot, target: RelayServer) -> Place | None:
    """换到 `target` 时会用的那个目录，现在是不是已经有一份这位员工的；没有、说不清返回 None。"""
    current = await session.get(RelayServer, bot.relay_server_id) if bot.relay_server_id else None
    node = await session.get(RuntimeNode, current.runtime_node_id) if current else None
    if node is None:
        return None
    # 共用的是工作区根目录：他的目录不在根目录里时，换过去落在另一个目录上（见 planned_path）。
    if PurePosixPath(bot.working_dir).is_relative_to(
        node.workspace_root
    ) and target.runtime_node_id in await node_links.shared_with(session, node.id):
        return Place(live=True)
    row = await session.scalar(
        select(WorkspaceCopy).where(
            WorkspaceCopy.bot_id == bot.id,
            WorkspaceCopy.relay_server_id.in_(await stale_copies.node_relays(session, target)),
            WorkspaceCopy.working_dir == await planned_path(session, bot, target),
        )
    )
    if row is None:
        return None
    live = row.error_code == stale_copies.SHARED
    if row.source == "node" and not live and (row.next_attempt_at is None or row.attempts):
        # 节点报上来、还没探明的：可能就是他正在用的那一份，不能拿备份去盖。
        return None
    return Place(
        live=live,
        left_at=row.left_at if row.source == "switch" else None,
        # 没带走文件的还没人确认过，没有瘦过。
        full=row.stage == "full" or row.error_code == stale_copies.UNCOPIED,
    )


async def bring_rules(
    bot: Bot, target: RelayServer, cipher: Cipher | None, directory: str, place: Place
) -> None:
    """把备份里的工作说明与 docs/ 放进目标上的旧目录 `directory`。

    他离开之后在备份里变过的那几个文件，已有的也换成备份里的；没变过的只补缺的，这里可能有还没
    备份就离开了的改动。说不准什么时候离开的都以备份为准，除非旧目录自己就是带远端的仓库：那时起
    规则随那个仓库走，不再备份，备份里的更旧。备份时替换过疑似密钥的文件不盖掉已有的，只在缺的时候
    写。工作说明哪儿都没有、或写不进去时抛错，这次不换过去；个别文档写不进去只记日志。他正在用的
    那一份不动。
    """
    if place.live:
        return
    settings = get_settings()
    backup = rules_backup.Stored({})
    if settings.rules_backup_repo and settings.rules_backup_token is not None:
        try:
            backup = await rules_backup.stored(
                settings.rules_backup_repo,
                settings.rules_backup_token.get_secret_value(),
                bot.bot_key,
                place.left_at,
            )
        except rules_backup.BackupError as exc:
            raise ApiError(502, 502, f"取不到规则文档的备份：{exc}") from exc
    where: dict[str, Any] = {"working_dir": directory, "bot_id": str(bot.id)}

    async def own_repo() -> bool:
        """旧目录自己是不是带远端的仓库；有仓库但节点看不了的（配置不让执行 git 等）也当它是。"""
        try:
            status = await node_call(target, cipher, "workspace-git-status", where)
        except AgentError as exc:
            if exc.code != REFUSED:
                raise
            return True
        return bool(status.get("initialized") and status.get("remote"))

    newer = backup.changed
    if place.left_at is None and backup.files and not await own_repo():
        newer = frozenset(backup.files)

    async def hash_of(path: str) -> str | None:
        """文件现在的哈希；不存在返回 None。"""
        read = {**where, "path": path, "offset": 0, "length": 1}
        try:
            return str((await node_call(target, cipher, "workspace-read", read))["hash"])
        except AgentError as exc:
            if exc.code != REFUSED:
                raise
            return None

    async def put(path: str, saved: str, have: str | None) -> None:
        """把备份里的 `saved` 写到 `path`。"""
        text = backup.files[saved]
        if have is not None and (
            saved not in newer
            or rules_backup.REDACTED in text
            or have == hashlib.sha256(text.encode()).hexdigest()
        ):
            return
        write = {**where, "path": path, "content": text, "expected_hash": have}
        await node_call(target, cipher, "workspace-write", write)

    # 两个名字是一份正本和指向它的链接，备份里正常只有正本：旧目录里有哪个就写哪个，节点会写到
    # 正本上。
    here = {name: await hash_of(name) for name in rules_backup.RULE_FILES}
    name = next((n for n, digest in here.items() if digest is not None), None)
    told = next((n for n in rules_backup.RULE_FILES if n in backup.files), None)
    if told is not None:
        await put(name or told, told, here[name or told])
    elif name is None:
        raise ApiError(409, 409, "目标目录里没有工作说明，备份里也没有，不能直接接着做")

    slots = asyncio.Semaphore(DOCS_PARALLEL)

    async def bring(path: str) -> bool:
        async with slots:
            try:
                await put(path, path, await hash_of(path))
            except AgentError as exc:
                if exc.code not in (REFUSED, CONFLICT):
                    raise
                log.warning(
                    "workspace_restore_doc_skipped",
                    bot_id=str(bot.id),
                    detail=exc.detail or exc.code,
                )
                return False
            return True

    docs = sorted(path for path in backup.files if path not in rules_backup.RULE_FILES)
    # 出错时也等同时在写的几个都收了尾再报：不留下还在往这份目录里写的。
    results = await asyncio.gather(*(bring(path) for path in docs), return_exceptions=True)
    for result in results:
        if isinstance(result, BaseException):
            raise result
    log.info(
        "workspace_rules_restored",
        bot_id=str(bot.id),
        newer=len(newer),
        docs=results.count(True),
        skipped=results.count(False),
    )
