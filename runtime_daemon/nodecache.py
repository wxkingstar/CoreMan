"""节点级的清理：不在任何员工工作目录里、又没人回头收拾的东西。

1. Go 构建缓存。Go 自己只删 5 天没用过的条目，没有容量上限；开发模式下每个会话一个 worktree，
   路径不同的同一份代码各编译、各缓存一遍，几天就是上百 G。超过 GO_CACHE_BYTES 时按最久没用的先删
   （Go 用到一个条目会把它的修改时间拨到现在，最多滞后一小时），删到预算以内为止；GO_CACHE_KEEP
   以内用过的不删，正在跑的构建不受影响。缓存删了只是下次重新编译。
2. 原生会话记录。Claude（`~/.claude/projects/<目录>/<会话>.jsonl` 及同名子目录）和 Codex
   （`sessions/年/月/日/rollout-*.jsonl`）的记录按启动目录认：在工作区根以内、RECORD_SECONDS 没动过
   的删掉。会话过了有效期平台就换新，旧记录不会再续；还在有效期内的在工作目录的会话状态镜像里另有
   一份。启动目录不在工作区根以内的（这台机器上别的用途）、认不出启动目录的都不碰。
3. 换机暂存目录。整包复制超时或节点断线时来不及删，留在工作区根下，可能有十几 G；下一次有员工换到
   这台时也会扫，但可能很久都没有下一次。

同一台节点上几个实例各跑各的定时任务：用临时目录里的一个锁文件串行，里面记着上次做完的时间，
INTERVAL 以内别的实例做过就不再做。
"""

from __future__ import annotations

import fcntl
import json
import logging
import os
import re
import shutil
import sys
import tempfile
import time
from pathlib import Path

from .workspace import sweep_stages

LOG = logging.getLogger("coreman-runtime")

INTERVAL = 6 * 3600
GO_CACHE_BYTES = 20 * 1024**3
# 环境变量按 GiB 改预算；0 表示不管 Go 缓存。
GO_CACHE_ENV = "COREMAN_GO_CACHE_GB"
GO_CACHE_KEEP = 24 * 3600
GO_ENTRY = re.compile(r"[0-9a-f]{64}-[ad]")
GO_SHARD = re.compile(r"[0-9a-f]{2}")
HOUR = 3600
RECORD_SECONDS = 7 * 24 * 3600
# 认启动目录时最多读记录开头这么多。
RECORD_HEAD = 256 * 1024
CWD = re.compile(rb'"cwd"\s*:\s*"((?:[^"\\]|\\.)*)"')
WALK_SECONDS = 120.0


def go_cache_dir(home: Path) -> Path:
    explicit = os.environ.get("GOCACHE")
    if explicit and os.path.isabs(explicit):
        return Path(explicit)
    if sys.platform == "darwin":
        return home / "Library" / "Caches" / "go-build"
    base = os.environ.get("XDG_CACHE_HOME")
    return (Path(base) if base and os.path.isabs(base) else home / ".cache") / "go-build"


def go_budget() -> int:
    raw = os.environ.get(GO_CACHE_ENV)
    if raw is None:
        return GO_CACHE_BYTES
    try:
        return max(0, int(float(raw) * 1024**3))
    except ValueError:
        return GO_CACHE_BYTES


def go_entries(cache: Path, deadline: float):
    """缓存里的条目（两位十六进制的分片目录下、名字是 <哈希>-a / -d 的普通文件）。"""
    try:
        shards = [e for e in os.scandir(cache) if GO_SHARD.fullmatch(e.name)]
    except OSError:
        return
    for shard in shards:
        if time.monotonic() > deadline:
            return
        try:
            if not shard.is_dir(follow_symlinks=False):
                continue
            with os.scandir(shard.path) as entries:
                for entry in entries:
                    if GO_ENTRY.fullmatch(entry.name) and entry.is_file(follow_symlinks=False):
                        yield entry
        except OSError:
            continue


def trim_go_cache(cache: Path, budget: int, now: float | None = None) -> int:
    """缓存超过预算时删最久没用的条目，返回腾出的字节数。先按小时统计各时段的占用，定出一条
    时间线（线以内的合计不超过预算，且不早于 GO_CACHE_KEEP），再删线以外的：不用把几十万个
    条目都记在内存里。"""
    now = time.time() if now is None else now
    if budget <= 0 or cache.is_symlink() or not cache.is_dir():
        return 0
    deadline = time.monotonic() + WALK_SECONDS
    by_hour: dict[int, int] = {}
    total = 0
    for entry in go_entries(cache, deadline):
        try:
            info = entry.stat(follow_symlinks=False)
        except OSError:
            continue
        size = info.st_blocks * 512
        hours = max(0, int((now - info.st_mtime) // HOUR))
        by_hour[hours] = by_hour.get(hours, 0) + size
        total += size
    if total <= budget or time.monotonic() > deadline:
        # 没超，或者没数完（数不完就不知道该删到哪）：这一轮不动。
        return 0
    kept, line = 0, GO_CACHE_KEEP // HOUR
    for hours in sorted(by_hour):
        if hours >= line and kept + by_hour[hours] > budget:
            line = hours
            break
        kept += by_hour[hours]
    else:
        return 0
    cutoff = now - line * HOUR
    freed = 0
    for entry in go_entries(cache, time.monotonic() + WALK_SECONDS):
        try:
            info = entry.stat(follow_symlinks=False)
            if info.st_mtime > cutoff:
                continue
            os.unlink(entry.path)
            freed += info.st_blocks * 512
        except OSError:
            continue
    if freed:
        LOG.info(
            "go build cache trimmed: freed %d MiB, kept entries used in the last %d hours",
            freed // 1024**2,
            line,
        )
    return freed


def started_in(path: Path, root: str, fold: bool) -> bool:
    """记录开头写的启动目录在工作区根以内。"""
    try:
        with open(path, "rb") as handle:
            head = handle.read(RECORD_HEAD)
    except OSError:
        return False
    match = CWD.search(head)
    if match is None:
        return False
    try:
        cwd = json.loads(b'"' + match.group(1) + b'"')
    except ValueError:
        return False
    if not isinstance(cwd, str) or not os.path.isabs(cwd):
        return False
    cwd = os.path.normpath(cwd)
    if fold:
        cwd = cwd.casefold()
    return cwd == root or cwd.startswith(root + os.sep)


def newest(path: Path, deadline: float) -> float | None:
    latest = 0.0
    for parent, dirs, files in os.walk(path):
        if time.monotonic() > deadline:
            return None
        for name in dirs + files:
            try:
                latest = max(latest, os.lstat(os.path.join(parent, name)).st_mtime)
            except OSError:
                continue
    return latest


def prune_claude_records(projects: Path, root: Path, now: float, deadline: float) -> int:
    """`projects/<目录>/` 下过期的 `<会话>.jsonl` 和同名子目录（子代理记录、工具输出）。记忆目录
    （`memory`，是指回工作目录的链接）和别的条目不碰；删空了的目录一并拿掉。"""
    if projects.is_symlink() or not projects.is_dir():
        return 0
    fold = sys.platform == "darwin"
    base = os.path.normpath(str(root))
    base = base.casefold() if fold else base
    # Claude 把路径里非字母数字的字符都换成 -：先按名字筛一遍，再读记录里的启动目录确认。
    prefix = re.sub(r"[^A-Za-z0-9]", "-", str(root))
    prefix = prefix.casefold() if fold else prefix
    removed = 0
    try:
        folders = sorted(projects.iterdir())
    except OSError:
        return 0
    for folder in folders:
        name = folder.name.casefold() if fold else folder.name
        if not name.startswith(prefix + "-") or folder.is_symlink() or not folder.is_dir():
            continue
        try:
            records = sorted(p for p in folder.iterdir() if p.suffix == ".jsonl")
        except OSError:
            continue
        for record in records:
            if time.monotonic() > deadline:
                return removed
            try:
                info = record.lstat()
                if (
                    record.is_symlink()
                    or not record.is_file()
                    or now - info.st_mtime <= RECORD_SECONDS
                    or not started_in(record, base, fold)
                ):
                    continue
                side = record.with_suffix("")
                if side.is_dir() and not side.is_symlink():
                    latest = newest(side, deadline)
                    if latest is None or now - latest <= RECORD_SECONDS:
                        continue
                    shutil.rmtree(side, ignore_errors=True)
                record.unlink()
                removed += 1
            except OSError:
                continue
        try:
            folder.rmdir()  # 只有空目录删得掉
        except OSError:
            pass
    return removed


def prune_codex_records(sessions: Path, root: Path, now: float, deadline: float) -> int:
    if sessions.is_symlink() or not sessions.is_dir():
        return 0
    fold = sys.platform == "darwin"
    base = os.path.normpath(str(root))
    base = base.casefold() if fold else base
    removed = 0
    for parent, _dirs, files in os.walk(sessions, topdown=False):
        if time.monotonic() > deadline:
            break
        for name in files:
            if not (name.startswith("rollout-") and name.endswith(".jsonl")):
                continue
            path = Path(parent) / name
            try:
                if (
                    path.is_symlink()
                    or now - path.lstat().st_mtime <= RECORD_SECONDS
                    or not started_in(path, base, fold)
                ):
                    continue
                path.unlink()
                removed += 1
            except OSError:
                continue
        if Path(parent) != sessions:
            try:
                os.rmdir(parent)
            except OSError:
                pass
    return removed


def run(
    home: Path, root: Path, projects: Path, codex_sessions: Path, now: float | None = None
) -> dict[str, int] | None:
    """做一轮；INTERVAL 以内本节点已经做过、或别的实例正在做时返回 None。"""
    now = time.time() if now is None else now
    lock = Path(tempfile.gettempdir()) / f"coreman-node-cleanup-{os.getuid()}.lock"
    try:
        handle = open(lock, "a+")
    except OSError:
        return None
    with handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return None
        handle.seek(0)
        try:
            last = float(handle.read(64).strip() or 0)
        except ValueError:
            last = 0.0
        if 0 <= now - last < INTERVAL:
            return None
        deadline = time.monotonic() + WALK_SECONDS
        counts = {
            "go_cache_bytes": trim_go_cache(go_cache_dir(home), go_budget(), now),
            "claude_records": prune_claude_records(projects, root, now, deadline),
            "codex_records": prune_codex_records(codex_sessions, root, now, deadline),
            "transfer_stages": sweep_stages(root, now),
        }
        handle.seek(0)
        handle.truncate()
        handle.write(str(int(now)))
        if any(counts.values()):
            LOG.info("node cleanup: %s", ", ".join(f"{k}={v}" for k, v in counts.items()))
        return counts
