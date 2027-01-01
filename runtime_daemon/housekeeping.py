"""员工工作目录的定期清理：只删能重新生成的、已经在远端的、约定为临时的东西。

会话 worktree 由 worktree.refresh 管；这里管它之外 AI 自己造出来、没人回头收拾的：

1. 工作目录里的 Git 检出（AI 临时克隆的仓库、自建的 worktree）闲置 CACHE_SECONDS：删掉被 Git 忽略的
   依赖与构建缓存目录（名字在 CACHE_DIRS 里的），下次用到时重新安装。
2. 放在临时位置（`.` 开头的目录、SCRATCH_DIRS 里的目录下）的临时克隆闲置 CLONE_SECONDS：工作区
   干净、没有未跟踪或被忽略的文件、没有 stash、所有提交都已在远端时整个删掉，丢不了东西。
   临时位置里 `git worktree add` 建的检出（`.git` 是文件，如评审员从节点评审镜像检出的 PR）闲置
   CLONE_SECONDS、工作区同样干净、HEAD 在所属仓库某个引用里够得着时用 `git worktree remove` 拿掉：
   分支、stash 都在所属仓库里，丢不了。所属仓库的元数据目录不在了（换机带过来的）的不动。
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
   Agent 建在工作目录 `.git/` 里的任务目录（`.git/t123-source`）同样算。
7. 失效的子代理 worktree（`.git` 文件指的元数据目录已经不在：换机带过来的残留，Git 认不出它了）
   闲置 CLONE_SECONDS：里面的文件逐个核对，内容在主仓库的历史里（任何引用够得着）的不留；不在的
   合计不超过 TRASH_LIMIT 就挪进 `.coreman-expired/`，然后整个删掉。超过的、里面还有仓库的留着。
8. 工作目录（或多仓库工作区里各仓库）的 `.git/objects/pack` 里对象完全相同的包只留一个，多出来的
   挪进 `.coreman-expired/`；有多包索引的先让索引不再管要挪走的包（见 dedupe_packs）。
9. 会话 worktree 根下的 `tmp/`：没被 Git 跟踪的顶层条目和第 4 条一样处理。
10. `.git` 里大半是没有引用够得着的旧对象（换机快照用完后留下的）时用 `git gc` 收，够不着满
   GARBAGE_SECONDS 的才真删（见 collect_garbage）。

不碰：工作目录本身（员工的主检出）、用过开发模式的仓库（有 `.coreman-worktrees`，由 worktree 管）、
平台目录（workspace.platform_name；员工自己起的 `.coreman-` 开头的名字照常看）、Agent 配置目录
（技能可能带虚拟环境）、依赖目录内部。
闲置时间看修改时间：检出取目录本身与 Git 元数据（index、HEAD、FETCH_HEAD）里最新的。
一次最多看 WALK_LIMIT 个目录、WALK_SECONDS 秒，到了就停，下一轮接着来。
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import shutil
import subprocess
import time
from collections.abc import Callable
from pathlib import Path

from .agent import OperationError
from .workspace import BUILD_CACHE_NAMES, platform_name, replace_file, same_dir
from .worktree import (
    CLEAN_KEEP,
    DIRECTORY,
    TRASH_LIMIT,
    admin_dir,
    git,
    is_repo,
    nested_repos,
    remove_worktree,
)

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
# 包的附属文件：有这些的包 Git 另有用途（保留、部分克隆、待回收对象），去重时不碰。
PACK_PINS = (".keep", ".promisor", ".mtimes")
PACK_PARTS = (".pack", ".idx", ".rev", ".bitmap")
# 包的索引文件（版本 2）开头：魔数、版本号，后面是 256 项的扇出表。
IDX_HEADER = b"\xfftOc\x00\x00\x00\x02"
MIDX = "multi-pack-index"
# 没有引用够得着的对象留这么久再删，和 Git 自己的默认一致。
GARBAGE_SECONDS = 14 * 24 * 3600
# 够不着的对象合计这么大、又占对象库一半以上才值得整理：重新打包要读写整个对象库，下次换机也要把
# 新包整个重传，正常的仓库不动。
GARBAGE_BYTES = 500 * 10**6
# 上次查看对象库的时间，记在 `.git` 里。隔得比 GARBAGE_SECONDS 长一点，下一次来时上次的都到期了。
GARBAGE_MARK = "coreman-gc"
GARBAGE_INTERVAL = GARBAGE_SECONDS + 24 * 3600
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


def linked_owner(checkout: Path) -> Path | None:
    """`git worktree add` 建的检出（`.git` 是文件）所属仓库的 Git 目录（普通仓库的 `.git`、裸仓库
    本身）；不是这种检出、元数据目录不在了时返回 None。"""
    meta = checkout / ".git"
    if meta.is_symlink() or not meta.is_file():
        return None
    admin = admin_dir(checkout)
    if admin is None or not admin.is_dir() or admin.parent.name != "worktrees":
        return None
    return admin.parent.parent


def drop_linked(checkout: Path, owner: Path) -> bool:
    """临时位置里闲置够了的 linked worktree：没有改动、未跟踪或被忽略的文件，HEAD 在所属仓库的某个
    引用里够得着时用 `git worktree remove` 拿掉，返回 True。"""
    status = (
        "--no-optional-locks",
        "status",
        "--porcelain",
        "--ignored",
        "--untracked-files=normal",
    )
    if git(checkout, *status):
        return False
    if git(checkout, "rev-list", "-n", "1", "HEAD", "--not", "--glob=refs/*"):
        return False
    remove_worktree(owner, checkout)
    return True


def tidy_checkout(
    checkout: Path,
    relative: tuple[str, ...],
    now: float,
    aside: Callable[[list[str]], bool] | None = None,
) -> str | None:
    """relative 含检出自己的名字（`.review-t1` 这样自己就以 `.` 开头的也算临时位置）。"""
    owner = linked_owner(checkout)
    if owner is None and (checkout / ".git").is_file():
        # 元数据目录不在了（换机带过来的）：git 在这里什么都做不了，内容也没处核对。
        return None
    idle = now - last_used(checkout)
    if idle <= CACHE_SECONDS:
        return None
    removed = clean_caches(checkout)
    if idle > CLONE_SECONDS and scratch(relative):
        if owner is not None and drop_linked(checkout, owner):
            return "clone"
        if owner is None and disposable(checkout, aside):
            shutil.rmtree(checkout, ignore_errors=True)
            return "clone"
    return "cache" if removed else None


def task_dirs(root: Path) -> list[tuple[Path, int]]:
    """任务目录和它的任务号：工作目录根下的临时目录（不是检出、平台目录、Agent 配置目录）里，名字以
    `t<任务号>` 开头的目录。工作目录自己的 `.git/` 里也看：有 Agent 把任务克隆建在那里。"""

    def folders(directory: Path) -> list[Path]:
        try:
            return [e for e in sorted(directory.iterdir()) if not e.is_symlink() and e.is_dir()]
        except OSError:
            return []

    found = []
    for top in folders(root):
        name = top.name
        if platform_name(name) or name in CLEAN_KEEP:
            continue
        if name != ".git" and (not scratch((name,)) or os.path.lexists(top / ".git")):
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
    counts = {"cache": 0, "clone": 0, "venv": 0, "tmp": 0, "bulk": 0, "pack": 0, "gc": 0}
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
    borrowers: list[Path] = []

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

    def walk(
        directory: Path,
        relative: tuple[str, ...],
        over: bool = False,
        only: list[Path] | None = None,
    ) -> bool:
        """over：directory 在已结束任务的任务目录里。only：只看 directory 下的这几项。"""
        try:
            entries = sorted(directory.iterdir()) if only is None else only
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
            if name == ".git" or platform_name(name) or name in CLEAN_KEEP:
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
            if os.path.lexists(entry / ".git" / "objects" / "info" / "alternates"):
                borrowers.append(entry)
            if os.path.lexists(entry / ".git") and entry not in keep:

                def aside(extra: list[str], checkout: Path = entry) -> bool:
                    return set_aside(root, checkout, extra, now, budget.deadline)

                try:
                    done = tidy_checkout(entry, relative + (name,), now, aside if inside else None)
                except (OperationError, OSError) as exc:
                    where = "/".join(relative + (name,))
                    LOG.warning("workspace checkout cleanup failed: %s: %s", where, str(exc)[:200])
                    continue
                if done:
                    counts[done] += 1
                continue
            if over and bulky(entry, relative):
                continue
            if len(relative) + 1 < WALK_DEPTH and not walk(entry, relative + (name,), inside):
                return False
        return True

    complete = walk(root, ())
    if complete:
        # 遍历不进 `.git`；里面已结束任务的任务目录单独看。
        walk(root / ".git", (".git",), only=sorted(p for p in ended if p.parent == root / ".git"))
    for tree in agent_trees(root):
        try:
            done = tidy_agent_tree(root, tree, now, budget.deadline)
        except (OperationError, OSError) as exc:
            where = tree.relative_to(root)
            LOG.warning("agent worktree cleanup failed: %s: %s", where, str(exc)[:200])
            continue
        if done:
            counts[done] += 1
    for repo in [root] if is_repo(root) else nested_repos(root):
        try:
            counts["pack"] += dedupe_packs(root, repo, now)
        except OSError as exc:
            LOG.warning("duplicate pack cleanup failed: %s", type(exc).__name__)
        # 有克隆借用别处的对象库（`git clone --shared`）、或没看全时不整理：借用方还要的对象，
        # 这边的引用可能已经够不着了。
        if complete and not borrowers:
            try:
                counts["gc"] += collect_garbage(repo, now)
            except (OperationError, OSError, ValueError) as exc:
                LOG.warning("git garbage collection failed: %s", str(exc)[:200])
    counts["tmp"] = expire_tmp(root, now) + expire_tree_tmp(root, now)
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


def git_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("COREMAN_")}
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def plain_files(tree: Path, deadline: float) -> tuple[list[Path], float] | None:
    """失效 worktree 里的普通文件（工具生成的目录不进去，链接和顶层的 `.git` 文件不算）和里面最新的
    修改时间。里面还有仓库、到点了还没看完、读不了时返回 None。"""

    def fail(error: OSError) -> None:
        raise error

    files, latest, seen = [], mtime(tree), 0
    try:
        for parent, dirs, names in os.walk(tree, onerror=fail):
            here = Path(parent)
            if ".git" in dirs or (".git" in names and here != tree):
                return None
            dirs[:] = [d for d in dirs if d not in GENERATED]
            seen += len(dirs) + len(names)
            if seen > SCAN_LIMIT or time.monotonic() > deadline:
                return None
            for name in dirs + names:
                info = os.lstat(here / name)
                latest = max(latest, info.st_mtime)
                if name in names and os.path.isfile(here / name) and not (here / name).is_symlink():
                    if here != tree or name != ".git":
                        files.append(here / name)
    except OSError:
        return None
    return files, latest


def unreachable(repo: Path, files: list[Path], deadline: float) -> list[Path] | None:
    """files 里内容不在 repo 的历史里（任何引用都够不着）的那些；算不出来返回 None。

    文件内容按原样算 blob 编号，不过换行、LFS 这类过滤器：仓库用了过滤器的文件对不上，当作不在。
    只在对象库里、没有引用够得着的（暂存过没提交）也当作不在：Git 迟早会回收它。"""
    env = git_env()
    # --stdin-paths 一行一个路径：名字里带换行的没法给，直接当作不在。
    plain = [f for f in files if "\n" not in str(f)]
    pending: dict[bytes, list[Path]] = {}
    if plain:
        try:
            hashed = subprocess.run(
                ["git", "hash-object", "--no-filters", "--stdin-paths"],
                cwd=repo,
                env=env,
                input=b"".join(os.fsencode(f) + b"\n" for f in plain),
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                timeout=max(1.0, deadline - time.monotonic()),
                check=True,
            ).stdout.split()
        except (OSError, subprocess.SubprocessError):
            return None
        if len(hashed) != len(plain):
            return None
        for blob, path in zip(hashed, plain, strict=True):
            pending.setdefault(blob, []).append(path)
        try:
            proc = subprocess.Popen(
                ["git", "rev-list", "--objects", "--all"],
                cwd=repo,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            )
        except OSError:
            return None
        try:
            assert proc.stdout is not None
            for line in proc.stdout:
                pending.pop(line.split(None, 1)[0], None)
                if not pending:
                    break
                if time.monotonic() > deadline:
                    return None
            else:
                if proc.wait() != 0:
                    return None
        finally:
            proc.kill()
            proc.wait()
            if proc.stdout is not None:
                proc.stdout.close()
    return [f for f in files if "\n" in str(f)] + [f for group in pending.values() for f in group]


def drop_broken_tree(root: Path, tree: Path, now: float, deadline: float) -> str | None:
    """失效的子代理 worktree：内容不在所在仓库历史里的文件挪进过期区，然后整个删掉。所在的不是仓库、
    还没闲置够、要留的超过 TRASH_LIMIT、核对不了时不动。"""
    base = tree.parent.parent.parent
    scan = plain_files(tree, deadline) if os.path.lexists(base / ".git") else None
    if scan is None or now - scan[1] <= CLONE_SECONDS:
        return None
    extra = unreachable(base, scan[0], deadline)
    if extra is None or sum(f.lstat().st_size for f in extra) > TRASH_LIMIT:
        return None
    for path in extra:
        expire(root, path, now)
    shutil.rmtree(tree, ignore_errors=True)
    return "clone"


def tidy_agent_tree(root: Path, tree: Path, now: float, deadline: float) -> str | None:
    broken = admin_dir(tree)
    if broken is None or not broken.is_dir():
        # 元数据目录不在了：git 在这里什么都做不了，下面的检查全会报错。
        return drop_broken_tree(root, tree, now, deadline)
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
        or not any(same_dir(parent, root) for parent in (main, *main.parents))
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
    remove_worktree(main, tree)
    return "clone"


def pack_objects(idx: Path) -> bytes | None:
    """包里有哪些对象：索引文件里排好序的对象名表，原样返回。不是版本 2 的索引、读不了、长度对不上
    时返回 None。"""
    try:
        with open(idx, "rb") as handle:
            head = handle.read(len(IDX_HEADER) + 1024)
            if len(head) != len(IDX_HEADER) + 1024 or not head.startswith(IDX_HEADER):
                return None
            count, total = int.from_bytes(head[-4:], "big"), idx.stat().st_size
            # 对象名之后还有每个对象 4 字节校验、4 字节偏移，末尾两个与对象名等长的校验和：
            # 据此分出对象名是 32 字节（SHA-256 仓库）还是 20 字节。
            width = next((w for w in (32, 20) if total >= len(head) + count * (w + 8) + 2 * w), 0)
            names = handle.read(count * width)
            return names if names and len(names) == count * width else None
    except OSError:
        return None


def midx_use(folder: Path) -> dict[str, int] | None:
    """多包索引管着哪些包、每个包有几个对象是从它那里取的（键是包的 `.idx` 文件名）。格式认不出、
    是增量的（接在别的多包索引后面）、数字对不上时返回 None。"""
    try:
        with open(folder / MIDX, "rb") as handle:
            # 签名、版本 1、对象名版本、块数、接在后面的多包索引数、包数；后面是块目录。
            head = handle.read(12)
            if len(head) != 12 or not head.startswith(b"MIDX\x01") or head[7]:
                return None
            table = handle.read((head[6] + 1) * 12)
            marks = [
                (table[i : i + 4], int.from_bytes(table[i + 4 : i + 12], "big"))
                for i in range(0, len(table), 12)
            ]
            spans = {
                name: (at, till) for (name, at), (_, till) in zip(marks, marks[1:], strict=False)
            }

            def chunk(name: bytes) -> bytes:
                handle.seek(spans[name][0])
                return handle.read(spans[name][1] - spans[name][0])

            names = [n.decode() for n in chunk(b"PNAM").split(b"\0") if n]
            total = int.from_bytes(chunk(b"OIDF")[-4:], "big")
            picks = chunk(b"OOFF")
    except (OSError, KeyError, ValueError):
        return None
    if len(names) != int.from_bytes(head[8:], "big") or len(names) > 256:
        return None
    # 每个对象 8 字节：4 字节包的序号、4 字节偏移。包不超过 256 个，序号只占第 4 个字节。
    if len(picks) != total * 8 or any(picks[i::8].count(0) != total for i in range(3)):
        return None
    which = picks[3::8]
    return {Path(n).with_suffix(".idx").name: which.count(i) for i, n in enumerate(names)}


def rewrite_midx(repo: Path, names: list[str]) -> bool:
    """让 repo 的多包索引只管 names 这些包（`.idx` 文件名）；写成了返回 True。"""
    try:
        done = subprocess.run(
            ["git", "multi-pack-index", "write", "--stdin-packs"],
            cwd=repo,
            env=git_env(),
            input="".join(f"{n}\n" for n in names).encode(),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            timeout=120,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        LOG.warning("multi-pack index rewrite failed: %s", type(exc).__name__)
        return False
    if done.returncode:
        reason = done.stderr.decode(errors="replace").strip()[-200:]
        LOG.warning("multi-pack index rewrite failed: %s", reason)
        return False
    return True


def dedupe_packs(root: Path, repo: Path, now: float) -> int:
    """repo 的对象库里，对象完全相同的包只留一个，多出来的挪进过期区；返回挪走几个。

    一模一样的对象存了两遍，少一份什么都不丢。只在包都闲置 CACHE_SECONDS 之后动：`git repack`
    写完新包、还没删旧包的那一刻，新旧两个包也会一样，这时插手可能和它各删一个。有 Git 另作他用的
    包（PACK_PINS）、正在跑的 gc 或 `git maintenance`（新版 Git 提交、拉取之后会在后台自动整理）时
    不碰。

    没有多包索引时留最新的一个。有多包索引时，索引把每个对象指到一个包上，正在跑的 Git 进程照着它
    取对象：只挪索引一个对象都没指过去的包（和索引没管的包），留下被指着的那个；挪之前先把索引重写
    成不管这个包，重写不成就不挪。索引刚写过、带位图、是增量的、看不懂时整个仓库不碰。"""
    folder = repo / ".git" / "objects" / "pack"
    if folder.is_symlink() or not folder.is_dir():
        return 0
    if any(os.path.lexists(repo / ".git" / n) for n in ("gc.pid", "objects/maintenance.lock")):
        return 0
    use: dict[str, int] | None = None
    chained = os.path.lexists(folder / (MIDX + ".d"))
    if chained or os.path.lexists(folder / MIDX):
        busy = os.path.lexists(folder / (MIDX + ".lock")) or any(folder.glob(MIDX + "-*.bitmap"))
        if chained or busy or now - mtime(folder / MIDX) <= CACHE_SECONDS:
            return 0
        use = midx_use(folder)
        if use is None:
            return 0
    groups: dict[bytes, list[Path]] = {}
    for pack in sorted(folder.glob("pack-*.pack"), key=lambda p: (-mtime(p), p.name)):
        idx = pack.with_suffix(".idx")
        if pack.is_symlink() or any(pack.with_suffix(s).exists() for s in PACK_PINS):
            continue
        if now - max(mtime(pack), mtime(idx)) <= CACHE_SECONDS:
            continue
        names = pack_objects(idx)
        if names is not None:
            groups.setdefault(hashlib.sha256(names).digest(), []).append(pack)
    drop: list[Path] = []
    for members in groups.values():
        keep = members[:1]
        if use is not None:
            keep = [p for p in members if use.get(p.with_suffix(".idx").name)] or keep
        drop += [p for p in members if p not in keep]
    listed = {p.with_suffix(".idx").name for p in drop} & set(use or {})
    if listed and not rewrite_midx(repo, [n for n in use or {} if n not in listed]):
        drop = [p for p in drop if p.with_suffix(".idx").name not in listed]
    for pack in drop:
        for suffix in PACK_PARTS:
            if os.path.lexists(pack.with_suffix(suffix)):
                expire(root, pack.with_suffix(suffix), now)
    return len(drop)


def collect_garbage(repo: Path, now: float) -> bool:
    """对象库大半是没有引用够得着的旧对象时整理一次，返回整理了没有。

    换机时每个 worktree 没提交的内容存成一个提交，放回后只删引用，对象一直留着：Git 自带的整理按
    松散对象数和包数触发，换机落位的是整包，够不着那个数。

    `git gc` 认所有引用、各 worktree 的 HEAD 与暂存区、reflog 和 stash，够不着满 GARBAGE_SECONDS 的
    才删，不满的先集中到一个包里，下次来再删。reflog 不过期，失联的 worktree 登记也不清。Git 早于
    2.37 会把够不着的对象拆成海量小文件，不做。部分克隆（`--filter=blob:none`）也不做：数对象会把
    本机没有的内容逐个从远端拉下来，而按需拉来的对象 Git 本来就不回收。"""
    folder = repo / ".git"
    if any(os.path.lexists(folder / n) for n in ("gc.pid", "objects/maintenance.lock")):
        return False
    if any((folder / "objects" / "pack").glob("*.promisor")):
        return False
    size = sum(p.stat().st_size for p in (folder / "objects" / "pack").glob("pack-*.pack"))
    if size < GARBAGE_BYTES:
        return False
    mark = folder / GARBAGE_MARK
    if mark.is_symlink():
        return False
    if mark.is_file() and now - float(mark.read_text()[:32]) < GARBAGE_INTERVAL:
        return False
    version = re.search(r"(\d+)\.(\d+)", git(repo, "version"))
    if version is None or (int(version[1]), int(version[2])) < (2, 37):
        return False
    replace_file(mark, f"{int(now)}\n".encode())
    used = int(
        git(
            repo,
            *("rev-list", "--objects", "--all", "--reflog", "--indexed-objects", "--disk-usage"),
            timeout=300,
        )
    )
    if size - used < max(GARBAGE_BYTES, size // 2):
        return False
    keep = ("gc.reflogExpire", "gc.reflogExpireUnreachable", "gc.worktreePruneExpire")
    options = [part for name in keep for part in ("-c", f"{name}=never")]
    expiry = f"--prune=@{int(now - GARBAGE_SECONDS)}"
    git(repo, *options, "-c", "gc.cruftPacks=true", "gc", "--quiet", expiry, timeout=1200)
    return True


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


def tracked_tmp(checkout: Path) -> set[str]:
    """checkout 的 tmp/ 里有 Git 跟踪的顶层条目：挪走就成了没提交的改动，主检出从此不再快进。"""
    listing = git(checkout, "ls-files", "-z", TMP).split("\0")
    return {Path(name).parts[1] for name in listing if name}


def expire_tmp(root: Path, now: float) -> int:
    """工作目录根下 tmp/ 里超过 TMP_SECONDS 没动过的顶层条目挪进 .coreman-expired/<时间>/。"""
    folder = root / TMP
    if folder.is_symlink() or not folder.is_dir():
        return 0
    budget = Budget()
    stale = []
    try:
        tracked = tracked_tmp(root) if is_repo(root) else set()
        entries = sorted(e for e in folder.iterdir() if e.name not in tracked)
    except (OperationError, OSError):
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


def expire_tree_tmp(root: Path, now: float) -> int:
    """会话 worktree 根下 tmp/ 里的顶层条目，和 expire_tmp 同样处理；Git 跟踪的不动。"""
    budget, moved = Budget(), 0
    for repo in [root] if is_repo(root) else nested_repos(root):
        for tree in sorted((repo / DIRECTORY).glob("[!.]*")):
            folder = tree / TMP
            if tree.is_symlink() or folder.is_symlink() or not folder.is_dir():
                continue
            try:
                tracked = tracked_tmp(tree)
                for entry in sorted(folder.iterdir()):
                    latest = None if entry.name in tracked else newest(entry, budget)
                    if latest is not None and now - latest > TMP_SECONDS:
                        expire(root, entry, now)
                        moved += 1
            except (OperationError, OSError) as exc:
                LOG.warning("worktree tmp cleanup failed: %s", type(exc).__name__)
    return moved


def purge_expired(folder: Path, now: float) -> None:
    if folder.is_symlink() or not folder.is_dir():
        return
    for entry in folder.iterdir():
        if not entry.is_symlink() and entry.is_dir() and now - mtime(entry) > EXPIRED_SECONDS:
            shutil.rmtree(entry, ignore_errors=True)
