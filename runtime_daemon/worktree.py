"""开发模式：工作目录是 Git 仓库时，每个会话在自己的 worktree 里改，改完开 PR 合进主干。

worktree 放在工作目录下的 `.coreman-worktrees/<会话 id>`，分支 `coreman/session-<会话 id>`。
路径由会话 id 定死：Claude 的续聊记录按目录存，同一会话换了目录就续不上。
`.coreman-` 前缀的目录文件管理看不到、换机复制也不带（worktree 元数据里是绝对路径）。

定期刷新：拉取远端、主检出干净且停在默认分支时快进；只清理分支已合进主干、没有未提交改动、
闲置超过 IDLE_SECONDS 的 worktree，连分支一起删。没合并的一律留着，由人定期审查要不要保留。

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
import sys
import time
from contextlib import contextmanager
from pathlib import Path

from .agent import OperationError, run_command
from .workspace import WORKTREES_DEPTH, git_exclude_file, replace_file

LOG = logging.getLogger("coreman-runtime")

DIRECTORY = ".coreman-worktrees"
BRANCH_PREFIX = "coreman/session-"
# 还没有提交的新分支也算「已合并」：闲置一周才删，免得删掉正在用的会话。
IDLE_SECONDS = 7 * 24 * 3600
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
            if (tree / ".git").is_file() and now - tree.stat().st_mtime > IDLE_SECONDS:
                prune(repo, tree, base)
        git(repo, "worktree", "prune")


def prune(repo: Path, tree: Path, base: str | None) -> None:
    branch = git(tree, "branch", "--show-current")
    if not base or not branch.startswith(BRANCH_PREFIX) or git(tree, "status", "--porcelain"):
        return
    # 只认分支提交都已在远端主干里（普通合并或快进）；squash / rebase 合并认不出来，留给人处理。
    if not succeeds(repo, "merge-base", "--is-ancestor", branch, f"origin/{base}"):
        return
    git(repo, "worktree", "remove", "--", str(tree))
    git(repo, "branch", "-D", branch)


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
