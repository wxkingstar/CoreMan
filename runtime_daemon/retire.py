"""员工换走之后留在本节点的旧副本：瘦身与删除（`Workspace.retire` 调用，平台按登记下发）。

平台只在「复制当前文件」换走成功之后登记旧副本：那时里面的内容都已经到了新节点，会话 worktree
里没提交的改动也存进了主仓库的 `.git` 一起走了。还留在旧副本里、别处没有的只有不随换机走的东西：
按名字像凭据的文件（`.env` 等）和凭据目录。

- 瘦身（`slim`）：只留所有权标记、工作目录（或多仓库工作区里各仓库）的 `.git` 与被 Git 跟踪的
  文件、按名字像凭据的文件、凭据目录；其余——会话 worktree、依赖目录、缓存、临时文件、交付物、
  任务临时克隆——全部移走。留下的是一份干净的检出，员工换回来时照样能当增量同步的基准。
- 删除（`remove`）：整个目录移走。

移走 = 改名进工作目录根下的 `.coreman-retired/<随机名>`（同一文件系统，一步完成），再在后台线程里
删，不占着节点的操作锁。瘦身是原地做的：只进含有要留内容的目录，把不留的条目整个改名出去，中途
断了目录仍然完整可用，下次接着做。先把要留的列全了才动手，列不全（目录太大、Git 看不了）就什么
都不动。
"""

from __future__ import annotations

import logging
import os
import secrets
import subprocess
import threading
import time
from pathlib import Path

from . import worktree
from .workspace import (
    DEPENDENCY_NAMES,
    MARKER,
    TRASH_ENTRY_BYTES,
    TRASH_ENTRY_NAME,
    private_dir,
    secret_name,
)

LOG = logging.getLogger("coreman-runtime")

RETIRED_DIR = ".coreman-retired"
# 不随换机走的凭据目录（workspace.EXCLUDED 里的）：整个留下，不往里看。
CREDENTIAL_DIRS = frozenset({".ssh", ".aws", ".config", ".codex"})
# 找凭据文件时不进的目录：依赖与缓存（能重装）、Git 元数据。`.coreman-` 开头的平台目录也不进
# （会话 worktree 里的凭据文件是各会话自己复制的一份，闲置的 worktree 平时也是连它一起清）。
PRUNED = frozenset({*DEPENDENCY_NAMES, "__pycache__", ".cache", ".git"})
WALK_LIMIT = 500_000
WALK_SECONDS = 120.0


class TooLarge(Exception):
    """要留的内容在限额内列不全。"""


def tracked(repo: Path) -> set[tuple[str, ...]]:
    """仓库里被 Git 跟踪的路径。调用方先按只读查看的规矩核对过仓库配置（Workspace.git）。"""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_TERMINAL_PROMPT="0", GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
    out = subprocess.run(
        [
            "git",
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "core.fsmonitor=false",
            "ls-files",
            "-z",
        ],
        cwd=repo,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        timeout=120,
        check=True,
    ).stdout
    return {tuple(os.fsdecode(name).split("/")) for name in out.split(b"\0") if name}


def keep_paths(root: Path, list_tracked, clock=time.monotonic) -> set[tuple[str, ...]]:
    """瘦身时要留下的路径（相对工作目录的分段）。`list_tracked(仓库)` 给出被跟踪的路径。"""
    keep: set[tuple[str, ...]] = {(MARKER,)}
    repos = [root] if worktree.is_repo(root) else worktree.nested_repos(root)
    for repo in repos:
        base = repo.relative_to(root).parts
        keep.add((*base, ".git"))
        keep.update((*base, *name) for name in list_tracked(repo))
    started, seen = clock(), 0
    stack: list[tuple[str, ...]] = [()]
    while stack:
        rel = stack.pop()
        with os.scandir(root.joinpath(*rel)) as entries:
            for entry in entries:
                seen += 1
                if seen > WALK_LIMIT or clock() - started > WALK_SECONDS:
                    raise TooLarge
                path = (*rel, entry.name)
                if entry.is_dir(follow_symlinks=False):
                    if entry.name in CREDENTIAL_DIRS:
                        keep.add(path)
                    elif entry.name not in PRUNED and not entry.name.startswith(".coreman-"):
                        stack.append(path)
                elif secret_name(entry.name):
                    keep.add(path)
    return keep


def strip(root: Path, keep: set[tuple[str, ...]], garbage: Path) -> int:
    """把不在 `keep` 里的条目改名进 `garbage`，返回移走的条目数。只进含有要留内容的目录。"""
    parents = {path[:i] for path in keep for i in range(1, len(path))}
    moved, failed = 0, 0
    stack: list[tuple[str, ...]] = [()]
    while stack:
        rel = stack.pop()
        with os.scandir(root.joinpath(*rel)) as entries:
            found = list(entries)
        for entry in found:
            path = (*rel, entry.name)
            if path in keep:
                continue
            if path in parents and entry.is_dir(follow_symlinks=False):
                stack.append(path)
                continue
            try:
                move(Path(entry.path), garbage / str(moved + failed))
            except OSError:
                failed += 1
                continue
            moved += 1
    if failed:
        LOG.warning("stale copy %s: %d entries could not be moved out", root.name, failed)
    return moved


def move(source: Path, target: Path) -> None:
    """改名；目录自己不可写时（如 Go 模块缓存）换父目录会被拒，放开权限再试一次。"""
    try:
        os.rename(source, target)
    except PermissionError:
        if source.is_symlink() or not source.is_dir():
            raise
        os.chmod(source, 0o700)
        os.rename(source, target)


def retired_dir(root: Path) -> Path:
    """工作目录根下放待删内容的目录。它要是某个员工的工作目录（带所有权标记）就不用。"""
    path = Path(root) / RETIRED_DIR
    if os.path.lexists(path / MARKER):
        raise OSError("retired directory is a workspace")
    return private_dir(root, RETIRED_DIR)


def new_entry(root: Path) -> Path:
    return retired_dir(root) / secrets.token_hex(TRASH_ENTRY_BYTES)


def sweep(root: Path) -> None:
    """后台删掉 `.coreman-retired` 里的全部条目（都是已经移走的内容，包括上次没删完的）。"""

    def run() -> None:
        from .sandbox import remove_tree

        try:
            folder = retired_dir(root)
            with os.scandir(folder) as entries:
                found = [e for e in entries if TRASH_ENTRY_NAME.fullmatch(e.name)]
        except OSError:
            return
        for entry in found:
            try:
                if entry.is_dir(follow_symlinks=False):
                    remove_tree(Path(entry.path))
                else:
                    os.unlink(entry.path)
            except OSError as exc:
                LOG.warning("stale copy leftovers not removed: %s", type(exc).__name__)

    threading.Thread(target=run, daemon=True).start()
