"""把闲置的会话 worktree「收起」：只留 `.git`，下次用到时按 HEAD 检出回来。

收起与换机时干净的 worktree 只带 `.git` 是同一回事：元数据目录里留 REBUILD_MARK，还原走
worktree.restore_skipped。提交、分支、暂存（stash）都在主仓库的 `.git` 里，不受影响。

能收的只有：闲置满 IDLE_SECONDS、没有进程在里面、没有做到一半的 Git 操作、没有改动也没有未跟踪
文件的。删的只有 Git 跟踪的文件和认得出来能重新生成的目录（housekeeping.CACHE_DIRS）；别的被忽略的
文件（`.env`、本地数据库）`git status` 不显示，删了找不回来，留在原处。看不清楚的一律不收。

由 Agent.park_worktrees 定期对本节点在用的员工目录执行；节点 config.json 里 `park_worktrees` 设为
false 的不做。只看会收哪些、能省多少，不改任何东西：

    python -m runtime_daemon.parking <工作目录>…
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path

from .agent import OperationError
from .housekeeping import CACHE_DIRS
from .usage import Budget, size_of
from .workspace import REBUILD_MARK, replace_file
from .worktree import (
    DIRECTORY,
    admin_dir,
    git,
    hollow,
    is_repo,
    last_used,
    locked,
    nested_repos,
)

IDLE_SECONDS = 24 * 3600
# 元数据目录里有这些就是有操作做到一半（或正在做）。
IN_PROGRESS = (
    "index.lock",
    "HEAD.lock",
    "MERGE_HEAD",
    "CHERRY_PICK_HEAD",
    "REVERT_HEAD",
    "BISECT_LOG",
    "rebase-merge",
    "rebase-apply",
)
SIZE_LIMIT = 500_000
SIZE_SECONDS = 30.0
READ_ONLY = {"GIT_OPTIONAL_LOCKS": "0"}


def working_directories() -> set[str] | None:
    """本机看得到的各进程的当前目录；问不出来返回 None（那就一个也不收）。"""
    proc = Path("/proc")
    if (proc / "self" / "cwd").is_symlink():
        found = set()
        for entry in proc.iterdir():
            if entry.name.isdigit():
                try:
                    found.add(os.readlink(entry / "cwd"))
                except OSError:
                    continue
        return found
    try:
        listing = subprocess.run(
            ["lsof", "-w", "-d", "cwd", "-Fn"], capture_output=True, text=True, timeout=60
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    return {line[1:] for line in listing.splitlines() if line.startswith("n")} or None


def occupied(tree: Path, directories: set[str]) -> bool:
    # 盘不分大小写，配置里写的路径大小写可能和系统报的不同。
    root = os.path.realpath(tree).casefold()
    return any(d.casefold() == root or d.casefold().startswith(root + "/") for d in directories)


def keep_reason(
    tree: Path, directories: set[str] | None, now: float, idle: float = IDLE_SECONDS
) -> str | None:
    """不能收起的原因；能收返回 None。idle 是要闲置多久，移交（worktree.take_over）时不等，传 0。"""
    admin = admin_dir(tree)
    if admin is None or not admin.is_dir():
        return "no_metadata"
    if idle and now - last_used(tree) <= idle:
        return "in_use"
    if directories is None or occupied(tree, directories):
        return "process"
    if any(os.path.lexists(admin / name) for name in IN_PROGRESS):
        return "git_in_progress"
    if hollow(tree):
        return "no_files"
    git(tree, "rev-parse", "--verify", "HEAD^{commit}", env=READ_ONLY)
    entries = [line for line in git(tree, "ls-files", "-v", "-z").split("\0") if line]
    # 小写字母是 assume-unchanged、S 是 skip-worktree：里面的改动 git status 不显示。
    if any(entry[0].islower() or entry[0] == "S" for entry in entries):
        return "hidden_changes"
    if any(line.startswith("160000 ") for line in git(tree, "ls-files", "-s").splitlines()):
        return "submodule"
    if git(tree, "ls-files", "--", ":(attr:filter=lfs)"):
        # 本机没有缓存的大文件要联网取，还原可能不成。
        return "lfs"
    status = git(
        tree,
        *("status", "--porcelain", "-z", "--untracked-files=normal", "--ignore-submodules=none"),
        env=READ_ONLY,
    )
    return "changed" if status.strip("\0") else None


def split_ignored(tree: Path) -> tuple[list[Path], list[Path]]:
    """被忽略的条目分成（能重新生成的目录, 其余）。"""
    listing = git(
        tree, "ls-files", "-z", "--others", "--ignored", "--exclude-standard", "--directory"
    )
    generated, other = [], []
    for name in listing.split("\0"):
        if name:
            path = tree / name.rstrip("/")
            made = name.endswith("/") and path.name in CACHE_DIRS and not path.is_symlink()
            (generated if made else other).append(path)
    return generated, other


def disk_size(path: Path) -> int:
    """占的盘；量不完当作 0（能省的只少报不多报）。"""
    try:
        if path.is_symlink() or not path.is_dir():
            return path.lstat().st_blocks * 512
    except OSError:
        return 0
    return size_of(path, Budget(SIZE_LIMIT, SIZE_SECONDS)) or 0


def judge(tree: Path, directories: set[str] | None, now: float | None = None) -> dict:
    """一个 worktree 的判定：`keep`（不收的原因，能收为 None）、`saves`（能省的字节）、
    `left`（收起后仍留着的被忽略条目数）、`idle_days`。"""
    now = time.time() if now is None else now
    result = {"name": tree.name, "keep": None, "saves": 0, "left": 0, "idle_days": 0.0}
    try:
        result["idle_days"] = round((now - last_used(tree)) / 86400, 1)
        result["keep"] = keep_reason(tree, directories, now)
        if result["keep"] is None:
            generated, other = split_ignored(tree)
            tracked = [name for name in git(tree, "ls-files", "-z").split("\0") if name]
            result["saves"] = sum(disk_size(tree / n) for n in tracked) + sum(
                disk_size(path) for path in generated
            )
            result["left"] = len(other)
    except (OperationError, OSError, ValueError, subprocess.SubprocessError):
        result["keep"] = "unreadable"
    return result


def session_trees(root: Path) -> list[tuple[Path, list[Path]]]:
    """工作目录里各仓库的会话 worktree：[(仓库, [worktree])]。"""
    found = []
    for repo in [root] if is_repo(root) else nested_repos(root):
        folder = repo / DIRECTORY
        if folder.is_symlink() or not folder.is_dir():
            continue
        trees = [
            tree
            for tree in sorted(folder.iterdir())
            if not tree.is_symlink() and (tree / ".git").is_file()
        ]
        found.append((repo, trees))
    return found


def survey(root: Path, directories: set[str] | None, now: float | None = None) -> dict[str, list]:
    """工作目录里各仓库的会话 worktree 逐个判定：{仓库相对路径: [判定]}。"""
    return {
        repo.relative_to(root).as_posix(): [judge(tree, directories, now) for tree in trees]
        for repo, trees in session_trees(root)
    }


def identity(path: Path) -> tuple[int, ...]:
    info = path.lstat()
    return info.st_ino, info.st_size, info.st_mtime_ns, info.st_mode


def park(repo: Path, tree: Path, now: float | None = None) -> int | None:
    """收起一个 worktree，返回腾出的字节；不能收返回 None。

    在仓库锁里判定和删除：同一会话的新一轮（worktree.ensure）要么先记下使用时间、这里不收，要么等
    这里收完再检出。先写标记再删，中途断了下次用到时照样检出。判定之后又被改过的文件不删，删掉的
    检出回来，整个不收。"""
    now = time.time() if now is None else now
    if now - last_used(tree) <= IDLE_SECONDS:
        return None
    with locked(repo):
        names = [name for name in git(tree, "ls-files", "-z").split("\0") if name]
        try:
            before = {name: identity(tree / name) for name in names}
        except OSError:
            # 有已跟踪的文件不在：有改动，或本来就没检出。
            return None
        if keep_reason(tree, working_directories(), now) is not None:
            return None
        generated, _ = split_ignored(tree)
        freed = sum(disk_size(path) for path in generated)
        stamp = tree.stat()
        mark = admin_dir(tree) / REBUILD_MARK
        replace_file(mark, (git(tree, "rev-parse", "HEAD") + "\n").encode())
        removed = []
        try:
            for name in names:
                path = tree / name
                if identity(path) != before[name]:
                    raise OSError("changed while parking")
                size = path.lstat().st_blocks * 512
                path.unlink()
                removed.append(name)
                freed += size
        except OSError:
            for start in range(0, len(removed), 100):
                git(tree, "checkout", "--", *removed[start : start + 100])
            mark.unlink()
            return None
        for path in generated:
            shutil.rmtree(path, ignore_errors=True)
        parents = {parent for name in names for parent in Path(name).parents} - {Path(".")}
        for parent in sorted(parents, key=lambda p: -len(p.parts)):
            try:
                (tree / parent).rmdir()
            except OSError:
                continue
        # 目录的修改时间还原：别处拿它判断闲置（开发环境预览的回收）。
        os.utime(tree, (stamp.st_atime, stamp.st_mtime))
    return freed


def main(argv: list[str]) -> int:
    if not argv:
        print(__doc__, file=sys.stderr)
        return 2
    directories = working_directories()
    for root in argv:
        for repo, results in survey(Path(root), directories).items():
            ready = [r for r in results if r["keep"] is None]
            saves = sum(r["saves"] for r in ready)
            print(f"== {Path(root).name}/{repo}: {len(ready)}/{len(results)}, {saves / 1e9:.1f} GB")
            print("   keep:", dict(Counter(r["keep"] for r in results if r["keep"])))
            for r in sorted(ready, key=lambda r: -r["saves"]):
                size = f"{r['saves'] / 1e6:.0f} MB"
                print(f"   {r['name']}  {r['idle_days']}d  {size}  left={r['left']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
