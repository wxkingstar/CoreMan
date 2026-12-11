"""开发模式：工作目录是 Git 仓库时，每个会话在自己的 worktree 里改，改完开 PR 合进主干。

worktree 放在工作目录下的 `.coreman-worktrees/<会话 id>`，分支 `coreman/session-<会话 id>`。
路径由会话 id 定死：Claude 的续聊记录按目录存，同一会话换了目录就续不上。
`.coreman-` 前缀的目录文件管理看不到、换机复制也不带（worktree 元数据里是绝对路径）。

定期刷新：拉取远端、主检出干净且停在默认分支时快进；清理闲置超过 IDLE_SECONDS 的已合并 worktree，
连分支一起删。「已合并」认三种：分支提交都在主干里（普通合并、快进）；把分支合进主干什么都不变
（squash / rebase 合并后内容已在主干）；推送过、远端分支已被删（PR 合并或关闭后 GitHub 删的，
提交还在 PR 的引用里）。有已跟踪文件改动的不删；只多了未跟踪文件的，文件先挪进
`.coreman-worktrees/.trash/`（留 TRASH_SECONDS）再删。没合并的一律留着，由人定期审查要不要保留。
闲置超过 CLEAN_SECONDS 还留着的 worktree 删掉被忽略的目录（依赖、构建产物），下次用时重新生成。
换机增量同步会删掉源节点上已删的 worktree 的 `.git` 和源码，但不碰依赖目录和 `.env`，
剩下没有 `.git` 的残留目录闲置超过 CLEAN_SECONDS 就整个删掉（drop_orphans）。
员工换走后留在本节点的旧目录只做后两步（clean_idle）。

换机增量同步时干净的 worktree 只带 `.git`（见 Workspace.worktree_skips），元数据目录里留
REBUILD_MARK；到了这边下次用到时按 HEAD 检出回来（restore_skipped）。

多仓库工作区：工作目录本身不是仓库，几个仓库放在子目录里（例如 `repos/<名字>`）。会话仍在工作
目录里跑（续聊按目录），改哪个仓库就先用 `coreman-worktree <仓库目录>` 给本会话在那个仓库下建
worktree（同样是 `<仓库>/.coreman-worktrees/<会话 id>`）；会话 id 由守护进程经环境变量 SESSION_ENV
交给这条命令。定期刷新也处理这些子目录里的仓库。
"""

from __future__ import annotations

import argparse
import fcntl
import logging
import os
import re
import shutil
import sys
import time
from contextlib import contextmanager
from pathlib import Path

from .agent import OperationError, run_command
from .workspace import REBUILD_MARK, WORKTREES_DEPTH, git_exclude_file, replace_file

LOG = logging.getLogger("coreman-runtime")

DIRECTORY = ".coreman-worktrees"
BRANCH_PREFIX = "coreman/session-"
# 已合并的闲置这么久就删。还没有提交的新分支也算「已合并」：删了下一轮按同一路径从主干重建，
# 续聊不受影响。
IDLE_SECONDS = 24 * 3600
# 闲置这么久删掉被忽略的目录（node_modules、.next、dist 等），worktree 本身留着。
CLEAN_SECONDS = 24 * 3600
# 被忽略的目录里这些不删：Agent 的本地配置，不是构建产物。
CLEAN_KEEP = (".claude", ".agents", ".codex", ".cursor", ".idea", ".vscode")
# 删已合并 worktree 前挪走的未跟踪文件放在这里，留 30 天；超过 TRASH_LIMIT 的不挪，worktree 留着。
TRASH = ".trash"
TRASH_SECONDS = 30 * 24 * 3600
TRASH_LIMIT = 100 * 1024 * 1024
# 没有提交进仓库的技能与项目 MCP 配置只在主检出里：链接进 worktree，并列入本地排除免得误提交。
SHARED = (".mcp.json", ".agents/skills", ".claude/skills")
SESSION = re.compile(r"[A-Za-z0-9_-]{1,200}")
# 开发模式这一轮的会话 id：守护进程放进对话进程的环境变量，coreman-worktree 靠它找 worktree。
SESSION_ENV = "COREMAN_WORKTREE_SESSION"
# 多仓库工作区里找仓库最多往下看几层（repos/<名字> 是两层）。
NESTED_DEPTH = WORKTREES_DEPTH


def is_repo(directory: Path) -> bool:
    gitdir = directory / ".git"
    return gitdir.is_dir() and not gitdir.is_symlink()


def git(directory: Path, *args: str, timeout: int = 120) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("COREMAN_")}
    env["GIT_TERMINAL_PROMPT"] = "0"
    return run_command(["git", *args], directory, timeout, env_override=env).strip()


def succeeds(directory: Path, *args: str) -> bool:
    try:
        git(directory, *args)
    except OperationError:
        return False
    return True


@contextmanager
def locked(repo: Path):
    """同一仓库的 worktree 增删、拉取串行：多个会话同时开始时 git 会抢同一把锁而失败。"""
    with open(repo / ".git" / "coreman-worktree.lock", "a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def exclude(repo: Path, entries: list[str]) -> None:
    current = git_exclude_file(repo)
    previous = current.read_text() if current.is_file() else ""
    lines = previous.splitlines()
    missing = [e for e in entries if e not in lines]
    if missing:
        current.parent.mkdir(parents=True, exist_ok=True)
        text = previous + ("\n" if previous and not previous.endswith("\n") else "")
        replace_file(current, (text + "".join(e + "\n" for e in missing)).encode())


def default_branch(repo: Path) -> str | None:
    """远端默认分支名；没有远端或取不到时返回 None。"""
    try:
        ref = git(repo, "symbolic-ref", "--quiet", "refs/remotes/origin/HEAD")
        return ref.removeprefix("refs/remotes/origin/")
    except OperationError:
        pass
    for name in ("main", "master"):
        if succeeds(repo, "rev-parse", "--verify", "--quiet", f"refs/remotes/origin/{name}"):
            return name
    return None


def fetch(repo: Path) -> str | None:
    """拉取远端并返回默认分支；离线或没有远端时用本地已有的远端分支。"""
    if succeeds(repo, "remote", "get-url", "origin"):
        try:
            git(repo, "fetch", "--prune", "origin", timeout=300)
        except OperationError:
            pass
    return default_branch(repo)


def link_shared(repo: Path, tree: Path) -> None:
    linked = []
    for relative in SHARED:
        source, target = repo / relative, tree / relative
        if not (source.exists() or source.is_symlink()):
            continue
        if target.exists() or target.is_symlink():
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        target.symlink_to(os.path.relpath(source, target.parent))
        linked.append("/" + relative)
    if linked:
        exclude(repo, linked)


def ensure(repo: Path, session_id: str) -> Path:
    """返回这个会话的 worktree；不是 Git 仓库（或会话 id 为空）时原样返回工作目录。"""
    if not session_id or not is_repo(repo):
        return repo
    if not SESSION.fullmatch(session_id):
        raise OperationError("会话标识无效")
    tree = repo / DIRECTORY / session_id
    if not (tree / ".git").is_file():
        with locked(repo):
            if not (tree / ".git").is_file() and not create(repo, tree, BRANCH_PREFIX + session_id):
                # 仓库还没有任何提交（刚 git init、远端没拉下来）：没有起点可建 worktree，
                # 这一轮直接在工作目录里跑，等有了提交再按会话分开。
                LOG.warning("worktree skipped: repository has no commits yet")
                return repo
    else:
        with locked(repo):
            restore_skipped(tree)
    # 每轮都补：worktree 建好之后才在主检出装的技能也要看得到。
    link_shared(repo, tree)
    # 记下最近一次使用，定期清理按它判断闲置。
    os.utime(tree)
    return tree


def create(repo: Path, tree: Path, branch: str) -> bool:
    """建会话 worktree；仓库没有任何提交可作起点时不建，返回 False。"""
    exclude(repo, ["/" + DIRECTORY + "/"])
    git(repo, "worktree", "prune")
    if tree.exists() and any(tree.iterdir()):
        raise OperationError("会话 worktree 目录已存在且不是 worktree")
    if succeeds(repo, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"):
        if f"branch refs/heads/{branch}" in git(repo, "worktree", "list", "--porcelain").split(
            "\n"
        ):
            # 分支被别的 worktree 检出着（另一个会话接着这条分支在做）：同一分支不能检出两处，
            # 停在分支当前提交上建，这一轮照常能跑，提交后推回这条分支。
            LOG.warning("worktree branch is checked out elsewhere: detached at its tip")
            git(repo, "worktree", "add", "--detach", "--", str(tree), branch)
        else:
            git(repo, "worktree", "add", "--", str(tree), branch)
        return True
    base = fetch(repo)
    if base:
        start = f"origin/{base}"
    elif succeeds(repo, "rev-parse", "--verify", "--quiet", "HEAD^{commit}"):
        start = "HEAD"
    else:
        return False
    git(repo, "worktree", "add", "--no-track", "-b", branch, "--", str(tree), start)
    return True


def nested_repos(root: Path) -> list[Path]:
    """多仓库工作区里的仓库：最多往下 NESTED_DEPTH 层，不进 `.` 开头的目录和链接；
    worktree 的 `.git` 是文件，不算仓库。"""
    found: list[Path] = []

    def walk(directory: Path, depth: int) -> None:
        try:
            entries = sorted(directory.iterdir())
        except OSError:
            return
        for entry in entries:
            if entry.name.startswith(".") or entry.is_symlink() or not entry.is_dir():
                continue
            if is_repo(entry):
                found.append(entry)
            elif depth < NESTED_DEPTH:
                walk(entry, depth + 1)

    walk(root, 1)
    return found


def refresh(repo: Path, now: float | None = None) -> None:
    """定期任务：只处理用过开发模式（有 worktree 目录）的仓库；多仓库工作区逐个处理里面的仓库，
    一个失败不影响别的。"""
    if not is_repo(repo):
        for nested in nested_repos(repo):
            if (nested / DIRECTORY).is_dir():
                try:
                    refresh(nested, now)
                except OperationError as exc:
                    LOG.warning("nested worktree refresh failed: %s", str(exc)[:200])
        return
    if not (repo / DIRECTORY).is_dir():
        return
    now = time.time() if now is None else now
    with locked(repo):
        base = fetch(repo)
        if base and git(repo, "branch", "--show-current") == base:
            if not git(repo, "status", "--porcelain"):
                git(repo, "merge", "--ff-only", f"origin/{base}")
        for tree in sorted((repo / DIRECTORY).iterdir()):
            if tree.is_symlink() or not (tree / ".git").is_file():
                continue
            idle = now - tree.stat().st_mtime
            try:
                if idle > IDLE_SECONDS and prune(repo, tree, base, now):
                    continue
                if idle > CLEAN_SECONDS:
                    clean_ignored(tree)
            except (OperationError, OSError) as exc:
                # 一个 worktree 处理失败不影响别的。
                LOG.warning("worktree cleanup failed: %s", str(exc)[:200])
        drop_orphans(repo / DIRECTORY, now)
        git(repo, "worktree", "prune")
        purge_trash(repo / DIRECTORY / TRASH, now)


def clean_idle(root: Path, now: float | None = None) -> None:
    """换走的员工留在本节点的旧目录：再换回来时整个目录是增量同步的基准，所以不拉取、不删
    worktree，只删闲置超过 CLEAN_SECONDS 的 worktree 里被忽略的目录（依赖、构建产物），和同样闲置的
    残留目录（drop_orphans）。"""
    now = time.time() if now is None else now
    for repo in [root] if is_repo(root) else nested_repos(root):
        folder = repo / DIRECTORY
        if folder.is_symlink() or not folder.is_dir():
            continue
        drop_orphans(folder, now)
        for tree in sorted(folder.iterdir()):
            if tree.is_symlink() or not (tree / ".git").is_file():
                continue
            try:
                if now - tree.stat().st_mtime > CLEAN_SECONDS:
                    clean_ignored(tree)
            except (OperationError, OSError) as exc:
                LOG.warning("stale worktree cleanup failed: %s", str(exc)[:200])


def drop_orphans(folder: Path, now: float) -> None:
    """worktree 目录下没有 `.git` 的残留目录：源节点上合并删掉的 worktree，换机增量同步删了它的
    `.git` 和源码，却按设计不碰依赖目录和 `.env`，剩下的再没人认领（刷新、清理都只看有 `.git` 的）。
    闲置超过 CLEAN_SECONDS 的整个删掉；`.` 开头的（回收站）和链接不动，刚建的按闲置时间躲开。"""
    try:
        entries = sorted(folder.iterdir())
    except OSError:
        return
    removed = 0
    for entry in entries:
        if entry.name.startswith(".") or entry.is_symlink() or not entry.is_dir():
            continue
        try:
            if os.path.lexists(entry / ".git") or now - entry.stat().st_mtime <= CLEAN_SECONDS:
                continue
        except OSError:
            continue
        shutil.rmtree(entry, ignore_errors=True)
        removed += 1
    if removed:
        LOG.info("removed %d orphaned worktree directories", removed)


def admin_dir(tree: Path) -> Path | None:
    """worktree 的元数据目录（`.git` 文件里 gitdir: 指的那个）；读不出来返回 None。"""
    try:
        text = (tree / ".git").read_text(errors="replace")[:4096].strip()
    except OSError:
        return None
    if not text.startswith("gitdir:"):
        return None
    path = Path(text[len("gitdir:") :].strip())
    return path if path.is_absolute() else tree / path


def restore_skipped(tree: Path) -> None:
    """换机时这个 worktree 是干净的、只带了 `.git`：已跟踪文件按 HEAD 检出回来，标记删掉。

    只在标记记的提交就是 HEAD、而且相对 HEAD 只有删除（文件没带过来）时检出；源节点上留下的
    标记（文件都在）直接删掉，不碰工作树。"""
    admin = admin_dir(tree)
    mark = admin / REBUILD_MARK if admin else None
    if mark is None or not mark.is_file() or mark.is_symlink():
        return
    try:
        recorded = mark.read_text(errors="replace")[:100].strip()
        if (
            recorded == git(tree, "rev-parse", "HEAD")
            and not succeeds(tree, "diff", "--quiet", "HEAD")
            and succeeds(tree, "diff", "--quiet", "--diff-filter=d", "HEAD")
        ):
            git(tree, "reset", "--hard", "--quiet", "HEAD", timeout=600)
    finally:
        mark.unlink(missing_ok=True)


def merged(repo: Path, branch: str, base: str) -> bool:
    main = f"origin/{base}"
    if succeeds(repo, "merge-base", "--is-ancestor", branch, main):
        return True
    # squash / rebase 合并：把分支合进主干，结果和主干一样（改动都已在主干里）。
    # merge-tree --write-tree 要 Git 2.38+，旧版本这一条不成立，退到下一条。
    try:
        if git(repo, "merge-tree", "--write-tree", main, branch).splitlines()[0] == git(
            repo, "rev-parse", f"{main}^{{tree}}"
        ):
            return True
    except (OperationError, IndexError):
        pass
    # 推送过、远端分支已经没了（fetch --prune 之后跟踪状态是 [gone]）。
    track = git(repo, "for-each-ref", "--format=%(upstream:track)", f"refs/heads/{branch}")
    return track == "[gone]"


def prune(repo: Path, tree: Path, base: str | None, now: float) -> bool:
    """已合并就删（返回 True）；没合并、有已跟踪文件改动、或未跟踪文件太多时留着。"""
    restore_skipped(tree)
    branch = git(tree, "branch", "--show-current")
    if not base or not branch.startswith(BRANCH_PREFIX) or not merged(repo, branch, base):
        return False
    status = git(tree, "status", "--porcelain", "-z", "--untracked-files=normal")
    entries = [e for e in status.split("\0") if e]
    if any(not e.startswith("?? ") for e in entries):
        return False
    untracked = [e[3:] for e in entries]
    if untracked and not stash_untracked(repo, tree, untracked, now):
        return False
    git(repo, "worktree", "remove", "--", str(tree))
    git(repo, "branch", "-D", branch)
    return True


def size_of(path: Path, limit: int) -> int:
    """path 占多少字节（不跟随链接）；超过 limit 就提前返回。"""
    if path.is_symlink() or not path.is_dir():
        return path.lstat().st_size
    total = 0
    for parent, _, files in os.walk(path):
        for name in files:
            total += os.lstat(os.path.join(parent, name)).st_size
            if total > limit:
                return total
    return total


def stash_untracked(repo: Path, tree: Path, names: list[str], now: float) -> bool:
    """已合并的 worktree 里剩下的未跟踪文件挪进回收站；太大时不挪，返回 False。"""
    total = 0
    for name in names:
        total += size_of(tree / name.rstrip("/"), TRASH_LIMIT)
        if total > TRASH_LIMIT:
            return False
    stamp = time.strftime("%Y%m%d%H%M%S", time.gmtime(now))
    target = repo / DIRECTORY / TRASH / f"{tree.name}-{stamp}"
    for name in names:
        source = tree / name.rstrip("/")
        dest = target / name.rstrip("/")
        dest.parent.mkdir(parents=True, exist_ok=True)
        os.rename(source, dest)
    LOG.info("moved %d untracked entries of a merged worktree to trash", len(names))
    return True


def purge_trash(trash: Path, now: float) -> None:
    if trash.is_symlink() or not trash.is_dir():
        return
    for entry in trash.iterdir():
        if not entry.is_symlink() and entry.is_dir():
            if now - entry.stat().st_mtime > TRASH_SECONDS:
                shutil.rmtree(entry, ignore_errors=True)


def clean_ignored(tree: Path) -> None:
    """删掉闲置 worktree 里被忽略的目录（依赖、构建产物）；被忽略的单个文件和 Agent 配置目录不动。
    闲置时间按 worktree 目录的修改时间算，删完还原它，免得清理本身把闲置计时清零。"""
    listing = git(
        tree, "ls-files", "-z", "--others", "--ignored", "--exclude-standard", "--directory"
    )
    targets = []
    for name in listing.split("\0"):
        if not name.endswith("/"):
            continue
        relative = name.rstrip("/")
        parts = Path(relative).parts
        if not parts or parts[0] in CLEAN_KEEP or any(p.startswith(".env") for p in parts):
            continue
        if relative in SHARED:
            continue
        path = tree / relative
        if path.is_dir() and not path.is_symlink():
            targets.append(path)
    if not targets:
        return
    stamp = tree.stat()
    for path in targets:
        shutil.rmtree(path, ignore_errors=True)
    os.utime(tree, (stamp.st_atime, stamp.st_mtime))
    LOG.info("removed %d ignored directories from an idle worktree", len(targets))


def main(argv: list[str] | None = None) -> int:
    """`coreman-worktree <仓库目录>`：多仓库工作区里，给本会话要改的仓库建（或找到）worktree，
    输出它的路径。"""
    parser = argparse.ArgumentParser(
        prog="coreman-worktree",
        description="开发模式的多仓库工作区：给本会话要改的仓库建好自己的 worktree，输出路径",
    )
    parser.add_argument("repository", help="仓库主检出的目录，例如 repos/api")
    args = parser.parse_args(argv)
    session = os.environ.get(SESSION_ENV, "")
    if not session:
        print("这一轮不是开发模式的会话：没有会话 worktree，直接在仓库里改", file=sys.stderr)
        return 2
    repo = Path(args.repository).resolve()
    if not is_repo(repo):
        print(
            "不是仓库的主检出：要给仓库目录本身（里面有 .git 目录），不是 worktree 或子目录",
            file=sys.stderr,
        )
        return 2
    try:
        tree = ensure(repo, session)
    except OperationError as exc:
        print(f"失败：{str(exc)[:200]}", file=sys.stderr)
        return 1
    if tree == repo:
        print("这个仓库还没有任何提交，建不了 worktree", file=sys.stderr)
        return 1
    print(tree)
    return 0


def command_script(release: Path) -> str:
    """守护进程写进 cli-bin 的 coreman-worktree。"""
    import shlex

    loader = (
        'import sys; sys.argv[0] = "coreman-worktree"; sys.path.insert(0, sys.argv.pop(1)); '
        "from runtime_daemon.worktree import main; raise SystemExit(main())"
    )
    command = [str(release / ".venv/bin/python"), "-I", "-c", loader, str(release)]
    return (
        "#!/bin/sh\n# CoreMan 开发模式多仓库命令，由守护进程生成，请勿手工修改。\n"
        "exec " + " ".join(shlex.quote(part) for part in command) + ' "$@"\n'
    )
