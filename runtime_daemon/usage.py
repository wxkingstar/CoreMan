"""量工作目录占了多少盘、换机时要带走多少，报给平台（agent.report_usage 调用，每 6 小时一次）。

平台拿这些数给管理员看：每位员工的目录有多大、大在哪一类、换机会不会超过上限、哪些会话
worktree 闲置很久却还留着没合并的改动；以及带员工标记却不在本实例分配里的目录（员工换走之后
留下的旧副本）。只读、不改任何东西，按条数和时间设上限，量不完的标成 `partial`。

各类的划分（按路径里最先出现的那一段）：

- `worktrees`：会话 worktree（`.coreman-worktrees/` 下的，连同里面的依赖）；
- `deps`：依赖目录（node_modules、虚拟环境）；
- `caches`：能重新生成的构建与工具缓存；
- `git`：`.git`；
- `tmp`：工作目录顶层的 `tmp/` 和已过期区；
- `other`：其余（源码、交付物、数据）。

`transfer_files`、`transfer_bytes` 是整包换机要带走的量（依赖、缓存、平台目录不带，`.git` 带），
按文件长度算；其余按实际占的盘块算。
"""

from __future__ import annotations

import os
import shutil
import stat
import time
from pathlib import Path

from . import housekeeping, worktree
from .workspace import (
    DEPENDENCY_NAMES,
    EXCLUDED,
    MARKER,
    WORKTREES_DIR,
    marker_data,
    platform_name,
)

# 一次上报里最多带这么多个目录。
REPORT_BATCH = 50
WALK_LIMIT = 3_000_000
WALK_SECONDS = 180.0
STRAY_LIMIT = 500_000
STRAY_SECONDS = 30.0
# 闲置这么久还在的会话 worktree 单独列出来（干净又合并了的一天就清掉了，留到现在的都有改动）。
STALE_SECONDS = 14 * 24 * 3600
STALE_ITEMS = 20
CACHES = housekeeping.CACHE_DIRS - set(DEPENDENCY_NAMES) | {".cache"}
PARTS = ("git", "worktrees", "deps", "caches", "tmp", "other")


class Budget:
    def __init__(self, limit: int, seconds: float, clock=time.monotonic) -> None:
        self.left, self.deadline, self.clock = limit, clock() + seconds, clock
        self.spent = False

    def take(self) -> bool:
        """再看一个条目；超了返回 False，之后一直是 False。"""
        self.left -= 1
        if self.left < 0 or (self.left % 512 == 0 and self.clock() > self.deadline):
            self.spent = True
        return not self.spent


def blocks(info: os.stat_result) -> int:
    return getattr(info, "st_blocks", 0) * 512


def part_of(name: str, depth: int, current: str) -> str:
    """进到名叫 `name` 的子目录之后算哪一类；已经归了类的（`current` 不是 other）不再变。"""
    if current != "other":
        return current
    if name == WORKTREES_DIR:
        return "worktrees"
    if name == ".git":
        return "git"
    if name in DEPENDENCY_NAMES:
        return "deps"
    if name in CACHES:
        return "caches"
    if depth == 0 and name in (housekeeping.TMP, housekeeping.EXPIRED):
        return "tmp"
    return "other"


def measure(root: Path, budget: Budget | None = None) -> dict:
    """量一个工作目录。目录看不了的部分跳过；超出上限时 `partial` 为真，数字是已经量到的。"""
    budget = budget or Budget(WALK_LIMIT, WALK_SECONDS)
    parts: dict[str, int] = dict.fromkeys(PARTS, 0)
    total = files = transfer_files = transfer_bytes = 0
    trees: dict[str, int] = {}
    # (目录, 相对深度, 归类, 换机带不带, 所属会话 worktree)
    stack: list[tuple[str, int, str, bool, str | None]] = [
        (os.fspath(root), 0, "other", True, None)
    ]
    while stack and not budget.spent:
        directory, depth, part, carried, tree = stack.pop()
        try:
            entries = os.scandir(directory)
        except OSError:
            continue
        with entries:
            for entry in entries:
                if not budget.take():
                    break
                try:
                    info = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                size = blocks(info)
                total += size
                if stat.S_ISDIR(info.st_mode):
                    name = entry.name
                    inner = part_of(name, depth, part)
                    parts[inner] += size
                    owner = tree
                    if part == "worktrees" and tree is None and not name.startswith("."):
                        # `.coreman-worktrees/` 的直接子目录就是一个会话的 worktree（回收站除外）。
                        owner = entry.path
                    if owner is not None:
                        trees[owner] = trees.get(owner, 0) + size
                    keep = carried and (
                        name == ".git" or (name not in EXCLUDED and not platform_name(name))
                    )
                    stack.append((entry.path, depth + 1, inner, keep, owner))
                    continue
                files += 1
                parts[part] += size
                if tree is not None:
                    trees[tree] = trees.get(tree, 0) + size
                if carried and entry.name != MARKER:
                    transfer_files += 1
                    transfer_bytes += info.st_size
    return {
        "bytes": total,
        "files": files,
        "parts": parts,
        "transfer_files": transfer_files,
        "transfer_bytes": transfer_bytes,
        "worktrees": worktrees(trees),
        "partial": budget.spent,
        "disk": disk(root),
    }


def worktrees(trees: dict[str, int], now: float | None = None) -> dict:
    """会话 worktree 的个数，以及闲置超过 STALE_SECONDS 的那些（最大的 STALE_ITEMS 个）。"""
    now = time.time() if now is None else now
    stale = []
    for path, size in trees.items():
        try:
            idle = now - worktree.last_used(Path(path))
        except OSError:
            continue
        if idle >= STALE_SECONDS:
            stale.append(
                {"name": os.path.basename(path), "idle_days": int(idle // 86400), "bytes": size}
            )
    stale.sort(key=lambda item: item["bytes"], reverse=True)
    return {
        "count": len(trees),
        "stale": len(stale),
        "stale_bytes": sum(item["bytes"] for item in stale),
        "items": stale[:STALE_ITEMS],
    }


def disk(root: Path) -> dict:
    try:
        found = shutil.disk_usage(root)
    except OSError:
        return {}
    return {"total": found.total, "free": found.free}


def size_of(root: Path, budget: Budget) -> int | None:
    """目录实际占的盘；量不完返回 None。"""
    total = 0
    stack = [os.fspath(root)]
    while stack:
        try:
            entries = os.scandir(stack.pop())
        except OSError:
            continue
        with entries:
            for entry in entries:
                if not budget.take():
                    return None
                try:
                    info = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                total += blocks(info)
                if stat.S_ISDIR(info.st_mode):
                    stack.append(entry.path)
    return total


def strays(root: Path, assigned: set[Path]) -> list[dict]:
    """工作目录根下带员工标记、又不在本实例分配里的目录：换走之后留下的旧副本。"""
    found = []
    try:
        entries = sorted(root.iterdir())
    except OSError:
        return found
    for path in entries:
        if path in assigned or path.is_symlink() or not path.is_dir():
            continue
        owner = marker_data(path).get("bot_id")
        if not isinstance(owner, str) or not owner:
            continue
        size = size_of(path, Budget(STRAY_LIMIT, STRAY_SECONDS))
        found.append({"working_dir": str(path), "bot_id": owner, "bytes": size})
    return found
