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
6. 任务目录（工作目录根下的临时目录里名字以 `t<任务号>` 开头的目录，如 `.coreman/t123`、
   `reports/t123-api`）所属任务已经关闭 TASK_SECONDS（平台说了才算，见 tidy 的 closed），里面闲置
   CLONE_SECONDS 的东西按下面收：
   - 克隆：远端没有的东西（没推送的提交、stash、已跟踪文件的改动）一样都没有时删掉。没被跟踪的
     文件不再拦着：工具生成的目录随克隆删，其余合计不超过 TRASH_LIMIT 的先挪进
     `.coreman-expired/`，超过的、里面还有仓库的，克隆留着。
   - 克隆之外工具生成的目录（GENERATED）：删掉。
   - 隐藏目录里（路径上有一段 `.` 开头）不含仓库的大块头（一个条目合计 BULK_BYTES 或 BULK_FILES
     个文件以上，构建出的二进制、预览运行目录、包管理器的仓库）：挪进 `.coreman-expired/`。
   小的证据、日志、报告留在原地；看得见的目录（`reports/` 等）里克隆之外的文件多大都不动。

不碰：工作目录本身（员工的主检出）、用过开发模式的仓库（有 `.coreman-worktrees`，由 worktree 管）、
`.coreman-` 开头的平台目录、Agent 配置目录（技能可能带虚拟环境）、依赖目录内部。
闲置时间看修改时间：检出取目录本身与 Git 元数据（index、HEAD、FETCH_HEAD）里最新的。
一次最多看 WALK_LIMIT 个目录、WALK_SECONDS 秒，到了就停，下一轮接着来。
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import time
from collections.abc import Callable
from pathlib import Path

from .agent import OperationError
from .workspace import BUILD_CACHE_NAMES
from .worktree import CLEAN_KEEP, DIRECTORY, TRASH_LIMIT, admin_dir, git, nested_repos

LOG = logging.getLogger("coreman-runtime")

CACHE_SECONDS = 3 * 24 * 3600
# 临时克隆一个任务一份，每天几十个任务的员工两周能攒下几十万个文件，换机都搬不动：闲置三天就删
# （能删的前提见 disposable：内容全在远端）。
CLONE_SECONDS = 3 * 24 * 3600
VENV_SECONDS = 7 * 24 * 3600
TMP_SECONDS = 7 * 24 * 3600
EXPIRED_SECONDS = 30 * 24 * 3600
# 被 Git 忽略、又叫这些名字的目录当作能重新生成的依赖与构建缓存。
CACHE_DIRS = BUILD_CACHE_NAMES | {"node_modules", ".venv", "venv", "__pycache__"}
# 这些名字的目录下面算临时位置；`.` 开头的目录也算。
SCRATCH_DIRS = frozenset(
    {"tmp", "temp", "scratch", "review", "reviews", "reports", "output", "outputs", "downloads"}
)
# 不看 Git 也认得出是工具生成的目录（build、dist、out 这类名字在检出外面分不清是不是成果，不算）。
GENERATED = CACHE_DIRS - {"build", "dist", "out", "target", "coverage"}
# 任务目录的名字：t<任务号>，后面可以跟 `-`、`_`、`.` 等再接别的。
TASK_NAME = re.compile(r"t(\d{1,12})(?![0-9A-Za-z])", re.IGNORECASE)
# 任务关闭这么久之后，它的任务目录才按已结束的收。
TASK_SECONDS = 3 * 24 * 3600
BULK_BYTES = 50 * 1024 * 1024
BULK_FILES = 2000
# 量一个条目最多看这么多个文件和目录，看不完当作还在用。
SCAN_LIMIT = 200_000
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


def disposable(checkout: Path, aside: Callable[[list[str]], bool] | None = None) -> bool:
    """临时克隆删了也丢不了东西：有远端、工作区干净（含未跟踪与被忽略的文件）、没有 stash、
    分支与 HEAD 的提交都在远端分支里。给了 aside（已关闭任务的克隆）时，只是多出没被跟踪的
    条目不算不干净：别的都核对过之后交给它安置（参数是 `git status` 的 `?? 路径`、`!! 路径`），
    它返回 True 才算。"""
    if not (checkout / ".git").is_dir() or (checkout / ".git").is_symlink():
        return False
    if not git(checkout, "remote"):
        return False
    # --no-optional-locks：不顺手刷新 index，免得检查本身把闲置计时清零。
    status = (
        "--no-optional-locks",
        "status",
        "--porcelain",
        "-z",
        "--ignored",
        "--untracked-files=normal",
    )
    extra = [e for e in git(checkout, *status).split("\0") if e]
    if extra and (aside is None or any(e[:3] not in ("?? ", "!! ") for e in extra)):
        return False
    if git(checkout, "stash", "list"):
        return False
    if git(checkout, "rev-list", "-n", "1", "HEAD", "--branches", "--not", "--remotes"):
        return False
    return aside(extra) if extra and aside else True


def tidy_checkout(
    checkout: Path,
    relative: tuple[str, ...],
    now: float,
    aside: Callable[[list[str]], bool] | None = None,
) -> str | None:
    """relative 含检出自己的名字（`.review-t1` 这样自己就以 `.` 开头的也算临时位置）。"""
    idle = now - last_used(checkout)
    if idle <= CACHE_SECONDS:
        return None
    removed = clean_caches(checkout)
    if idle > CLONE_SECONDS and scratch(relative) and disposable(checkout, aside):
        shutil.rmtree(checkout, ignore_errors=True)
        return "clone"
    return "cache" if removed else None


def task_dirs(root: Path) -> list[tuple[Path, int]]:
    """任务目录和它的任务号：工作目录根下的临时目录（不是检出、平台目录、Agent 配置目录）里，名字以
    `t<任务号>` 开头的目录。"""

    def folders(directory: Path) -> list[Path]:
        try:
            return [e for e in sorted(directory.iterdir()) if not e.is_symlink() and e.is_dir()]
        except OSError:
            return []

    found = []
    for top in folders(root):
        name = top.name
        if name == ".git" or name.startswith(".coreman-") or name in CLEAN_KEEP:
            continue
        if not scratch((name,)) or os.path.lexists(top / ".git"):
            continue
        for entry in folders(top):
            match = TASK_NAME.match(entry.name)
            if match:
                found.append((entry, int(match.group(1))))
    return found


def measure(path: Path, deadline: float) -> tuple[int, int, float] | None:
    """不含仓库的条目有多大：(字节数, 文件数, 里面最新的修改时间)，工具生成的目录不进去、不算。
    里面有 Git 仓库、到点了还没看完、读不了时返回 None，当作不能动。"""

    def fail(error: OSError) -> None:
        raise error

    try:
        info = path.lstat()
        if path.is_symlink() or not path.is_dir():
            return info.st_size, 1, info.st_mtime
        size, files, latest, seen = 0, 0, info.st_mtime, 0
        for parent, dirs, names in os.walk(path, onerror=fail):
            if ".git" in dirs or ".git" in names:
                return None
            dirs[:] = [d for d in dirs if d not in GENERATED]
            seen += len(dirs) + len(names)
            if seen > SCAN_LIMIT or time.monotonic() > deadline:
                return None
            for name in dirs:
                latest = max(latest, os.lstat(os.path.join(parent, name)).st_mtime)
            for name in names:
                info = os.lstat(os.path.join(parent, name))
                size, files, latest = size + info.st_size, files + 1, max(latest, info.st_mtime)
    except OSError:
        return None
    return size, files, latest


def expire(root: Path, path: Path, now: float) -> None:
    """把 path 挪进 `.coreman-expired/<时间>/<它相对工作目录的位置>`，留 EXPIRED_SECONDS 再删。"""
    stamp = time.strftime("%Y%m%d%H%M%S", time.gmtime(now))
    target = root / EXPIRED / stamp / path.relative_to(root)
    target.parent.mkdir(parents=True, exist_ok=True)
    os.rename(path, target)


def set_aside(root: Path, checkout: Path, entries: list[str], now: float, deadline: float) -> bool:
    """已关闭任务的克隆里没被跟踪的条目（`?? 路径`、`!! 路径`）：工具生成的目录随克隆删，其余挪进
    过期区。合计超过 TRASH_LIMIT、里面还有仓库或看不完时一个都不挪，返回 False（克隆留着）。"""
    moving, total = [], 0
    for entry in entries:
        parts = Path(entry[3:]).parts
        if entry.endswith("/") and parts[-1] in GENERATED:
            continue
        path = checkout.joinpath(*parts)
        size = measure(path, deadline)
        if size is None:
            return False
        total += size[0]
        if total > TRASH_LIMIT:
            return False
        moving.append(path)
    for path in moving:
        expire(root, path, now)
    return True


def venv_idle(venv: Path) -> float:
    lib = venv / "lib"
    stamps = [mtime(venv), mtime(venv / "pyvenv.cfg"), mtime(lib)]
    try:
        stamps += [mtime(p / "site-packages") for p in lib.iterdir()]
    except OSError:
        pass
    return max(stamps)


def tidy(
    root: Path, now: float | None = None, closed: dict[int, float] | None = None
) -> dict[str, int]:
    """清理一个员工工作目录，返回各类处理了几个。closed 是平台查到的已关闭任务（任务号 → 关闭
    时间）：关闭满 TASK_SECONDS 的任务目录按已结束的收；没给、没查到的按普通临时位置处理。"""
    now = time.time() if now is None else now
    counts = {"cache": 0, "clone": 0, "venv": 0, "tmp": 0, "bulk": 0}
    keep = {root}
    for repo in nested_repos(root):
        if (repo / DIRECTORY).is_dir():
            keep.add(repo)
    ended = {
        path
        for path, number in task_dirs(root)
        if now - (closed or {}).get(number, now) > TASK_SECONDS
    }
    budget = Budget()

    def bulky(entry: Path, relative: tuple[str, ...]) -> bool:
        """已结束任务的隐藏目录里不含仓库的大块头：闲置够了就挪进过期区。"""
        if not any(p.startswith(".") for p in relative):
            return False
        size = measure(entry, budget.deadline)
        if size is None or (size[0] < BULK_BYTES and size[1] < BULK_FILES):
            return False
        if now - size[2] <= CLONE_SECONDS:
            return False
        try:
            expire(root, entry, now)
        except OSError as exc:
            LOG.warning("task leftover cleanup failed: %s", type(exc).__name__)
            return False
        counts["bulk"] += 1
        return True

    def walk(directory: Path, relative: tuple[str, ...], over: bool = False) -> bool:
        """over：directory 在已结束任务的任务目录里。"""
        try:
            entries = sorted(directory.iterdir())
        except OSError:
            return True
        for entry in entries:
            if budget.spent():
                return False
            name = entry.name
            if entry.is_symlink():
                continue
            if not entry.is_dir():
                if over:
                    bulky(entry, relative)
                continue
            if name == ".git" or name.startswith(".coreman-") or name in CLEAN_KEEP:
                continue
            if (entry / "pyvenv.cfg").is_file():
                if scratch(relative) and now - venv_idle(entry) > VENV_SECONDS:
                    shutil.rmtree(entry, ignore_errors=True)
                    counts["venv"] += 1
                continue
            if over and name in GENERATED:
                if now - mtime(entry) > CACHE_SECONDS:
                    shutil.rmtree(entry, ignore_errors=True)
                    counts["cache"] += 1
                continue
            if name in CACHE_DIRS or name == DIRECTORY:
                continue
            inside = over or entry in ended
            if os.path.lexists(entry / ".git") and entry not in keep:

                def aside(extra: list[str], checkout: Path = entry) -> bool:
                    return set_aside(root, checkout, extra, now, budget.deadline)

                try:
                    done = tidy_checkout(entry, relative + (name,), now, aside if inside else None)
                except (OperationError, OSError) as exc:
                    LOG.warning("workspace checkout cleanup failed: %s", str(exc)[:200])
                    continue
                if done:
                    counts[done] += 1
                continue
            if over and bulky(entry, relative):
                continue
            if len(relative) + 1 < WALK_DEPTH and not walk(entry, relative + (name,), inside):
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
