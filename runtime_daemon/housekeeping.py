"""员工工作目录的定期清理：只删能重新生成的、已经在远端的、约定为临时的东西。

会话 worktree 由 worktree.refresh 管；这里管它之外 AI 自己造出来、没人回头收拾的：

1. 工作目录里的 Git 检出（AI 临时克隆的仓库、自建的 worktree）闲置 CACHE_SECONDS：删掉被 Git 忽略的
   依赖与构建缓存目录（名字在 CACHE_DIRS 里的），下次用到时重新安装。
2. 放在临时位置（`.` 开头的目录、SCRATCH_DIRS 里的目录下）的临时克隆闲置 CLONE_SECONDS：工作区
   干净、没有未跟踪或被忽略的文件、没有 stash、所有提交都已在远端时整个删掉，丢不了东西。
3. 临时位置里的 Python 虚拟环境（有 pyvenv.cfg 的目录）闲置 VENV_SECONDS：整个删掉。
4. 工作目录根下的 `tmp/` 约定为临时区：顶层条目里最新的修改也超过 TMP_SECONDS 的挪进
   `.coreman-expired/`，再过 EXPIRED_SECONDS 彻底删掉。

5. Claude Code 给子代理建的 worktree（`<检出>/.claude/worktrees/<名字>`）用完没人收：闲置
   CACHE_SECONDS 删依赖与构建缓存；闲置 CLONE_SECONDS 且工作区干净（没有改动、未跟踪或被忽略的文件）
   的用 `git worktree remove` 拿掉，分支留在主仓库里，提交丢不了。

不碰：工作目录本身（员工的主检出）、用过开发模式的仓库（有 `.coreman-worktrees`，由 worktree 管）、
`.coreman-` 开头的平台目录、Agent 配置目录（技能可能带虚拟环境）、依赖目录内部。
闲置时间看修改时间：检出取目录本身与 Git 元数据（index、HEAD、FETCH_HEAD）里最新的。
一次最多看 WALK_LIMIT 个目录、WALK_SECONDS 秒，到了就停，下一轮接着来。
"""

from __future__ import annotations

import logging
import os
import shutil
import time
from pathlib import Path

from .agent import OperationError
from .worktree import CLEAN_KEEP, DIRECTORY, admin_dir, git, nested_repos

LOG = logging.getLogger("coreman-runtime")

CACHE_SECONDS = 3 * 24 * 3600
# 临时克隆一个任务一份，每天几十个任务的员工两周能攒下几十万个文件，换机都搬不动：闲置三天就删
# （能删的前提见 disposable：内容全在远端）。
CLONE_SECONDS = 3 * 24 * 3600
VENV_SECONDS = 7 * 24 * 3600
TMP_SECONDS = 7 * 24 * 3600
EXPIRED_SECONDS = 30 * 24 * 3600
# 被 Git 忽略、又叫这些名字的目录当作能重新生成的依赖与构建缓存。
CACHE_DIRS = frozenset(
    {
        "node_modules",
        ".venv",
        "venv",
        ".pnpm-store",
        ".next",
        ".nuxt",
        ".turbo",
        ".svelte-kit",
        ".parcel-cache",
        ".vite",
        ".gradle",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        "build",
        "dist",
        "out",
        "target",
        "coverage",
    }
)
# 这些名字的目录下面算临时位置；`.` 开头的目录也算。
SCRATCH_DIRS = frozenset(
    {"tmp", "temp", "scratch", "review", "reviews", "reports", "output", "outputs", "downloads"}
)
TMP = "tmp"
EXPIRED = ".coreman-expired"
# Claude Code 子代理的 worktree 相对检出的位置。
AGENT_TREES = (".claude", "worktrees")
WALK_DEPTH = 4
WALK_LIMIT = 20000
WALK_SECONDS = 60.0


class Budget:
    def __init__(self) -> None:
        self.deadline = time.monotonic() + WALK_SECONDS
        self.left = WALK_LIMIT

    def spent(self) -> bool:
        self.left -= 1
        return self.left < 0 or time.monotonic() > self.deadline


def mtime(path: Path) -> float:
    try:
        return path.lstat().st_mtime
    except OSError:
        return 0.0


def last_used(checkout: Path) -> float:
    """检出最近一次被用的时间：目录本身与 Git 元数据里最新的修改时间。"""
    meta = checkout / ".git"
    if meta.is_file():
        meta = admin_dir(checkout) or meta
    names = ("", "index", "HEAD", "FETCH_HEAD", "logs/HEAD")
    return max([mtime(checkout)] + [mtime(meta / n) if n else mtime(meta) for n in names])


def scratch(relative: tuple[str, ...]) -> bool:
    """relative 是相对工作目录的上级目录分段：有一段是 `.` 开头或临时目录名就算临时位置。"""
    return any(p.startswith(".") or p.lower() in SCRATCH_DIRS for p in relative)


def clean_caches(checkout: Path) -> int:
    """删掉检出里被忽略的依赖与构建缓存目录；还原检出目录的修改时间，免得清理把闲置计时清零。"""
    listing = git(
        checkout, "ls-files", "-z", "--others", "--ignored", "--exclude-standard", "--directory"
    )
    targets = []
    for name in listing.split("\0"):
        if not name.endswith("/"):
            continue
        parts = Path(name.rstrip("/")).parts
        if not parts or parts[-1] not in CACHE_DIRS or parts[0] in CLEAN_KEEP:
            continue
        if any(p.startswith(".env") for p in parts):
            continue
        path = checkout / name.rstrip("/")
        if path.is_dir() and not path.is_symlink():
            targets.append(path)
    if not targets:
        return 0
    stamp = checkout.stat()
    for path in targets:
        shutil.rmtree(path, ignore_errors=True)
    os.utime(checkout, (stamp.st_atime, stamp.st_mtime))
    return len(targets)


def disposable(checkout: Path) -> bool:
    """临时克隆删了也丢不了东西：有远端、工作区干净（含未跟踪与被忽略的文件）、没有 stash、
    分支与 HEAD 的提交都在远端分支里。"""
    if not (checkout / ".git").is_dir() or (checkout / ".git").is_symlink():
        return False
    if not git(checkout, "remote"):
        return False
    # --no-optional-locks：不顺手刷新 index，免得检查本身把闲置计时清零。
    status = (
        "--no-optional-locks",
        "status",
        "--porcelain",
        "--ignored",
        "--untracked-files=normal",
    )
    if git(checkout, *status):
        return False
    if git(checkout, "stash", "list"):
        return False
    return not git(checkout, "rev-list", "-n", "1", "HEAD", "--branches", "--not", "--remotes")


def tidy_checkout(checkout: Path, relative: tuple[str, ...], now: float) -> str | None:
    """relative 含检出自己的名字（`.review-t1` 这样自己就以 `.` 开头的也算临时位置）。"""
    idle = now - last_used(checkout)
    if idle <= CACHE_SECONDS:
        return None
    removed = clean_caches(checkout)
    if idle > CLONE_SECONDS and scratch(relative) and disposable(checkout):
        shutil.rmtree(checkout, ignore_errors=True)
        return "clone"
    return "cache" if removed else None


def venv_idle(venv: Path) -> float:
    lib = venv / "lib"
    stamps = [mtime(venv), mtime(venv / "pyvenv.cfg"), mtime(lib)]
    try:
        stamps += [mtime(p / "site-packages") for p in lib.iterdir()]
    except OSError:
        pass
    return max(stamps)


def tidy(root: Path, now: float | None = None) -> dict[str, int]:
    """清理一个员工工作目录，返回各类删了几个。"""
    now = time.time() if now is None else now
    counts = {"cache": 0, "clone": 0, "venv": 0, "tmp": 0}
    keep = {root}
    for repo in nested_repos(root):
        if (repo / DIRECTORY).is_dir():
            keep.add(repo)
    budget = Budget()

    def walk(directory: Path, relative: tuple[str, ...]) -> bool:
        try:
            entries = sorted(directory.iterdir())
        except OSError:
            return True
        for entry in entries:
            if budget.spent():
                return False
            name = entry.name
            if entry.is_symlink() or not entry.is_dir():
                continue
            if name == ".git" or name.startswith(".coreman-") or name in CLEAN_KEEP:
                continue
            if (entry / "pyvenv.cfg").is_file():
                if scratch(relative) and now - venv_idle(entry) > VENV_SECONDS:
                    shutil.rmtree(entry, ignore_errors=True)
                    counts["venv"] += 1
                continue
            if name in CACHE_DIRS or name == DIRECTORY:
                continue
            if os.path.lexists(entry / ".git") and entry not in keep:
                try:
                    done = tidy_checkout(entry, relative + (name,), now)
                except (OperationError, OSError) as exc:
                    LOG.warning("workspace checkout cleanup failed: %s", str(exc)[:200])
                    continue
                if done:
                    counts[done] += 1
                continue
            if len(relative) + 1 < WALK_DEPTH and not walk(entry, relative + (name,)):
                return False
        return True

    walk(root, ())
    for tree in agent_trees(root):
        try:
            done = tidy_agent_tree(root, tree, now)
        except (OperationError, OSError) as exc:
            LOG.warning("agent worktree cleanup failed: %s", str(exc)[:200])
            continue
        if done:
            counts[done] += 1
    counts["tmp"] = expire_tmp(root, now)
    purge_expired(root / EXPIRED, now)
    if any(counts.values()):
        LOG.info("workspace cleanup: %s", ", ".join(f"{k}={v}" for k, v in counts.items()))
    return counts


def agent_trees(root: Path) -> list[Path]:
    """Claude Code 子代理的 worktree：工作目录、多仓库工作区里的仓库、它们的会话 worktree 下面的
    `.claude/worktrees/<名字>`（`.git` 是文件的才算）。"""
    bases = [root, *nested_repos(root)]
    for repo in list(bases):
        folder = repo / DIRECTORY
        if folder.is_symlink() or not folder.is_dir():
            continue
        try:
            bases += [
                t
                for t in sorted(folder.iterdir())
                if not t.name.startswith(".") and not t.is_symlink() and t.is_dir()
            ]
        except OSError:
            continue
    found = []
    for base in bases:
        folder = base.joinpath(*AGENT_TREES)
        if folder.is_symlink() or folder.parent.is_symlink() or not folder.is_dir():
            continue
        try:
            entries = sorted(folder.iterdir())
        except OSError:
            continue
        found += [e for e in entries if not e.is_symlink() and (e / ".git").is_file()]
    return found


def tidy_agent_tree(root: Path, tree: Path, now: float) -> str | None:
    idle = now - last_used(tree)
    if idle <= CACHE_SECONDS:
        return None
    removed = clean_caches(tree)
    admin = admin_dir(tree)
    if idle <= CLONE_SECONDS or admin is None:
        return "cache" if removed else None
    # 元数据目录形如 <主仓库>/.git/worktrees/<名字>，主仓库要在这个工作目录里。
    main = admin.resolve().parent.parent.parent
    if (
        admin.resolve().parent.name != "worktrees"
        or not (main / ".git").is_dir()
        or not main.is_relative_to(root.resolve())
    ):
        return "cache" if removed else None
    status = (
        "--no-optional-locks",
        "status",
        "--porcelain",
        "--ignored",
        "--untracked-files=normal",
    )
    if git(tree, *status):
        return "cache" if removed else None
    git(main, "worktree", "remove", "--", str(tree))
    return "clone"


def newest(path: Path, budget: Budget) -> float | None:
    """path 下最新的修改时间；看不完（太多）时返回 None，当作还在用。"""
    latest = mtime(path)
    if path.is_symlink() or not path.is_dir():
        return latest
    for parent, dirs, files in os.walk(path):
        for name in dirs + files:
            if budget.spent():
                return None
            latest = max(latest, mtime(Path(parent) / name))
    return latest


def expire_tmp(root: Path, now: float) -> int:
    """工作目录根下 tmp/ 里超过 TMP_SECONDS 没动过的顶层条目挪进 .coreman-expired/<时间>/。"""
    folder = root / TMP
    if folder.is_symlink() or not folder.is_dir():
        return 0
    budget = Budget()
    stale = []
    try:
        entries = sorted(folder.iterdir())
    except OSError:
        return 0
    for entry in entries:
        latest = newest(entry, budget)
        if latest is None:
            break
        if now - latest > TMP_SECONDS:
            stale.append(entry)
    if not stale:
        return 0
    stamp = time.strftime("%Y%m%d%H%M%S", time.gmtime(now))
    target = root / EXPIRED / stamp / TMP
    target.mkdir(parents=True, exist_ok=True)
    moved = 0
    for entry in stale:
        try:
            os.rename(entry, target / entry.name)
            moved += 1
        except OSError:
            continue
    return moved


def purge_expired(folder: Path, now: float) -> None:
    if folder.is_symlink() or not folder.is_dir():
        return
    for entry in folder.iterdir():
        if not entry.is_symlink() and entry.is_dir() and now - mtime(entry) > EXPIRED_SECONDS:
            shutil.rmtree(entry, ignore_errors=True)
