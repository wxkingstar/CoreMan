"""员工的临时区：在节点数据目录里、工作目录之外。

守护进程每轮把 `TMPDIR` 指到 `<数据目录>/scratch/<工作目录的哈希>/`，中间文件、下载、一次性脚本都
落在这里：不进工作目录，也就不随换机走。同一个工作目录每轮、每个会话都是同一个目录，这一轮留下的下一轮
还在；顶层条目 IDLE_SECONDS 没动过就删，要留的由员工用 `coreman-files` 存进平台对象存储。

Python 字节码和 ruff 的缓存也一并指到数据目录：两者都按源文件的完整路径分开存，各项目共用不会串。
包管理器（pnpm、npm、uv、pip、Go、Playwright）的缓存本来就在节点用户的 home 里各员工共用，不用管；
Turborepo 自己会在同一仓库的 worktree 之间共用缓存，也不改。
"""

from __future__ import annotations

import hashlib
import logging
import os
import shutil
import time
from pathlib import Path

LOG = logging.getLogger("coreman-runtime")

ROOT = "scratch"
CACHE = "tool-cache"
IDLE_SECONDS = 7 * 24 * 3600
WALK_SECONDS = 60.0
# coreman-files 靠这两个认出是哪位员工、用哪个实例的身份。
WORKSPACE_ENV = "COREMAN_WORKSPACE"
PROVIDER_ENV = "COREMAN_PROVIDER"


def directory(data_dir: Path, workspace: Path) -> Path:
    """workspace（解析过的绝对路径）的临时区。名字取短：Unix socket 路径不能超过 104 字节，有的工具
    把 socket 建在 TMPDIR 里。"""
    return data_dir / ROOT / hashlib.sha256(str(workspace).encode()).hexdigest()[:12]


def turn_env(data_dir: Path, workspace: Path, working_dir: str, provider: str) -> dict[str, str]:
    """这一轮对话进程要加的环境变量；目录建不出来时抛 OSError。"""
    folder = directory(data_dir, workspace)
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    cache = data_dir / CACHE
    return {
        "TMPDIR": str(folder),
        "PYTHONPYCACHEPREFIX": str(cache / "pycache"),
        "RUFF_CACHE_DIR": str(cache / "ruff"),
        WORKSPACE_ENV: working_dir,
        PROVIDER_ENV: provider,
    }


def clean(data_dir: Path, now: float | None = None) -> int:
    """删掉各临时区里闲置的顶层条目和旧的工具缓存，返回删了几个顶层条目。"""
    from .nodecache import newest

    cutoff = (time.time() if now is None else now) - IDLE_SECONDS
    deadline = time.monotonic() + WALK_SECONDS
    removed = 0
    root = data_dir / ROOT
    folders = [p for p in root.iterdir() if not p.is_symlink()] if root.is_dir() else []
    for folder in folders:
        try:
            entries = list(folder.iterdir())
        except OSError:
            continue
        for entry in entries:
            try:
                latest = entry.lstat().st_mtime
                real_dir = entry.is_dir() and not entry.is_symlink()
                if real_dir and latest <= cutoff:
                    inner = newest(entry, deadline)
                    if inner is None:
                        return removed
                    latest = max(latest, inner)
                if latest > cutoff:
                    continue
                if real_dir:
                    shutil.rmtree(entry, ignore_errors=True)
                else:
                    entry.unlink()
                removed += 1
            except OSError:
                continue
    clean_cache(data_dir / CACHE, cutoff, deadline)
    if removed:
        LOG.info("scratch cleaned: removed %d idle entries", removed)
    return removed


def clean_cache(cache: Path, cutoff: float, deadline: float) -> None:
    for parent, _dirs, files in os.walk(cache, topdown=False):
        if time.monotonic() > deadline:
            return
        for name in files:
            path = os.path.join(parent, name)
            try:
                if os.lstat(path).st_mtime <= cutoff:
                    os.unlink(path)
            except OSError:
                continue
        try:
            if parent != str(cache) and os.lstat(parent).st_mtime <= cutoff:
                os.rmdir(parent)
        except OSError:
            continue  # 还有东西在里面
