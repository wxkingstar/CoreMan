"""开发模式：工作目录是 Git 仓库时，每个会话在自己的 worktree 里改，改完开 PR 合进主干。

worktree 放在工作目录下的 `.coreman-worktrees/<会话 id>`，分支 `coreman/session-<会话 id>`。
路径由会话 id 定死：Claude 的续聊记录按目录存，同一会话换了目录就续不上。
`.coreman-` 前缀的目录文件管理看不到、换机复制也不带（worktree 元数据里是绝对路径）。

定期刷新：拉取远端、主检出停在默认分支且已跟踪文件没有改动时快进；清理闲置超过 IDLE_SECONDS 的
已合并 worktree，连分支一起删（认位置不认分支名：Agent 把分支改成 `fix/…` 的也清，见 prune）。
闲置按最近一次使用算（mark_used，每轮对话记一次，记在 worktree 的元数据目录里随
`.git` 走）：目录的修改时间每换一次机就被刷新，频繁换机的员工永远到不了闲置时间。
「已合并」认三种：分支提交都在主干里（普通合并、快进）；把分支合进主干什么都不变
（squash / rebase 合并后内容已在主干）；推送过、远端分支已被删（PR 合并或关闭后 GitHub 删的，
提交还在 PR 的引用里）。有已跟踪文件改动的不删；只多了未跟踪文件的，文件先挪进
`.coreman-worktrees/.trash/`（留 TRASH_SECONDS）再删。没合并的一律留着，由人定期审查要不要保留。
闲置超过 CLEAN_SECONDS 还留着的 worktree 删掉被忽略的目录（依赖、构建产物），下次用时重新生成。
换机增量同步会删掉源节点上已删的 worktree 的 `.git` 和源码，但不碰依赖目录和 `.env`，
剩下没有 `.git` 的残留目录闲置超过 CLEAN_SECONDS 就整个删掉（drop_orphans）。
员工换走后留在本节点的旧目录只做后两步（clean_idle）。

换机导出前，每个 worktree 里没提交的内容存成主仓库里 UNCOMMITTED_REF/<会话> 这个提交
（save_uncommitted），随 .git 走：整包复制不带 worktree 目录，增量同步也可能退回整包复制。到了这边
下次用到时放回工作树（restore_uncommitted）。增量同步时干净的 worktree 只带 `.git`（见
Workspace.worktree_skips），两端都能放回存下的内容时有改动的也一样；元数据目录里留 REBUILD_MARK，
到了这边下次用到时按 HEAD 检出回来（restore_skipped）。

同一主任务拆出的子任务各有会话，多数先后进行、接着改同一处。平台给出主任务编号（GROUP_ENV）时，
新会话先看同组有没有空闲又干净的 worktree，有就整个移交过来（take_over）：目录连同装好的依赖改名成
新会话的，代码切到新会话该在的位置（没有自己的分支就是最新主干，和新建的一样）。一个会话一个目录的
约定不变。原会话停在哪记在 HANDED_REF 里，再被叫起时按它重建。

多仓库工作区：工作目录本身不是仓库，几个仓库放在子目录里（例如 `repos/<名字>`）。会话仍在工作
目录里跑（续聊按目录），改哪个仓库就先用 `coreman-worktree <仓库目录>` 给本会话在那个仓库下建
worktree（同样是 `<仓库>/.coreman-worktrees/<会话 id>`）；会话 id 由守护进程经环境变量 SESSION_ENV
交给这条命令。定期刷新也处理这些子目录里的仓库。
"""

from __future__ import annotations

import argparse
import fcntl
import json
import logging
import os
import re
import shutil
import socket
import sys
import tempfile
import time
from collections.abc import Callable
from contextlib import contextmanager
from pathlib import Path

from .agent import OperationError, run_command
from .workspace import (
    BUILD_CACHE_NAMES,
    REBUILD_MARK,
    USED_MARK,
    WORKTREES_DEPTH,
    git_exclude_file,
    replace_file,
    same_dir,
    secret_name,
)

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
# 移交 worktree 时替原会话留的文件，回收站里的目录名多这一段（见 hand_over）。
HANDED = ".handed"
# 没有提交进仓库的技能与项目 MCP 配置只在主检出里：链接进 worktree，并列入本地排除免得误提交。
SHARED = (".mcp.json", ".agents/skills", ".claude/skills")
# 一看名字就知道是工具生成的缓存目录。仓库的 .gitignore 漏写时列入本地排除：不然 Git 当它是没提交的
# 改动，worktree 收不起来，换机还会把整个缓存存进 .git。build、dist 这类名字可能是成果，不列。
CACHE_EXCLUDES = [f"{name}/" for name in sorted(BUILD_CACHE_NAMES) if name.startswith(".")]
# 换机时会话 worktree 里没提交的内容存成这个前缀下的提交（save_uncommitted），随主仓库 .git 走。
UNCOMMITTED_REF = "refs/coreman/uncommitted"
# 一个 worktree 的未跟踪文件合计超过这么多就不存：换机失败，请员工先提交或清理。
UNCOMMITTED_LIMIT = 2 * 1024**3
UNCOMMITTED_IDENTITY = {
    "GIT_AUTHOR_NAME": "CoreMan",
    "GIT_AUTHOR_EMAIL": "coreman@localhost",
    "GIT_COMMITTER_NAME": "CoreMan",
    "GIT_COMMITTER_EMAIL": "coreman@localhost",
}
SESSION = re.compile(r"[A-Za-z0-9_-]{1,200}")
# 开发模式这一轮的会话 id：守护进程放进对话进程的环境变量，coreman-worktree 靠它找 worktree。
SESSION_ENV = "COREMAN_WORKTREE_SESSION"
# 主任务编号，平台放进这一轮的环境变量；同组的会话可以移交 worktree。记在元数据目录的 GROUP_MARK。
GROUP_ENV = "COREMAN_WORKTREE_GROUP"
GROUP_MARK = "coreman-group"
# 定时任务的会话就在这个 worktree 里跑（见 ensure 的 on_demand），不是 Agent 自己另建的。
HOME_MARK = "coreman-home"
# 守护进程回答「哪些会话眼下不能碰」的本机 socket（daemon.serve_busy），coreman-worktree 靠它。
BUSY_ENV = "COREMAN_WORKTREE_BUSY"
# worktree 移交出去的会话停在哪：`<前缀>/<会话>/<移交时间>/<分支>`，没有分支时最后一段是 HEAD。
HANDED_REF = "refs/coreman/handed"
# 多仓库工作区里找仓库最多往下看几层（repos/<名字> 是两层）。
NESTED_DEPTH = WORKTREES_DEPTH


def is_repo(directory: Path) -> bool:
    gitdir = directory / ".git"
    return gitdir.is_dir() and not gitdir.is_symlink()


def git(directory: Path, *args: str, timeout: int = 120, env: dict[str, str] | None = None) -> str:
    environment = {k: v for k, v in os.environ.items() if not k.startswith("COREMAN_")}
    environment["GIT_TERMINAL_PROMPT"] = "0"
    environment.update(env or {})
    return run_command(["git", *args], directory, timeout, env_override=environment).strip()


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
        if target.is_dir() and not target.is_symlink():
            # 仓库自己提交了一部分技能：目录已经在，只补主检出里没进仓库的那些。
            linked += link_skills(repo, tree, relative)
            continue
        if target.exists() or target.is_symlink():
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        target.symlink_to(os.path.relpath(source, target.parent))
        linked.append("/" + relative)
    if linked:
        exclude(repo, linked)


def link_skills(repo: Path, tree: Path, relative: str) -> list[str]:
    """主检出里没被跟踪的技能逐个链接进 worktree 已有的技能目录，返回要列入本地排除的路径。

    被跟踪的不链接：这个 worktree 里没有，是它那个版本就没有。主检出里卸载了的，链接去掉。"""
    source, target = repo / relative, tree / relative
    for entry in target.iterdir():
        if shared_link(tree, f"{relative}/{entry.name}") and not entry.exists():
            entry.unlink()
    if not source.is_dir():
        return []
    tracked = {
        Path(name).relative_to(relative).parts[0]
        for name in git(repo, "ls-files", "-z", "--", f"{relative}/").split("\0")
        if name
    }
    linked = []
    for skill in sorted(source.iterdir()):
        entry = target / skill.name
        if skill.name in tracked or not (skill / "SKILL.md").is_file():
            continue
        if not os.path.lexists(entry):
            entry.symlink_to(os.path.relpath(skill, target))
        if shared_link(tree, f"{relative}/{skill.name}"):
            linked.append(f"/{relative}/{skill.name}")
    return linked


def shared_link(tree: Path, name: str) -> bool:
    """worktree 里的这一项是不是 link_shared 建的：整个目录，或单个技能指向主检出的链接。"""
    if name in SHARED:
        return True
    path = tree / name
    if path.parent.relative_to(tree).as_posix() not in SHARED or not path.is_symlink():
        return False
    repo = tree.parent.parent
    return os.readlink(path) == os.path.relpath(repo / name, path.parent)


def ensure(
    repo: Path,
    session_id: str,
    group: str = "",
    busy: Callable[[], set[str] | None] | None = None,
    on_demand: bool = False,
) -> Path:
    """返回这个会话的 worktree；不是 Git 仓库（或会话 id 为空）时原样返回工作目录。

    on_demand（定时任务）：多数只读代码，主检出干净又是最新时不预先建，留在工作目录里跑；要改代码
    时 Agent 自己用 `coreman-worktree .` 建，和多仓库工作区一样。主检出停在旧代码上、有改动时照旧
    预先建，不能拿旧代码干活；这样开始的会话以后一直在那个 worktree 里（续聊按目录）。

    多仓库工作区里，这个会话早先建过的 worktree 每轮都备好：Agent 记得路径，续聊时不一定再叫
    `coreman-worktree`，收起了的（见 parking）、换机过来还没检出的不能让它看到空目录；移交给了
    别的会话的（take_over）也在原路径重建。

    group 是主任务编号，busy 返回眼下不能碰的会话（问不出来返回 None）；都给了才会接手同组的
    worktree。"""
    home = on_demand and is_repo(repo) and bool(SESSION.fullmatch(session_id or ""))
    if home:
        admin = admin_dir(repo / DIRECTORY / session_id)
        on_demand = not (admin and (admin / HOME_MARK).is_file()) and current(repo)
    if on_demand or not session_id or not is_repo(repo):
        if SESSION.fullmatch(session_id or ""):
            for nested in [repo] if is_repo(repo) else nested_repos(repo):
                tree = nested / DIRECTORY / session_id
                if (tree / ".git").is_file() or handed(nested, session_id):
                    prepare(nested, tree)
        return repo
    if not SESSION.fullmatch(session_id):
        raise OperationError("会话标识无效")
    tree = repo / DIRECTORY / session_id
    if not prepare(repo, tree, group if SESSION.fullmatch(group) else "", busy):
        # 仓库还没有任何提交（刚 git init、远端没拉下来）：没有起点可建 worktree，
        # 这一轮直接在工作目录里跑，等有了提交再按会话分开。
        LOG.warning("worktree skipped: repository has no commits yet")
        return repo
    # 每轮都补：worktree 建好之后才在主检出装的技能也要看得到。
    link_shared(repo, tree)
    # 记下最近一次使用，定期清理按它判断闲置。
    mark_used(tree)
    admin = admin_dir(tree)
    if home and admin is not None:
        replace_file(admin / HOME_MARK, b"")
    return tree


def fast_forward(repo: Path, base: str | None) -> bool:
    """主检出停在默认分支、已跟踪的文件没有改动时快进到远端最新（已经拉取过）；返回快进之后是不是
    干净又最新。没有远端默认分支时没有更新的可比，只看干不干净。在仓库锁里调用。"""
    restore_dropped(repo)
    if base and git(repo, "branch", "--show-current") != base:
        return False
    # 只看已跟踪的文件：主检出里常有没进仓库的临时文件，不能因此一直停在旧代码上。
    # 新提交要写的位置正好有未跟踪文件时 git 自己会拒绝，什么都不动。
    if git(repo, "status", "--porcelain", "--untracked-files=no"):
        return False
    if base:
        try:
            git(repo, "merge", "--ff-only", f"origin/{base}")
        except OperationError as exc:
            LOG.warning("main checkout fast-forward failed: %s", str(exc)[:200])
            return False
    return True


def current(repo: Path) -> bool:
    """拉取远端，看主检出能不能直接拿来读：干净，而且是默认分支的最新提交。"""
    with locked(repo):
        return fast_forward(repo, fetch(repo))


def prepare(
    repo: Path,
    tree: Path,
    group: str = "",
    busy: Callable[[], set[str] | None] | None = None,
) -> bool:
    """备好一个会话的 worktree：没有的接手同组的或新建，没检出的检出、存着的改动放回来，并记下使用
    时间。仓库没有提交、建不了时返回 False。都在仓库锁里做，正在收起它的（parking.park）要么已经
    收完、这里检出回来，要么看到刚用过就不收；正在移交它的（take_over）要么已经移走、这里重建，
    要么看到会话在跑就不动。"""
    with locked(repo):
        if (tree / ".git").is_file():
            restore_skipped(tree)
        else:
            if not take_over(repo, tree, group, busy) and not create(repo, tree):
                return False
            for ref, _, _ in handed(repo, tree.name):
                put_back(repo, tree)
                git(repo, "update-ref", "-d", ref)
        restore_uncommitted(repo, tree)
        mark_used(tree)
        admin = admin_dir(tree)
        if group and admin is not None:
            replace_file(admin / GROUP_MARK, (group + "\n").encode())
    return True


def mark_used(tree: Path, when: float | None = None) -> None:
    """记下 worktree 最近一次使用：目录的修改时间之外，在元数据目录里留 USED_MARK（内容是时间戳）。

    换机同步会把目录的修改时间刷新成落位的时刻（文件重新写、`.git` 改写成新路径），记号随主仓库的
    `.git` 原样带走，闲置时间不因换机清零。记号写不了（元数据目录不在）时只改目录时间。"""
    when = time.time() if when is None else when
    os.utime(tree, (when, when))
    admin = admin_dir(tree)
    if admin is None or admin.is_symlink() or not admin.is_dir():
        return
    try:
        mark = admin / USED_MARK
        if mark.is_symlink():
            mark.unlink()
        replace_file(mark, f"{int(when)}\n".encode())
    except OSError:
        pass


def last_used(tree: Path) -> float:
    """worktree 最近一次使用的时间：有记号按记号，没有（升级前建的）按目录的修改时间。"""
    admin = admin_dir(tree)
    if admin is not None:
        mark = admin / USED_MARK
        try:
            if mark.is_file() and not mark.is_symlink():
                return float(int(mark.read_text(errors="replace")[:32].strip()))
        except (OSError, ValueError):
            pass
    return tree.stat().st_mtime


def adopt(tree: Path) -> None:
    """升级前建的 worktree 没有记号：第一次见到时按目录当前的修改时间补上，此后换机不再把它的
    闲置时间清零。"""
    admin = admin_dir(tree)
    if admin is None or admin.is_symlink() or not admin.is_dir():
        return
    mark = admin / USED_MARK
    if not mark.is_file() and not mark.is_symlink():
        stamp = tree.stat()
        mark_used(tree, stamp.st_mtime)


def create(repo: Path, tree: Path) -> bool:
    """建会话 worktree；仓库没有任何提交可作起点时不建，返回 False。"""
    exclude(repo, ["/" + DIRECTORY + "/", *CACHE_EXCLUDES])
    git(repo, "worktree", "prune")
    if tree.exists() and any(tree.iterdir()):
        raise OperationError("会话 worktree 目录已存在且不是 worktree")
    place = placement(repo, tree.name)
    if place is None:
        return False
    branch, start = place
    if branch is None:
        git(repo, "worktree", "add", "--detach", "--", str(tree), start)
    elif start is None:
        git(repo, "worktree", "add", "--", str(tree), branch)
    else:
        git(repo, "worktree", "add", "--no-track", "-b", branch, "--", str(tree), start)
    return True


def placement(repo: Path, session_id: str) -> tuple[str | None, str | None] | None:
    """这个会话的 worktree 该停在哪：(分支, None) 检出已有的分支；(分支, 起点) 从起点新建分支；
    (None, 提交) 不带分支停在提交上。仓库没有任何提交时返回 None。"""
    branch = BRANCH_PREFIX + session_id
    left = handed(repo, session_id)
    if left:
        # 移交出去之前停在哪就回哪：分支没了（收尾时被删）按当时的提交重建。
        ref, _, name = left[-1]
        if name is None:
            return None, ref
        branch = name
        if not succeeds(repo, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"):
            return branch, ref
    if succeeds(repo, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"):
        listing = git(repo, "worktree", "list", "--porcelain").split("\n")
        if f"branch refs/heads/{branch}" in listing:
            # 分支被别的 worktree 检出着（另一个会话接着这条分支在做）：同一分支不能检出两处，
            # 停在分支当前提交上建，这一轮照常能跑，提交后推回这条分支。
            LOG.warning("worktree branch is checked out elsewhere: detached at its tip")
            return None, f"refs/heads/{branch}"
        return branch, None
    base = fetch(repo)
    if base:
        return branch, f"origin/{base}"
    if succeeds(repo, "rev-parse", "--verify", "--quiet", "HEAD^{commit}"):
        return branch, "HEAD"
    return None


def handed(repo: Path, session_id: str = "") -> list[tuple[str, float, str | None]]:
    """移交出去的会话停在哪（见 HANDED_REF）：[(引用, 移交时间, 分支或 None)]；给了会话只看它的。"""
    prefix = f"{HANDED_REF}/{session_id}" if session_id else HANDED_REF
    try:
        listing = git(repo, "for-each-ref", "--format=%(refname)", prefix)
    except OperationError:
        # 多仓库工作区里每轮都要看各个仓库：有一个看不了，不能让整轮起不来。
        return []
    found = []
    for ref in listing.splitlines():
        stamp, _, name = ref.removeprefix(HANDED_REF + "/").partition("/")[2].partition("/")
        if stamp.isdigit() and name:
            found.append((ref, float(stamp), None if name == "HEAD" else name))
    return found


def group_of(tree: Path) -> str:
    admin = admin_dir(tree)
    try:
        return (admin / GROUP_MARK).read_text(errors="replace")[:200].strip() if admin else ""
    except OSError:
        return ""


def take_over(
    repo: Path,
    tree: Path,
    group: str,
    busy: Callable[[], set[str] | None] | None,
) -> bool:
    """接手同一主任务里另一个会话空闲的 worktree，成了返回 True；没有合适的由调用方新建。在仓库锁
    里调用。

    能接手的条件和收起（parking.keep_reason）一样，只是不等闲置满一天：会话没在跑、没有进程在里面、
    没有做到一半的 Git 操作、没有改动也没有未跟踪文件。文件已经收起的不接手，没有依赖可以沿用。"""
    from . import parking

    if not group or busy is None or os.path.lexists(tree):
        return False
    peers = [
        peer
        for peer in (repo / DIRECTORY).glob("*")
        if not peer.is_symlink() and (peer / ".git").is_file() and group_of(peer) == group
    ]
    sessions = busy() if peers else None
    if sessions is None:
        return False
    directories = parking.working_directories()
    for peer in sorted(peers, key=last_used, reverse=True):
        if peer.name in sessions:
            continue
        try:
            if parking.keep_reason(peer, directories, time.time(), idle=0) is None:
                if hand_over(repo, peer, tree):
                    LOG.info("worktree handed over within the same task")
                    return True
        except (OperationError, OSError) as exc:
            LOG.warning("worktree handover skipped: %s", str(exc)[:200])
    return False


def hand_over(repo: Path, peer: Path, tree: Path) -> bool:
    """把 peer 移交成 tree。原会话停的位置先记下。被忽略的东西里只有 node_modules 跟着走：构建产物是
    原来那份代码的，虚拟环境里写死了原来的路径，都删掉；其余的（`.env`、本地数据库）是原会话的，
    挪进回收站等它重建时放回。中途失败全部还原，返回 False。"""
    from . import housekeeping, parking

    if any(peer.joinpath(*housekeeping.AGENT_TREES).glob("*")):
        # Claude 子代理在里面又建了 worktree：元数据里是绝对路径，改名就失效了。
        return False
    now = time.time()
    head = git(peer, "rev-parse", "HEAD")
    branch = git(peer, "branch", "--show-current")
    generated, other = parking.split_ignored(peer)
    names = [path.relative_to(peer).as_posix() for path in other]
    names = [name for name in names if not shared_link(peer, name)]
    record = f"{HANDED_REF}/{peer.name}/{int(now)}/{branch or 'HEAD'}"
    created = ""
    try:
        if names and not stash_untracked(repo, peer, names, now, HANDED):
            return False
        for ref, _, _ in handed(repo, peer.name):
            git(repo, "update-ref", "-d", ref)
        git(repo, "update-ref", record, head)
        # 先松开原来的分支：新会话可能正要接着它做。
        git(peer, "switch", "--quiet", "--detach")
        place = placement(repo, tree.name)
        if place is None:
            raise OperationError("没有可用的起点")
        target, start = place
        if target is None:
            git(peer, "switch", "--quiet", "--detach", start, timeout=600)
        elif start is None:
            git(peer, "switch", "--quiet", target, timeout=600)
        else:
            git(peer, "switch", "--quiet", "--no-track", "-c", target, start, timeout=600)
            created = target
        git(repo, *folded(peer), "worktree", "move", "--", str(peer), str(tree))
    except (OperationError, OSError) as exc:
        LOG.warning("worktree handover undone: %s", str(exc)[:200])
        git(peer, "switch", "--quiet", *([branch] if branch else ["--detach", head]), timeout=600)
        if created:
            git(repo, "branch", "-D", created)
        put_back(repo, peer)
        git(repo, "update-ref", "-d", record)
        return False
    for path in generated:
        if path.name != "node_modules":
            shutil.rmtree(tree / path.relative_to(peer), ignore_errors=True)
    admin = admin_dir(tree)
    if admin is not None:
        (admin / REBUILD_MARK).unlink(missing_ok=True)
    return True


def put_back(repo: Path, tree: Path) -> None:
    """移交时替这个会话留着的文件（hand_over）放回它的 worktree；已经有同名的不覆盖，留在回收站。"""

    def restore(source: Path, target: Path) -> None:
        for entry in source.iterdir():
            dest = target / entry.name
            if not os.path.lexists(dest):
                os.rename(entry, dest)
            elif entry.is_dir() and not entry.is_symlink() and dest.is_dir():
                restore(entry, dest)

    for kept in sorted((repo / DIRECTORY / TRASH).glob(f"{tree.name}{HANDED}-*"), reverse=True):
        try:
            restore(kept, tree)
        except OSError as exc:
            LOG.warning("files kept for a session not restored: %s", type(exc).__name__)


def drop_handed(repo: Path, base: str | None, now: float) -> None:
    """移交出去、闲置满 IDLE_SECONDS、停的位置又已合并的会话：和 prune 删 worktree 一样，连分支
    一起清掉；没合并的留着。"""
    for ref, stamp, name in handed(repo):
        if not base or now - stamp <= IDLE_SECONDS:
            continue
        alive = name and succeeds(repo, "rev-parse", "--verify", "--quiet", f"refs/heads/{name}")
        if name == base or not merged(repo, name if alive else ref, base):
            continue
        session = ref.removeprefix(HANDED_REF + "/").partition("/")[0]
        git(repo, "update-ref", "-d", ref)
        drop_branches(repo, name or "", session, base)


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
                except OSError as exc:
                    LOG.warning("nested worktree refresh failed: %s", type(exc).__name__)
        return
    if not (repo / DIRECTORY).is_dir():
        return
    now = time.time() if now is None else now
    with locked(repo):
        exclude(repo, CACHE_EXCLUDES)
        base = fetch(repo)
        if base:
            fast_forward(repo, base)
        for tree in sorted((repo / DIRECTORY).iterdir()):
            if tree.is_symlink() or not (tree / ".git").is_file():
                continue
            try:
                adopt(tree)
                idle = now - last_used(tree)
                if idle > IDLE_SECONDS and prune(repo, tree, base, now):
                    continue
                if idle > CLEAN_SECONDS:
                    clean_ignored(tree)
            except (OperationError, OSError) as exc:
                # 一个 worktree 处理失败不影响别的。
                LOG.warning("worktree cleanup failed: %s", str(exc)[:200])
        drop_handed(repo, base, now)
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
                if now - last_used(tree) > CLEAN_SECONDS:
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


def hollow(tree: Path) -> bool:
    """已跟踪的文件一个都不在工作树里（凭据名的不算：它们会单独放回来，见 restore_dropped）。"""
    tracked = {name for name in git(tree, "ls-files", "-z").split("\0") if name}
    missing = set(git(tree, "ls-files", "-z", "--deleted").split("\0"))
    return bool(tracked) and all(secret_name(name) for name in tracked - missing)


def unrestored(tree: Path) -> bool:
    """换机带过来之后还没用到：只有 `.git`，文件要等 restore_skipped 检出。这时的「文件都没了」
    不是谁删的，再换机时不能当成改动存下来。"""
    admin = admin_dir(tree)
    mark = admin / REBUILD_MARK if admin else None
    return mark is not None and mark.is_file() and not mark.is_symlink() and hollow(tree)


def restore_skipped(tree: Path) -> None:
    """换机时这个 worktree 是干净的、只带了 `.git`：已跟踪文件按 HEAD 检出回来，标记删掉。

    文件一个都不在，或标记记的提交就是 HEAD、而且相对 HEAD 只有删除（文件没带过来）时检出；没检出成
    就报错、标记留着，下一轮再来，不让 Agent 在没有文件的目录里干活。源节点上留下的
    标记（文件都在）直接删掉，不碰工作树。有改动、改动存成了提交的 worktree（save_uncommitted），
    标记第二行记着那个提交：工作树内容就是它（源节点上，改动里只有删除也一样）时也不碰。"""
    admin = admin_dir(tree)
    mark = admin / REBUILD_MARK if admin else None
    if mark is None or not mark.is_file() or mark.is_symlink():
        return
    recorded = mark.read_text(errors="replace")[:100].split()
    if (
        hollow(tree)
        or (
            recorded
            and recorded[0] == git(tree, "rev-parse", "HEAD")
            and not succeeds(tree, "diff", "--quiet", "HEAD")
            and succeeds(tree, "diff", "--quiet", "--diff-filter=d", "HEAD")
        )
    ) and not (
        len(recorded) > 1 and state_tree(tree) == git(tree, "rev-parse", f"{recorded[1]}^{{tree}}")
    ):
        git(tree, "reset", "--hard", "--quiet", "HEAD", timeout=600)
    mark.unlink(missing_ok=True)


def mark_hollow(repo: Path, tree: Path) -> None:
    """早先连着换两次机、中间没用到的 worktree：标记丢了，文件一个都没有，Git 看来是「全删了」，
    合并了也清不掉。只有没暂存的删除、没有别的改动和未跟踪文件时补上标记，下次用到时检出
    （restore_skipped），这里不占盘；那次换机把「全删了」存成的引用去掉，免得检出后又照着删。"""
    admin = admin_dir(tree)
    if (
        admin is None
        or (admin / REBUILD_MARK).is_symlink()
        or not hollow(tree)
        or not succeeds(tree, "diff", "--cached", "--quiet")
        or not succeeds(tree, "diff", "--quiet", "--diff-filter=d")
        or git(tree, "ls-files", "--others", "--exclude-standard")
    ):
        return
    ref = f"{UNCOMMITTED_REF}/{tree.name}"
    if succeeds(repo, "rev-parse", "--verify", "--quiet", ref):
        if git(repo, "rev-parse", f"{ref}^{{tree}}") == state_tree(tree):
            git(repo, "update-ref", "-d", ref)
    (admin / REBUILD_MARK).write_text(git(tree, "rev-parse", "HEAD") + "\n")


def state_tree(tree: Path) -> str:
    """worktree 当前内容对应的 Git 目录树：HEAD 加上已跟踪文件的改动与删除、没被忽略的未跟踪文件
    （凭据名的不算，它们本来就不随换机走）。用临时暂存区算，不碰这个 worktree 自己的暂存区。"""
    untracked = [
        name
        for name in git(tree, "ls-files", "-z", "--others", "--exclude-standard").split("\0")
        if name and not secret_name(name)
    ]
    size = 0
    for name in untracked:
        path = tree / name
        if path.is_file() and not path.is_symlink():
            size += path.stat().st_size
    if size > UNCOMMITTED_LIMIT:
        raise OperationError("未跟踪文件合计超过上限")
    with tempfile.TemporaryDirectory() as tmp:
        env = {"GIT_INDEX_FILE": str(Path(tmp) / "index")}
        git(tree, "read-tree", "HEAD", env=env)
        git(tree, "add", "--update", "--", ".", env=env, timeout=600)
        if untracked:
            listing = Path(tmp) / "untracked"
            listing.write_bytes(b"\0".join(name.encode() for name in untracked))
            git(
                tree,
                "add",
                f"--pathspec-from-file={listing}",
                "--pathspec-file-nul",
                env=env,
                timeout=600,
            )
        return git(tree, "write-tree", env=env)


def save_uncommitted(repo: Path, tree: Path) -> bool:
    """换机导出前：把 worktree 里没提交的内容存成 `UNCOMMITTED_REF/<会话>` 这个提交（父提交是
    HEAD），随主仓库的 .git 去目标节点，那边 restore_uncommitted 放回来。干净的什么都不做：
    以前存下、还没放回去的引用照样留着随迁。
    换机过来还没用到的（unrestored）同样不碰，上一台存下的引用原样接着带。
    返回存了没有；存不下抛 OperationError（调用方让这次换机失败，不能悄悄丢掉改动）。"""
    if unrestored(tree):
        return False
    ref = f"{UNCOMMITTED_REF}/{tree.name}"
    status = git(tree, "status", "--porcelain", "-z", "--untracked-files=normal")
    if not status.strip("\0"):
        return False
    head = git(tree, "rev-parse", "--verify", "HEAD^{commit}")
    state = state_tree(tree)
    if succeeds(repo, "rev-parse", "--verify", "--quiet", ref) and (
        git(repo, "rev-parse", f"{ref}^{{tree}}"),
        git(repo, "rev-parse", f"{ref}^"),
    ) == (state, head):
        # 和上一遍存的一样（增量同步的两遍、重试）：不再造一个新提交。
        return True
    commit = git(
        repo,
        "commit-tree",
        "--no-gpg-sign",
        state,
        "-p",
        head,
        "-m",
        f"coreman: uncommitted changes of worktree {tree.name}",
        env=UNCOMMITTED_IDENTITY,
    )
    git(repo, "update-ref", ref, commit)
    return True


def restore_uncommitted(repo: Path, tree: Path) -> None:
    """换机过来的会话 worktree：把源节点存下的未提交内容（save_uncommitted）放回工作树，暂存区
    仍是 HEAD，然后删掉引用。

    工作树已经和存下的一样（增量同步整个带过来了、或就是存下它的那台节点）只删引用；HEAD 不是
    存下时的父提交、或工作树另有改动时不动，引用留着，内容还能手动找回。"""
    ref = f"{UNCOMMITTED_REF}/{tree.name}"
    try:
        if not succeeds(repo, "rev-parse", "--verify", "--quiet", ref):
            return
        saved = git(repo, "rev-parse", "--verify", f"{ref}^{{commit}}")
        if state_tree(tree) == git(repo, "rev-parse", f"{saved}^{{tree}}"):
            git(repo, "update-ref", "-d", ref, saved)
            return
        parent = git(repo, "rev-parse", f"{saved}^")
        status = git(tree, "status", "--porcelain", "-z", "--untracked-files=normal")
        if parent != git(tree, "rev-parse", "HEAD") or status.strip("\0"):
            LOG.warning("uncommitted changes from the previous node left at %s", ref)
            return
        git(tree, "checkout", saved, "--", ".", timeout=600)
        removed = git(
            tree, "diff", "--name-only", "-z", "--no-renames", "--diff-filter=D", parent, saved
        )
        for name in removed.split("\0"):
            if name:
                (tree / name).unlink(missing_ok=True)
        git(tree, "reset", "--quiet")
        git(repo, "update-ref", "-d", ref, saved)
        LOG.info("restored uncommitted changes carried from the previous node")
    except (OperationError, OSError) as exc:
        LOG.warning("uncommitted changes not restored, kept at %s: %s", ref, str(exc)[:200])


def restore_dropped(tree: Path) -> None:
    """早先的换机不带凭据名的文件，连被 Git 跟踪的（`.env.example` 等）也落下了：worktree 里从此
    一直有一条「已删除」的改动，合并了也删不掉，每次换机还因为不干净而整个带走；主检出里有这样
    一条就一直不快进。工作树里缺的、
    凭据名的已跟踪文件按暂存区放回来；别的改动不碰。"""
    deleted = git(tree, "ls-files", "-z", "--deleted")
    names = [name for name in deleted.split("\0") if name and secret_name(name)]
    for start in range(0, len(names), 100):
        git(tree, "checkout", "--", *names[start : start + 100])
    if names:
        LOG.info("restored %d tracked files dropped by an earlier switch", len(names))


def remove_worktree(repo: Path, tree: Path) -> None:
    """`git worktree remove`；工作区不干净、锁定了的 Git 自己会拒绝。

    Git 按字符串核对路径：参数、主仓库登记的、worktree 的 `.git` 指回去的。不分大小写的盘（macOS
    默认）上，这几处可以只差大小写（工作目录根照节点配置的写，Git 记的是系统给的写法）；仓库是从
    Linux 节点换过来的就没有 core.ignorecase，Git 会认不出。所以在这样的盘上带着这个配置删。"""
    git(repo, *folded(tree), "worktree", "remove", "--", str(tree))


def folded(tree: Path) -> tuple[str, ...]:
    """tree 在不分大小写的盘上时，按路径认 worktree 的 Git 命令要带的配置（见 remove_worktree）。"""
    return ("-c", "core.ignorecase=true") if same_dir(tree / ".git", tree / ".GIT") else ()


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
    """已合并就删（返回 True）；没合并、有已跟踪文件改动、或未跟踪文件太多时留着。

    认位置不认分支名：这个目录下的 worktree 都是平台按会话建的，Agent 把分支改了名或另起了分支
    （`fix/…`、`feat/…`）的一样清。停在默认分支上的、没有分支（游离 HEAD）的不动。平台起的会话
    分支随 worktree 删；别的分支名只在提交都在主干里时删（丢不了东西），否则留在主仓库里。"""
    mark_hollow(repo, tree)
    branch = git(tree, "branch", "--show-current")
    finished = bool(base and branch and branch != base and merged(repo, branch, base))
    if not finished and unrestored(tree):
        # 还没合并、也没人用：文件等用到时再检出，不提前占盘。
        return False
    restore_skipped(tree)
    restore_uncommitted(repo, tree)
    restore_dropped(tree)
    if not finished:
        return False
    status = git(tree, "status", "--porcelain", "-z", "--untracked-files=normal")
    entries = [e for e in status.split("\0") if e]
    if any(not e.startswith("?? ") for e in entries):
        return False
    untracked = [e[3:] for e in entries]
    if untracked and not stash_untracked(repo, tree, untracked, now):
        return False
    remove_worktree(repo, tree)
    drop_branches(repo, branch, tree.name, base)
    return True


def drop_branches(repo: Path, branch: str, session: str, base: str) -> None:
    """已合并的会话不再有 worktree 之后，删它留下的分支；还被别的 worktree 检出着的 Git 不让删。"""
    if branch.startswith(BRANCH_PREFIX):
        succeeds(repo, "branch", "-D", branch)
        return
    # 另起分支后剩下的会话分支同样处理：下次这个会话再来，从最新主干重建，不停在旧提交上。
    for name in (branch, BRANCH_PREFIX + session):
        if succeeds(repo, "merge-base", "--is-ancestor", f"refs/heads/{name}", f"origin/{base}"):
            succeeds(repo, "branch", "-D", name)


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


def stash_untracked(repo: Path, tree: Path, names: list[str], now: float, label: str = "") -> bool:
    """worktree 里没被跟踪的文件挪进回收站（目录名里会话后面接 label）；太大时不挪，返回 False。"""
    total = 0
    for name in names:
        total += size_of(tree / name.rstrip("/"), TRASH_LIMIT)
        if total > TRASH_LIMIT:
            return False
    stamp = time.strftime("%Y%m%d%H%M%S", time.gmtime(now))
    target = repo / DIRECTORY / TRASH / f"{tree.name}{label}-{stamp}"
    for name in names:
        source = tree / name.rstrip("/")
        dest = target / name.rstrip("/")
        dest.parent.mkdir(parents=True, exist_ok=True)
        os.rename(source, dest)
    LOG.info("moved %d untracked entries of a worktree to trash", len(names))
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
    删完还原 worktree 目录的修改时间：没有使用记号的按它算闲置，免得清理本身把计时清零。"""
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
    """`coreman-worktree <仓库目录>`：会话在工作目录里跑时（多仓库工作区、定时任务），给它要改的
    仓库建（或找到）worktree，输出它的路径。"""
    parser = argparse.ArgumentParser(
        prog="coreman-worktree",
        description="开发模式：给本会话要改的仓库建好自己的 worktree，输出路径",
    )
    parser.add_argument(
        "repository", help="仓库主检出的目录，例如 repos/api；工作目录本身就是仓库时用 ."
    )
    from . import parking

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
    existed = (repo / DIRECTORY / session / ".git").is_file()
    try:
        tree = ensure(repo, session, os.environ.get(GROUP_ENV, ""), ask_busy)
    except OperationError as exc:
        print(f"失败：{str(exc)[:200]}", file=sys.stderr)
        return 1
    if tree == repo:
        print("这个仓库还没有任何提交，建不了 worktree", file=sys.stderr)
        return 1
    if not existed and parking.split_ignored(tree)[0]:
        # 新备好的 worktree 里就有依赖：是从同一主任务接手来的。
        print("依赖是同一任务之前装的，代码已换过；锁文件有变化时先重新安装", file=sys.stderr)
    print(tree)
    return 0


def ask_busy() -> set[str] | None:
    """问守护进程哪些会话眼下不能碰；问不到返回 None。"""
    try:
        with socket.socket(socket.AF_UNIX) as sock:
            sock.settimeout(5)
            sock.connect(os.environ[BUSY_ENV])
            with sock.makefile("rb") as answer:
                sessions = json.loads(answer.read())
    except (KeyError, OSError, ValueError):
        return None
    return set(sessions) if isinstance(sessions, list) else None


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
