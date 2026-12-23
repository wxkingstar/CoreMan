"""会话状态镜像：每轮结束把一个 relay 会话的原生文件留一份在员工工作目录的
`.coreman-state/<后端>/<relay 会话>/` 里。换到看得见同一份目录的实例、或目录随换机搬走之后，
下一轮开始前从这里恢复，驱动照常原生续聊。

「一个会话由哪些文件组成」沿用换机导出的定义（Agent.session_files），恢复时落到原生位置也走
换机导入的那套路径校验（Agent.session_path）。本机那份始终是工作副本，这里只是副本。

镜像目录里的东西：
- `files/<区域>/<相对路径>`：原生文件的副本。对话记录只追加，镜像时只补新增的字节。
- `manifest.json`：最近一次完整镜像的清单（各文件的字节数、是哪个实例写的）。恢复只认清单里的
  字节数，镜像到一半的内容不会被恢复出去。对话记录只记到最后一个完整的行。
- `turn.open`：这个会话有一轮开始了、它的镜像还没落好；内容是开这一轮的实例。别的实例看到它，
  就知道清单可能比实际的会话旧。

工作目录员工写得到（包括这一轮结束后还在跑的进程），守护进程却能读写 CLI 的会话与凭据：这里的
一切都当成不可信、随时可能被换掉的输入。镜像目录下的读写都从工作目录起逐级打开目录描述符
（不跟随链接、必须是本用户的目录），文件经描述符打开后再核对，不按路径先查后用。没有这套接口的
平台上整个功能不工作。

只在平台要求时工作（对话请求带 `state_mirror`）：平台没开时这里不起线程、不碰磁盘。

平台配了对象存储时（`state_mirror` 里再带 `store`）镜像不放工作目录：目录换成守护进程自己的
（各函数的 root 参数），做完再传上去，换到别的实例后开轮前取回，见 session_state.py。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import queue
import re
import shutil
import stat
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from . import session_state
from .agent import (
    CODEX_ROLLOUT,
    OPENCODE_SESSION,
    SESSION_ID,
    SESSION_ONE_FILES,
    OperationError,
)
from .workspace import STATE_DIR, forbidden, secret_name

LOG = logging.getLogger("coreman-runtime")

# 能镜像的后端。Antigravity 的会话不随换机迁移（见 Agent.session_areas），也就没有镜像。
PROVIDERS = ("claude", "codex", "opencode")
MANIFEST = "manifest.json"
OPEN_MARK = "turn.open"
FILES = "files"
# 只追加的区域：Claude 的对话记录（主目录或 worktree 下）与 Codex 的 rollout。恢复时只在本机没有
# 或比镜像短时才写；驱动会话目录（relay）里是绑定与用量基线这类小文件，跟着对话记录整份换。
LOG_AREAS = ("project", "worktree", "codex")
AREAS = (*LOG_AREAS, "relay")
# OpenCode 的会话在它的数据库里：镜像时导出成这个文件，恢复后由驱动导入
# （见 Agent.opencode_export）。
OPENCODE_EXPORT = "opencode_import.json"
COPY_CHUNK = 1024 * 1024
# 判断「镜像是不是原生文件的前缀」时比对末尾这么多字节。
TAIL = 64 * 1024
# 一个会话的原生文件超过这么大就不镜像（节点 config.json 的 state_mirror_max_bytes 可改）。
MAX_BYTES = 1024**3
MAX_FILES = 1000
MANIFEST_LIMIT = 1024 * 1024
# turn.open 与绑定文件（codex_thread.txt、opencode_session.txt）最多读这么多字节。
MARK_LIMIT = 200
# 恢复时不认的稀疏文件：至少这么大、实际占用的空间不到长度的 1/SPARSE_RATIO。
SPARSE_MIN = 1024 * 1024
SPARSE_RATIO = 16
# 恢复时 OpenCode 导出最多这么大（更大的照常镜像，只是不从镜像恢复）；其中会话头（info）
# 最多这么大：只解析这一段，不把整份导出读成对象。
OPENCODE_EXPORT_MAX = 64 * 1024 * 1024
OPENCODE_INFO_MAX = 1024 * 1024
# 恢复前探一下 OpenCode 的会话在本机是否已有，最多等这么久。
PROBE_SECONDS = 30.0
# 清理与删除镜像目录时一次最多走这么多项（加上本次镜像的时限）；没走完下次接着来。
ENTRY_LIMIT = 20_000
PRUNE_SECONDS = 10.0
# 恢复 Codex 会话时，绑定写上之前先在驱动的会话目录里记一笔；中途断了，下次据此补上绑定。
INTENT = ".coreman-restore.json"
# 镜像目录里的目录最多这么深：员工造的深层目录不能把清理拖进无底的递归。
MAX_DEPTH = 64
# 一次镜像最多做这么久；没做完的部分下一轮接着补。
MIRROR_SECONDS = 60.0
# turn.open 早于这么久之前写的：那一轮的镜像早该做完了，不再等它（镜像开始时会刷新它的时间）。
MARK_STALE = MIRROR_SECONDS + 10 * 60
# 开轮前看到别的实例留下的 turn.open 时，最多等这么久让那边镜像完。
RESTORE_WAIT = 5.0
RESTORE_POLL = 0.2
# 导出、查询前等刚结束的那一轮镜像完，最多这么久。
IDLE_WAIT = 30.0
# 换机导出里带上镜像这一步（等刚结束的一轮镜像完、列清单、算哈希）一共最多这么久：平台调用
# workspace-export 的超时是 130 秒，带镜像不能让本来能成的换机超时。超了就不带。
STATE_EXPORT_BUDGET = 45.0
DEFAULT_TTL_HOURS = 72
PRUNE_EVERY = 3600.0

# 逐级打开目录、按目录描述符读写所需的接口；没有（如 Windows）时整个功能不工作，
# 不退回按路径操作：镜像 absent、恢复 none、查询为空。
SUPPORTED = (
    hasattr(os, "O_NOFOLLOW")
    and hasattr(os, "O_DIRECTORY")
    and {os.open, os.mkdir, os.unlink, os.rmdir, os.rename, os.stat} <= os.supports_dir_fd
    and os.scandir in os.supports_fd
)
CLOEXEC = getattr(os, "O_CLOEXEC", 0)
NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
NONBLOCK = getattr(os, "O_NONBLOCK", 0)
DIR_FLAGS = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | NOFOLLOW | CLOEXEC
# 不在 FIFO、设备上等待：O_NONBLOCK 打开，再用 fstat 只认普通文件。
READ_FLAGS = os.O_RDONLY | NOFOLLOW | NONBLOCK | CLOEXEC


class Expired(Exception):
    """镜像超过了时限：已写进去的部分留着（都是原生文件的前缀），下一轮接着补。"""


class Refused(OSError):
    """镜像目录里有链接、别人的文件或不像样的东西：这次不做。"""


class Unfinished(Exception):
    """清理走到了本次的项数或时间上限：剩下的下次接着来。"""


def now() -> float:
    """换机带镜像那一步的计时（time.monotonic()）：测试替换它就能拨钟，不动整个进程的时钟。"""
    return time.monotonic()


class Budget:
    """一次清理最多走的项数与截止时刻（time.monotonic()）。"""

    def __init__(self, deadline: float, entries: int | None = None) -> None:
        self.deadline = deadline
        self.left = ENTRY_LIMIT if entries is None else entries

    def tick(self) -> None:
        self.left -= 1
        if self.left < 0 or time.monotonic() > self.deadline:
            raise Unfinished


def scan(fd: int):
    """逐项列目录（不一次性全读进来）。"""
    entries = os.scandir(fd)
    try:
        yield from entries
    finally:
        close = getattr(entries, "close", None)
        if close is not None:
            close()


# 解析失败时的异常：不像样的 JSON、嵌套过深、过大。
JSON_ERRORS = (ValueError, RecursionError, MemoryError)


# ---- 按目录描述符操作的几样基本动作 ----


def check_name(name: str) -> None:
    if not name or name in (".", "..") or "/" in name or "\x00" in name:
        raise Refused("镜像路径无效")


def open_dir(parent: int, name: str, *, create: bool = False) -> tuple[int, bool]:
    """parent 下的一个目录：不跟随链接，必须是本用户的目录。返回（描述符，是不是刚建的）。"""
    check_name(name)
    created = False
    try:
        fd = os.open(name, DIR_FLAGS, dir_fd=parent)
    except FileNotFoundError:
        if not create:
            raise
        try:
            os.mkdir(name, 0o700, dir_fd=parent)
            created = True
        except FileExistsError:
            pass
        fd = os.open(name, DIR_FLAGS, dir_fd=parent)
    try:
        info = os.fstat(fd)
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
            raise Refused("镜像目录不是本用户的目录")
        if created:
            os.fchmod(fd, 0o700)
    except BaseException:
        os.close(fd)
        raise
    return fd, created


def open_dirs(parent: int, parts, *, create: bool = False) -> int:
    """从 parent 起逐级打开（或建）一串目录，返回最后一级的描述符。"""
    fd = os.dup(parent)
    try:
        for part in parts:
            child, _created = open_dir(fd, part, create=create)
            os.close(fd)
            fd = child
    except BaseException:
        os.close(fd)
        raise
    return fd


def open_state(workspace: Path, *, create: bool = False) -> int:
    """工作目录下的 `.coreman-state/`。为写而打开时，没有忽略规则就放一份：员工的仓库不管有没有
    自己的 .gitignore，都不会把镜像提交进去。"""
    top = os.open(workspace, DIR_FLAGS)
    try:
        state, created = open_dir(top, STATE_DIR, create=create)
    finally:
        os.close(top)
    if create:
        try:
            try:
                os.stat(".gitignore", dir_fd=state, follow_symlinks=False)
            except FileNotFoundError:
                replace_file(state, ".gitignore", b"*\n")
        except BaseException:
            os.close(state)
            raise
    return state


def open_session(workspace: Path, provider: str, sid: str, *, create: bool = False) -> int:
    state = open_state(workspace, create=create)
    try:
        return open_dirs(state, (provider, sid), create=create)
    finally:
        os.close(state)


def open_regular(parent: int, name: str) -> int:
    """parent 下的一个普通文件，只读打开（不跟随链接、不在管道上等）。"""
    check_name(name)
    fd = os.open(name, READ_FLAGS, dir_fd=parent)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise Refused("镜像里的文件不是普通文件")
    return fd


def read_upto(fd: int, limit: int) -> bytes:
    """从当前位置读，最多 limit 字节；更长就拒绝，不把整份读进来。"""
    chunks, total = [], 0
    while total <= limit:
        chunk = os.read(fd, min(COPY_CHUNK, limit + 1 - total))
        if not chunk:
            break
        chunks.append(chunk)
        total += len(chunk)
    if total > limit:
        raise Refused("镜像里的文件过大")
    return b"".join(chunks)


def read_file(parent: int, parts, limit: int) -> bytes:
    """parent 下（逐级打开）一份不超过 limit 字节的文件。"""
    *dirs, name = parts
    folder = open_dirs(parent, dirs)
    try:
        fd = open_regular(folder, name)
    finally:
        os.close(folder)
    try:
        if os.fstat(fd).st_size > limit:
            raise Refused("镜像里的文件过大")
        return read_upto(fd, limit)
    finally:
        os.close(fd)


def owned_file(fd: int) -> bool:
    info = os.fstat(fd)
    return stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_uid == os.getuid()


def open_target(parent: int, name: str) -> int:
    """parent 下要写的一份镜像文件（读写打开，不截断）。

    那个名字上是链接、硬链接、别人的文件或管道时，删掉这个名字、自己新建一份：不往别处写。
    打开时不带 O_TRUNC：截断要等核对过是自己的文件之后（否则硬链接的另一端先被清空）。
    """
    check_name(name)
    flags = os.O_RDWR | NOFOLLOW | NONBLOCK | CLOEXEC
    try:
        fd = os.open(name, flags | os.O_CREAT, 0o600, dir_fd=parent)
    except OSError:
        fd = -1
    if fd >= 0:
        try:
            if owned_file(fd):
                os.fchmod(fd, 0o600)
                return fd
        except BaseException:
            os.close(fd)
            raise
        os.close(fd)
    try:
        os.unlink(name, dir_fd=parent)
    except FileNotFoundError:
        pass
    fd = os.open(name, flags | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=parent)
    try:
        if not owned_file(fd):
            raise Refused("镜像文件被占用")
        os.fchmod(fd, 0o600)
    except BaseException:
        os.close(fd)
        raise
    return fd


def write_at(fd: int, data: bytes, offset: int) -> None:
    view = memoryview(data)
    while view:
        written = os.pwrite(fd, view, offset)
        view, offset = view[written:], offset + written


def pread_exact(fd: int, size: int, offset: int) -> bytes:
    chunks, total = [], 0
    while total < size:
        chunk = os.pread(fd, size - total, offset + total)
        if not chunk:
            break
        chunks.append(chunk)
        total += len(chunk)
    return b"".join(chunks)


def replace_with(parent: int, name: str, fill: Callable[[int], None]) -> None:
    """原子写 parent 下的一份文件（0600）：同目录里 O_EXCL 建临时文件，fill 写完再改名替换。"""
    check_name(name)
    part = f".{name}.coreman-{os.urandom(8).hex()}"
    fd = os.open(
        part, os.O_WRONLY | os.O_CREAT | os.O_EXCL | NOFOLLOW | CLOEXEC, 0o600, dir_fd=parent
    )
    try:
        try:
            os.fchmod(fd, 0o600)
            fill(fd)
        finally:
            os.close(fd)
        os.replace(part, name, src_dir_fd=parent, dst_dir_fd=parent)
    except BaseException:
        try:
            os.unlink(part, dir_fd=parent)
        except OSError:
            pass
        raise


def replace_file(parent: int, name: str, data: bytes) -> None:
    replace_with(parent, name, lambda fd: write_at(fd, data, 0))


# ---- 原生一侧（CLI 自己的会话目录）：同样从区域根目录起逐级打开 ----


def open_base(base: Path, *, create: bool = False) -> int:
    """一个区域的根目录（如 Claude 的项目目录、Codex 的 sessions、驱动会话目录）：不跟随链接，
    必须是本用户的目录。create 时先按路径建出来（根目录本身在守护进程自己的目录树里）。"""
    if create:
        base.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(base, DIR_FLAGS)
    try:
        info = os.fstat(fd)
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
            raise Refused("会话目录不是本用户的目录")
    except BaseException:
        os.close(fd)
        raise
    return fd


def open_native_dir(base: Path, dirs, *, create: bool = False) -> int:
    """区域根目录下逐级打开（create 时逐级建）的一个目录。"""
    top = open_base(base, create=create)
    try:
        return open_dirs(top, dirs, create=create)
    finally:
        os.close(top)


def open_native(base: Path, parts) -> int:
    """区域根目录下的一份原生文件，只读、逐级不跟随链接；中途哪一级不在抛 FileNotFoundError。"""
    *dirs, name = parts
    folder = open_native_dir(base, dirs)
    try:
        return open_regular(folder, name)
    finally:
        os.close(folder)


def daemon_private(rel: str) -> bool:
    """守护进程自己的文件（如恢复中途的记录）：路径里有一级以 `.coreman-` 开头。镜像不带它们，
    清单里列了它们的恢复整个拒绝，换机也不带（workspace.forbidden 同样拒绝这类名字）。"""
    return any(part.startswith(".coreman-") for part in PurePosixPath(rel).parts)


def is_log(area: str, rel: str) -> bool:
    """只追加的对话记录：只有日志区域里的 *.jsonl。别的文件（工具结果、元数据、附件）整份算。"""
    return area in LOG_AREAS and rel.endswith(".jsonl")


def unlink_quietly(parent: int, name: str) -> None:
    try:
        os.unlink(name, dir_fd=parent)
    except FileNotFoundError:
        pass


def remove_contents(fd: int, budget: Budget, depth: int = 0) -> None:
    """删掉目录 fd 里的一切：只沿着打开的描述符往下走，链接只删链接本身。
    超过 budget 抛 Unfinished。"""
    if depth > MAX_DEPTH:
        raise Refused("镜像目录过深")
    for entry in scan(fd):
        budget.tick()
        try:
            if entry.is_dir(follow_symlinks=False):
                child, _created = open_dir(fd, entry.name)
                try:
                    remove_contents(child, budget, depth + 1)
                finally:
                    os.close(child)
                os.rmdir(entry.name, dir_fd=fd)
            else:
                os.unlink(entry.name, dir_fd=fd)
        except FileNotFoundError:
            continue


def remove_session(backend: int, sid: str, budget: Budget, folder: int | None = None) -> None:
    """删掉一个会话的镜像：先撤清单，免得半删的目录还像一份完整的镜像。"""
    own = folder is None
    if folder is None:
        folder, _created = open_dir(backend, sid)
    try:
        unlink_quietly(folder, MANIFEST)
        remove_contents(folder, budget)
    finally:
        if own:
            os.close(folder)
    os.rmdir(sid, dir_fd=backend)


# ---- 清单与标记 ----


def read_manifest(folder: int) -> dict | None:
    """会话镜像目录（描述符）里的清单；不像样（含重复的文件）时返回 None。"""
    found = read_manifest_bytes(folder)
    return None if found is None else found[0]


def read_manifest_bytes(folder: int) -> tuple[dict, bytes] | None:
    """同 read_manifest，另带读到的原文：换机挑选据此确认带走的清单就是核对过的那一份。"""
    try:
        raw = read_file(folder, (MANIFEST,), MANIFEST_LIMIT)
        data = json.loads(raw)
    except (OSError, *JSON_ERRORS):
        return None
    files = data.get("files") if isinstance(data, dict) else None
    if not isinstance(files, list) or len(files) > MAX_FILES:
        return None
    seen = set()
    for item in files:
        size = item.get("size") if isinstance(item, dict) else None
        if (
            not isinstance(item, dict)
            or item.get("area") not in AREAS
            or not isinstance(item.get("path"), str)
            or not isinstance(size, int)
            or isinstance(size, bool)
            or size < 0
            or (item["area"], item["path"]) in seen
        ):
            return None
        seen.add((item["area"], item["path"]))
    return data, raw


def read_mark(folder: int) -> str | None:
    """turn.open 里记的实例；没有这个文件返回 None，读不出来（链接、过大）按「别的实例」算。"""
    return mark_info(folder)[0]


def drop_own_mark(folder: int, relay_id: str) -> None:
    """撤掉 turn.open，只撤本实例写的：别的实例（如换过去之后的新节点）这一轮的标记留着。"""
    if read_mark(folder) == relay_id:
        unlink_quietly(folder, OPEN_MARK)


def mark_open(agent, working_dir: str, sid: str, root: Path | None = None) -> bool:
    """记下这个会话有一轮开始了。镜像目录用不了时返回 False，这一轮就不镜像。"""
    if not SUPPORTED or agent.provider not in PROVIDERS or not SESSION_ID.fullmatch(sid):
        return False
    try:
        folder = open_session(
            root or agent.workspace(working_dir), agent.provider, sid, create=True
        )
        try:
            replace_file(folder, OPEN_MARK, agent.relay_id.encode())
        finally:
            os.close(folder)
    except (OSError, OperationError):
        return False
    return True


# ---- 镜像 ----


def same_prefix(a: int, b: int, size: int) -> bool:
    """两份文件的前 size 字节是不是一样：只比末尾一小段，够认出「同一份文件接着写」。"""
    window = min(size, TAIL)
    if window <= 0:
        return True
    left = pread_exact(a, window, size - window)
    return len(left) == window and left == pread_exact(b, window, size - window)


def last_line_end(fd: int, size: int, deadline: float) -> int:
    """前 size 字节里最后一个换行之后的位置；一个换行都没有时为 0。"""
    end = size
    while end > 0:
        if time.monotonic() > deadline:
            raise Expired
        start = max(0, end - COPY_CHUNK)
        found = pread_exact(fd, end - start, start).rfind(b"\n")
        if found >= 0:
            return start + found + 1
        end = start
    return 0


def sync_file(
    source: int,
    parent: int,
    name: str,
    size: int,
    deadline: float,
    invalidate: Callable[[], None],
    log: bool,
) -> int | None:
    """把 source 的前 size 字节镜像到 parent 下的 name。对话记录（log）已是它的前缀就只补后面的；
    别的文件大小相同、末尾（小文件即全文）一致就不动；其余整份重写。

    重写之前先调 invalidate()（作废清单）：重写到一半的文件不能按旧清单恢复出去。返回镜像里
    真正落下的字节数（对话记录截到最后一个完整的行）；源文件比预期短（拷贝途中被截短）时返回 None。
    """
    target = open_target(parent, name)
    try:
        have = os.fstat(target).st_size
        if (have <= size if log else have == size) and same_prefix(source, target, have):
            offset = have
        else:
            offset = 0
            invalidate()
            os.ftruncate(target, 0)
        position = offset
        while position < size:
            if time.monotonic() > deadline:
                raise Expired
            chunk = os.pread(source, min(COPY_CHUNK, size - position), position)
            if not chunk:
                return None
            write_at(target, chunk, position)
            position += len(chunk)
        end = last_line_end(target, size, deadline) if log else size
        if end < have:
            invalidate()
        os.ftruncate(target, end)
        return end
    finally:
        os.close(target)


def open_source(base: Path, parts, expected: os.stat_result) -> int | None:
    """本机的一份原生文件：从区域根目录起逐级打开、不跟随链接，必须仍是列文件时 lstat 到的那份
    普通文件（列文件按路径走，中间一级被换成链接时这里打不开或不是同一个 inode）。"""
    try:
        fd = open_native(base, parts)
    except OSError:
        return None
    try:
        info = os.fstat(fd)
        if (info.st_dev, info.st_ino) == (expected.st_dev, expected.st_ino):
            return fd
    except OSError:
        pass
    os.close(fd)
    return None


def clean_files(
    fd: int,
    keep: set[tuple[str, ...]],
    before_remove: Callable[[], None],
    budget: Budget,
    prefix=(),
    kept_dirs: set[tuple[str, ...]] | None = None,
) -> None:
    """删掉 files/ 下清单之外的旧副本（如换了 thread 之后原来那份 rollout），以及清单用不到的
    空目录（自下而上，在同一个 budget 里）。超过 budget（项数或时间）抛 Unfinished：员工可能在这里
    放了海量文件或目录；每次都删掉一批，几次之后就清完了。"""
    if len(prefix) > MAX_DEPTH:
        return
    if kept_dirs is None:
        kept_dirs = {item[:depth] for item in keep for depth in range(1, len(item))}
    for entry in scan(fd):
        budget.tick()
        rel = (*prefix, entry.name)
        try:
            if entry.is_dir(follow_symlinks=False):
                child, _created = open_dir(fd, entry.name)
                try:
                    clean_files(child, keep, before_remove, budget, rel, kept_dirs)
                finally:
                    os.close(child)
                if rel not in kept_dirs:
                    try:
                        os.rmdir(entry.name, dir_fd=fd)
                    except OSError:
                        # 还有东西（没走完，或员工放的别的）：留着，下次再看。
                        pass
            elif rel not in keep:
                before_remove()
                unlink_quietly(fd, entry.name)
        except OSError:
            continue


def export_base(agent) -> Path | None:
    """OpenCode 导出先落到守护进程自己的数据目录（驱动会话目录的上一级），不落在工作目录里。"""
    if agent.sessions_dir is None:
        return None
    base = Path(agent.sessions_dir).parent
    return base if base.is_dir() and not base.is_symlink() else None


def export_opencode(agent, sid: str, deadline: float, limit: int) -> bytes | None:
    """现导出这个会话，返回导出内容；导不出返回 None，超过 limit 返回 b""。"""
    folder = tempfile.mkdtemp(prefix="coreman-mirror-", dir=export_base(agent))
    try:
        dest = Path(folder) / OPENCODE_EXPORT
        left = max(1.0, deadline - time.monotonic())
        if not agent.opencode_export(sid, dest, timeout=left):
            return None
        fd = os.open(dest, READ_FLAGS)
        try:
            if os.fstat(fd).st_size > limit:
                return b""
            return read_upto(fd, limit)
        finally:
            os.close(fd)
    except OSError:
        return None
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def drop(workspace: Path, provider: str, sid: str, deadline: float) -> None:
    try:
        state = open_state(workspace)
        try:
            backend = open_dirs(state, (provider,))
        finally:
            os.close(state)
        try:
            remove_session(backend, sid, Budget(deadline))
        finally:
            os.close(backend)
    except (OSError, Unfinished):
        pass


def mirror(
    agent,
    working_dir: str,
    sid: str,
    *,
    max_bytes: int = MAX_BYTES,
    seconds: float = MIRROR_SECONDS,
    root: Path | None = None,
) -> str:
    """把会话的原生文件镜像到工作目录（给了 root 就是那个目录）。返回 mirrored / absent（本机没有
    这个会话，或镜像目录用不了）/ oversized / incomplete（源文件在拷贝途中变了、镜像目录里有东西被
    换掉：这一轮没镜像完，turn.open 留着，下一轮接着补）。

    超时抛 Expired：清单不更新、turn.open 留着，别的实例据此知道镜像不是最新的。除此之外不抛异常。
    """
    if not SUPPORTED or agent.provider not in PROVIDERS or not SESSION_ID.fullmatch(sid):
        return "absent"
    deadline = time.monotonic() + seconds
    try:
        workspace = root or agent.workspace(working_dir)
        found = agent.session_files(working_dir, sid, with_worktree=True, export=False)
    except (OSError, OperationError):
        return "absent"
    if found is None:
        try:
            folder = open_session(workspace, agent.provider, sid)
        except OSError:
            return "absent"
        try:
            if read_manifest(folder) is None:
                # 这一轮没留下原生会话，也没有更早的镜像：没有什么可过期的，不留标记。
                drop_own_mark(folder, agent.relay_id)
        except OSError:
            pass
        finally:
            os.close(folder)
        return "absent"
    bases, candidates = found
    complete = True
    entries = []
    for area, path in candidates:
        # 驱动会话目录里还没导入的那份导出不算会话的一部分：镜像自己现导一份。
        if area == "relay" and path.name == OPENCODE_EXPORT:
            continue
        try:
            info = path.lstat()
            rel = path.relative_to(bases[area]).as_posix()
        except (OSError, ValueError):
            complete = False
            continue
        if daemon_private(rel):
            continue
        if not stat.S_ISREG(info.st_mode):
            complete = False
            continue
        entries.append((area, rel, bases[area], info))
    total = sum(info.st_size for _area, _rel, _base, info in entries)
    if len(entries) > MAX_FILES or total > max_bytes:
        drop(workspace, agent.provider, sid, deadline)
        return "oversized"
    try:
        folder = open_session(workspace, agent.provider, sid, create=True)
    except OSError:
        return "absent"
    try:
        return mirror_into(agent, workspace, folder, sid, entries, complete, max_bytes, deadline)
    except Expired:
        raise
    except (OSError, OperationError, Unfinished, *JSON_ERRORS) as exc:
        LOG.warning(
            "state mirror incomplete: provider=%s session=%s %s",
            agent.provider,
            sid,
            type(exc).__name__,
        )
        return "incomplete"
    finally:
        os.close(folder)


def mirror_into(agent, workspace, folder, sid, entries, complete, max_bytes, deadline) -> str:
    def invalidate() -> None:
        unlink_quietly(folder, MANIFEST)

    # 镜像开始了：刷新 turn.open 的时间，别的实例据此知道这边还在镜像、值得等一下。
    try:
        os.utime(OPEN_MARK, dir_fd=folder, follow_symlinks=False)
    except (OSError, NotImplementedError):
        pass
    total = 0
    listed = []
    for area, rel, base, info in entries:
        parts = PurePosixPath(rel).parts
        source = open_source(base, parts, info)
        if source is None:
            # 列文件之后变成了链接或不再是那份文件：不拷，这次也不算镜像完。
            complete = False
            continue
        try:
            parent = open_dirs(folder, (FILES, area, *parts[:-1]), create=True)
            try:
                size = sync_file(
                    source, parent, parts[-1], info.st_size, deadline, invalidate, is_log(area, rel)
                )
            finally:
                os.close(parent)
        finally:
            os.close(source)
        if size is None:
            # 源文件在拷贝途中被截短：清单不能替没拷到的字节作保，下一轮重新来。
            invalidate()
            return "incomplete"
        if size == 0 and info.st_size > 0:
            # 对话记录还没有一整行：不列进清单（否则会被恢复成一份空文件）。
            continue
        total += size
        listed.append({"area": area, "path": rel, "size": size})
    if agent.provider == "opencode":
        invalidate()
        data = export_opencode(agent, sid, deadline, max_bytes - total)
        if data == b"":
            drop(workspace, agent.provider, sid, deadline)
            return "oversized"
        if data is None:
            return "incomplete"
        parent = open_dirs(folder, (FILES, "relay", sid), create=True)
        try:
            replace_file(parent, OPENCODE_EXPORT, data)
        finally:
            os.close(parent)
        listed.append({"area": "relay", "path": f"{sid}/{OPENCODE_EXPORT}", "size": len(data)})
    if not complete:
        return "incomplete"
    keep = {(item["area"], *PurePosixPath(item["path"]).parts) for item in listed}
    removing: list[bool] = []

    def before_remove() -> None:
        # 删清单里列着的文件之前先撤清单：任何时候都不会有一份指向缺失文件的有效清单。
        if not removing:
            invalidate()
            removing.append(True)

    files = open_dirs(folder, (FILES,), create=True)
    try:
        clean_files(files, keep, before_remove, Budget(deadline))
    except Unfinished:
        # 没清完：不写清单，turn.open 留着，下一轮接着清。
        invalidate()
        raise
    finally:
        os.close(files)
    manifest = {
        "version": 1,
        "provider": agent.provider,
        "session": sid,
        "writer": agent.relay_id,
        "updated_at": int(time.time()),
        "files": listed,
    }
    replace_file(folder, MANIFEST, json.dumps(manifest).encode())
    drop_own_mark(folder, agent.relay_id)
    return "mirrored"


# ---- 恢复 ----


def open_mirror_file(folder: int, area: str, parts) -> int:
    *dirs, name = parts
    parent = open_dirs(folder, (FILES, area, *dirs))
    try:
        return open_regular(parent, name)
    finally:
        os.close(parent)


@dataclass
class Step:
    """恢复计划里的一份文件。local 为本机已有那份的长度（没有为 None）。"""

    area: str
    parts: tuple[str, ...]
    base: Path
    size: int
    ident: tuple[int, int] = (0, 0)
    # 核对过、直接写到本机的内容（绑定、OpenCode 导出）；None 时从镜像里拷。
    data: bytes | None = None
    log: bool = False
    local: int | None = None
    # 本机原生位置上已有一份，及其长度。
    exists: bool = False
    length: int = 0
    # 这一轮要不要写：对话记录本机不比镜像短时不写。
    needed: bool = True


def native_base(agent, working_dir: str, area: str, rel: str) -> tuple[Path, tuple[str, ...]]:
    """恢复的落点：先走换机导入的路径校验（区域、文件名、Codex 的 rollout 格式），
    再给出区域根目录与其下的各级名字。是否有链接、是不是目录，由之后逐级打开的描述符决定。"""
    agent.session_path(working_dir, area, rel)
    parts = PurePosixPath(rel).parts
    if area == "worktree":
        base = agent.worktree_project_dir(working_dir, parts[0].removesuffix(".jsonl"))
    else:
        base = agent.session_areas(working_dir)[area]
    for part in parts:
        check_name(part)
    return base, parts


def local_file(base: Path, parts) -> int | None:
    """本机原生位置上已有的那份（逐级不跟随链接打开）；任一级还不在时为 None。
    有链接、不是普通文件、不是本用户的或别处还有硬链接时拒绝（抛 OSError）。"""
    try:
        fd = open_native(base, parts)
    except FileNotFoundError:
        return None
    try:
        if not owned_file(fd):
            raise Refused("本机的会话文件不是本用户的普通文件")
    except BaseException:
        os.close(fd)
        raise
    return fd


def install(folder: int, step: Step) -> None:
    """把镜像里的一份文件装到原生位置，全程经目录描述符（逐级建目录、不跟随链接）。

    本机已有的对话记录只在末尾追加 [本机长度, size) 这一段，前面的字节一个不改；本机没有时
    写临时文件再在同一目录里原子替换。核对时那份镜像文件（设备，inode）之后被换掉就不装。
    """
    source = open_mirror_file(folder, step.area, step.parts)
    try:
        info = os.fstat(source)
        if (info.st_dev, info.st_ino) != step.ident or info.st_size < step.size:
            raise Refused("会话状态镜像在恢复途中被改动")
        start = step.local or 0

        def fill(fd: int) -> None:
            position = 0
            while position < step.size:
                chunk = os.pread(source, min(COPY_CHUNK, step.size - position), position)
                if not chunk:
                    raise Refused("会话状态镜像不完整")
                write_at(fd, chunk, position)
                position += len(chunk)

        parent = open_native_dir(step.base, step.parts[:-1], create=True)
        try:
            if step.local is None:
                replace_with(parent, step.parts[-1], fill)
                return
            fd = os.open(
                step.parts[-1],
                os.O_WRONLY | os.O_APPEND | NOFOLLOW | NONBLOCK | CLOEXEC,
                dir_fd=parent,
            )
            try:
                if not owned_file(fd) or os.fstat(fd).st_size != step.local:
                    raise Refused("本机的会话文件在恢复途中变了")
                # O_APPEND：写入位置由内核放在文件末尾，pwrite 的偏移不起作用（Linux），
                # 这里用 write 逐块追加。
                position = start
                while position < step.size:
                    chunk = os.pread(source, min(COPY_CHUNK, step.size - position), position)
                    if not chunk:
                        raise Refused("会话状态镜像不完整")
                    view = memoryview(chunk)
                    while view:
                        view = view[os.write(fd, view) :]
                    position += len(chunk)
            finally:
                os.close(fd)
        finally:
            os.close(parent)
    finally:
        os.close(source)


def install_data(step: Step) -> None:
    """把核对过的内容（绑定、OpenCode 导出）写到原生位置，同样经目录描述符原子替换。"""
    data = step.data or b""
    parent = open_native_dir(step.base, step.parts[:-1], create=True)
    try:
        replace_file(parent, step.parts[-1], data)
    finally:
        os.close(parent)


def local_binding(agent, sid: str, name: str) -> str | None:
    """本机驱动给这个 relay 会话记的绑定；没有为 None，读不出来（链接、过大）为空串。"""
    try:
        fd = os.open(agent.sessions_dir / sid / name, READ_FLAGS)
    except FileNotFoundError:
        return None
    except OSError:
        return ""
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return ""
        return read_upto(fd, MARK_LIMIT).decode(errors="replace").strip()
    except OSError:
        return ""
    finally:
        os.close(fd)


def local_bindings(agent, name: str) -> dict[str, str]:
    """本机各 relay 会话记的这种绑定（会话 → 绑定）：扫一遍驱动会话目录。"""
    try:
        entries = list(os.scandir(agent.sessions_dir))
    except FileNotFoundError:
        return {}
    found = {}
    for entry in entries:
        if SESSION_ID.fullmatch(entry.name):
            value = local_binding(agent, entry.name, name)
            if value is not None:
                found[entry.name] = value
    return found


def bound_elsewhere(
    agent, sid: str, name: str, value: str, bindings: dict[str, str] | None = None
) -> bool:
    """本机还有别的 relay 会话绑着同一个 thread / OpenCode 会话。bindings 是 local_bindings 的结果
    （一次查很多会话时只扫一遍）；不给就现扫。"""
    if bindings is None:
        bindings = local_bindings(agent, name)
    return any(other != sid and bound == value for other, bound in bindings.items())


def binding_conflict(
    agent,
    sid: str,
    name: str,
    binding: str,
    local: str | None,
    bindings: dict[str, str] | None = None,
) -> str | None:
    """镜像里的绑定与本机已知的冲突时给出原因（恢复据此拒绝，status 据此不报可用）；
    不冲突为 None。"""
    if local is not None and local != binding:
        return "镜像里的会话绑定与本机的不一致"
    if bound_elsewhere(agent, sid, name, binding, bindings):
        return "镜像里的会话绑定属于本机的另一个会话"
    return None


def own_intent(intent: dict | None, binding: str, rollout: str | None, lists_binding: bool) -> bool:
    """驱动会话目录里的记录是本守护进程这次要恢复的那个 thread 与 rollout 留下的。"""
    return (
        intent is not None
        and lists_binding
        and rollout is not None
        and intent["thread"] == binding
        and intent["rollout"] == rollout
    )


def unclaimed_rollout(
    exists: bool, intent: dict | None, binding: str, rollout: str | None, lists_binding: bool
) -> bool:
    """（本机没有这个会话的绑定时）本机已有这个 thread 的 rollout，却不是本守护进程恢复到一半
    留下的：来历不明，恢复不接长它、不绑上。"""
    return exists and not own_intent(intent, binding, rollout, lists_binding)


def mirror_binding(folder: int, sid: str, name: str, pattern) -> tuple[str, bytes]:
    """镜像里这个会话的绑定（最多读 MARK_LIMIT 字节），必须是驱动用的那种 ID。"""
    raw = read_file(folder, (FILES, "relay", sid, name), MARK_LIMIT)
    value = raw.decode().strip()
    if not pattern.fullmatch(value):
        raise Refused("镜像里的会话绑定无效")
    return value, raw


# OpenCode 导出的顶层结构：手工扫括号与字符串，不建对象、不对员工写的内容跑正则（正则的重复组
# 会按重复次数占内存），只切出 info 那一段来解析。
JSON_SPACE = b" \t\r\n"
# 顶层最多这么多个键（真实导出只有 info 与 messages 两个）。
EXPORT_KEYS_MAX = 16
# 扫一份导出最多看这么多个括号、引号（几秒的量；超过的导出不从镜像恢复）；顶层之间的空白
# 最多这么长。
EXPORT_TOKENS_MAX = 2_000_000
EXPORT_SPACE_MAX = 4096
EXPORT_SCALAR_MAX = 64


def skip_space(data: bytes, pos: int) -> int:
    end = min(len(data), pos + EXPORT_SPACE_MAX)
    while pos < end and data[pos] in JSON_SPACE:
        pos += 1
    if pos == end and end < len(data) and data[pos] in JSON_SPACE:
        raise ValueError("too much whitespace")
    return pos


def escaped(data: bytes, start: int, quote: int) -> bool:
    """quote 处的引号前面紧挨着奇数个反斜杠（在 start 之后）：是被转义的。
    先逐个往回看几个字节，长串反斜杠再分块往回数。"""
    run, end = 0, quote
    while end > start and run < 16:
        if data[end - 1] != 0x5C:
            return run % 2 == 1
        run += 1
        end -= 1
    while end > start:
        begin = max(start, end - 4096)
        chunk = data[begin:end]
        kept = len(chunk.rstrip(b"\\"))
        run += len(chunk) - kept
        if kept:
            break
        end = begin
    return run % 2 == 1


def skip_string(data: bytes, pos: int, tokens: Tokens) -> int:
    """data[pos] 是开头的引号：返回结尾引号之后的位置。被转义的引号也算一个记号。"""
    start = search = pos + 1
    while True:
        quote = data.find(b'"', search)
        if quote < 0:
            raise ValueError("unterminated string")
        if not escaped(data, start, quote):
            return quote + 1
        tokens.take()
        search = quote + 1


class Tokens:
    """数着看过的括号与字符串：超过 EXPORT_TOKENS_MAX 就不扫了。"""

    def __init__(self) -> None:
        self.left = EXPORT_TOKENS_MAX

    def take(self) -> None:
        self.left -= 1
        if self.left < 0:
            raise ValueError("export too complex")


def skip_value(data: bytes, pos: int, tokens: Tokens) -> int:
    """data[pos:] 开头的一个 JSON 值到哪里结束（只认括号与字符串，不校验内容）。"""
    first = data[pos : pos + 1]
    if first == b'"':
        tokens.take()
        return skip_string(data, pos, tokens)
    if first not in (b"{", b"["):
        end = pos
        limit = min(len(data), pos + EXPORT_SCALAR_MAX)
        while end < limit and data[end] not in b",}] \t\r\n":
            end += 1
        if end == pos or end == limit:
            raise ValueError("bad scalar")
        return end
    size = len(data)

    def find(token: bytes, start: int) -> int:
        found = data.find(token, start)
        return size if found < 0 else found

    # 各种记号下一次出现的位置：每种只往前找，整份导出每种最多扫一遍。
    marks = [b'"', b"{", b"}", b"[", b"]"]
    nexts = [find(mark, pos) for mark in marks]
    depth = 0
    while True:
        at = min(nexts)
        if at >= size:
            raise ValueError("unterminated value")
        tokens.take()
        which = nexts.index(at)
        if which == 0:
            pos = skip_string(data, at, tokens)
        else:
            depth += 1 if which in (1, 3) else -1
            pos = at + 1
            if depth == 0:
                return pos
        for index, mark in enumerate(marks):
            if nexts[index] < pos:
                nexts[index] = find(mark, pos)


def export_session(data: bytes) -> str | None:
    """OpenCode 导出（{"info": {...,"id": ...}, "messages": [...]}）里的会话 ID。

    只扫顶层：顶层必须是对象、最多 EXPORT_KEYS_MAX 个键、键不重复（重复时 opencode 导入认最后
    一个），只解析 info 那一段（不超过 OPENCODE_INFO_MAX）。不像样时返回 None。内存只多用 info
    那一段与几个键名。
    """
    try:
        tokens = Tokens()
        pos = skip_space(data, 0)
        if data[pos : pos + 1] != b"{":
            return None
        pos += 1
        keys: dict[str, tuple[int, int]] = {}
        while True:
            pos = skip_space(data, pos)
            if data[pos : pos + 1] == b"}":
                break
            if data[pos : pos + 1] != b'"' or len(keys) >= EXPORT_KEYS_MAX:
                return None
            end = skip_string(data, pos, tokens)
            if end - pos > 256:
                return None
            name = json.loads(data[pos:end])
            pos = skip_space(data, end)
            if data[pos : pos + 1] != b":":
                return None
            start = skip_space(data, pos + 1)
            pos = skip_value(data, start, tokens)
            if name in keys:
                return None
            keys[name] = (start, pos)
            pos = skip_space(data, pos)
            if data[pos : pos + 1] == b",":
                pos += 1
            elif data[pos : pos + 1] != b"}":
                return None
        if skip_space(data, pos + 1) != len(data) or "info" not in keys:
            return None
        start, end = keys["info"]
        if end - start > OPENCODE_INFO_MAX:
            return None
        header = json.loads(data[start:end])
    except JSON_ERRORS:
        return None
    value = header.get("id") if isinstance(header, dict) else None
    return value if isinstance(value, str) else None


# 真 CLI 找不到会话时 stderr 上的那一行（去掉颜色）与退出码：与驱动认的一样（见 relay-opencode 的
# canRebuildStaleSession，那里实测的是 `opencode run --session`；`opencode export` 是否同样措辞
# 本机无法实测）。对不上就当会话可能在，不恢复。
OPENCODE_MISSING = "Error: Session not found"
OPENCODE_MISSING_EXIT = 1
ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def missing_session(returncode: int, out: bytes, err: bytes, session: str = "") -> bool:
    """`opencode export` 的结果是不是确切的「没有这个会话」：退出码 1、stdout 为空、stderr
    （去掉颜色后）只有那一行——1.x 是「Error: Session not found」，2.x 的 `session export` 是
    「Session not found: <会话 ID>」（实测 2.4.0）。"""
    if returncode != OPENCODE_MISSING_EXIT or out.strip():
        return False
    text = ANSI.sub("", err.decode(errors="replace"))
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return lines == [OPENCODE_MISSING] or (
        bool(session) and lines == [f"Session not found: {session}"]
    )


def opencode_known(agent, session: str) -> bool | None:
    """本机 OpenCode 的数据库里有没有这个会话：跑一次 `opencode export`（输出落到守护进程的私有
    临时目录，只读开头几 KB）。有为 True，确切报找不到（见 missing_session）为 False，
    其余（超时、别的错误、措辞不同）为 None。"""
    from .seats import cli_env, opencode_command, opencode_generation

    command = ["session", "export"] if opencode_generation() >= 2 else ["export"]
    folder = tempfile.mkdtemp(prefix="coreman-probe-", dir=export_base(agent))
    try:
        out_path, err_path = Path(folder) / "out", Path(folder) / "err"
        with out_path.open("wb") as out, err_path.open("wb") as err:
            result = subprocess.run(
                opencode_command(*command, session),
                cwd=agent.home,
                env=cli_env(dict(os.environ)),
                stdin=subprocess.DEVNULL,
                stdout=out,
                stderr=err,
                timeout=PROBE_SECONDS,
            )
        with out_path.open("rb") as out, err_path.open("rb") as err:
            head = out.read(4096)
            said = err.read(4097)
        if result.returncode == 0 and head.lstrip().startswith(b"{"):
            return True
        if len(said) <= 4096 and missing_session(result.returncode, head, said, session):
            return False
        return None
    except (OSError, subprocess.SubprocessError):
        return None
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def read_intent(agent, sid: str, *, drop: bool = True) -> dict | None:
    """驱动会话目录里记的「Codex 恢复做到一半」；没有或不像样为 None（drop 时不像样的会被删掉，
    只查询的 status 不删）。"""
    try:
        fd = open_native(agent.sessions_dir, (sid, INTENT))
    except FileNotFoundError:
        return None
    except OSError:
        if drop:
            drop_intent(agent, sid)
        return None
    try:
        record = json.loads(read_upto(fd, 4096))
    except (OSError, *JSON_ERRORS):
        record = None
    finally:
        os.close(fd)
    if (
        not isinstance(record, dict)
        or not isinstance(record.get("thread"), str)
        or not isinstance(record.get("rollout"), str)
        or not isinstance(record.get("size"), int)
        or isinstance(record["size"], bool)
        or record["size"] <= 0
    ):
        if drop:
            drop_intent(agent, sid)
        return None
    return record


def write_intent(agent, sid: str, record: dict) -> None:
    parent = open_native_dir(agent.sessions_dir, (sid,), create=True)
    try:
        replace_file(parent, INTENT, json.dumps(record).encode())
    finally:
        os.close(parent)


def drop_intent(agent, sid: str) -> None:
    try:
        parent = open_native_dir(agent.sessions_dir, (sid,))
    except OSError:
        return
    try:
        unlink_quietly(parent, INTENT)
    except OSError:
        pass
    finally:
        os.close(parent)


def set_aside(agent, working_dir: str, sid: str) -> bool:
    """把本机这个会话的对话记录改名留底（`<名字>.diverged-<时间>`），驱动就续不上它、改用平台的
    续接文本开新会话：与「镜像过期、本机什么都没有」走同一条路。改了名返回 True。"""
    stamp = int(time.time())
    targets: list[tuple[Path, tuple[str, ...]]] = []
    try:
        if agent.provider == "codex":
            rollout = agent.codex_rollout(sid)
            if rollout is not None:
                base = agent.codex_sessions_dir()
                targets.append((base, rollout.relative_to(base).parts))
        elif agent.provider == "claude":
            for base in (
                agent.claude_project_dir(working_dir),
                agent.worktree_project_dir(working_dir, sid),
            ):
                targets.append((base, (f"{sid}.jsonl",)))
    except (OSError, ValueError, OperationError):
        return False
    moved = False
    for base, parts in targets:
        try:
            parent = open_native_dir(base, parts[:-1])
        except OSError:
            continue
        try:
            os.rename(
                parts[-1], f"{parts[-1]}.diverged-{stamp}", src_dir_fd=parent, dst_dir_fd=parent
            )
            moved = True
        except OSError:
            continue
        finally:
            os.close(parent)
    return moved


def restore(
    agent,
    working_dir: str,
    sid: str,
    *,
    has_fallback: bool = False,
    wait: float = RESTORE_WAIT,
    max_bytes: int = MAX_BYTES,
    root: Path | None = None,
    behind: bool = False,
) -> str:
    """开轮前：本机没有这个会话的原生文件、或比镜像短时，从镜像恢复。
    返回 none / restored / stale / diverged。

    - turn.open 是本实例留下的：本机上一轮之后还没镜像成，本机的原生文件才是最新的，不恢复。
    - 是别的实例留下的：那边可能正在镜像，等一小会儿（标记早已过了镜像时限的不等）。一直不消失
      就当镜像是旧的：本机什么都没有、平台又带了续接文本时不恢复（返回 stale，由驱动用文本开新
      会话，不悄悄丢掉最近几轮），其余情况恢复到清单为止（总比本机更旧的那份新）。

    镜像在员工写得到的目录里：清单与绑定只当作待核对的说法。只恢复这个 relay 会话自己的文件，
    本机已知属于别的会话的 thread / OpenCode 会话不碰；本机的对话记录只会被接长，不会被换成另一份；
    超过总量、个数上限或像稀疏文件的不恢复。先核对全部再动手，绑定最后装：中途失败时会话没有绑上
    半份状态（驱动退回文本续接）；Codex 恢复断在绑定之前的，下次据驱动会话目录里的记录补上绑定。
    任何问题都返回 none，不抛异常。max_bytes 同镜像的大小上限。root 同 mirror；behind 表示已知
    镜像缺了最近一轮，与一直没消失的 turn.open 同样处理。

    - diverged：本机有这个会话的对话记录，镜像是别的实例写的，却不是本机那份的接续（本机最后
      一轮没镜像成、别的实例又续了几轮）。什么都不写，由调用方决定用续接文本开新会话。
    """
    if not SUPPORTED or agent.provider not in PROVIDERS or not SESSION_ID.fullmatch(sid):
        return "none"
    try:
        folder = open_session(root or agent.workspace(working_dir), agent.provider, sid)
    except (OSError, OperationError):
        return "none"
    try:
        return restore_from(agent, working_dir, sid, folder, has_fallback, wait, max_bytes, behind)
    except (OSError, OperationError, *JSON_ERRORS) as exc:
        LOG.warning(
            "state mirror restore refused: provider=%s session=%s %s: %s",
            agent.provider,
            sid,
            type(exc).__name__,
            exc,
        )
        return "none"
    finally:
        os.close(folder)


def mark_info(folder: int) -> tuple[str | None, float]:
    """turn.open 记的实例（同 read_mark）与它最近一次被写的时间。"""
    try:
        fd = open_regular(folder, OPEN_MARK)
    except FileNotFoundError:
        return None, 0.0
    except OSError:
        # 读不了（链接、管道、目录）：时间取它自己的 mtime；连这个都取不到就当早已过期。
        try:
            return "", os.stat(OPEN_MARK, dir_fd=folder, follow_symlinks=False).st_mtime
        except OSError:
            return "", 0.0
    try:
        info = os.fstat(fd)
        if info.st_size > MARK_LIMIT:
            return "", info.st_mtime
        try:
            return read_upto(fd, MARK_LIMIT).decode(errors="replace").strip(), info.st_mtime
        except OSError:
            return "", info.st_mtime
    except OSError:
        return "", 0.0
    finally:
        os.close(fd)


def restore_from(
    agent, working_dir, sid, folder, has_fallback, wait, max_bytes, incomplete=False
) -> str:
    mark, stamp = mark_info(folder)
    if mark == agent.relay_id:
        return "none"
    # 只是轻量地睡一会儿再看：不持有别的会话这一轮要用的锁或描述符（只有本会话的目录描述符）。
    deadline = time.monotonic() + wait
    while mark is not None and time.time() - stamp < MARK_STALE and time.monotonic() < deadline:
        time.sleep(RESTORE_POLL)
        mark, stamp = mark_info(folder)
    manifest = read_manifest(folder)
    if (
        manifest is None
        or manifest.get("provider") != agent.provider
        or manifest.get("session") != sid
    ):
        return "none"
    items = manifest["files"]
    if len(items) > SESSION_ONE_FILES or sum(item["size"] for item in items) > max_bytes:
        raise Refused("会话状态镜像超过上限")
    if agent.provider in ("codex", "opencode") and agent.sessions_dir is None:
        return "none"
    # 镜像里的绑定：核对过的内容直接写到本机，不再从镜像里重新读（读完之后可能被改）。
    binding_name, binding, raw_binding = "", "", b""
    local: str | None = None
    if agent.provider == "codex":
        binding_name = "codex_thread.txt"
        binding, raw_binding = mirror_binding(folder, sid, binding_name, SESSION_ID)
    elif agent.provider == "opencode":
        binding_name = "opencode_session.txt"
        binding, raw_binding = mirror_binding(folder, sid, binding_name, OPENCODE_SESSION)
    if binding_name:
        local = local_binding(agent, sid, binding_name)
        conflict = binding_conflict(agent, sid, binding_name, binding, local)
        if conflict is not None:
            raise Refused(conflict)
        if (
            agent.provider == "opencode"
            and local == binding
            and manifest.get("writer") == agent.relay_id
        ):
            # 本机绑着同一个会话、镜像也是本实例写的：本机那份就是最新的，不再导入。镜像是别的实例
            # 写的（在那边续过几轮）就照常导入；归属已由本机一致的绑定认定，员工改 writer 至多让
            # 本员工自己的会话多导入一次。
            return "none"
    plan: list[Step] = []
    rollouts = []
    foreign = manifest.get("writer") != agent.relay_id
    diverged = False
    for item in items:
        area, rel, size = item["area"], item["path"], item["size"]
        parts = PurePosixPath(rel).parts
        if area == "codex":
            match = CODEX_ROLLOUT.fullmatch(rel)
            owned = bool(match) and match.group(1) == binding
            rollouts.append(rel)
        else:
            owned = bool(parts) and parts[:1] in ((sid,), (f"{sid}.jsonl",))
        if not owned:
            # 清单在员工写得到的目录里，不能凭它去动别的会话。
            raise Refused("镜像清单列了不属于这个会话的文件")
        if daemon_private(rel):
            # 守护进程自己的记录（如恢复中途的记录）只能由守护进程写，镜像不能带进来。
            raise Refused("镜像清单列了守护进程自己的文件")
        base, parts = native_base(agent, working_dir, area, rel)
        step = Step(area, parts, base, size, log=is_log(area, rel))
        if area == "relay" and rel == f"{sid}/{binding_name}":
            if len(raw_binding) != size:
                raise Refused("镜像里的会话绑定与清单不一致")
            # 装核对过的 ID 本身，不装读到的原始字节（两边去空白的规则不一样）。
            step.data = binding.encode()
        source = open_mirror_file(folder, area, parts)
        try:
            info = os.fstat(source)
            step.ident = (info.st_dev, info.st_ino)
            if info.st_size < size:
                raise Refused("会话状态镜像不完整")
            # 稀疏文件：几乎不占空间，却要往本机写满 size 字节。
            if size >= SPARSE_MIN and info.st_blocks * 512 * SPARSE_RATIO < size:
                raise Refused("会话状态镜像像是稀疏文件")
            if agent.provider == "opencode" and rel == f"{sid}/{OPENCODE_EXPORT}":
                if size > OPENCODE_EXPORT_MAX:
                    raise Refused("镜像里的 OpenCode 导出过大")
                step.data = pread_exact(source, size, 0)
                if export_session(step.data) != binding:
                    raise Refused("镜像里的 OpenCode 导出不是绑定的那个会话")
            local_fd = local_file(base, parts)
            if local_fd is not None:
                try:
                    step.length = os.fstat(local_fd).st_size
                    if step.log:
                        common = min(step.length, size)
                        if not same_prefix(source, local_fd, common):
                            if not foreign:
                                raise Refused("会话状态镜像与本机的对话记录对不上")
                            # 别的实例写的镜像不是本机那份的接续：两边各续了几轮。
                            diverged = True
                        if step.length >= size:
                            step.needed = False
                        else:
                            step.local = step.length
                finally:
                    os.close(local_fd)
            step.exists = local_fd is not None
        finally:
            os.close(source)
        plan.append(step)
    if len(rollouts) > 1:
        raise Refused("镜像清单列了多份 rollout")
    if agent.provider == "codex":
        # 这个 thread 在本机别处已有 rollout：那是别的东西的，不碰。
        base = agent.codex_sessions_dir()
        for path in base.glob(f"*/*/*/rollout-*-{binding}.jsonl"):
            if path.relative_to(base).as_posix() not in rollouts:
                raise Refused("这个 thread 在本机已有别的记录")
    if diverged:
        return "diverged"
    logs = [step for step in plan if step.log]
    if agent.provider == "opencode":
        # OpenCode 没有可比大小的原生文件：走到这里就是本机没有绑定，或镜像是别的实例写的，算落后。
        behind = True
        empty = local is None
    else:
        behind = any(step.needed for step in logs)
        empty = not any(step.exists for step in logs)
    bind = next((step for step in plan if step.parts[-1] == binding_name), None)
    if agent.provider == "codex" and local is not None:
        # 绑定已在：之前留下的记录（写完绑定、删记录之前断的）没用了。
        drop_intent(agent, sid)
    elif agent.provider == "codex":
        intent = read_intent(agent, sid)
        rollout = next((step for step in plan if step.area == "codex"), None)
        rollout_rel = None if rollout is None else "/".join(rollout.parts)
        ours = own_intent(intent, binding, rollout_rel, bind is not None)
        if intent is not None:
            if (
                ours
                and not behind
                and rollout is not None
                and rollout.exists
                and rollout.length >= intent["size"]
            ):
                # 上次装完 rollout、没来得及写绑定：补上绑定。
                install_data(bind)
                drop_intent(agent, sid)
                return "restored"
            # 接着恢复的话下面会重新写一份。
            drop_intent(agent, sid)
        if unclaimed_rollout(
            rollout is not None and rollout.exists, intent, binding, rollout_rel, bind is not None
        ):
            raise Refused("这个 thread 在本机已有记录，却没有绑定")
    if not plan or not behind:
        return "none"
    if (mark is not None or incomplete) and has_fallback and empty:
        return "stale"
    if agent.provider == "opencode" and local is None:
        # 本机还没绑这个会话：OpenCode 的数据库里已有同 ID 的会话（没有哪个 relay 会话绑着它，
        # 如换过绑定留下的、节点主人自己的），导入会把镜像的内容并进去。探不出来也不恢复。
        known = opencode_known(agent, binding)
        if known is not False:
            raise Refused("这个 OpenCode 会话在本机已有，或探不出来")
    if agent.provider == "codex" and local is None and bind is not None:
        rollout = next((step for step in plan if step.area == "codex"), None)
        if rollout is not None:
            write_intent(
                agent,
                sid,
                {"thread": binding, "rollout": "/".join(rollout.parts), "size": rollout.size},
            )
    # 对话记录先装，驱动会话目录里的文件随后，绑定最后。整份的文件（不是对话记录）只在这一轮
    # 确实要恢复对话记录（本机没有或落后）时才装，装就整份替换本机那份。
    for step in sorted(
        plan,
        key=lambda step: (
            0 if step.log else 1 + (step.parts[-1] == binding_name),
            step.parts,
        ),
    ):
        if not step.needed:
            continue
        if step.data is not None:
            install_data(step)
        else:
            install(folder, step)
    if agent.provider == "codex":
        drop_intent(agent, sid)
    return "restored"


# ---- 换机复制 ----


def transfer_candidates(
    folder: int, provider: str, sid: str
) -> tuple[list[tuple[str, tuple[str, ...]]], dict, bytes] | None:
    """一个会话镜像里随换机带的文件（相对 `.coreman-state/` 的名字，逐级目录）：清单与它列的
    原生文件副本；连同核对过的清单与它的原文一起返回，这个会话的挑选只用这一份（清单只读一次）。
    镜像不完整（没有像样的清单、有 turn.open、清单对不上这个会话）或有不能带的名字
    （打包与导入会拒绝的）时返回 None。"""
    try:
        os.stat(OPEN_MARK, dir_fd=folder, follow_symlinks=False)
        return None
    except FileNotFoundError:
        pass
    except OSError:
        return None
    checked = read_manifest_bytes(folder)
    if checked is None:
        return None
    manifest, raw = checked
    if manifest.get("provider") != provider or manifest.get("session") != sid:
        return None
    names = [(MANIFEST,)]
    for item in manifest["files"]:
        parts = PurePosixPath(item["path"]).parts
        if not parts or str(PurePosixPath(item["path"])) != item["path"] or ".." in parts:
            return None
        names.append((FILES, item["area"], *parts))
    found = []
    for parts in names:
        rel = "/".join((STATE_DIR, provider, sid, *parts))
        try:
            rel.encode("utf-8")
        except UnicodeEncodeError:
            return None
        if (
            any(ord(c) < 32 or ord(c) == 127 or c == "\\" for c in rel)
            or forbidden(rel, transfer=True, state=True)
            or secret_name(rel)
        ):
            return None
        found.append((rel, parts))
    rels = {rel for rel, _parts in found}
    if len(rels) != len(found) or any(
        str(parent) in rels for rel in rels for parent in PurePosixPath(rel).parents
    ):
        return None
    return found, manifest, raw


def candidate_fd(folder: int, parts) -> int | None:
    """会话镜像里一个随换机带的文件，按目录描述符逐级打开：必须是本用户、没有别的硬链接的普通文件；
    不行返回 None。换机的挑选与 `status` 共用这一条规则。"""
    try:
        parent = open_dirs(folder, parts[:-1])
    except OSError:
        return None
    try:
        fd = open_regular(parent, parts[-1])
    except OSError:
        return None
    finally:
        os.close(parent)
    try:
        if owned_file(fd):
            return fd
    except OSError:
        pass
    os.close(fd)
    return None


def listed_sizes(manifest: dict) -> dict:
    """清单列的原生文件副本在会话镜像里的名字（逐级目录）与大小：副本不能比这短。"""
    return {
        (FILES, item["area"], *PurePosixPath(item["path"]).parts): item["size"]
        for item in manifest["files"]
    }


def transferable(folder: int, provider: str, sid: str) -> bool:
    """这个会话的镜像换机时会不会被带走：transfer_files 对一个会话的挑选，只看描述符属性
    （不读内容、不算哈希）。"""
    checked = transfer_candidates(folder, provider, sid)
    if checked is None:
        return False
    listed, manifest, _raw = checked
    minimum = listed_sizes(manifest)
    for _rel, parts in listed:
        fd = candidate_fd(folder, parts)
        if fd is None:
            return False
        try:
            if os.fstat(fd).st_size < minimum.get(parts, 0):
                return False
        except OSError:
            return False
        finally:
            os.close(fd)
    return True


def transfer_files(
    workspace: Path, max_files: int, max_total: int, deadline: float | None = None
) -> tuple[list[dict], int] | None:
    """换机时随工作目录带走的镜像文件：（清单项，总字节数）；带不下（超过文件数、总量上限或
    deadline）返回 None。没有镜像目录、平台不支持时是空清单。

    只带真正的镜像内容：顶层的 `.gitignore`，和每个完整会话镜像（见 transfer_candidates）的清单
    与它列的文件；别的名字（员工写得到这个目录）一律不带。每个文件按目录描述符打开：链接、管道、
    设备、别处还有硬链接的文件、不是本用户的文件、比清单列的短的文件，都使整个会话不带。哈希与大小来自
    打开的描述符本身。deadline 是 now()（即 time.monotonic()）的时刻。
    """
    if not SUPPORTED:
        return [], 0
    try:
        state = open_state(workspace)
    except OSError:
        return [], 0
    entries: list[dict] = []
    total = 0

    def take(
        folder: int, parts, rel: str, minimum: int = 0, expect: str | None = None
    ) -> dict | None:
        """folder 下的一个文件的清单项；不能带（或给了 expect、读到的内容哈希不是它）返回 None；
        超过总量上限或 deadline 抛 Expired。"""
        nonlocal total
        fd = candidate_fd(folder, parts)
        if fd is None:
            return None
        try:
            digest = hashlib.sha256()
            size = 0
            while chunk := os.read(fd, COPY_CHUNK):
                if deadline is not None and now() > deadline:
                    raise Expired
                digest.update(chunk)
                size += len(chunk)
                if total + size > max_total:
                    raise Expired
            mode = stat.S_IMODE(os.fstat(fd).st_mode) & 0o777
        except OSError:
            return None
        finally:
            os.close(fd)
        if size < minimum or (expect is not None and digest.hexdigest() != expect):
            return None
        total += size
        return {"path": rel, "size": size, "hash": digest.hexdigest(), "mode": mode}

    try:
        top = take(state, (".gitignore",), f"{STATE_DIR}/.gitignore")
        if top is not None:
            entries.append(top)
        for provider in PROVIDERS:
            try:
                backend = open_dirs(state, (provider,))
                names = sorted(
                    entry.name
                    for entry in os.scandir(backend)
                    if SESSION_ID.fullmatch(entry.name) and entry.is_dir(follow_symlinks=False)
                )
            except OSError:
                continue
            try:
                for sid in names:
                    if deadline is not None and now() > deadline:
                        raise Expired
                    try:
                        folder, _created = open_dir(backend, sid)
                    except OSError:
                        continue
                    try:
                        checked = transfer_candidates(folder, provider, sid)
                        if checked is None:
                            continue
                        listed, manifest, raw = checked
                        mark, before = len(entries), total
                        minimum = listed_sizes(manifest)
                        # 带走的清单必须就是上面核对过的那一份：中途被换掉就整个会话不带。
                        expect = {(MANIFEST,): hashlib.sha256(raw).hexdigest()}
                        for rel, parts in listed:
                            entry = take(
                                folder, parts, rel, minimum.get(parts, 0), expect.get(parts)
                            )
                            if entry is None:
                                del entries[mark:]
                                total = before
                                break
                            entries.append(entry)
                            if len(entries) > max_files:
                                raise Expired
                    finally:
                        os.close(folder)
            finally:
                os.close(backend)
    except Expired:
        return None
    finally:
        os.close(state)
    return entries, total


def open_transfer_file(workspace: Path, rel: str):
    """打包时读镜像里的一个文件（路径形如 `.coreman-state/...`）：按目录描述符逐级打开，
    不跟随链接，必须是本用户、没有别的硬链接的普通文件。出错抛 OSError。"""
    parts = PurePosixPath(rel).parts
    if not SUPPORTED or len(parts) < 2 or parts[0] != STATE_DIR or len(parts) > MAX_DEPTH + 2:
        raise Refused("镜像路径无效")
    state = open_state(workspace)
    try:
        folder = open_dirs(state, parts[1:-1])
    finally:
        os.close(state)
    try:
        fd = open_regular(folder, parts[-1])
    finally:
        os.close(folder)
    try:
        if not owned_file(fd):
            raise Refused("镜像里的文件不是本用户的普通文件")
        return os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise


# ---- 查询与清理 ----


def status(agent, working_dir: str, sids: list[str], root: Path | None = None) -> dict:
    """这些会话的镜像情况。会话列表不像样（不是列表、超过 500 个、有不是 uuid 的）时两项都为空。

    available：这个目录里有完整的镜像（有清单、没有未落好的一轮），并且在这里恢复会被接受或用不着
    恢复：恢复会以归属为由拒绝的（镜像里的绑定与本机的冲突、Codex 本机已有这个 thread 来历不明的
    rollout）两项都不报，平台照旧逐个搬它。
    current：在此之上，镜像与本机的原生文件一致、镜像文件本身也完好（换机时会被带走），换走时不用再
    逐个搬会话文件；本机没有这个会话的原生文件时，完好的镜像就算 current。OpenCode 的会话从不算
    current。available 只看清单与 turn.open：它不代表镜像文件完好，平台只据 current 行事（目标节点的
    available 用来确认它打得开这份镜像）。
    """
    current: list[str] = []
    available: list[str] = []
    result = {"current": current, "available": available}
    if (
        not SUPPORTED
        or agent.provider not in PROVIDERS
        or not isinstance(sids, list)
        or len(sids) > 500
        or any(not isinstance(sid, str) or not SESSION_ID.fullmatch(sid) for sid in sids)
    ):
        return result
    try:
        workspace = root or agent.workspace(working_dir)
    except (OSError, OperationError):
        return result
    # 别的会话的绑定每次查询只扫一遍；扫不了时恢复也会拒绝，一个都不报。
    try:
        bindings = (
            local_bindings(agent, BINDINGS[agent.provider][0])
            if agent.provider in BINDINGS and agent.sessions_dir is not None
            else None
        )
    except OSError:
        return result
    for sid in sids:
        try:
            folder = open_session(workspace, agent.provider, sid)
        except OSError:
            continue
        try:
            manifest = read_manifest(folder)
            mark = read_mark(folder)
            intact = transferable(folder, agent.provider, sid)
            refused = (
                manifest is not None
                and bindings is not None
                and refused_here(agent, working_dir, sid, folder, manifest, bindings)
            )
        finally:
            os.close(folder)
        if (
            manifest is None
            or mark is not None
            or manifest.get("provider") != agent.provider
            or manifest.get("session") != sid
            or refused
        ):
            continue
        available.append(sid)
        if agent.provider == "opencode":
            # OpenCode 本机只有一个定长的绑定文件，比不出镜像是不是最后一轮之后的：这一版不跳过，
            # 换机时照旧逐个搬（镜像照样随文件走，搬完绑定后用得上）。
            continue
        try:
            found = agent.session_files(working_dir, sid, with_worktree=True, export=False)
            if found is None:
                # 本机没有这个会话：完好的镜像就是这里唯一、也是最新的一份（如经镜像换过来、
                # 还没聊过一轮），再换走时照样不用逐个搬。
                if intact:
                    current.append(sid)
                continue
            bases, candidates = found
            native = {}
            for area, path in candidates:
                if area == "relay" and path.name == OPENCODE_EXPORT:
                    continue
                rel = path.relative_to(bases[area]).as_posix()
                if daemon_private(rel):
                    continue
                # 大小经逐级打开的描述符取：不跟随链接。
                fd = open_native(bases[area], PurePosixPath(rel).parts)
                try:
                    native[(area, rel)] = os.fstat(fd).st_size
                finally:
                    os.close(fd)
        except (OSError, ValueError, OperationError):
            continue
        listed = {
            (item["area"], item["path"]): item["size"]
            for item in manifest["files"]
            if not (item["area"] == "relay" and item["path"].endswith("/" + OPENCODE_EXPORT))
        }
        if intact and native == listed:
            current.append(sid)
    return result


BINDINGS = {
    "codex": ("codex_thread.txt", SESSION_ID),
    "opencode": ("opencode_session.txt", OPENCODE_SESSION),
}


def refused_here(agent, working_dir: str, sid: str, folder: int, manifest: dict, bindings) -> bool:
    """在这里恢复会以归属为由被拒绝（与 restore_from 用同样的判断）：镜像里的绑定不像样、与本机
    已知的冲突，或 Codex 本机已有这个 thread 的来历不明的 rollout。只做几次打开与小读取。"""
    if agent.provider not in BINDINGS:
        return False
    name, pattern = BINDINGS[agent.provider]
    try:
        binding, _raw = mirror_binding(folder, sid, name, pattern)
    except (OSError, ValueError):
        return True
    local = local_binding(agent, sid, name)
    if binding_conflict(agent, sid, name, binding, local, bindings) is not None:
        return True
    if agent.provider != "codex" or local is not None:
        return False
    rollouts = [item["path"] for item in manifest["files"] if item["area"] == "codex"]
    if len(rollouts) != 1:
        return False
    lists_binding = any(
        item["area"] == "relay" and item["path"] == f"{sid}/{name}" for item in manifest["files"]
    )
    try:
        base, parts = native_base(agent, working_dir, "codex", rollouts[0])
        fd = local_file(base, parts)
    except (OSError, OperationError, ValueError):
        return True
    if fd is not None:
        os.close(fd)
    return unclaimed_rollout(
        fd is not None, read_intent(agent, sid, drop=False), binding, "/".join(parts), lists_binding
    )


def idle_since(folder: int) -> float:
    """镜像目录最近一次被动过的时间：目录本身、清单、turn.open 里最晚的那个。"""
    stamps = [os.fstat(folder).st_mtime]
    for name in (MANIFEST, OPEN_MARK):
        try:
            stamps.append(os.stat(name, dir_fd=folder, follow_symlinks=False).st_mtime)
        except FileNotFoundError:
            continue
    return max(stamps)


def prune(workspace: Path, ttl_hours: int, now: float | None = None) -> int:
    """删掉闲置超过会话有效期的镜像：平台那边这些会话早已换新，留着只占地方。返回删了几个。

    一次最多走 ENTRY_LIMIT 项、PRUNE_SECONDS 秒（目录员工写得到，可能塞满了东西）：到了就停，
    下次接着删。
    """
    if not SUPPORTED:
        return 0
    cutoff = (time.time() if now is None else now) - ttl_hours * 3600
    budget = Budget(time.monotonic() + PRUNE_SECONDS)
    try:
        state = open_state(workspace)
    except OSError:
        return 0
    removed = 0
    try:
        for provider in PROVIDERS:
            try:
                backend = open_dirs(state, (provider,))
            except OSError:
                continue
            try:
                for entry in scan(backend):
                    budget.tick()
                    try:
                        if not SESSION_ID.fullmatch(entry.name) or not entry.is_dir(
                            follow_symlinks=False
                        ):
                            continue
                        folder, _created = open_dir(backend, entry.name)
                        try:
                            if idle_since(folder) >= cutoff:
                                continue
                            remove_session(backend, entry.name, budget, folder)
                        finally:
                            os.close(folder)
                        removed += 1
                    except OSError:
                        continue
            except OSError:
                continue
            finally:
                os.close(backend)
    except Unfinished:
        pass
    finally:
        os.close(state)
    return removed


@dataclass
class Turn:
    """一轮要镜像的对话：开轮时登记，响应发完后排队镜像。"""

    provider: str
    working_dir: str
    session_id: str
    ttl_hours: int = DEFAULT_TTL_HOURS
    # 开轮前的准备（恢复、写 turn.open）做成了：只有这样的一轮结束后才镜像，也才告诉平台。
    marked: bool = False
    # 平台带来的存储参数（见 session_state.Spec）；None 表示照旧镜像在工作目录里。
    store: session_state.Spec | None = None
    # 已记进 marked_inflight（见 MirrorQueue）：写 turn.open 之前先记上，写不成再撤掉。
    counted: bool = False

    @property
    def key(self) -> tuple[str, str, str]:
        return (self.provider, self.working_dir, self.session_id)


class MirrorQueue:
    """守护进程里排队做镜像的地方：一轮的响应发完之后才镜像，一次只做一个，不占这一轮的槽位。

    第一次有带 state_mirror 的请求结束时才起线程；平台没开时这里不起线程、不碰磁盘。
    """

    def __init__(
        self,
        agents: dict,
        max_bytes: object = None,
        enabled: Callable[[str], bool] = lambda provider: True,
        data_dir: Path | None = None,
    ) -> None:
        self.agents = agents
        # 会话状态存对象存储时，本机那份放在这下面（见 session_state）。
        self.data_dir = data_dir
        # 各会话已结束的轮里最大的轮次：几轮并着跑时，最后排镜像的不一定是最晚开的那轮。
        self.finished: dict[tuple[str, str, str], int] = {}
        # 这个后端上本节点参与镜像吗（守护进程按配置、平台与实例类型判断，与能力位同一个判断）。
        self.enabled = enabled
        valid = isinstance(max_bytes, int) and not isinstance(max_bytes, bool) and max_bytes > 0
        self.max_bytes = max_bytes if valid else MAX_BYTES
        self.jobs: queue.SimpleQueue[Turn] = queue.SimpleQueue()
        self.lock = threading.Condition()
        # 各工作目录里在跑的轮数加上排着或正在做的镜像数（见 wait_idle）。
        self.active: dict[str, int] = {}
        # 同一会话（后端、工作目录、会话标识）的状态，都在 lock 下读写：写了 turn.open、还在跑的
        # 轮数（准备没成功的轮不算：它没写标记，也不会排镜像）、自上次镜像拿走之后有没有新结束的
        # 轮、有没有已排上的镜像、正在做的镜像。
        self.marked_inflight: dict[tuple[str, str, str], int] = {}
        self.dirty: set[tuple[str, str, str]] = set()
        self.queued: set[tuple[str, str, str]] = set()
        self.running: set[tuple[str, str, str]] = set()
        # 超过大小上限的会话：之后不再试，也不再告诉平台它有镜像。
        self.oversized: set[tuple[str, str]] = set()
        self.pruned: dict[str, float] = {}
        self.thread: threading.Thread | None = None

    def admit(self, provider: str, working_dir: object, session_id: object, spec: object):
        """这一轮要不要镜像；要就登记并返回 Turn（之后必须交给 finish），否则返回 None。

        在事件循环里调，不碰磁盘。spec 是请求里的 state_mirror，认不出就当没带。
        """
        if (
            not isinstance(spec, dict)
            or not self.enabled(provider)
            or provider not in PROVIDERS
            or provider not in self.agents
            or not isinstance(working_dir, str)
            or not working_dir
            or not isinstance(session_id, str)
            or not SESSION_ID.fullmatch(session_id)
            or (provider, session_id) in self.oversized
        ):
            return None
        ttl = spec.get("ttl_hours")
        valid = isinstance(ttl, int) and not isinstance(ttl, bool) and 1 <= ttl <= 720
        turn = Turn(provider, working_dir, session_id, ttl if valid else DEFAULT_TTL_HOURS)
        if self.data_dir is not None:
            turn.store = session_state.parse(spec.get("store"))
        with self.lock:
            self.active[working_dir] = self.active.get(working_dir, 0) + 1
        return turn

    def prepare(self, turn: Turn, *, restore_first: bool = True, has_fallback: bool = False):
        """开轮前（在线程里调）：先从镜像恢复，再记下这一轮开始了。出错只记日志，这一轮不镜像。"""
        agent = self.agents[turn.provider]
        try:
            root = self.root(turn)
            if restore_first:
                outcome = self.bring_back(agent, turn, root, has_fallback)
                if outcome == "diverged":
                    # 本机那份与别的实例续过的镜像对不上：有续接文本时与「镜像过期」同一条路，
                    # 本机那份改名留底，驱动续不上原会话，用续接文本开新会话；没有就续本机那份。
                    aside = has_fallback and set_aside(agent, turn.working_dir, turn.session_id)
                    LOG.warning(
                        "state mirror diverged: provider=%s session=%s %s",
                        turn.provider,
                        turn.session_id,
                        "local session set aside, starting from the text continuation"
                        if aside
                        else "resuming the local session",
                    )
                elif outcome != "none":
                    LOG.info(
                        "state mirror %s: provider=%s session=%s",
                        outcome,
                        turn.provider,
                        turn.session_id,
                    )
            # 先记上再写标记：镜像做完时据此知道有一轮的标记要留着，不会在两步之间漏掉。
            with self.lock:
                turn.counted = True
                self.marked_inflight[turn.key] = self.marked_inflight.get(turn.key, 0) + 1
            turn.marked = mark_open(agent, turn.working_dir, turn.session_id, root)
        except Exception as exc:  # noqa: BLE001 镜像出任何问题都不能拦住这一轮
            LOG.warning(
                "state mirror unavailable: provider=%s session=%s %s",
                turn.provider,
                turn.session_id,
                type(exc).__name__,
            )
        finally:
            if turn.counted and not turn.marked:
                with self.lock:
                    self.uncount(turn)

    def root(self, turn: Turn) -> Path | None:
        """镜像放在哪个目录下；None 表示工作目录。"""
        if turn.store is None or self.data_dir is None:
            return None
        workspace = self.agents[turn.provider].workspace(turn.working_dir)
        return session_state.directory(self.data_dir, workspace, create=True)

    def bring_back(self, agent, turn: Turn, root: Path | None, has_fallback: bool) -> str:
        """开轮前恢复；存对象存储时，本机那份不是最新的先取回来。"""
        options = {"has_fallback": has_fallback, "max_bytes": self.max_bytes}
        store = turn.store
        if store is None or root is None or not store.generation:
            # 没存过（刚从工作目录里的镜像换成存对象存储也是）：看工作目录里有没有。
            return restore(agent, turn.working_dir, turn.session_id, **options)
        if not session_state.pull(agent, root, turn.session_id, store, self.max_bytes):
            # 取不到，本机原有的那份又比存着的旧：不能悄悄接着旧的续。
            return "diverged"
        return restore(
            agent,
            turn.working_dir,
            turn.session_id,
            root=root,
            behind=not store.latest,
            **options,
        )

    def uncount(self, turn: Turn) -> None:
        """（持有 lock 时调）这一轮不再算写了标记的进行中轮次。"""
        if not turn.counted:
            return
        turn.counted = False
        left = self.marked_inflight.get(turn.key, 1) - 1
        if left > 0:
            self.marked_inflight[turn.key] = left
        else:
            self.marked_inflight.pop(turn.key, None)

    def release(self, working_dir: str) -> None:
        """（持有 lock 时调）一份占用结束：轮结束，或镜像做完、被跳过。"""
        left = self.active.get(working_dir, 1) - 1
        if left > 0:
            self.active[working_dir] = left
        else:
            self.active.pop(working_dir, None)
        self.lock.notify_all()

    def finish(self, turn: Turn) -> None:
        """这一轮的响应已经发完（或已失败、被取消）：排队镜像，不等它。

        同一会话最多排一个镜像：这一轮之后还有同会话的轮在跑，就由最后结束的那一轮来排
        （turn.open 一直留着，直到一次在所有已结束的轮之后开始、期间没有轮在跑的镜像撤掉它）。
        """
        with self.lock:
            key = turn.key
            self.uncount(turn)
            if turn.marked:
                self.dirty.add(key)
                if turn.store is not None:
                    self.finished[key] = max(self.finished.get(key, 0), turn.store.turn)
            if key in self.dirty and key not in self.queued and key not in self.marked_inflight:
                self.queued.add(key)
                # 这份镜像自己占一份，直到做完或被跳过。
                self.active[turn.working_dir] = self.active.get(turn.working_dir, 0) + 1
                self.jobs.put(turn)
                if self.thread is None or not self.thread.is_alive():
                    self.thread = threading.Thread(
                        target=self.run, daemon=True, name="coreman-state-mirror"
                    )
                    self.thread.start()
            self.release(turn.working_dir)

    def run(self) -> None:
        while True:
            turn = self.jobs.get()
            key = turn.key
            with self.lock:
                self.queued.discard(key)
                # 没写标记的轮不影响清单是否有效，不拦着镜像。
                skip = key in self.marked_inflight
                if not skip:
                    self.dirty.discard(key)
                    self.running.add(key)
            try:
                # 又有同会话的轮在跑：不做，那一轮结束时会再排；它写的 turn.open 留着。
                if not skip:
                    self.mirror_one(turn)
            except Exception as exc:  # noqa: BLE001 镜像失败只记日志
                LOG.warning(
                    "state mirror failed: provider=%s session=%s %s",
                    turn.provider,
                    turn.session_id,
                    type(exc).__name__,
                )
            finally:
                with self.lock:
                    # 做的时候有写了标记的轮开始、或开始又结束了（dirty：还排着镜像）：
                    # 这次镜像撤掉了它们的 turn.open，补写回去，直到覆盖它们的那次镜像做完。
                    restart = not skip and (key in self.marked_inflight or key in self.dirty)
                if restart:
                    self.remark(turn)
                with self.lock:
                    # running 到补写之后才清：测试与等待者据此知道这个会话的后续步骤做完了。
                    self.running.discard(key)
                    self.release(turn.working_dir)

    def remark(self, turn: Turn) -> None:
        try:
            mark_open(
                self.agents[turn.provider], turn.working_dir, turn.session_id, self.root(turn)
            )
        except Exception as exc:  # noqa: BLE001 补写失败只记日志，标记的过期时限兜底
            LOG.warning(
                "state mirror mark failed: provider=%s session=%s %s",
                turn.provider,
                turn.session_id,
                type(exc).__name__,
            )

    def mirror_one(self, turn: Turn) -> None:
        agent = self.agents[turn.provider]
        started = time.monotonic()
        root = self.root(turn)
        with self.lock:
            covered = self.finished.pop(turn.key, 0)
        outcome = mirror(
            agent, turn.working_dir, turn.session_id, max_bytes=self.max_bytes, root=root
        )
        if outcome == "mirrored" and turn.store is not None and root is not None:
            session_state.push(agent, root, turn.session_id, turn.store, covered, turn.ttl_hours)
        if outcome == "oversized":
            self.oversized.add((turn.provider, turn.session_id))
        # 每次镜像记一行结果与耗时：上线前核对大会话的镜像开销就看它。
        LOG.log(
            logging.INFO if outcome in ("mirrored", "absent") else logging.WARNING,
            "state mirror %s: provider=%s session=%s seconds=%.2f",
            outcome,
            turn.provider,
            turn.session_id,
            time.monotonic() - started,
        )
        last = self.pruned.get(turn.working_dir)
        if last is None or time.monotonic() - last >= PRUNE_EVERY:
            self.pruned[turn.working_dir] = time.monotonic()
            prune(agent.workspace(turn.working_dir), turn.ttl_hours)
            if root is not None:
                prune(root, turn.ttl_hours)

    def busy(self) -> bool:
        """还有没做完的镜像。"""
        with self.lock:
            return any(self.active.values())

    def wait_idle(self, working_dir: str, timeout: float) -> bool:
        """等这个工作目录里已经开轮的镜像都做完；超时返回 False。"""
        with self.lock:
            return self.lock.wait_for(lambda: not self.active.get(working_dir), timeout)
