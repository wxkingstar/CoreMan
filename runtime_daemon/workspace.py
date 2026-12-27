"""Bounded workspace administration over the authenticated daemon channel."""

from __future__ import annotations

import base64
import contextlib
import errno
import hashlib
import io
import json
import logging
import os
import re
import secrets
import shutil
import sqlite3
import stat
import subprocess
import tarfile
import tempfile
import threading
import time
from pathlib import Path, PurePosixPath
from urllib.parse import urlsplit

LOG = logging.getLogger("coreman-runtime")
# worktree 两头的记录（一行路径）最多读这么多。
WORKTREE_RECORD_LIMIT = 64 * 1024
WORKTREE_DEPTH = 100
# 查看源目录的 Git 配置时最多读这么多（正常的不过几 KB）；更大的、不是普通文件的当作配置无效。
GIT_CONFIG_LIMIT = 1024 * 1024
# 查看状态与改动时不进子模块、嵌套仓库：它们各有一份没核对过的配置。指向的提交变了仍然看得到。
SKIP_SUBMODULES = "--ignore-submodules=dirty"
# 换机分块：平台按两端 ping 报的 workspace_chunk 取小，旧平台仍按 256KB 读写。
CHUNK = 2 * 1024 * 1024
MAX_TEXT = 1024 * 1024
MAX_TOTAL = 4 * 1024**3
MAX_FILES = 50000
# 未推送提交随描述内联传过去；超过这个大小就整仓复制。
BUNDLE_LIMIT = 8 * 1024 * 1024
# 整包换机：源节点把清单里的文件打成一个 gzip 压缩的 tar 按块传，目标节点收齐后校验再解开。
# 压缩级别取 1：瓶颈是逐块经平台中转，压得更小不如打得更快。
PACK_NAME = "pack.tar.gz"
PACK_LEVEL = 1
# 打包途中变了的文件重取一份，用这个前缀的名字追加在包尾（`.coreman-` 开头的不会出现在清单里）。
REFRESHED_PREFIX = ".coreman-refreshed/"
# 重取时文件正在被写：隔一会儿再读，最多读这么多次。
REFRESH_ATTEMPTS = 5
REFRESH_WAIT = 0.5
SOURCE_CHANGED = "源文件在复制时发生变化，请重试"
# 压缩包可能比原文件略大（不可压缩的内容加每个文件 512 字节的 tar 头）。
PACK_LIMIT = MAX_TOTAL + MAX_FILES * 1024 + CHUNK
# 局域网直连（同一网络区的两台节点，压缩包不经平台中转）放宽的上限：清单仍经平台下发，
# 20 万条约 40MB，在控制通道单次请求的上限之内。
DIRECT_MAX_FILES = 200000
DIRECT_MAX_TOTAL = 32 * 1024**3
DIRECT_PACK_LIMIT = DIRECT_MAX_TOTAL + DIRECT_MAX_FILES * 1024 + CHUNK
# 换机暂存目录超过这个时长还在，一定是中断的迁移留下的（单次迁移最长 30 分钟）。
STALE_STAGE = 6 * 3600
# 哈希缓存的条数上限。增量同步两遍之间靠它免去重算，按直连的文件数上限放宽。
DIGEST_LIMIT = 20000
DELTA_DIGEST_LIMIT = 250000
SHA = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
PROBE_TOKEN = re.compile(r"[0-9a-f]{32}")
MARKER = ".coreman-workspace.json"
# 员工记忆：Claude 与 Codex 共用；`.coreman-` 前缀让文件管理看不到、换机复制不带（经平台库部署）。
MEMORY_DIR = ".coreman-memory"
# 会话状态镜像（见 state_mirror.py）：每个 relay 会话的原生文件在工作目录里留的一份副本。
STATE_DIR = ".coreman-state"
# 开发模式的 worktree（worktree.py 的 DIRECTORY；那边会反向导入本模块，这里不 import）。
# 平时换机复制不带，增量同步（delta）时带上，目标节点再用 git worktree repair 改成新路径。
WORKTREES_DIR = ".coreman-worktrees"
# 增量同步时干净的 worktree 只带 `.git`，在它的元数据目录（<主仓库>/.git/worktrees/<名字>）里
# 留这个文件记下 HEAD；目标节点下次用到它时按 HEAD 检出回来（worktree.restore_skipped）。
REBUILD_MARK = "coreman-rebuild"
# 会话 worktree 最近一次使用的时间（worktree.mark_used），同样放在它的元数据目录里随 `.git` 走。
USED_MARK = "coreman-used"
# 多仓库工作区里仓库所在的最深层级（worktree.NESTED_DEPTH 用的也是它）。
WORKTREES_DEPTH = 2
EXCLUDED = {
    ".git",
    ".ssh",
    ".aws",
    ".config",
    ".cache",
    "node_modules",
    "__pycache__",
    ".venv",
    "venv",
    ".codex",
    MARKER,
}
# 依赖目录的名字（与 envsync.DEPENDENCY_DIRS 一致）。平时都不随换机走；增量同步时平台点名的
# 那几个原样带走（请求里的 carry）。
DEPENDENCY_NAMES = ("node_modules", ".venv", "venv")
# 能重新生成的构建缓存目录的名字：整个被所在的 Git 仓库忽略时不随换机走（见
# Workspace.build_cache）。清理闲置检出时删的也是这些（housekeeping.CACHE_DIRS）。
BUILD_CACHE_NAMES = frozenset(
    {
        ".pnpm-store",
        ".next",
        ".nuxt",
        ".turbo",
        ".svelte-kit",
        ".parcel-cache",
        ".vite",
        ".gradle",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        "build",
        "dist",
        "out",
        "target",
        "coverage",
    }
)
# 一个 Python 虚拟环境的目录顶层只有这些名字（venv、virtualenv、uv 建的；装过 Jupyter 的多出
# share、etc）。
VENV_NAMES = frozenset(
    {
        "pyvenv.cfg",
        "bin",
        "lib",
        "lib64",
        "include",
        "share",
        "etc",
        ".gitignore",
        ".lock",
        "CACHEDIR.TAG",
    }
)


def virtualenv(names):
    """names（一个目录里的全部名字）像不像一个 Python 虚拟环境：有 pyvenv.cfg，别的也都是虚拟
    环境自己的东西。名字不叫 .venv、venv 的虚拟环境靠它认出来，和依赖目录一样不随换机走（里面
    写死了本机的路径）。里面还放着别的文件的不算：那是把项目目录本身建成了虚拟环境。"""
    return "pyvenv.cfg" in names and VENV_NAMES.issuperset(names)


MAX_DIFF = 256 * 1024
# 所有权标记由守护进程写、不到 1 KB；读它时最多读这么多（目录里的东西可能被助理换掉）。
MARKER_LIMIT = 64 * 1024
# 工作目录根下守护进程自己用的目录：健康探测目录、个人助理工作目录的回收站。助理专用实例拒绝把它们
# （及其下的任何目录）当作工作目录。
HEALTH_DIR = ".coreman-health"
TRASH_DIR = ".coreman-trash"
# 助理专用实例的归属登记：每个助理工作目录一条（文件名是目录真实路径的 sha256），记着员工与目录的
# inode。它在工作目录之外，沙箱里改不到；删目录时据此认归属，不看助理写得到的标记。删掉之后这条
# 换成墓碑（{"bot_id": ..., "removed": true}），平台重发时据此答「已删除」；墓碑留
# TOMBSTONE_SECONDS。
OWNERS_DIR = ".coreman-owners"
TOMBSTONE_SECONDS = 30 * 24 * 3600
# 旧副本瘦身、删除时移走的内容先放这里再在后台删（见 retire.py）：同样不能当工作目录。
RETIRED_DIR = ".coreman-retired"
RESERVED_DIRS = (HEALTH_DIR, TRASH_DIR, OWNERS_DIR, RETIRED_DIR)
# 平台自己放在工作目录里的名字（及临时文件的前缀）：文件管理看不到、换机不带。别的 `.coreman-`
# 开头的名字是员工自己起的（如 `.coreman-notes/`），和普通文件一样对待。新加平台名字要登记在这里。
PLATFORM_NAMES = frozenset(
    {
        MARKER,
        MEMORY_DIR,
        STATE_DIR,
        WORKTREES_DIR,
        HEALTH_DIR,
        TRASH_DIR,
        OWNERS_DIR,
        RETIRED_DIR,
        ".coreman-kb",
        ".coreman-expired",
        ".coreman-refreshed",
        ".coreman-archive.json",
        ".coreman-restore.json",
    }
)
PLATFORM_PREFIXES = (
    ".coreman-tmp-",
    ".coreman-transfer-",
    ".coreman-stub-",
    ".coreman-probe-",
    ".coreman-case-",
    ".coreman-file-",
    ".coreman-files-",
)


def platform_name(name: str) -> bool:
    """name（路径里的一级）是不是平台自己的文件或目录。"""
    return name in PLATFORM_NAMES or name.startswith(PLATFORM_PREFIXES)


# Workspace.remove 把目录改名放进回收站时用的名字（secrets.token_hex(16)）：32 位小写十六进制。
TRASH_ENTRY_BYTES = 16
TRASH_ENTRY_NAME = re.compile(f"[0-9a-f]{{{2 * TRASH_ENTRY_BYTES}}}")


def read_small(path, limit=MARKER_LIMIT):
    """读一个别人可能换掉的小文件，读不了或不像样一律返回 None。

    不跟随链接（O_NOFOLLOW），不在 FIFO、设备上等待（O_NONBLOCK 打开、fstat 只认普通文件），
    超过 `limit` 字节不读。打开之后核对的是同一个文件描述符，没有先查后用的窗口。
    """
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        return None
    return read_open(fd, limit)


def read_open(fd, limit):
    """read_small 打开之后的那一半：核对同一个描述符，读完关掉。"""
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            return None
        chunks, total = [], 0
        while True:
            chunk = os.read(fd, min(65536, limit + 1 - total))
            if not chunk:
                return b"".join(chunks)
            chunks.append(chunk)
            total += len(chunk)
            if total > limit:
                return None
    except OSError:
        return None
    finally:
        os.close(fd)


def read_small_at(parent, name, limit=MARKER_LIMIT):
    """read_small 的目录描述符版本：parent 下的 name，规则相同。"""
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(name, flags, dir_fd=parent)
    except OSError:
        return None
    return read_open(fd, limit)


def marker_data(root):
    """工作目录里所有权标记的内容；没有、读不了、不是 JSON 对象都返回空字典。"""
    return parse_object(read_small(Path(root) / MARKER))


def touch_marker(directory):
    """记下这份工作目录刚被一轮对话用过（刷新所有权标记的修改时间）。旧副本清理据此认出登记
    之后又被用过的目录（见 Workspace.retire）；标记不在、改不了都不管。"""
    try:
        os.utime(Path(directory) / MARKER, follow_symlinks=False)
    except (OSError, NotImplementedError, TypeError, ValueError):
        pass


def parse_object(raw):
    """JSON 对象；读不了、不是 JSON 对象（含嵌套过深）都返回空字典。"""
    if raw is None:
        return {}
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):
        return {}
    return data if isinstance(data, dict) else {}


def reserved(root, raw):
    """`raw`（相对工作目录根或绝对路径）按真实位置算，是不是落在保留目录里（含保留目录本身）。"""
    if not isinstance(raw, str) or not raw or "\x00" in raw:
        return False
    base = Path(root).resolve()
    path = Path(raw).expanduser()
    if not path.is_absolute():
        path = base / path
    resolved = path.resolve()
    return any(resolved.is_relative_to(base / name) for name in RESERVED_DIRS)


def private_dir(root, name, create=True):
    """工作目录根下守护进程自己的目录：没有就建（0700）；必须是本用户的真实目录，不是链接，
    权限不是 0700 就收紧。核对与收紧都在同一个不跟随链接打开的描述符上做。"""
    path = Path(root) / name
    if create:
        try:
            os.mkdir(path, 0o700)
        except FileExistsError:
            pass
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    fd = os.open(path, flags)
    try:
        info = os.fstat(fd)
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
            raise OSError("private directory is not ours")
        if stat.S_IMODE(info.st_mode) != 0o700:
            os.fchmod(fd, 0o700)
    finally:
        os.close(fd)
    return path


def trash_dir(root):
    """工作目录根下的回收站（见 private_dir）。"""
    return private_dir(root, TRASH_DIR)


def owners_dir(root, create=True):
    """工作目录根下的归属登记目录（见 private_dir）。`create=False` 时没有就返回 None。"""
    try:
        return private_dir(root, OWNERS_DIR, create=create)
    except FileNotFoundError:
        if create:
            raise
        return None


def record_name(path):
    """归属登记的文件名：目录真实路径的 sha256，不取目录里的任何东西。"""
    return hashlib.sha256(os.fsencode(str(path))).hexdigest()


class RecordUnreadable(Exception):
    """归属登记读不了（网络存储报 ESTALE、EIO、没权限等）。

    说不清有没有、记着谁，调用方只能当认不准。
    """


def read_record(record):
    """归属登记的内容。

    只有确知不存在（ENOENT）才返回 None（没有登记）；在但不是普通文件、太大、不像样返回空字典
    （谁的都不算）；别的读取错误抛 RecordUnreadable——不能把读不了当成没有。
    """
    try:
        info = os.lstat(record)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise RecordUnreadable(type(exc).__name__) from None
    if not stat.S_ISREG(info.st_mode) or info.st_size > MARKER_LIMIT:
        return {}
    raw = read_small(record)
    if raw is None:
        raise RecordUnreadable("read")
    return parse_object(raw)


def lookup_record(root, name):
    """工作目录根下名为 `name` 的归属登记，只读不建。

    `.coreman-owners` 确知不存在等同没有登记（None）；它在但打不开、不对劲（链接、不是本用户的），
    或登记本身读不了，都抛 RecordUnreadable。
    """
    try:
        owners = owners_dir(root, create=False)
    except OSError as exc:
        raise RecordUnreadable(type(exc).__name__) from None
    if owners is None:
        return None
    return read_record(owners / name)


def write_record(record, data):
    """原子写一条归属登记（0600，同目录临时文件再改名）。"""
    temporary = record.parent / f".tmp-{secrets.token_hex(8)}"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    fd = os.open(temporary, flags, 0o600)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(json.dumps(data).encode())
            f.flush()
            os.fsync(f.fileno())
        os.replace(temporary, record)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


def live_record(data):
    """像样的归属登记：有员工编号与 inode，不是墓碑。"""
    bot = data.get("bot_id")
    return (
        isinstance(bot, str)
        and bool(bot)
        and type(data.get("ino")) is int
        and "removed" not in data
    )


def tombstone_of(data, bot):
    """这个员工的墓碑：本登记删掉过这个员工在这里的目录。"""
    return data.get("bot_id") == bot and data.get("removed") is True and "ino" not in data


def registered_to(data, bot, info):
    """登记是不是记着这个员工、且就是眼前这个目录。

    只比 inode、不比设备号：工作目录根可以放在几台节点共同挂载的网络存储上，网络挂载的设备号
    换一台机器、重启或重新挂载都可能变，比设备号会把本助理的目录认成别人的。
    """
    return live_record(data) and data.get("bot_id") == bot and data.get("ino") == info.st_ino


def purge_tombstones(root, now=None):
    """删掉归属登记里超过 TOMBSTONE_SECONDS 的墓碑，以及同样旧的 `.tmp-*`（write_record 中途崩了
    留下的临时文件）。

    别的一概不动，只删普通文件、不跟随链接，没有登记目录就不建。
    """
    owners = owners_dir(root, create=False)
    if owners is None:
        return
    cutoff = (time.time() if now is None else now) - TOMBSTONE_SECONDS
    with os.scandir(owners) as entries:
        found = list(entries)
    for entry in found:
        try:
            info = entry.stat(follow_symlinks=False)
            if not stat.S_ISREG(info.st_mode) or info.st_mtime >= cutoff:
                continue
            if entry.name.startswith(".tmp-"):
                os.unlink(entry.path)
                continue
            data = parse_object(read_small(entry.path))
            if data.get("removed") is True and "ino" not in data:
                os.unlink(entry.path)
        except OSError:
            continue


def same_dir(first, second):
    """两个路径是不是同一个目录（按文件系统认，不按字符串：不分大小写的盘上写法可以不同）。"""
    try:
        return os.path.samefile(first, second)
    except OSError:
        return False


def redact(url):
    """远端地址里可能带着令牌（https://user:token@host/...），只展示主机与路径。"""
    parts = urlsplit(url)
    if parts.scheme and (parts.username or parts.password):
        return parts._replace(
            netloc=parts.hostname + (f":{parts.port}" if parts.port else "")
        ).geturl()
    return url


def untracked_diff(name, path):
    header = f"--- /dev/null\n+++ b/{name}\n"
    if path.is_symlink():
        return header + f"+{os.readlink(path)}\n\\ 符号链接\n"
    if path.is_dir():
        return header + "\\ 未跟踪的目录\n"
    try:
        fd = open_regular(path)
    except OSError as exc:
        from .agent import OperationError

        raise OperationError("文件类型或大小不支持") from exc
    with os.fdopen(fd, "rb") as f:
        raw = f.read(MAX_DIFF + 1)
    if b"\0" in raw:
        return header + "\\ 二进制文件\n"
    lines = raw[:MAX_DIFF].decode(errors="replace").splitlines()
    return header + "".join(f"+{line}\n" for line in lines)


SECRET_NAMES = {
    "credentials.json",
    "auth.json",
    "id_rsa",
    "id_ed25519",
    ".netrc",
    ".npmrc",
    ".pypirc",
}


def secret_name(name):
    """按文件名看像凭据（.env*、密钥、auth.json 等）。"""
    return any(
        p.startswith(".env")
        or p.lower().endswith((".pem", ".key", ".p12", ".pfx"))
        or p.lower() in SECRET_NAMES
        for p in PurePosixPath(name).parts
    )


def forbidden(name, transfer=False, state=False, delta=False, carry=()):
    """transfer=True 用于换机复制：.git 随工作目录一起迁移，文件管理里仍然看不到它。
    再加 state=True（平台要求带上会话状态镜像）时，放行工作目录顶层的 .coreman-state/。
    再加 delta=True（增量同步）时，放行工作目录顶层的 .coreman-worktrees/。
    carry 是随增量同步原样带走的依赖目录（各自的路径分段，见 Workspace.carry_roots）：它们
    里面嵌套的依赖目录不再排除，别的照常——缓存、凭据目录、平台自己的名字仍然不带。

    `.coreman-` 开头的名字只拦平台自己的（platform_name）；员工自己起的照常能看、能带走。镜像
    目录里面从严，这个开头的一律不带（state_mirror.daemon_private 也是这条规矩）。

    换机复制不在这里按凭据名拦：源节点上由 Workspace.shareable 判断，被 Git 跟踪的照常带走
    （内容本来就在随迁的 .git 里，如多语言包 messages/en/auth.json、.env.example）。
    .git 里的锁文件是正在运行或崩掉的 Git 进程留下的，带过去会让目标上的 Git 一直报锁占用。
    """
    parts = PurePosixPath(name).parts
    if transfer and ".git" in parts[:-1] and parts[-1].endswith(".lock"):
        return True
    for root in carry:
        if transfer and parts[: len(root)] == root:
            return any(
                (p in EXCLUDED and p not in DEPENDENCY_NAMES and p != ".git") or platform_name(p)
                for p in parts[len(root) :]
            )
    reserved = platform_name
    if transfer and state and parts[:1] == (STATE_DIR,):
        # 只放行顶层这一个目录名：它里面的路径照常检查。
        parts = parts[1:]
        reserved = _coreman_prefixed
    if transfer and delta and WORKTREES_DIR in parts[: WORKTREES_DEPTH + 1]:
        # 开发模式的 worktree：工作目录下的，和多仓库工作区里两级以内各仓库下的
        # （如 `repos/<名字>/`）。只放行第一个这样的目录名：它里面的路径照常检查。
        at = parts.index(WORKTREES_DIR)
        parts = parts[:at] + parts[at + 1 :]
    return any(
        (p in EXCLUDED and not (transfer and p == ".git")) or reserved(p) for p in parts
    ) or (not transfer and secret_name(name))


def _coreman_prefixed(name):
    return name.startswith(".coreman-")


def open_regular(path):
    """打开一个只读的普通文件（跟随链接，指令文件的别名就是链接）：不在 FIFO、设备上等待
    （O_NONBLOCK 打开、fstat 只认普通文件），不是普通文件抛 OSError。"""
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_CLOEXEC", 0))
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(errno.EINVAL, "not a regular file")
    except BaseException:
        os.close(fd)
        raise
    return fd


def read_instruction_file(path, limit=None):
    """指令文件的全部内容（跟随链接，同 open_regular）；不在、不是普通文件、超过上限（默认
    TEXT_LIMIT）或读不了都返回 None。"""
    limit = TEXT_LIMIT if limit is None else limit
    try:
        fd = open_regular(path)
    except OSError:
        return None
    with os.fdopen(fd, "rb") as f:
        try:
            raw = f.read(limit + 1)
        except OSError:
            return None
    return None if len(raw) > limit else raw


def digest(path, deadline=None):
    h = hashlib.sha256()
    with os.fdopen(open_regular(path), "rb") as f:
        for chunk in iter(lambda: f.read(CHUNK), b""):
            if deadline is not None:
                deadline.check()
            h.update(chunk)
    return h.hexdigest()


def _call_digest(path, deadline=None):
    """只在真正有时限或取消信号时传 deadline，兼容单参数 digest(path) 调用方与测试替身。"""
    if deadline is not None and (deadline.at is not None or deadline.cancel is not None):
        return digest(path, deadline)
    return digest(path)


def cached_digest(cache, path, limit=None, lock=None, deadline=None):
    """换机按块读取时每块都要带整文件哈希；按 inode、大小与修改时间缓存，大文件不再每块重算。"""
    st = path.stat()
    key = (str(path), st.st_ino, st.st_size, st.st_mtime_ns)
    ctx = lock if lock is not None else contextlib.nullcontext()
    with ctx:
        found = cache.get(key)
    if found is not None:
        return found
    value = _call_digest(path, deadline)
    with ctx:
        if len(cache) > (DIGEST_LIMIT if limit is None else limit):
            cache.clear()
        cache[key] = value
    return value


# 增量同步读工作目录里的内容：每一级目录都不跟随链接打开，文件不在 FIFO、设备上等待。
NOFOLLOW_DIR = (
    os.O_RDONLY
    | getattr(os, "O_DIRECTORY", 0)
    | getattr(os, "O_NOFOLLOW", 0)
    | getattr(os, "O_CLOEXEC", 0)
)
NOFOLLOW_READ = (
    os.O_RDONLY
    | getattr(os, "O_NOFOLLOW", 0)
    | getattr(os, "O_NONBLOCK", 0)
    | getattr(os, "O_CLOEXEC", 0)
)


def open_dirs_at(root, parts):
    """从目录描述符 root 起逐级打开 parts（每一级不跟随链接、必须是目录），返回最后一级的
    描述符（parts 为空时是 root 的副本）。哪一级是链接、不是目录或不在了都抛 OSError。"""
    fd = os.dup(root)
    try:
        for part in parts:
            child = os.open(part, NOFOLLOW_DIR, dir_fd=fd)
            os.close(fd)
            fd = child
    except BaseException:
        os.close(fd)
        raise
    return fd


def open_regular_at(parent, name):
    """parent 下的一个普通文件，只读打开（不跟随链接、不在管道上等）：返回 (描述符, fstat)。
    不是普通文件抛 OSError。"""
    fd = os.open(name, NOFOLLOW_READ, dir_fd=parent)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise OSError(errno.EINVAL, "not a regular file")
    except BaseException:
        os.close(fd)
        raise
    return fd, info


# 节点按平台给的 deadline 停下时报的固定提示（平台据此改走整包复制）。
TIMED_OUT = "增量同步超过时限"


def now():
    """deadline 的计时（time.monotonic()）：测试替换它就能拨钟，不动整个进程的时钟。"""
    return time.monotonic()


class Deadline:
    """平台给的时限（请求里的 deadline，整数秒）：从收到请求起算（`received`，now() 的时刻；
    排在操作锁后面等的时间也算），过了就以固定提示报错，守护进程照常放开操作锁。

    `cancel` 是守护进程给这条命令的取消事件（平台不再等它时置位）：置位了也以同一提示停下。
    请求不带 deadline、也没有取消事件时什么都不查。"""

    def __init__(self, error, seconds, received=None, cancel=None):
        self.error, self.cancel = error, cancel
        if seconds is None:
            self.at = None
            return
        if type(seconds) is not int or seconds < 0:
            raise error("迁移参数无效")
        self.at = (now() if received is None else received) + seconds

    def check(self):
        if self.cancel is not None and self.cancel.is_set():
            raise self.error(TIMED_OUT)
        if self.at is not None and now() >= self.at:
            raise self.error(TIMED_OUT)


def hash_fd(fd, size, deadline=None):
    """从描述符读满 size 字节算哈希；读到的比 size 少或多（文件在途中变了）都抛 OSError。"""
    h, left = hashlib.sha256(), size
    while left:
        if deadline is not None:
            deadline.check()
        chunk = os.read(fd, min(CHUNK, left))
        if not chunk:
            raise OSError(errno.EIO, "file shrank while hashing")
        h.update(chunk)
        left -= len(chunk)
    if os.read(fd, 1):
        raise OSError(errno.EIO, "file grew while hashing")
    return h.hexdigest()


# 修改时间或 ctime 离开始算哈希不到这么久的文件，哈希不进缓存：时间戳按内核的时钟节拍走，
# 同一个节拍里原地再改一次，大小和两个时间戳都可能不变（与 Git 的「racy」规则同理）。
RACY_MARGIN_NS = 2 * 10**9


def wall_ns():
    """与文件时间戳比较用的当前时刻（纳秒）：测试替换它就能拨钟。"""
    return time.time_ns()


DELTA_DIGEST_DB = "delta_digests.sqlite"
DELTA_SHA256 = re.compile(r"[0-9a-f]{64}")
STAGE_VERIFIED_LIMIT = 16


def _delta_db_path(agent) -> Path | None:
    data_dir = getattr(agent, "data_dir", None)
    return None if data_dir is None else Path(data_dir) / DELTA_DIGEST_DB


def _open_delta_db(db: Path) -> sqlite3.Connection | None:
    """以 0600 权限且不跟随符号链接打开增量哈希缓存库；符号链接或权限异常时放弃落盘缓存。

    注意：同 OS 用户的非沙箱节点上，data_dir 与工作目录同属一个系统用户，磁盘缓存仅作为重启
    后加速的尽力缓存；加载时严格校验每行类型与 SHA256 格式，且采用 DELETE 日志模式避免残留
    -wal/-shm 侧文件。
    """
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(db, flags, 0o600)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return None
        with contextlib.suppress(OSError):
            os.fchmod(fd, 0o600)
    finally:
        os.close(fd)
    conn = sqlite3.connect(str(db), timeout=5.0)
    conn.execute("PRAGMA journal_mode=DELETE")
    return conn


def load_delta_digests(agent) -> None:
    """从节点数据目录预热增量同步哈希缓存：守护进程升级重启后不必对未变文件全量重算。"""
    state = getattr(agent, "_delta_digests_state", None)
    if state is not None:
        if state.get("loaded"):
            return
    elif getattr(agent, "_delta_digests_loaded", False):
        return
    lock = getattr(agent, "cache_lock", None)
    ctx = lock if lock is not None else contextlib.nullcontext()
    db = _delta_db_path(agent)
    with ctx:
        if state is not None:
            if state.get("loaded"):
                return
            state["loaded"] = True
        else:
            if getattr(agent, "_delta_digests_loaded", False):
                return
            agent._delta_digests_loaded = True
    if db is None or db.is_symlink() or not db.is_file():
        return
    loaded: dict = {}
    try:
        conn = sqlite3.connect(str(db), timeout=2.0)
        try:
            rows = conn.execute(
                "SELECT path, ino, size, mtime_ns, ctime_ns, sha FROM delta_digests LIMIT ?",
                (DELTA_DIGEST_LIMIT,),
            ).fetchall()
            for row_path, ino, size, mtime_ns, ctime_ns, sha in rows:
                if (
                    isinstance(row_path, str)
                    and type(ino) is int
                    and type(size) is int
                    and size >= 0
                    and type(mtime_ns) is int
                    and type(ctime_ns) is int
                    and isinstance(sha, str)
                    and DELTA_SHA256.fullmatch(sha) is not None
                ):
                    loaded[(row_path, ino, size, mtime_ns, ctime_ns)] = sha
        finally:
            conn.close()
    except (sqlite3.Error, OSError):
        return
    with ctx:
        if len(agent.delta_digests) + len(loaded) <= DELTA_DIGEST_LIMIT:
            for k, v in loaded.items():
                agent.delta_digests.setdefault(k, v)


def flush_delta_digests(agent) -> None:
    """把本轮新增的增量同步哈希批量落盘；失败不影响换机（纯粹是缓存）。"""
    db = _delta_db_path(agent)
    dirty_map = getattr(agent, "_delta_digests_dirty", None)
    if db is None or not dirty_map:
        return
    lock = getattr(agent, "cache_lock", None)
    ctx = lock if lock is not None else contextlib.nullcontext()
    with ctx:
        if not dirty_map:
            return
        batch = [(p, *vals) for p, vals in dirty_map.items()]
        dirty_map.clear()
    try:
        db.parent.mkdir(parents=True, exist_ok=True)
        conn = _open_delta_db(db)
        if conn is None:
            return
        try:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS delta_digests ("
                "path TEXT PRIMARY KEY, ino INTEGER NOT NULL, size INTEGER NOT NULL,"
                " mtime_ns INTEGER NOT NULL, ctime_ns INTEGER NOT NULL, sha TEXT NOT NULL)"
            )
            conn.executemany(
                "INSERT OR REPLACE INTO delta_digests (path, ino, size, mtime_ns, ctime_ns, sha)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                batch,
            )
            count = conn.execute("SELECT COUNT(*) FROM delta_digests").fetchone()[0]
            if count > DELTA_DIGEST_LIMIT:
                conn.execute(
                    "DELETE FROM delta_digests WHERE rowid IN ("
                    "SELECT rowid FROM delta_digests ORDER BY rowid ASC LIMIT ?)",
                    (count - DELTA_DIGEST_LIMIT,),
                )
            conn.commit()
        finally:
            conn.close()
    except (sqlite3.Error, OSError):
        pass


def verify_staged(ws, stage: Path, rel: str, path: Path, entry: dict) -> bool:
    """核对暂存文件与清单是否一致：unpack 内联校验过且 inode/size/mtime/ctime 未变时免重读。"""
    try:
        st = os.lstat(path)
    except OSError:
        return False
    if not stat.S_ISREG(st.st_mode) or st.st_size != entry["size"]:
        return False
    verified = getattr(ws.agent, "stage_verified", None)
    if verified is not None:
        lock = getattr(ws.agent, "cache_lock", None)
        ctx = lock if lock is not None else contextlib.nullcontext()
        with ctx:
            stamp = verified.get(str(stage), {}).get(rel)
        if stamp == (st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns, entry["hash"]):
            return True
    return _call_digest(path, ws.deadline) == entry["hash"]


def clear_stage_verified(agent, stage: Path) -> None:
    verified = getattr(agent, "stage_verified", None)
    if verified is None:
        return
    lock = getattr(agent, "cache_lock", None)
    ctx = lock if lock is not None else contextlib.nullcontext()
    with ctx:
        verified.pop(str(stage), None)


def delta_digest(cache, path, info, fd, deadline=None, *, dirty=None, lock=None):
    """增量同步自己的哈希缓存（Agent.delta_digests，与普通读取的缓存分开）：按 inode、大小、
    修改时间与 ctime 缓存（原地改写再把修改时间改回去，ctime 也会变）。时间戳还可能没变的
    （离现在不到 RACY_MARGIN_NS）只算不存。超过上限整个清掉。"""
    path_str = str(path)
    key = (path_str, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
    ctx = lock if lock is not None else contextlib.nullcontext()
    with ctx:
        found = cache.get(key)
    if found is not None:
        return found
    started = wall_ns()
    value = hash_fd(fd, info.st_size, deadline)
    if max(info.st_mtime_ns, info.st_ctime_ns) < started - RACY_MARGIN_NS:
        with ctx:
            if len(cache) > DELTA_DIGEST_LIMIT:
                cache.clear()
            cache[key] = value
            if dirty is not None:
                dirty[path_str] = (
                    info.st_ino,
                    info.st_size,
                    info.st_mtime_ns,
                    info.st_ctime_ns,
                    value,
                )
    return value


class DirChain:
    """增量同步列清单时用：从工作目录根起逐级不跟随链接打开目录，同一时刻只开着当前这一级。"""

    def __init__(self, root):
        self.root = os.open(root, NOFOLLOW_DIR)
        self.parts, self.fd = None, None

    def folder(self, parts):
        if parts != self.parts:
            self.release()
            self.fd = open_dirs_at(self.root, parts)
            self.parts = parts
        return self.fd

    def release(self):
        if self.fd is not None:
            os.close(self.fd)
        self.parts, self.fd = None, None

    def close(self):
        self.release()
        os.close(self.root)


def raise_walk_error(exc):
    raise exc


# 初始化时读的指令文件、Git 排除配置最多这么大（正常的不过几 KB）；更大的当作读不了。
TEXT_LIMIT = 16 * 1024 * 1024
# .claude/skills 里逐个技能的链接最多认这么多个，更多的原样保留。
MAX_SKILL_LINKS = 10000


@contextlib.contextmanager
def directory_fd(directory):
    """调用方给的目录（路径由守护进程定，不是员工写的）的描述符；不在时给 None。目录里的每一步
    再从它逐级不跟随链接打开。"""
    try:
        fd = os.open(directory, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | os.O_CLOEXEC)
    except (FileNotFoundError, NotADirectoryError):
        yield None
        return
    try:
        yield fd
    finally:
        os.close(fd)


def entry_at(parent, name):
    """parent 下 name 本身的 lstat（不跟随链接）；不在返回 None。"""
    try:
        return os.stat(name, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        return None


def link_at(parent, name):
    """parent 下的 name 是链接时返回它的指向，否则 None。"""
    entry = entry_at(parent, name)
    if entry is None or not stat.S_ISLNK(entry.st_mode):
        return None
    return os.readlink(name, dir_fd=parent)


def open_dir_or_none(parent, name):
    """parent 下的真实目录（不跟随链接）；不在、是链接或不是目录返回 None。"""
    try:
        return os.open(name, NOFOLLOW_DIR, dir_fd=parent)
    except (FileNotFoundError, NotADirectoryError):
        return None
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            return None
        raise


def read_regular_at(parent, name, limit=TEXT_LIMIT):
    """parent 下一个普通文件的全部内容（不跟随链接、不在管道上等、不超过 limit）。
    不是普通文件、超过上限都抛 OSError。"""
    fd, info = open_regular_at(parent, name)
    try:
        if info.st_size > limit:
            raise OSError(errno.EFBIG, "file too large")
        chunks, total = [], 0
        while True:
            chunk = os.read(fd, min(CHUNK, limit + 1 - total))
            if not chunk:
                return b"".join(chunks)
            chunks.append(chunk)
            total += len(chunk)
            if total > limit:
                raise OSError(errno.EFBIG, "file too large")
    finally:
        os.close(fd)


def same_content(parent, first, second, deadline=None):
    """parent 下两个普通文件内容是否一样（逐块比，不整份读进来）。不是普通文件抛 OSError；超过
    TEXT_LIMIT 当作不一样（调用方报指令文件内容冲突，让人自己统一）；带 deadline 时每块查一次。"""
    a, a_info = open_regular_at(parent, first)
    try:
        b, b_info = open_regular_at(parent, second)
        try:
            if a_info.st_size != b_info.st_size:
                return False
            if a_info.st_size > TEXT_LIMIT:
                return False
            while True:
                if deadline is not None:
                    deadline.check()
                left, right = os.read(a, CHUNK), os.read(b, CHUNK)
                if left != right:
                    return False
                if not left:
                    return True
        finally:
            os.close(b)
    finally:
        os.close(a)


def as_text(raw, encoding="locale"):
    """与 Path.read_text() 一样解码：默认用本机编码，换行统一成 \\n。"""
    return io.TextIOWrapper(io.BytesIO(raw), encoding=encoding).read()


def replace_at(parent, name, raw, *, mode=None, times=None):
    """parent 下原子替换 name 的内容（同目录里建临时文件再改名）：name 上是链接时换掉的是链接
    本身，不跟过去写。

    不给 mode 时与 replace_file 一样：保留原文件（普通文件）的权限和属组，新文件按 umask 取权限。
    给了 mode 就用它；times 是 (atime, mtime)，写好后设在临时文件上。
    """
    temporary = f".coreman-tmp-{os.urandom(8).hex()}"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | os.O_CLOEXEC
    fd = os.open(temporary, flags, 0o666, dir_fd=parent)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(raw)
            f.flush()
            if mode is not None:
                os.fchmod(f.fileno(), mode)
            else:
                existing = entry_at(parent, name)
                if existing is not None and stat.S_ISREG(existing.st_mode):
                    os.fchmod(f.fileno(), stat.S_IMODE(existing.st_mode))
                    try:
                        os.fchown(f.fileno(), -1, existing.st_gid)
                    except PermissionError:
                        pass
            if times is not None:
                os.utime(f.fileno(), times)
        os.replace(temporary, name, src_dir_fd=parent, dst_dir_fd=parent)
    except BaseException:
        try:
            os.unlink(temporary, dir_fd=parent)
        except OSError:
            pass
        raise


def scan_dir(fd):
    """逐项列目录描述符下的条目（不一次性全读进来）。"""
    entries = os.scandir(fd)
    try:
        yield from entries
    finally:
        entries.close()


class HashingReader:
    """打包时边读边算哈希：打进包里的字节必须正是导出清单记下的那份。"""

    def __init__(self, f, pad=False, deadline=None):
        self.f, self.hash, self.pad, self.deadline = f, hashlib.sha256(), pad, deadline

    def read(self, size=-1):
        if self.deadline is not None:
            self.deadline.check()
        data = self.f.read(size)
        if self.pad and 0 <= len(data) < size:
            # 宽容模式（增量同步的预同步）：文件在打包途中变短了就补零凑够长度，包不坏；
            # 哈希对不上，目标节点会丢掉这一份、留着旧的，等第二遍再补。
            data += bytes(size - len(data))
        self.hash.update(data)
        return data


class Unsettled(Exception):
    """打包途中变了、又没法单独重取的文件。报错文字不带路径，文件名放在打包结果里报给平台。"""


def refreshable(rel):
    """打包途中变了可以单独重取的文件。Git 的元数据与会话状态镜像不行：它们的文件互相对应，
    只换其中一个会对不上，要整遍重来。"""
    parts = PurePosixPath(rel).parts
    return ".git" not in parts and parts[:1] != (STATE_DIR,)


def sweep_stages(parent, now=None):
    """删掉中断的换机留下的暂存目录，返回删了几个。"""
    cutoff = (time.time() if now is None else now) - STALE_STAGE
    removed = 0
    for stage in parent.glob(".coreman-transfer-*"):
        if stage.is_dir() and not stage.is_symlink() and stage.stat().st_mtime < cutoff:
            shutil.rmtree(stage, ignore_errors=True)
            removed += 1
    return removed


def merge_tree(overlay, base):
    """把 overlay 里的条目挪到 base 上，同名的以 overlay 为准；两边都是目录时逐层合并。"""
    for entry in list(overlay.iterdir()):
        target = base / entry.name
        if (
            entry.is_dir()
            and not entry.is_symlink()
            and target.is_dir()
            and not target.is_symlink()
        ):
            merge_tree(entry, target)
            continue
        if target.is_dir() and not target.is_symlink():
            shutil.rmtree(target)
        elif target.exists() or target.is_symlink():
            target.unlink()
        entry.rename(target)


def clean_in_repo(rel, repos):
    """rel 是否落在某个可克隆仓库里、且与 HEAD 一致（目标节点克隆即可还原，不必复制）。"""
    parts = PurePosixPath(rel).parts
    for i in range(len(parts) - 1, -1, -1):
        key = "/".join(parts[:i])
        if key in repos:
            return "/".join(parts[i:]) in repos[key]
    return False


def instruction_alias(root, name):
    """name 是指向另一份指令文件的相对链接时，返回那份文件名。

    AGENTS.md 与 CLAUDE.md 是同一份指令：一个是普通文件，另一个链接过去。CoreMan 新建的目录
    以 AGENTS.md 为正本；其他机器人系统已有的目录常以 Git 里跟踪的 CLAUDE.md 为正本、AGENTS.md
    链接过去。两种方向都认，不改写已有目录的布局。
    """
    if name not in ("AGENTS.md", "CLAUDE.md"):
        return None
    partner = "CLAUDE.md" if name == "AGENTS.md" else "AGENTS.md"
    path = root / name
    if (
        path.is_symlink()
        and os.readlink(path) == partner
        and (root / partner).is_file()
        and not (root / partner).is_symlink()
    ):
        return partner
    return None


def replace_file(path, raw):
    """原子替换文件内容，保留原文件的权限和属组；新文件按 umask / 目录默认 ACL 取权限。

    工作目录可能与其它实例用户共用（如多个实例用户共用的机器人目录），
    不能像私有文件那样收成 0600，否则别的实例读不到。
    """
    temporary = path.parent / f".coreman-tmp-{os.urandom(8).hex()}"
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(raw)
        if path.is_file() and not path.is_symlink():
            st = path.stat()
            os.chmod(temporary, stat.S_IMODE(st.st_mode))
            try:
                os.chown(temporary, -1, st.st_gid)
            except PermissionError:
                pass
        os.replace(temporary, path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


def git_exclude_file(directory):
    from .agent import OperationError

    current = directory
    for part in (".git", "info", "exclude"):
        current = current / part
        if current.is_symlink():
            raise OperationError("Git 排除配置不能是符号链接")
    return current


def remove_legacy_instruction_excludes(directory):
    with directory_fd(directory) as root:
        if root is not None:
            remove_legacy_instruction_excludes_at(root)


def remove_legacy_instruction_excludes_at(root):
    """去掉旧版写进 .git/info/exclude 的 AGENTS.md 排除项（root 是工作目录的描述符）。"""
    info = git_info_at(root)
    if info is None:
        return
    try:
        if regular_or_none(info, "exclude") is None:
            return
        previous = as_text(read_regular_at(info, "exclude"))
        updated = "".join(
            line
            for line in previous.splitlines(keepends=True)
            if line.rstrip("\r\n") not in {"/AGENTS.md", "AGENTS.md"}
        )
        if updated != previous:
            replace_at(info, "exclude", updated.encode())
    finally:
        os.close(info)


def exclude_private(directory):
    """Git 仓库里把所有权标记和记忆目录列入本地排除：共用目录的另一套系统部署时可能
    git clean -fd，不排除就会删掉它们；也免得它们出现在 git status 里、被误提交。"""
    with directory_fd(directory) as root:
        if root is not None:
            exclude_private_at(root)


def exclude_private_at(root):
    """exclude_private 的描述符版本：.git、.git/info、exclude 都逐级不跟随链接打开。"""
    git = entry_at(root, ".git")
    if git is None or not stat.S_ISDIR(git.st_mode):
        return
    gitdir = os.open(".git", NOFOLLOW_DIR, dir_fd=root)
    try:
        info_entry = entry_at(gitdir, "info")
        if info_entry is not None and stat.S_ISLNK(info_entry.st_mode):
            raise exclude_link_error()
        info = (
            os.open("info", NOFOLLOW_DIR, dir_fd=gitdir)
            if info_entry is not None and stat.S_ISDIR(info_entry.st_mode)
            else None
        )
        try:
            previous = ""
            if info is not None and regular_or_none(info, "exclude") is not None:
                previous = as_text(read_regular_at(info, "exclude"))
            missing = [
                line
                for line in ("/" + MARKER, "/" + MEMORY_DIR + "/")
                if line not in previous.splitlines()
            ]
            if not missing:
                return
            if info is None:
                if info_entry is not None:
                    raise OSError(errno.EEXIST, "Git info is not a directory")
                os.mkdir("info", dir_fd=gitdir)
                info = os.open("info", NOFOLLOW_DIR, dir_fd=gitdir)
            text = previous + ("\n" if previous and not previous.endswith("\n") else "")
            replace_at(info, "exclude", (text + "".join(line + "\n" for line in missing)).encode())
        finally:
            if info is not None:
                os.close(info)
    finally:
        os.close(gitdir)


def exclude_link_error():
    from .agent import OperationError

    return OperationError("Git 排除配置不能是符号链接")


def git_info_at(root):
    """工作目录里 .git/info 的描述符（逐级不跟随链接）；.git 不是目录、没有 info 时返回 None。
    .git、.git/info 或其中的 exclude 是链接时报错（与 git_exclude_file 一样）。"""
    git = entry_at(root, ".git")
    if git is None:
        return None
    if stat.S_ISLNK(git.st_mode):
        raise exclude_link_error()
    if not stat.S_ISDIR(git.st_mode):
        return None
    gitdir = os.open(".git", NOFOLLOW_DIR, dir_fd=root)
    try:
        entry = entry_at(gitdir, "info")
        if entry is not None and stat.S_ISLNK(entry.st_mode):
            raise exclude_link_error()
        if entry is None or not stat.S_ISDIR(entry.st_mode):
            return None
        info = os.open("info", NOFOLLOW_DIR, dir_fd=gitdir)
    finally:
        os.close(gitdir)
    return info


def regular_or_none(parent, name):
    """`exclude` 是普通文件时返回它的 lstat；不在、不是普通文件返回 None；是链接报错。"""
    entry = entry_at(parent, name)
    if entry is not None and stat.S_ISLNK(entry.st_mode):
        raise exclude_link_error()
    return entry if entry is not None and stat.S_ISREG(entry.st_mode) else None


def repair_skills_link(directory):
    """`.claude/skills` 整目录链接到 `../.agents/skills`、目标却不在时，补建空的 `.agents/skills`。

    换机清单只记文件和链接、不记空目录：还没装过技能的员工换机后只剩一条断链，之后装什么技能
    都会被拒。Git 也不记空目录，克隆回来的仓库同样会这样，补一个空目录不影响仓库。
    只认平台自己建的这一种链接，`.agents` 被文件或链接占用时不动。
    """
    with directory_fd(directory) as root:
        if root is not None:
            repair_skills_link_at(root)


def repair_skills_link_at(root):
    """repair_skills_link 的描述符版本：.claude 与 .agents 都不跟随链接打开。"""
    claude = open_dir_or_none(root, ".claude")
    if claude is None:
        return
    try:
        if link_at(claude, "skills") != "../.agents/skills":
            return
    finally:
        os.close(claude)
    agents_entry = entry_at(root, ".agents")
    if agents_entry is not None and not stat.S_ISDIR(agents_entry.st_mode):
        return
    if agents_entry is None:
        os.mkdir(".agents", dir_fd=root)
    agents = os.open(".agents", NOFOLLOW_DIR, dir_fd=root)
    try:
        if entry_at(agents, "skills") is None:
            os.mkdir("skills", dir_fd=agents)
    finally:
        os.close(agents)


def link_skills(directory):
    """让 .claude/skills 整个链接到 .agents/skills，Claude 与 Codex 读同一份技能。

    已有的 .claude/skills 目录里只有指回 .agents/skills 同名技能的链接时，换成整目录链接；
    放着别的内容就原样保留，安装技能时仍逐个补链接。Git 仓库的布局归仓库管，不动。
    """
    with directory_fd(directory) as root:
        if root is not None:
            link_skills_at(root)


def link_skills_at(root):
    """link_skills 的描述符版本：每一级都不跟随链接打开，链接在目录描述符下建。"""
    repair_skills_link_at(root)
    if entry_at(root, ".git") is not None:
        return
    for name in (".agents", ".claude"):
        entry = entry_at(root, name)
        if entry is not None and not stat.S_ISDIR(entry.st_mode):
            return
    agents = open_dir_or_none(root, ".agents")
    claude = None
    try:
        if agents is not None:
            entry = entry_at(agents, "skills")
            if entry is not None and not stat.S_ISDIR(entry.st_mode):
                return
        claude = open_dir_or_none(root, ".claude")
        alias = entry_at(claude, "skills") if claude is not None else None
        if alias is not None:
            if not stat.S_ISDIR(alias.st_mode):
                return
            skills = os.open("skills", NOFOLLOW_DIR, dir_fd=claude)
            try:
                names = []
                for entry in scan_dir(skills):
                    if (
                        len(names) >= MAX_SKILL_LINKS
                        or not entry.is_symlink()
                        or os.readlink(entry.name, dir_fd=skills)
                        != f"../../.agents/skills/{entry.name}"
                    ):
                        return
                    names.append(entry.name)
                for name in names:
                    os.unlink(name, dir_fd=skills)
            finally:
                os.close(skills)
            os.rmdir("skills", dir_fd=claude)
        if agents is None:
            os.mkdir(".agents", dir_fd=root)
            agents = os.open(".agents", NOFOLLOW_DIR, dir_fd=root)
        try:
            os.mkdir("skills", dir_fd=agents)
        except FileExistsError:
            os.close(os.open("skills", NOFOLLOW_DIR, dir_fd=agents))
        if claude is None:
            try:
                os.mkdir(".claude", dir_fd=root)
            except FileExistsError:
                pass
            claude = os.open(".claude", NOFOLLOW_DIR, dir_fd=root)
        os.symlink("../.agents/skills", "skills", dir_fd=claude)
    finally:
        for fd in (agents, claude):
            if fd is not None:
                os.close(fd)


GITIGNORE = f"""# 技能（.agents、.claude）与 MCP 配置（.mcp.json）随仓库提交，这里只排除本机文件。
/{MARKER}
/{MEMORY_DIR}/
/{STATE_DIR}/
.env
.env.*
.claude/settings.local.json
"""


def write_gitignore(directory):
    """新目录写一份 .gitignore，AI 员工以后 git init 时技能与 MCP 配置一并提交。
    已有 .gitignore 或已是 Git 仓库的目录归仓库管，不动。"""
    with directory_fd(directory) as root:
        if root is not None:
            write_gitignore_at(root)


def write_gitignore_at(root):
    if entry_at(root, ".git") is not None or entry_at(root, ".gitignore") is not None:
        return
    replace_at(root, ".gitignore", GITIGNORE.encode())


class RepairBudget(Exception):
    """修 worktree 时整次调用能打开的目录数用完了。"""


def spend(budget, count):
    """从 budget（[剩下几次]）里扣掉 count 次目录打开，不够就抛 RepairBudget。"""
    if budget[0] < count:
        raise RepairBudget
    budget[0] -= count


class InstructionsConflict(Exception):
    """Canonical instruction files require a user merge before initialization."""


class Workspace:
    def __init__(self, agent, data, received=None):
        self.agent, self.data = agent, data
        from .agent import COMMAND_CANCEL, OperationError

        self.error = OperationError
        raw = Path(str(data.get("working_dir") or "")).expanduser()
        if not raw.is_absolute():
            raw = agent.root / raw
        current, inside = Path(raw.anchor), False
        for part in raw.parts[1:]:
            current = current / part
            if inside and current.is_symlink():
                raise self.error("工作目录不能包含符号链接")
            if current.resolve() == agent.root:
                inside = True
        self.root = agent.workspace(str(data.get("working_dir") or ""))
        self.checked_repos = set()
        # 工作目录根的别的写法（见 within），认出一个记一个。
        self.root_aliases = []
        # 各个 Git 检出里整个被忽略的目录（见 build_cache），一次命令里只问一遍。
        self.ignored_folders = {}
        # 平台要求换机复制带上会话状态镜像（.coreman-state/）；两端都报 workspace_state 时才会传。
        self.state = data.get("state_mirror") is True
        # 增量同步（两端都报 workspace_delta 时平台才会传）：带上开发模式的 worktree。
        self.delta_mode = data.get("delta") is True
        # 平台给增量同步的每一步带的时限（秒）：列清单、比对、落位、打包都按它停下。
        self.deadline = Deadline(self.error, data.get("deadline"), received, COMMAND_CANCEL.get())
        # 随增量同步原样带走的依赖目录（平台核对过两端的系统、架构、路径与解释器才会传）。
        self.carry = self.carry_roots(data.get("carry")) if self.delta_mode else ()
        self.bot = str(data.get("bot_id") or "")
        if not self.bot:
            raise self.error("缺少员工标识")
        marker = self.root / MARKER
        if (
            data.get("type") not in ("workspace-info", "workspace-remove", "workspace-retire")
            and (marker.exists() or marker.is_symlink())
            and not self.owned()
        ):
            raise self.error("工作目录属于其他员工或所有权标记无效")

    def path(self, name, root=None, allow_link=False, transfer=False):
        root = root or self.root
        if not isinstance(name, str) or "\x00" in name or "\\" in name:
            raise self.error("文件路径无效")
        p = PurePosixPath(name)
        if (
            p.is_absolute()
            or ".." in p.parts
            or forbidden(name, transfer, self.state, self.delta_mode, self.carry)
        ):
            raise self.error("该文件路径不允许访问")
        target = root / p
        if (
            self.carry
            and allow_link
            and target.is_symlink()
            and self.readlink_interpreter(name, target)
        ):
            # 带走的虚拟环境里指向解释器的链接：它指向工作目录之外是预期的，只核对它所在的目录。
            resolved = target.parent.resolve() / target.name
        else:
            resolved = target.resolve()
        if not resolved.is_relative_to(root.resolve()):
            raise self.error("文件超出工作目录")
        rel = resolved.relative_to(root.resolve()).as_posix()
        if forbidden(rel, transfer, self.state, self.delta_mode, self.carry):
            raise self.error("链接目标不允许访问")
        # 源节点读工作目录本身时，凭据名文件只放行被 Git 跟踪的；目标节点写的是暂存目录。
        if transfer and root == self.root and not self.shareable(rel):
            raise self.error("该文件路径不允许访问")
        current = root
        for part in p.parts:
            current = current / part
            if current.is_symlink() and not (allow_link and current == target):
                raise self.error("不允许通过链接访问文件")
        return target

    def owned(self, root=None):
        return marker_data(root or self.root).get("bot_id") == self.bot

    @property
    def assistant_only(self):
        return getattr(self.agent, "assistant_only", False) is True

    def init(self, root=None, *, clear_syncing=False):
        """初始化工作目录。标记里记着「增量同步到一半」（syncing）的照样留着：只有增量同步最后一遍
        的收尾（clear_syncing）才去掉它，单独的 workspace-init 不能让半截的目录看起来是好的。"""
        root = root or self.root
        if self.assistant_only and root == self.root and root.exists():
            # 助理专用实例只在全新的目录上初始化，绝不读写助理在沙箱里写过的文件：标记是本员工的说明
            # 上一次初始化已经做完（标记最后写），原样返回；没有标记的非空目录一律拒绝。
            if self.owned(root):
                return {"initialized": True, "owned": True, "workspace_protocol": 1}
            if root.is_symlink() or not root.is_dir() or any(root.iterdir()):
                raise self.error("工作目录已存在，个人助理只能使用全新的目录")
        record = None
        if self.assistant_only and root == self.root:
            # 全新目录：在目录之外登记归属，删除时认这条登记。登记着别的员工、且就是眼前这个空目录
            # 的，不接管；墓碑不挡（那个目录已经删掉了）。
            record = owners_dir(self.agent.root) / record_name(self.root)
            try:
                data = read_record(record)
            except RecordUnreadable:
                raise self.error("工作目录的归属登记暂时读不了，请稍后重试") from None
            if data is not None and data.get("bot_id") != self.bot:
                # 只有确知不存在才算不在；lstat 报别的错就整个初始化失败。
                try:
                    info = os.lstat(root)
                except FileNotFoundError:
                    info = None
                if info is not None and registered_to(data, data.get("bot_id"), info):
                    raise self.error("工作目录属于其他员工或所有权标记无效")
        root.mkdir(parents=True, exist_ok=True)
        if record is not None:
            # 建好目录马上登记，之后才往里写东西：中途崩了，留下的目录删除时也认得出。
            write_record(record, {"bot_id": self.bot, "ino": os.lstat(root).st_ino})
        # 以下每一步都从目录描述符逐级不跟随链接做：员工（或他留下的进程）随时可能把这里的
        # 名字换成链接、管道，读不卡住、写不跟着链接写到别处。
        directory = os.open(root, NOFOLLOW_DIR)
        try:
            previous = {}
            # 目录的来历（旧副本清理只自动处理平台自己建的，见 retire）：暂存目录里的内容是平台
            # 导入的；正式目录上已有标记的沿用原来的（升级前建的没有这一项）；没有标记的，空目录
            # 是平台新建的，有内容的是接管来的（里面的东西平台不知道还有谁在用）。
            origin = "platform"
            if entry_at(directory, MARKER) is not None:
                previous = parse_object(read_small_at(directory, MARKER))
                if previous.get("bot_id") != self.bot:
                    raise self.error("工作目录属于其他员工或所有权标记无效")
                if root == self.root:
                    origin = previous.get("origin")
            elif root == self.root and os.listdir(directory):
                origin = "adopted"
            self.instructions(directory)
            link_skills_at(directory)
            write_gitignore_at(directory)
            remove_legacy_instruction_excludes_at(directory)
            exclude_private_at(directory)
            marker = {
                "bot_id": self.bot,
                "workspace_protocol": 1,
                "transfer_id": self.data.get("transfer_id"),
            }
            if origin in ("platform", "adopted"):
                marker["origin"] = origin
            # 只在正式目录上沿用：暂存目录里（整包复制带来的）标记说什么都不算。
            if previous.get("syncing") and not clear_syncing and root == self.root:
                marker["syncing"] = True
            replace_at(directory, MARKER, json.dumps(marker).encode())
        finally:
            os.close(directory)
        # 暂存目录还要整体挪到目标位置，链接要指向最终路径：只在正式目录上建。
        if root == self.root:
            self.agent.ensure_memory_layout(str(root))
        return {"initialized": True, "owned": True, "workspace_protocol": 1}

    def instructions(self, root):
        """确保 AGENTS.md 与 CLAUDE.md 是一份正本加一个指向它的链接；已有的正本原样沿用。

        root 是工作目录的描述符：两个名字都只看它们本身（不跟随链接），内容经不跟随链接、不在管道
        上等的描述符读，写都是同目录临时文件再改名。
        """
        agents, alias = entry_at(root, "AGENTS.md"), entry_at(root, "CLAUDE.md")
        if (
            agents is not None
            and stat.S_ISLNK(agents.st_mode)
            and os.readlink("AGENTS.md", dir_fd=root) == "CLAUDE.md"
            and alias is not None
            and stat.S_ISREG(alias.st_mode)
        ):
            return
        if alias is not None and stat.S_ISREG(alias.st_mode) and agents is None:
            # 只有 CLAUDE.md（Git 仓库、其他机器人系统的目录）：它可能被 Git 跟踪、与别人共用，
            # 不改动它，只补一个 AGENTS.md 链接让 Codex 也读到同一份。
            os.symlink("CLAUDE.md", "AGENTS.md", dir_fd=root)
            return
        if agents is not None and stat.S_ISLNK(agents.st_mode):
            raise self.error("不允许通过链接访问文件")
        if (
            alias is not None
            and not stat.S_ISLNK(alias.st_mode)
            and agents is not None
            and not same_content(root, "CLAUDE.md", "AGENTS.md", self.deadline)
        ):
            raise InstructionsConflict("AGENTS.md 与 CLAUDE.md 内容冲突，请统一内容后重试")
        if agents is None:
            text = (
                as_text(read_regular_at(root, "CLAUDE.md"))
                if alias is not None and stat.S_ISREG(alias.st_mode)
                else str(self.data.get("content") or "# 工作区说明\n")
            )
            replace_at(root, "AGENTS.md", text.encode("utf-8"))
        if link_at(root, "CLAUDE.md") != "AGENTS.md":
            if entry_at(root, "CLAUDE.md") is not None:
                n = 1
                while entry_at(root, f"CLAUDE.md.preserved-{n}") is not None:
                    n += 1
                os.rename("CLAUDE.md", f"CLAUDE.md.preserved-{n}", src_dir_fd=root, dst_dir_fd=root)
            os.symlink("AGENTS.md", "CLAUDE.md", dir_fd=root)

    def info(self):
        marker = self.root / MARKER
        return {
            "exists": self.root.is_dir(),
            "empty": not self.root.exists() or not any(self.root.iterdir()),
            "owned": self.owned(),
            # 有标记但不属于本员工 = 其他员工的目录；没有标记的已有目录（如另一套机器人系统在用的）
            # 可以接管。
            "marked": marker.exists() or marker.is_symlink(),
            # 被一遍还没收尾的增量同步动过（见 delta.mark_syncing）：内容半新半旧，不能直接拿来用。
            "partial": self.owned() and bool(marker_data(self.root).get("syncing")),
            "workspace_protocol": 1,
        }

    def probe(self):
        """换机前判断两台节点是不是共用同一个目录：源节点建一个随机名文件，目标节点在它的目标路径找。

        文件名每次都是新的，NFS 客户端不可能缓存过它，目标查得到就一定是同一份目录。目标只查不删，
        由建文件的源节点删除：两台节点的用户对目录的写权限可能不同。
        该操作绕过节点全局锁执行（见 agent.UNLOCKED_WORKSPACE_OPS）：`.coreman-probe-*`
        属于平台保留前缀，导出与增量同步一律跳过，不会与并发迁移互相干扰。
        """
        token = self.data.get("token")
        if not isinstance(token, str) or not PROBE_TOKEN.fullmatch(token):
            raise self.error("探测令牌无效")
        path = self.root / f".coreman-probe-{token}"
        action = self.data.get("action")
        if action == "create":
            if not self.root.is_dir():
                raise self.error("工作目录不存在")
            os.close(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
            return {"created": True}
        if action == "check":
            return {"found": path.is_file() and not path.is_symlink()}
        if action == "remove":
            path.unlink(missing_ok=True)
            return {"removed": True}
        raise self.error("不支持的探测操作")

    def remove(self):
        """个人助理停用或换走之后删掉它的工作目录。只在助理专用实例上做，只删本员工的目录。

        归属按守护进程自己保管的登记认（见 OWNERS_DIR），只比 inode（见 registered_to）。平台见到
        「已删除」或「不是这位助理的」就不再来，所以这两种回答只在能确认时给；确认不了一律答
        `unverified`（平台留着登记、隔一阵再来），什么都不动。依次是：

        - 登记是本员工的墓碑：上次已经删了，答「已删除」，眼前这里有什么都不碰；
        - 登记记着别的员工：答「不是这位助理的」；
        - 目录确知不在（lstat 报 ENOENT）：登记记着本员工（运维手工删了，或上次改名进回收站后
          没来得及写墓碑）就写墓碑、答「已删除」；没有登记（例如共享存储没挂上）认不准；
        - 目录在：登记记着本员工且 inode 对得上才删；登记读不懂、inode 对不上、没有登记都认不准。
          目录里的标记沙箱里写得到，从不凭它删。

        网络存储上 lstat 或读登记报 ENOENT 以外的错（ESTALE、EIO、没权限等）一律认不准：说不清
        目录在不在、登记记着谁。判断时只读不建：`.coreman-owners` 与回收站只在真要删时才建。

        删的时候先把目录原子地改名进工作目录根下的回收站（同一文件系统，一步完成），把登记换成墓碑，
        再在后台线程里删：不跟随任何链接，删不掉的留给助理侧的清扫（启动时与之后每 10 分钟）。还有
        在跑的沙箱轮次用着它时不动（`busy`），平台稍后再来。`in_use` 核对与改名都在轮次准入的锁里
        （见 AssistantTurns.admission）：准入在同一把锁里登记工作目录并核对它还在原处，所以改名之后
        不会再有轮次挂上这棵树，后台删除重试时改权限、按路径删也就碰不到沙箱写得到的东西。
        """
        if not self.assistant_only:
            raise self.error("不支持的工作区操作")
        name = record_name(self.root)
        # 只有 ENOENT 才算目录不在；看不了（info 为 None 而 exists 为真）说不清，按「可能在」答。
        exists, info = True, None
        try:
            info = os.lstat(self.root)
        except FileNotFoundError:
            exists = False
        except OSError:
            pass
        unverified = {"removed": False, "existed": exists, "unverified": True}
        try:
            data = lookup_record(self.agent.root, name)
        except RecordUnreadable:
            return unverified
        if data is not None and tombstone_of(data, self.bot):
            return {"removed": True, "existed": False}
        if exists and info is None:
            return unverified
        if data is None:
            return unverified
        if live_record(data) and data["bot_id"] != self.bot:
            return {"removed": False, "existed": exists}
        if not exists:
            if live_record(data):
                with contextlib.suppress(OSError):
                    write_record(
                        owners_dir(self.agent.root) / name, {"bot_id": self.bot, "removed": True}
                    )
                return {"removed": True, "existed": False}
            return unverified
        if info is None or not stat.S_ISDIR(info.st_mode):
            return unverified
        if not registered_to(data, self.bot, info):
            return unverified
        from .sandbox import remove_tree

        target = trash_dir(self.agent.root) / secrets.token_hex(TRASH_ENTRY_BYTES)
        turns = getattr(getattr(self.agent, "daemon", None), "assistant", None)
        with turns.admission if turns is not None else contextlib.nullcontext():
            if turns is not None and turns.in_use(self.root):
                return {"removed": False, "existed": True, "busy": True}
            os.rename(self.root, target)
        # 换成墓碑写不进去也已经删了：如实答「已删除」。回执丢了再来时没有墓碑，按上面的规则作答。
        with contextlib.suppress(OSError):
            write_record(owners_dir(self.agent.root) / name, {"bot_id": self.bot, "removed": True})
        threading.Thread(target=remove_tree, args=(target,), daemon=True).start()
        return {"removed": True, "existed": True}

    def retire(self):
        """员工换走之后留在本节点的旧副本：瘦身（`stage` 为 `slim`）或删除（`remove`），
        见 retire.py。

        平台按它的登记下发，下发前核对过这个目录现在没有员工在用。这里再核对目录本身，任何一条
        不满足都不动：

        - 所有权标记不是本员工的、没有标记（`not_owned`）；增量同步写到一半（`syncing`）。
        - 不是平台自己建的目录（`unverified`）：接管来的现成目录、升级前建的目录，里面可能有
          平台不知道的人或程序在用。管理员确认过的（`confirmed`）不看这一条。
        - 登记的离开时间（`left_at`）之后又有对话用过（`used_since`，按标记的修改时间，
          见 touch_marker）：员工回来过，后来写的内容没有随换机复制走。
        - 在别的工作目录里面，或里面还有别的工作目录（`nested_workspace`）；里面挂着别的
          文件系统（`mount_inside`）。

        助理专用实例不接（助理的目录走 `workspace-remove`，按目录之外的登记认归属）。
        """
        if self.assistant_only:
            raise self.error("不支持的工作区操作")
        from . import retire

        stage, left_at = self.data.get("stage"), self.data.get("left_at")
        if (
            stage not in ("slim", "remove")
            or isinstance(left_at, bool)
            or not isinstance(left_at, (int, float))
        ):
            raise self.error("不支持的旧副本操作")
        try:
            info = os.lstat(self.root)
        except FileNotFoundError:
            return {"done": True, "existed": False}
        marker = marker_data(self.root)
        if not stat.S_ISDIR(info.st_mode) or marker.get("bot_id") != self.bot:
            return {"done": False, "reason": "not_owned"}
        if marker.get("syncing"):
            return {"done": False, "reason": "syncing"}
        if self.data.get("confirmed") is not True and marker.get("origin") != "platform":
            return {"done": False, "reason": "unverified"}
        try:
            used = os.lstat(self.root / MARKER).st_mtime
        except OSError:
            return {"done": False, "reason": "not_owned"}
        if used > left_at + retire.USED_SLACK:
            return {"done": False, "reason": "used_since"}
        for parent in self.root.parents:
            if not parent.is_relative_to(self.agent.root):
                break
            if os.path.lexists(parent / MARKER):
                return {"done": False, "reason": "nested_workspace"}
        try:
            kept = retire.scan(self.root)
        except retire.TooLarge:
            return {"done": False, "reason": "too_large"}
        except retire.Nested:
            return {"done": False, "reason": "nested_workspace"}
        except retire.Mounted:
            return {"done": False, "reason": "mount_inside"}
        if stage == "remove":
            os.rename(self.root, retire.new_entry(self.agent.root))
            retire.sweep(self.agent.root)
            return {"done": True, "existed": True}

        def list_tracked(repo):
            # 先按只读查看的规矩核对仓库配置：不在带执行类配置的仓库里跑 Git。
            self.git(["rev-parse", "--git-dir"], repo)
            return retire.tracked(repo)

        try:
            keep = retire.keep_paths(self.root, list_tracked, kept)
        except (self.error, subprocess.SubprocessError):
            return {"done": False, "reason": "git_unreadable"}
        garbage = retire.new_entry(self.agent.root)
        os.mkdir(garbage, 0o700)
        moved = retire.strip(self.root, keep, garbage)
        retire.sweep(self.agent.root)
        return {"done": True, "existed": True, "moved": moved}

    def list(self):
        parent = self.path(self.data.get("path", ""))
        entries = []
        for child in parent.iterdir():
            rel = child.relative_to(self.root).as_posix()
            if forbidden(rel):
                continue
            st = child.lstat()
            entries.append(
                {
                    "name": child.name,
                    "path": rel,
                    "type": "link"
                    if child.is_symlink()
                    else "directory"
                    if child.is_dir()
                    else "file",
                    "size": st.st_size,
                }
            )
            if len(entries) > 1000:
                break
        entries.sort(key=lambda entry: entry["name"])
        return {"entries": entries[:1000], "truncated": len(entries) > 1000}

    def read(self):
        transfer = bool(self.data.get("transfer_id"))
        path = self.path(self.data["path"], allow_link=True, transfer=transfer)
        if not path.is_file() or path.stat().st_size > MAX_TOTAL:
            raise self.error("文件类型或大小不支持")
        offset = int(self.data.get("offset", 0))
        length = int(self.data.get("length", CHUNK))
        if offset < 0 or length < 1 or length > CHUNK:
            raise self.error("读取范围无效")
        size = path.stat().st_size
        with os.fdopen(open_regular(path), "rb") as f:
            f.seek(offset)
            raw = f.read(length)
        # 换机复制只用 data：再带一份原文，2MB 的文本块经 JSON 转义后会超出平台 4MB 的响应上限。
        try:
            content = None if transfer else raw.decode("utf-8")
        except UnicodeDecodeError:
            content = None
        return {
            "data": base64.b64encode(raw).decode(),
            "content": content,
            "size": size,
            "hash": cached_digest(
                self.agent.digests,
                path,
                lock=getattr(self.agent, "cache_lock", None),
                deadline=self.deadline,
            ),
            "editable": size <= MAX_TEXT
            and content is not None
            and (not path.is_symlink() or bool(instruction_alias(self.root, self.data["path"]))),
            "offset": offset,
            "eof": offset + len(raw) >= size,
        }

    def write(self):
        name = self.data["path"]
        path = self.path(instruction_alias(self.root, name) or name)
        raw = self.data["content"].encode("utf-8")
        if len(raw) > MAX_TEXT or "expected_hash" not in self.data:
            raise self.error("文件过大或缺少版本校验")
        actual = digest(path) if path.is_file() else None
        if actual != self.data["expected_hash"]:
            return {
                "success": False,
                "code": "conflict",
                "message": "文件已发生变化，请重新读取后保存",
            }
        path.parent.mkdir(parents=True, exist_ok=True)
        replace_file(path, raw)
        return {"hash": hashlib.sha256(raw).hexdigest(), "size": len(raw)}

    def export(self):
        """换机复制的清单。

        git=True 时，有远端、能在目标节点重新克隆的仓库只带描述（远端、分支、未推送提交的 bundle），
        仓库里与 HEAD 一致的已跟踪文件不进清单，由目标节点克隆还原；expand 里的仓库仍整仓复制。

        增量同步（delta）时文件内容只经从工作目录根起逐级不跟随链接打开的描述符读（见 DirChain）：
        大小、权限、修改时间与哈希都取自同一个描述符。
        """
        if self.delta_mode:
            load_delta_digests(self.agent)
        chain = DirChain(self.root) if self.delta_mode else None
        try:
            return self.list_files(chain)
        finally:
            if chain is not None:
                chain.close()
            if self.delta_mode:
                flush_delta_digests(self.agent)

    def list_files(self, chain):
        git_aware = self.data.get("git") is True and not self.delta_mode
        expand = self.data.get("expand") or []
        if not isinstance(expand, list):
            raise self.error("迁移参数无效")
        manifest, excluded, total = [], [], 0
        repos, descriptors = {}, []
        max_files, max_total = self.limits()
        tolerant = self.delta_mode and self.data.get("tolerant") is True
        # 增量同步的严格一遍：列不了的目录不能悄悄漏掉（最后一遍会把它当成源上没有、在目标删掉）。
        onerror = raise_walk_error if self.delta_mode and not tolerant else None
        # 先把各会话 worktree 没提交的内容存进主仓库（整包复制、增量同步都做），再列 .git。
        saved = self.save_worktrees()
        skips = self.worktree_skips(saved) if self.delta_mode else set()
        for parent, dirs, files in os.walk(self.root, followlinks=False, onerror=onerror):
            self.deadline.check()
            here = Path(parent)
            rel_dir = here.relative_to(self.root).as_posix()
            rel_dir = "" if rel_dir == "." else rel_dir
            if git_aware and ".git" in dirs and rel_dir not in expand:
                described = self.describe_repo(here, rel_dir)
                if described is not None:
                    descriptors.append(described[0])
                    repos[rel_dir] = described[1]
                    dirs.remove(".git")
            if rel_dir and virtualenv(dirs + files) and not self.carried(rel_dir):
                # 名字不叫 .venv、venv 的虚拟环境：整个不带，员工在目标节点上重建。
                excluded.append(rel_dir)
                dirs[:] = []
                continue
            for name in list(dirs) + files:
                self.deadline.check()
                path = here / name
                rel = path.relative_to(self.root).as_posix()
                if forbidden(rel, True, False, self.delta_mode, self.carry) or not (
                    self.shareable(rel)
                ):
                    excluded.append(rel)
                    if name in dirs:
                        dirs.remove(name)
                    continue
                if rel in skips:
                    # worktree 里可以重新生成的（见 worktree_skips）：不算、不带。
                    if name in dirs:
                        dirs.remove(name)
                    continue
                if repos and clean_in_repo(rel, repos):
                    if name in dirs:
                        dirs.remove(name)
                    continue
                if (
                    name in dirs
                    and name in BUILD_CACHE_NAMES
                    and not path.is_symlink()
                    and not self.carried(rel)
                    and self.build_cache(rel)
                ):
                    # 构建缓存：在目标节点上重新生成，不带。
                    excluded.append(rel)
                    dirs.remove(name)
                    continue
                if path.is_symlink():
                    if name in dirs:
                        dirs.remove(name)
                    link = os.readlink(path)
                    if self.interpreter_link(rel, link):
                        # 带走的虚拟环境里指向解释器的链接：照原样记下，目标节点核对后重建。
                        manifest.append({"path": rel, "link": link})
                        continue
                    if os.path.isabs(link):
                        link = self.relative_link(here, link)
                    target = None if link is None else (here / link).resolve()
                    if (
                        target is None
                        or not target.is_relative_to(self.root)
                        or forbidden(
                            target.relative_to(self.root).as_posix(),
                            True,
                            False,
                            self.delta_mode,
                            self.carry,
                        )
                        or not self.shareable(target.relative_to(self.root).as_posix())
                    ):
                        excluded.append(rel)
                        continue
                    manifest.append({"path": rel, "link": link})
                elif path.is_file():
                    try:
                        if chain is not None:
                            entry = self.listed_file(chain, rel_dir, name, path, rel)
                            size = entry["size"]
                        else:
                            size = path.stat().st_size
                            entry = {
                                "path": rel,
                                "size": size,
                                "hash": cached_digest(
                                    self.agent.digests,
                                    path,
                                    lock=getattr(self.agent, "cache_lock", None),
                                    deadline=self.deadline,
                                ),
                                "mode": stat.S_IMODE(path.stat().st_mode) & 0o777,
                            }
                    except OSError:
                        # 预同步（增量同步带 tolerant）时员工还在干活：列出来之后才删掉、挪走、换成
                        # 管道或链接的文件跳过，隔离之后那一遍再看。别的时候照旧报错。
                        if not tolerant:
                            raise
                        continue
                    total += size
                    manifest.append(entry)
                elif name in files:
                    excluded.append(rel)
                if (len(manifest) > max_files or total > max_total) and self.direct_limits():
                    raise self.error(
                        "工作目录超过迁移上限（20 万个文件或 32G，可从远端重新克隆的仓库不计）"
                    )
                if len(manifest) > max_files or total > max_total:
                    raise self.error(
                        "工作目录超过迁移上限（5 万个文件或 4G，可从远端重新克隆的仓库不计）"
                    )
        result = {
            "manifest": manifest,
            "excluded": excluded[:1000],
            "total_size": total,
            "repos": descriptors,
        }
        if self.state:
            # 镜像带不下（会让整次迁移超限）、或刚结束的一轮还没镜像完，就不带：平台据此改回逐个
            # 搬会话文件，不会因为镜像让本来能成的换机失败。
            found = self.state_files(max_files - len(manifest), max_total - total)
            if found is not None:
                manifest += found[0]
                result["total_size"] = total + found[1]
            result["state_included"] = found is not None
        return result

    def listed_file(self, chain, rel_dir, name, path, rel):
        """增量同步清单里的一个文件：一个描述符（逐级不跟随链接打开、只认普通文件）给出全部信息。
        打不开、不是普通文件、算哈希途中变长变短都抛 OSError。"""
        folder = chain.folder(PurePosixPath(rel_dir).parts if rel_dir else ())
        fd, info = open_regular_at(folder, name)
        try:
            return {
                "path": rel,
                "size": info.st_size,
                "hash": delta_digest(
                    self.agent.delta_digests,
                    path,
                    info,
                    fd,
                    self.deadline,
                    dirty=getattr(self.agent, "_delta_digests_dirty", None),
                    lock=getattr(self.agent, "cache_lock", None),
                ),
                "mode": stat.S_IMODE(info.st_mode) & 0o777,
                # 修改时间只随增量同步的清单带着（给人排查用），判断一律看哈希。
                "mtime": int(info.st_mtime),
            }
        finally:
            os.close(fd)

    def state_files(self, files_left, bytes_left):
        """会话状态镜像（.coreman-state/）里随换机带走的文件：(清单项, 总大小)。不带时返回 None：
        节点不参与镜像、刚结束的一轮还没镜像完、或带上会超过迁移上限。"""
        from . import state_mirror

        if not state_mirror.SUPPORTED or not self.agent.state_mirror_enabled():
            return None
        # 等镜像与列清单、算哈希共用一份时间：不能让带镜像把导出拖过平台的超时。
        deadline = state_mirror.now() + state_mirror.STATE_EXPORT_BUDGET
        wait = min(state_mirror.IDLE_WAIT, deadline - state_mirror.now())
        if not self.agent.state_mirror_idle(str(self.root), wait):
            return None
        if state_mirror.now() >= deadline:
            return None
        return state_mirror.transfer_files(self.root, files_left, bytes_left, deadline)

    def shareable(self, rel):
        """换机复制能否带走：不像凭据，或虽然像凭据但被所在仓库跟踪。原样带走的依赖目录里不看
        名字（包里常有 cacert.pem、auth.json 这类文件）。"""
        return self.carried(rel) or not secret_name(rel) or self.tracked(rel)

    def carry_roots(self, raw):
        """核对平台给的「原样带走的依赖目录」：每项是工作目录里一个依赖目录的规范相对路径
        （见 envsync.dependency_path）。返回各自的路径分段。"""
        from .envsync import MAX_ENTRIES, dependency_path

        if raw is None:
            return ()
        if not isinstance(raw, list) or len(raw) > MAX_ENTRIES:
            raise self.error("迁移参数无效")
        roots = tuple(dependency_path(rel) for rel in raw)
        if None in roots:
            raise self.error("迁移参数无效")
        return roots

    def carried(self, rel):
        """rel 是否在某个原样带走的依赖目录里（含目录本身）。"""
        parts = PurePosixPath(rel).parts
        return any(parts[: len(root)] == root for root in self.carry)

    def readlink_interpreter(self, rel, target):
        """target（磁盘上的链接）是不是上面说的解释器链接；读不出来（刚被换掉）就不算。"""
        try:
            return self.interpreter_link(rel, os.readlink(target))
        except OSError:
            return False

    def interpreter_link(self, rel, link):
        """rel 是不是带走的虚拟环境里指向解释器的链接：<虚拟环境>/bin/python*，指向一个解释器的
        绝对路径，或同目录里另一个这样的名字（python3 -> python）。这种链接最终落在工作目录
        之外，照原样带；别处指向外面的链接一律不带。"""
        from .envsync import INTERPRETER, interpreter_path

        parts = PurePosixPath(rel).parts
        return (
            isinstance(link, str)
            and (interpreter_path(link) or bool(INTERPRETER.fullmatch(link)))
            and any(
                root[-1] != "node_modules"
                and parts[:-1] == (*root, "bin")
                and bool(INTERPRETER.fullmatch(parts[-1]))
                for root in self.carry
            )
        )

    def dev_trees(self):
        """开发模式的会话 worktree：(主仓库, worktree)。工作目录本身是仓库时看它，否则看多仓库工作区
        里的各个仓库。"""
        from . import worktree

        repos = [self.root] if self.is_repo() else worktree.nested_repos(self.root)
        for repo in repos:
            folder = repo / WORKTREES_DIR
            if folder.is_symlink() or not folder.is_dir():
                continue
            for tree in sorted(folder.iterdir()):
                if tree.is_symlink() or not tree.is_dir() or not (tree / ".git").is_file():
                    continue
                yield repo, tree

    def save_worktrees(self):
        """换机导出前：各会话 worktree 没提交的内容存进主仓库（worktree.save_uncommitted），随 .git
        去目标节点，那边用到这个会话时放回。整包复制不带 worktree 目录、增量同步也可能退回整包复制，
        改动只能这样跟着走。存不下就报错让这次换机失败，不能把改动悄悄留在这台节点上。

        返回存了内容的 worktree。"""
        from . import worktree

        saved = set()
        try:
            trees = list(self.dev_trees())
        except OSError:
            # 看不了的目录下面的列举也带不走：严格的一遍照常报错，预同步跳过。
            return saved
        count = 0
        for repo, tree in trees:
            self.deadline.check()
            main, _ = self.linked_worktree(tree)
            if main is None:
                pointer = self.worktree_pointer(tree)
                if pointer is not None and pointer.is_dir():
                    # 元数据目录还在、却认不出它属于工作目录里的哪个仓库：里面没提交的改动存不了，
                    # 整包复制又不带 worktree 目录，不能当作没有这个会话。
                    count += 1
                    LOG.warning(
                        "uncommitted changes of worktree %s not saved: unknown repo", tree.name
                    )
                continue
            if not same_dir(main, repo):
                continue
            try:
                # 先按只读查看的规矩核对仓库配置：不在带执行类配置的仓库里跑 git add。
                self.git(["rev-parse", "--git-dir"], repo)
                with worktree.locked(repo):
                    if worktree.save_uncommitted(repo, tree):
                        saved.add(tree)
            except (self.error, OSError) as exc:
                if isinstance(exc, self.error) and repo not in self.checked_repos:
                    # 仓库没过核对（如 .git 里有链接）是整个仓库的事：原样报出去，不算成会话存不下。
                    raise
                count += 1
                reason = str(exc)[:200] if isinstance(exc, self.error) else type(exc).__name__
                LOG.warning("uncommitted changes of worktree %s not saved: %s", tree.name, reason)
        if count:
            raise self.error(
                f"有 {count} 个会话的 worktree 里没提交的改动存不下来（如未跟踪文件过大），"
                "为免丢失已停止换机；会话标识见运行时日志，请先提交或清理再换"
            )
        return saved

    def worktree_skips(self, saved=frozenset()):
        """增量同步时开发模式 worktree 里不带的条目（相对工作目录的路径）：

        - 干净的（没有改动、没有未跟踪文件）：只带 `.git`，元数据目录里写 REBUILD_MARK 记下 HEAD，
          目标节点按 HEAD 检出回来（提交都在随迁的主仓库 .git 里）；
        - 平台带 worktree_uncommitted（目标节点能放回 save_worktrees 存下的内容）时，`saved` 里
          有改动的也按干净的处理：改动随主仓库的 .git 走，目标检出 HEAD 后再放回来；
        - 其余的：被忽略的文件与目录（构建产物等）不带。

        平台要原样带走的依赖目录照带（它在里面的 worktree 也不按干净处理）。看不了的 worktree
        照旧整个带。"""
        from . import worktree

        skips = set()
        try:
            repos = [self.root] if self.is_repo() else worktree.nested_repos(self.root)
        except OSError:
            # 看不了的目录由下面的列举照常处理（严格的一遍报错、预同步跳过）。
            return skips
        for repo in repos:
            try:
                folder = repo / WORKTREES_DIR
                if folder.is_symlink() or not folder.is_dir():
                    continue
                trees = sorted(folder.iterdir())
            except OSError:
                continue
            for tree in trees:
                try:
                    if tree.is_symlink() or not tree.is_dir() or not (tree / ".git").is_file():
                        continue
                    skips |= self.worktree_skip(repo, tree, tree in saved)
                except (self.error, OSError, ValueError) as exc:
                    LOG.warning("worktree transfer scan skipped: %s", str(exc)[:200])
        return skips

    def worktree_skip(self, repo, tree, saved=False):
        main, gitdir = self.linked_worktree(tree)
        if main is None or not same_dir(main, repo):
            return set()
        rel = tree.relative_to(self.root).as_posix()
        parts = PurePosixPath(rel).parts
        args = ["--git-dir", str(gitdir), "--work-tree", str(tree)]
        mark = gitdir / REBUILD_MARK
        status = self.git(
            [*args, "status", "--porcelain", "-z", "--untracked-files=normal", SKIP_SUBMODULES],
            main,
        )
        holds_carry = any(root[: len(parts)] == parts for root in self.carry)
        from . import worktree

        if worktree.unrestored(tree):
            # 换机过来还没用到、文件还没检出：标记（和存着的改动）原样接着带。
            return {f"{rel}/{name}" for name in os.listdir(tree) if name != ".git"}
        clean = not status.strip("\0") or (saved and self.data.get("worktree_uncommitted") is True)
        # 子模块里有没有改动没去看（SKIP_SUBMODULES）：检出了子模块的一律整个带，不当成干净的。
        # 列表被截断时 git_paths 报错：看不全就整个带。
        names = self.git_paths([*args, "ls-files", "-z"], main) if clean else ()
        clean = clean and not any(os.path.lexists(tree / name / ".git") for name in names)
        if clean and not holds_carry:
            head = self.git([*args, "rev-parse", "--verify", "HEAD"], main).strip()
            if not SHA.fullmatch(head):
                raise self.error("worktree HEAD 无效")
            record = head
            if status.strip("\0"):
                # 改动存成的提交记在第二行：源节点上的 restore_skipped 据此认出文件都在、不检出。
                commit = self.git(
                    ["rev-parse", "--verify", f"{worktree.UNCOMMITTED_REF}/{tree.name}^{{commit}}"],
                    main,
                ).strip()
                if not SHA.fullmatch(commit):
                    raise self.error("worktree 改动的提交无效")
                record = f"{head}\n{commit}"
            if mark.is_symlink():
                mark.unlink()
            replace_file(mark, (record + "\n").encode())
            return {f"{rel}/{name}" for name in os.listdir(tree) if name != ".git"}
        if mark.is_file() or mark.is_symlink():
            mark.unlink()
        listing = self.git_paths(
            [*args, "ls-files", "-z", "--others", "--ignored", "--exclude-standard", "--directory"],
            main,
        )
        skips = set()
        for name in listing:
            path = f"{rel}/{name.rstrip('/')}"
            inner = PurePosixPath(path).parts
            if self.carried(path) or any(root[: len(inner)] == inner for root in self.carry):
                continue
            skips.add(path)
        return skips

    def tracked(self, rel):
        """rel 是否被它所在的 Git 仓库（含 git worktree 建的工作树）跟踪。"""
        parts = PurePosixPath(rel).parts
        for i in range(len(parts) - 1, -1, -1):
            repo = self.root.joinpath(*parts[:i])
            dotgit = repo / ".git"
            sub = "/".join(parts[i:])
            try:
                if dotgit.is_dir() and not dotgit.is_symlink():
                    return sub in self.git_paths(["ls-files", "-z", "--", sub], repo)
                if dotgit.is_file() and not dotgit.is_symlink():
                    main, gitdir = self.linked_worktree(repo)
                    if main is None:
                        return False
                    args = ["--git-dir", str(gitdir), "--work-tree", str(repo)]
                    return sub in self.git_paths([*args, "ls-files", "-z", "--", sub], main)
            except (self.error, OSError):
                return False
        return False

    def build_cache(self, rel):
        """rel（名字在 BUILD_CACHE_NAMES 里的目录）是不是能重新生成的构建缓存：整个被它所在的
        Git 检出忽略（里面没有被跟踪的文件）。不在检出里的、Git 看不了的不算，照常带走；Agent 的
        本地配置目录里的也不算。"""
        from .worktree import CLEAN_KEEP

        parts = PurePosixPath(rel).parts
        for i in range(len(parts) - 1, -1, -1):
            repo = self.root.joinpath(*parts[:i])
            dotgit = repo / ".git"
            if dotgit.is_symlink() or not (dotgit.is_dir() or dotgit.is_file()):
                continue
            if repo not in self.ignored_folders:
                self.ignored_folders[repo] = self.ignored_in(repo)
            return (
                parts[i] not in CLEAN_KEEP
                and "/".join(parts[i:]) + "/" in self.ignored_folders[repo]
            )
        return False

    def ignored_in(self, repo):
        """repo（工作目录里的一个 Git 检出，含 git worktree 建的工作树）里被忽略的文件与目录
        （相对检出；整个被忽略的目录只列它自己，带结尾的 /）。看不了返回空集合。"""
        listing = ["ls-files", "-z", "--others", "--ignored", "--exclude-standard", "--directory"]
        try:
            if (repo / ".git").is_dir():
                return self.git_paths(listing, repo)
            main, gitdir = self.linked_worktree(repo)
            if main is None:
                return set()
            return self.git_paths(
                ["--git-dir", str(gitdir), "--work-tree", str(repo), *listing], main
            )
        except (self.error, OSError):
            return set()

    def within(self, path):
        """path（绝对路径）在工作目录里时，返回它按工作目录根的写法拼出来的路径；不在返回 None。

        不分大小写的盘上（macOS 默认）同一个目录有几种写法：工作目录根照节点配置的写，Git 记在
        worktree 里的、链接里写的是系统给的写法（只差大小写）。按字符串对不上时，
        逐级往上找与工作目录根是同一个目录的那一级。"""
        root = self.root.resolve()
        for alias in (root, *self.root_aliases):
            if path.is_relative_to(alias):
                return root / path.relative_to(alias)
        for parent in (path, *path.parents):
            if same_dir(parent, root):
                self.root_aliases.append(parent)
                return root / path.relative_to(parent)
        return None

    def relative_link(self, here, link):
        """here 目录里一个绝对路径的链接改成相对的写法：换了节点绝对路径就不一样了，相对的照样
        指得到。不指向工作目录里返回 None。"""
        inside = self.within(Path(link))
        return None if inside is None else os.path.relpath(inside, here)

    def worktree_pointer(self, repo):
        """repo/.git 是 git worktree 写的指向文件时，返回它指的元数据目录（解析过的路径）；
        不是返回 None。"""
        # 员工可以把 .git 换成管道或超大文件：只读有上限的普通文件，读不了当作不是工作树。
        raw = read_small(repo / ".git", WORKTREE_RECORD_LIMIT)
        if raw is None:
            return None
        text = io.TextIOWrapper(io.BytesIO(raw), encoding="locale", errors="replace").read()
        text = text[:4096].strip()
        if not text.startswith("gitdir:"):
            return None
        gitdir = Path(text[len("gitdir:") :].strip())
        if not gitdir.is_absolute():
            gitdir = repo / gitdir
        return gitdir.resolve()

    def linked_worktree(self, repo):
        """repo 是 git worktree 建的工作树、主仓库也在工作目录里时，返回 (主仓库, 它的元数据目录)。

        元数据目录必须形如 <主仓库>/.git/worktrees/<名字>；否则返回 (None, None)。
        """
        pointer = self.worktree_pointer(repo)
        gitdir = None if pointer is None else self.within(pointer)
        if (
            gitdir is None
            or gitdir.parent.name != "worktrees"
            or gitdir.parent.parent.name != ".git"
            or not gitdir.is_dir()
        ):
            return None, None
        return gitdir.parent.parent.parent, gitdir

    def repair_worktrees(self, manifest):
        """换机后 git worktree 两头记的都是源节点的绝对路径：按清单找出工作目录里的工作树，
        把两头改成新路径。尽力而为，修不了不影响迁移结果。

        不调 git（git worktree repair 会顺着工作树里 .git 写的指向去改别的仓库）：只认一对互相
        对得上的记录——主仓库的 <主仓库>/.git/worktrees/<名字>/gitdir 记着 <工作树>/.git，而
        <工作树>/.git 写着 `gitdir: …/<主仓库>/.git/worktrees/<名字>`——两边都在工作目录里，
        都经逐级不跟随链接打开的描述符读写。对不上的跳过，记一行日志。
        """
        linked = {
            str(PurePosixPath(e["path"]).parent)
            for e in manifest
            if "link" not in e and PurePosixPath(e["path"]).name == ".git"
        }
        linked.discard(".")
        # <主仓库>/.git/worktrees/<名字>/gitdir 记着工作树 .git 的原路径。
        records = [
            PurePosixPath(e["path"]).parts
            for e in manifest
            if "link" not in e
            and PurePosixPath(e["path"]).name == "gitdir"
            and len(PurePosixPath(e["path"]).parts) >= 4
            and PurePosixPath(e["path"]).parts[-4:-2] == (".git", "worktrees")
        ]
        if not linked or not records:
            return
        try:
            root = os.open(self.root, NOFOLLOW_DIR)
        except OSError:
            return
        # 每条记录只读一次，从它记的路径推出工作树在哪（集合里查），按条目线性处理。整包复制没有
        # 平台给的时限：整次调用打开的目录总数按清单的文件数上限封顶（很深的目录结构每条记录要
        # 打开很多级），到顶就停。日志整次调用最多一行（只有数目，没有路径）。
        budget = [self.limits()[0]]
        repaired = skipped = 0
        stopped = None
        try:
            for parts in records:
                self.deadline.check()
                try:
                    outcome = self.repair_worktree(root, parts[:-4], parts[-2], linked, budget)
                except RepairBudget:
                    stopped = "too many directory opens"
                    break
                except (OSError, ValueError):
                    outcome = "skipped"
                repaired += outcome == "repaired"
                skipped += outcome == "skipped"
        finally:
            os.close(root)
            if stopped is not None:
                LOG.info(
                    "worktree repair stopped: %s (%d repaired, %d skipped)",
                    stopped,
                    repaired,
                    skipped,
                )
            elif skipped:
                LOG.info(
                    "worktree repair skipped records: %d repaired, %d skipped", repaired, skipped
                )

    def repair_worktree(self, root, main, name, linked, budget):
        """一条记录：主仓库（main 是它的各级目录名）里名为 name 的工作树记录。它记的原路径
        `…/<工作树>/.git` 里、在 linked（清单里工作树 .git 的位置）中的后缀就是工作树；对得上就
        改写两头，返回 "repaired"；有候选却对不上返回 "skipped"，没有候选返回 None。

        budget（[剩下几次]）是整次调用还能打开几级目录，用完抛 RepairBudget。"""
        record = (*main, ".git", "worktrees", name)
        if forbidden("/".join((*record, "gitdir")), True, False, True):
            return None
        spend(budget, len(record))
        folder = open_dirs_at(root, record)
        try:
            old = as_text(read_regular_at(folder, "gitdir", WORKTREE_RECORD_LIMIT)).strip()
            parts = old.split("/")
            if len(parts) < 2 or parts[-1] != ".git":
                return None
            places = [
                rel
                # 工作树在工作目录里最多这么深：只看记录末尾这几级，记录再长也不多算。
                for rel in (
                    "/".join(parts[i:-1])
                    for i in range(max(0, len(parts) - 1 - WORKTREE_DEPTH), len(parts) - 1)
                )
                if rel in linked
            ]
            for rel in places:
                if any(part in ("", ".", "..") for part in rel.split("/")) or forbidden(
                    rel + "/.git", True, False, True
                ):
                    continue
                spend(budget, len(rel.split("/")))
                tree = open_dirs_at(root, rel.split("/"))
                try:
                    pointer = as_text(read_regular_at(tree, ".git", WORKTREE_RECORD_LIMIT)).strip()
                    suffix = "/" + "/".join(record)
                    target = pointer[len("gitdir:") :].strip()
                    if not pointer.startswith("gitdir:") or not target.endswith(suffix):
                        continue
                    replace_at(tree, ".git", f"gitdir: {self.root}{suffix}\n".encode())
                    replace_at(folder, "gitdir", f"{self.root}/{rel}/.git\n".encode())
                    return "repaired"
                finally:
                    os.close(tree)
            return "skipped" if places else None
        finally:
            os.close(folder)

    def git_paths(self, args, repo):
        from .agent import MAX_BODY

        out = self.git(args, repo)
        # run_command 只读前 MAX_BODY 字节；截断的列表会把改动当成未改动，宁可整仓复制。
        if len(out.encode()) >= MAX_BODY - 16:
            raise self.error("Git 输出过长")
        return {name for name in out.split("\0") if name}

    def describe_repo(self, repo, rel):
        """能在目标节点重新克隆的仓库：返回 (描述, 与 HEAD 一致的已跟踪文件)。

        否则返回 None，整仓复制。
        """
        gitdir = repo / ".git"
        # 子模块、多工作树、浅克隆与 LFS 都无法靠克隆原样还原。
        if (repo / ".gitmodules").exists() or any(
            (gitdir / name).exists() for name in ("shallow", "worktrees", "modules", "lfs")
        ):
            return None
        try:
            url = self.git(["remote", "get-url", "origin"], repo).strip()
            # 带凭证、非 HTTPS/SSH 的远端不往外传，整仓复制。
            self.agent.git_source(url, any_host=True)
            head = self.git(["rev-parse", "--verify", "HEAD"], repo).strip()
            # 储藏、会话 worktree 存下的未提交改动（worktree.UNCOMMITTED_REF）也克隆不回来。
            if (
                not SHA.fullmatch(head)
                or self.optional(["rev-parse", "--verify", "--quiet", "refs/stash"], repo)
                or self.optional(["for-each-ref", "--count=1", "refs/coreman/uncommitted"], repo)
            ):
                return None
            branch = self.optional(["symbolic-ref", "--quiet", "--short", "HEAD"], repo)
            branches = []
            listing = self.git(
                [
                    "for-each-ref",
                    "--format=%(refname:short)%00%(objectname)%00%(upstream:short)",
                    "refs/heads",
                ],
                repo,
            )
            for line in listing.splitlines():
                name, sha, upstream = line.split("\0")
                branches.append({"name": name, "sha": sha, "upstream": upstream})
            local = ["--branches"] if branch else ["--branches", "HEAD"]
            unpushed = int(self.git(["rev-list", "--count", *local, "--not", "--remotes"], repo))
            bundle = None
            if unpushed:
                with tempfile.TemporaryDirectory() as tmp:
                    target = Path(tmp) / "repo.bundle"
                    self.git(["bundle", "create", str(target), *local, "--not", "--remotes"], repo)
                    if target.stat().st_size > BUNDLE_LIMIT:
                        return None
                    bundle = base64.b64encode(target.read_bytes()).decode()
            tracked = self.git_paths(["ls-files", "-z"], repo)
            if any(os.path.lexists(repo / name / ".git") for name in tracked):
                # 跟踪的是嵌套仓库（没有 .gitmodules）：克隆只还原出空目录，里面的改动会丢。
                return None
            options = ["diff", "--no-ext-diff", "--no-textconv", "--name-only", "-z"]
            options.append(SKIP_SUBMODULES)
            changed = self.git_paths([*options, "HEAD"], repo)
            deleted = self.git_paths([*options, "--diff-filter=D", "HEAD"], repo)
        except (self.error, ValueError):
            return None
        descriptor = {
            "path": rel,
            "url": url,
            "head": head,
            "branch": branch,
            "branches": branches,
            "bundle": bundle,
            "deleted": sorted(deleted),
        }
        return descriptor, tracked - changed

    def stage(self):
        transfer = self.data.get("transfer_id", "")
        if not re.fullmatch(r"[a-fA-F0-9-]{16,64}", transfer):
            raise self.error("迁移标识无效")
        stage = self.root.parent / (
            ".coreman-transfer-"
            + hashlib.sha256((str(self.root) + self.bot + transfer).encode()).hexdigest()[:32]
        )
        if stage.is_symlink():
            raise self.error("暂存目录无效")
        return stage

    def repo_stage(self, stage, repo):
        rel = repo.get("path") if isinstance(repo, dict) else None
        if not isinstance(rel, str):
            raise self.error("仓库描述无效")
        if rel:
            self.path(rel, transfer=True)
        return stage / "repos" / hashlib.sha256(rel.encode()).hexdigest()[:16]

    def clone(self):
        """换机：按源仓库描述在暂存区重新克隆，带回未推送的提交，还原分支、上游与 HEAD。

        用节点用户自己的 Git 凭证访问远端；失败时平台改为整仓复制。
        """
        from .agent import run_command

        stage = self.stage()
        repo = self.data.get("repo")
        dest = self.repo_stage(stage, repo)
        url, _ = self.agent.git_source(str(repo.get("url", "")), any_host=True)
        head, branch = str(repo.get("head", "")), str(repo.get("branch") or "")
        branches = repo.get("branches")
        if (
            not SHA.fullmatch(head)
            or not isinstance(branches, list)
            or len(branches) > 1000
            or any(not SHA.fullmatch(str(b.get("sha", ""))) for b in branches)
            or (branch and branch not in [b.get("name") for b in branches])
        ):
            raise self.error("仓库描述无效")
        sweep_stages(self.root.parent)
        stage.mkdir(mode=0o700, parents=True, exist_ok=True)
        if dest.exists():
            shutil.rmtree(dest)
        dest.parent.mkdir(exist_ok=True)
        deadline = time.monotonic() + 900
        env = {k: v for k, v in os.environ.items() if not k.startswith(("COREMAN_", "GIT_"))}
        env["GIT_TERMINAL_PROMPT"] = "0"
        base = ["git", "-c", "core.hooksPath=/dev/null", "-c", "protocol.file.allow=never"]

        def run(args, *, prefix=base):
            remaining = int(deadline - time.monotonic())
            if remaining <= 0:
                raise self.error("克隆超时")
            return run_command([*prefix, *args], timeout=remaining, env_override=env, git_auth=True)

        def git(*args, prefix=base):
            return run(["-C", str(dest), *args], prefix=prefix)

        # 只拉提交与目录树，文件内容在检出时按需取，历史很大的仓库也快。
        run(["clone", "--quiet", "--no-checkout", "--filter=blob:none", "--", url, str(dest)])
        if repo.get("bundle"):
            raw = base64.b64decode(str(repo["bundle"]), validate=True)
            if len(raw) > BUNDLE_LIMIT:
                raise self.error("仓库描述无效")
            bundle = dest.parent / (dest.name + ".bundle")
            bundle.write_bytes(raw)
            refspecs = ["+refs/*:refs/coreman-transfer/*"]
            if not branch:
                refspecs.append("+HEAD:refs/coreman-transfer/HEAD")
            # 暂存区里我们自己写的 bundle 文件：放开 file 协议只用于这一次读取。
            local = ["git", "-c", "core.hooksPath=/dev/null", "-c", "protocol.file.allow=always"]
            git("fetch", "--quiet", "--no-tags", str(bundle), *refspecs, prefix=local)
            bundle.unlink()
        wanted = set()
        for item in branches:
            name, upstream = str(item.get("name", "")), str(item.get("upstream") or "")
            git("check-ref-format", "--branch", name)
            git("update-ref", f"refs/heads/{name}", item["sha"])
            wanted.add(f"refs/heads/{name}")
            if upstream.startswith("origin/"):
                git("config", f"branch.{name}.remote", "origin")
                git("config", f"branch.{name}.merge", "refs/heads/" + upstream[len("origin/") :])
        if branch:
            git("symbolic-ref", "HEAD", f"refs/heads/{branch}")
        else:
            git("update-ref", "--no-deref", "HEAD", head)
        if git("rev-parse", "HEAD").strip() != head:
            raise self.error("克隆后的 HEAD 与源仓库不一致")
        # 克隆自带、源仓库没有的本地分支与 bundle 的临时引用都删掉。
        refs = git("for-each-ref", "--format=%(refname)", "refs/heads", "refs/coreman-transfer")
        for ref in refs.split():
            if ref not in wanted:
                git("update-ref", "-d", ref)
        git("reset", "--quiet", "--hard", "HEAD")
        return {"cloned": True}

    def direct_limits(self):
        """平台走局域网直连时带 limits=direct，上限放宽到 20 万个文件、32G。"""
        return self.data.get("limits") == "direct"

    def limits(self, direct=None):
        direct = self.direct_limits() if direct is None else direct
        return (DIRECT_MAX_FILES, DIRECT_MAX_TOTAL) if direct else (MAX_FILES, MAX_TOTAL)

    def validate_manifest(self, manifest, root, direct=None):
        max_files, max_total = self.limits(direct)
        if not isinstance(manifest, list) or len(manifest) > max_files:
            raise self.error("迁移清单无效")
        seen, total = set(), 0
        for entry in manifest:
            self.deadline.check()
            name = entry["path"]
            p = self.path(name, root, allow_link="link" in entry, transfer=True)
            if not name or str(PurePosixPath(name)) != name or name in seen:
                raise self.error("迁移清单路径冲突")
            seen.add(name)
            if "link" in entry:
                link = entry["link"]
                if not self.interpreter_link(name, link):
                    # 解释器链接照原样带、从不解析；别的链接才算出落点来核对。
                    target = (p.parent / link).resolve()
                    if (
                        os.path.isabs(link)
                        or not target.is_relative_to(root.resolve())
                        or forbidden(
                            target.relative_to(root.resolve()).as_posix(),
                            True,
                            False,
                            self.delta_mode,
                            self.carry,
                        )
                    ):
                        raise self.error("迁移链接越界")
            else:
                size = entry.get("size")
                if (
                    not isinstance(size, int)
                    or size < 0
                    or not re.fullmatch("[a-f0-9]{64}", entry.get("hash", ""))
                ):
                    raise self.error("迁移清单校验无效")
                total += size
        for name in seen:
            if any(str(p) in seen for p in PurePosixPath(name).parents if str(p) != "."):
                raise self.error("迁移清单目录冲突")
        if total > max_total:
            raise self.error("迁移超过大小限制")

    def import_(self):
        stage = self.stage()
        meta = stage / "transfer.json"
        files = stage / "files"
        if not meta.exists():
            manifest = self.data.get("manifest")
            self.validate_manifest(manifest, files)
            if not stage.exists():
                sweep_stages(self.root.parent)
            stage.mkdir(mode=0o700, parents=True, exist_ok=True)
            files.mkdir(exist_ok=True)
            meta.write_text(
                json.dumps(
                    {
                        "bot_id": self.bot,
                        "target": str(self.root),
                        "manifest": manifest,
                        "direct": self.direct_limits(),
                    }
                )
            )
            for entry in manifest:
                if "link" not in entry and entry["size"] == 0:
                    p = self.path(entry["path"], files, transfer=True)
                    p.parent.mkdir(parents=True, exist_ok=True)
                    p.touch()
        record = json.loads(meta.read_text())
        if (
            record["bot_id"] != self.bot
            or record["target"] != str(self.root)
            or ("manifest" in self.data and self.data["manifest"] != record["manifest"])
        ):
            raise self.error("迁移清单或归属发生变化")
        if not self.data.get("path"):
            return {"received": 0}
        entry = next((e for e in record["manifest"] if e["path"] == self.data["path"]), None)
        if not entry or "link" in entry:
            raise self.error("文件不在迁移清单中")
        if (
            not isinstance(self.data.get("data"), str)
            or len(self.data["data"]) > ((CHUNK + 2) // 3) * 4
        ):
            raise self.error("迁移分块超过大小限制")
        raw = base64.b64decode(self.data["data"], validate=True)
        p = self.path(entry["path"], files, transfer=True)
        received = p.stat().st_size if p.exists() else 0
        if (
            len(raw) > CHUNK
            or int(self.data.get("offset", 0)) != received
            or received + len(raw) > entry["size"]
        ):
            raise self.error("迁移分块大小或顺序不正确")
        p.parent.mkdir(parents=True, exist_ok=True)
        with p.open("ab") as f:
            f.write(raw)
        return {"received": received + len(raw)}

    def pack(self):
        """源节点整包换机：按清单把普通文件打成一个压缩包，平台按块读走后删掉暂存目录。

        链接不进包，目标节点照旧按清单重建。打包时逐个核对哈希，源文件在导出之后改过就停下；
        平台带 refresh 时改过的重取一份追加在包尾，结果里报 refreshed（新的清单项）与 gone
        （已经删掉的），取不到稳定内容的才停下，只报 unsettled（是哪个文件）。
        """
        try:
            return self.pack_files()
        except Unsettled as exc:
            return {"unsettled": str(exc)}

    def pack_files(self):
        stage = self.stage()
        pack = stage / PACK_NAME
        action = self.data.get("action")
        if action == "remove":
            if self.agent.direct is not None:
                self.agent.direct.withdraw(pack)
            shutil.rmtree(stage, ignore_errors=True)
            return {"removed": True}
        if action == "read":
            offset = int(self.data.get("offset", 0))
            length = int(self.data.get("length", CHUNK))
            if not pack.is_file() or offset < 0 or not 0 < length <= CHUNK:
                raise self.error("迁移压缩包不存在或读取范围无效")
            with pack.open("rb") as f:
                f.seek(offset)
                raw = f.read(length)
            return {
                "data": base64.b64encode(raw).decode(),
                "eof": offset + len(raw) >= pack.stat().st_size,
            }
        if action == "serve":
            # 直连拉取断了：包还在，按平台的令牌重新开放（守护进程重启后内存里的登记没了）。
            token, direct = self.data.get("serve_token"), self.agent.direct
            if (
                direct is None
                or not pack.is_file()
                or not isinstance(token, str)
                or not re.fullmatch("[0-9a-f]{64}", token)
            ):
                raise self.error("迁移压缩包不存在或读取范围无效")
            known = direct.serving(token, pack)
            return {"known": known, "served": direct.serve(token, pack)}
        if action != "create":
            raise self.error("迁移参数无效")
        manifest = self.data.get("manifest")
        self.validate_manifest(manifest, self.root)
        sweep_stages(self.root.parent)
        stage.mkdir(mode=0o700, parents=True, exist_ok=True)
        count = 0
        compress = self.data.get("compress", True)
        if not isinstance(compress, bool):
            raise self.error("迁移参数无效")
        skip_pack_hash = self.data.get("skip_pack_hash") is True
        # 宽容模式只用于增量同步的预同步：员工还在干活，打包途中改掉、删掉的文件跳过不算失败，
        # 第二遍（隔离之后，不带这个参数）再补。
        tolerant = self.delta_mode and self.data.get("tolerant") is True
        refresh = self.data.get("refresh") is True and not tolerant
        changed, refreshed, gone = [], [], []
        tar_mode = "w:gz" if compress else "w"
        tar_kwargs = {"compresslevel": PACK_LEVEL} if compress else {}
        with tarfile.open(pack, tar_mode, format=tarfile.PAX_FORMAT, **tar_kwargs) as tar:
            for entry in manifest:
                self.deadline.check()
                if "link" in entry:
                    continue
                info = tarfile.TarInfo(entry["path"])
                info.size, info.mode = entry["size"], 0o600
                movable = refresh and refreshable(entry["path"])
                try:
                    source = self.source_file(entry["path"])
                except (OSError, self.error) as exc:
                    if tolerant:
                        continue
                    if movable:
                        changed.append(entry)
                        continue
                    if refresh and isinstance(exc, OSError):
                        raise self.source_changed(entry["path"], refresh) from exc
                    raise
                with source as f:
                    reader = HashingReader(f, pad=tolerant or movable, deadline=self.deadline)
                    try:
                        tar.addfile(info, reader)
                    except OSError as exc:  # 文件变短了：tarfile 读不够 size 个字节
                        raise self.source_changed(entry["path"], refresh) from exc
                if reader.hash.hexdigest() != entry["hash"] and not tolerant:
                    if not movable:
                        raise self.source_changed(entry["path"], refresh)
                    changed.append(entry)
                    continue
                count += 1
            for entry in changed:
                latest = self.refresh_file(tar, stage, entry)
                if latest is None:
                    gone.append(entry["path"])
                else:
                    refreshed.append(latest)
                    count += 1
        result = {
            "size": pack.stat().st_size,
            "hash": None if skip_pack_hash else _call_digest(pack, self.deadline),
            "files": count,
        }
        if refresh:
            result["refreshed"], result["gone"] = refreshed, gone
        token = self.data.get("serve_token")
        if token is not None:
            # 平台要走局域网直连：登记到下载口，目标节点凭这个一次性令牌来拉。
            if not isinstance(token, str) or not re.fullmatch("[0-9a-f]{64}", token):
                raise self.error("迁移参数无效")
            direct = self.agent.direct
            result["served"] = direct is not None and direct.serve(token, pack)
        return result

    def source_changed(self, rel, named):
        """源文件途中变了。平台带 refresh 时由 pack 报出是哪个文件；不带的照原来那样报错。"""
        return Unsettled(rel) if named else self.error(SOURCE_CHANGED)

    def refresh_file(self, tar, stage, entry):
        """打包途中变了的文件：先抄进暂存目录，抄的前后大小与修改时间没变才算数，再追加进包。
        返回新的清单项；文件已经不在了返回 None；一直在变就停下。"""
        rel, copy = entry["path"], stage / "refreshed"
        for attempt in range(REFRESH_ATTEMPTS):
            if attempt:
                time.sleep(REFRESH_WAIT)
            self.deadline.check()
            try:
                source = self.source_file(rel)
            except (FileNotFoundError, NotADirectoryError):
                return None
            except OSError as exc:
                raise self.source_changed(rel, True) from exc
            h, size = hashlib.sha256(), 0
            with source as f, copy.open("wb") as out:
                before = os.fstat(f.fileno())
                # 只抄打开那一刻的长度：一直在追加的日志也有抄完的时候。
                while size < before.st_size and (
                    chunk := f.read(min(CHUNK, before.st_size - size))
                ):
                    self.deadline.check()
                    h.update(chunk)
                    out.write(chunk)
                    size += len(chunk)
                after = os.fstat(f.fileno())
            if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
                continue
            latest = {
                **entry,
                "size": size,
                "hash": h.hexdigest(),
                "mode": stat.S_IMODE(after.st_mode) & 0o777,
            }
            if "mtime" in entry:
                latest["mtime"] = int(after.st_mtime)
            info = tarfile.TarInfo(REFRESHED_PREFIX + rel)
            info.size, info.mode = size, 0o600
            with copy.open("rb") as f:
                tar.addfile(info, f)
            copy.unlink()
            return latest
        raise self.source_changed(rel, True)

    def source_file(self, rel):
        """打包时读源文件。会话状态镜像里的文件（员工写得到）只经目录描述符打开，不跟随链接。"""
        if self.state and PurePosixPath(rel).parts[:1] == (STATE_DIR,):
            from . import state_mirror

            try:
                return state_mirror.open_transfer_file(self.root, rel)
            except OSError as exc:
                raise self.error("源文件在复制时发生变化，请重试") from exc
        path = self.path(rel, transfer=True)
        if self.delta_mode:
            # 增量同步：与列清单一样从工作目录根起逐级不跟随链接打开。
            parts = PurePosixPath(rel).parts
            root = os.open(self.root, NOFOLLOW_DIR)
            try:
                folder = open_dirs_at(root, parts[:-1])
            finally:
                os.close(root)
            try:
                fd, _ = open_regular_at(folder, parts[-1])
            finally:
                os.close(folder)
        else:
            # 不跟随最后一级的链接、不在管道上等：导出之后被换掉的文件打开失败，不会卡住打包。
            fd = os.open(path, NOFOLLOW_READ)
            try:
                if not stat.S_ISREG(os.fstat(fd).st_mode):
                    raise OSError(errno.EINVAL, "not a regular file")
            except BaseException:
                os.close(fd)
                raise
        return os.fdopen(fd, "rb")

    def unpack(self):
        """目标节点整包换机：按顺序接收压缩包，收齐后核对大小与哈希，只按清单解出普通文件。

        不用 extractall：包里每一项都必须是清单里的普通文件、大小一致且只出现一次，逐个经
        path() 写进暂存目录，链接、目录项、越界路径一律拒绝。解完由 finish 照旧逐个核对哈希。
        """
        stage = self.stage()
        meta = stage / "transfer.json"
        if not meta.is_file():
            raise self.error("迁移清单尚未建立")
        record = json.loads(meta.read_text())
        if record["bot_id"] != self.bot or record["target"] != str(self.root):
            raise self.error("迁移清单或归属发生变化")
        pack = stage / PACK_NAME
        action = self.data.get("action")
        if action == "fetch":
            from . import direct_transfer

            size, token = self.data.get("size"), self.data.get("token")
            limit = DIRECT_PACK_LIMIT if record.get("direct") is True else PACK_LIMIT
            if (
                not isinstance(size, int)
                or not 0 < size <= limit
                or not isinstance(token, str)
                or not re.fullmatch("[0-9a-f]{64}", token)
                or not re.fullmatch("[0-9a-f]{64}", str(self.data.get("fingerprint") or ""))
                or direct_transfer.parse_address(self.data.get("address")) is None
            ):
                raise self.error("迁移参数无效")
            direct_transfer.start_fetch(
                str(self.data["address"]),
                token,
                str(self.data["fingerprint"]),
                size,
                pack,
                keep=self.data.get("keep") is True,
                resume=self.data.get("resume") is True,
            )
            return {"started": True}
        if action == "fetch-status":
            from . import direct_transfer

            return direct_transfer.status(pack)
        if action == "write":
            data = self.data.get("data")
            if not isinstance(data, str) or len(data) > ((CHUNK + 2) // 3) * 4:
                raise self.error("迁移分块超过大小限制")
            raw = base64.b64decode(data, validate=True)
            if int(self.data.get("offset", 0)) == 0:
                # 从头写：直连没拉完留下的半截不要。
                pack.unlink(missing_ok=True)
            received = pack.stat().st_size if pack.exists() else 0
            if (
                len(raw) > CHUNK
                or int(self.data.get("offset", 0)) != received
                or received + len(raw) > (DIRECT_PACK_LIMIT if record.get("direct") else PACK_LIMIT)
            ):
                raise self.error("迁移分块大小或顺序不正确")
            with pack.open("ab") as f:
                f.write(raw)
            return {"received": received + len(raw)}
        if action != "extract":
            raise self.error("迁移参数无效")
        compress = self.data.get("compress", True)
        if not isinstance(compress, bool):
            raise self.error("迁移参数无效")
        skip_pack_hash = self.data.get("skip_pack_hash") is True and self.data.get("hash") is None
        if (
            not pack.is_file()
            or pack.stat().st_size != self.data.get("size")
            or (not skip_pack_hash and _call_digest(pack, self.deadline) != self.data.get("hash"))
        ):
            raise self.error("迁移压缩包不完整或校验失败")
        files = stage / "files"
        replaced = self.replace_changed(record, files)
        wanted = {e["path"]: e for e in record["manifest"] if "link" not in e}
        # 增量同步的预同步（宽容模式）：源节点跳过了打包途中删掉的文件，包里可以少几项。
        partial = "delta" in record and self.data.get("tolerant") is True
        done = set()
        verified: dict[str, tuple[int, int, int, int, str]] = {}
        mismatch = self.error("迁移压缩包内容与清单不符")
        tar_mode = "r:gz" if compress else "r"
        with tarfile.open(pack, tar_mode) as tar:
            for member in tar:
                self.deadline.check()
                name = member.name
                if name in replaced:
                    # 打包途中变了的那一份：作数的是包尾重取的。
                    continue
                if name.startswith(REFRESHED_PREFIX):
                    name = name.removeprefix(REFRESHED_PREFIX)
                    if name not in replaced:
                        raise mismatch
                entry = wanted.get(name)
                if (
                    entry is None
                    or not member.isreg()
                    or name in done
                    or member.size != entry["size"]
                ):
                    raise mismatch
                target = self.path(name, files, transfer=True)
                target.parent.mkdir(parents=True, exist_ok=True)
                src = tar.extractfile(member)
                if src is None:
                    raise mismatch
                h = hashlib.sha256()
                written = 0
                with src, target.open("wb") as out:
                    while chunk := src.read(CHUNK):
                        self.deadline.check()
                        h.update(chunk)
                        out.write(chunk)
                        written += len(chunk)
                    out.flush()
                    st = os.fstat(out.fileno())
                if written != entry["size"] or h.hexdigest() != entry["hash"]:
                    target.unlink(missing_ok=True)
                    if partial:
                        done.add(name)
                        continue
                    raise self.error("迁移文件不完整或校验失败")
                verified[name] = (
                    st.st_ino,
                    st.st_size,
                    st.st_mtime_ns,
                    st.st_ctime_ns,
                    entry["hash"],
                )
                done.add(name)
        if len(done) != len(wanted) and not partial:
            raise mismatch
        stage_cache = getattr(self.agent, "stage_verified", None)
        if stage_cache is not None:
            lock = getattr(self.agent, "cache_lock", None)
            ctx = lock if lock is not None else contextlib.nullcontext()
            with ctx:
                if len(stage_cache) >= STAGE_VERIFIED_LIMIT:
                    stage_cache.clear()
                stage_cache[str(stage)] = verified
        if replaced:
            meta.write_text(json.dumps(record))
        pack.unlink()
        return {"extracted": len(done)}

    def replace_changed(self, record, files):
        """源节点打包时重取的文件（refreshed）与已经删掉的（gone）：改进这次迁移的清单里。
        返回这些路径。"""
        refreshed, gone = self.data.get("refreshed") or [], self.data.get("gone") or []
        if not refreshed and not gone:
            return set()
        listed = {e["path"] for e in record["manifest"] if "link" not in e}
        if not isinstance(refreshed, list) or not isinstance(gone, list):
            raise self.error("迁移参数无效")
        latest = {e["path"]: e for e in refreshed}
        names = set(latest) | set(gone)
        if (
            len(names) != len(refreshed) + len(gone)
            or not names <= listed
            or not all(refreshable(name) for name in names)
        ):
            raise self.error("迁移参数无效")
        record["manifest"] = [
            latest.get(e["path"], e) for e in record["manifest"] if e["path"] not in gone
        ]
        self.validate_manifest(record["manifest"], files, direct=record.get("direct") is True)
        for name in gone:
            self.path(name, files, transfer=True).unlink(missing_ok=True)
        if "delta" in record:
            if record["delta"].get("final") is not True:
                raise self.error("迁移参数无效")
            # 源上没有了：目标上留着的旧的一起删。
            record["delta"]["remove"] = [*record["delta"]["remove"], *gone]
        return names

    def delta(self):
        """增量同步（目标节点）：plan 拿源清单跟本目录比出要传、要删的；apply 把收到的落到位；
        abort 丢掉没做完的那一遍留下的暂存目录。"""
        from . import delta

        action = self.data.get("action")
        if action == "plan":
            return delta.plan(self)
        if action == "apply":
            return delta.apply(self)
        if action == "abort":
            # 这一遍没做完：暂存目录不要了。目录名由本目录、员工与迁移标识算出，删不到别人的。
            delta.guard(self)
            stage = self.stage()
            clear_stage_verified(self.agent, stage)
            shutil.rmtree(stage, ignore_errors=True)
            return {"removed": True}
        raise self.error("迁移参数无效")

    def skills(self):
        """换机后这些技能的文件在不在本目录里（在的不用重装）。"""
        from . import delta

        return delta.skills(self)

    def env(self):
        """依赖目录（见 envsync）：scan 在源节点找出来，probe 在目标节点核对。都只读。"""
        from . import envsync

        action = self.data.get("action")
        if action == "scan":
            return envsync.scan(self)
        if action == "probe":
            return envsync.probe(self)
        raise self.error("迁移参数无效")

    def install(self, files, replace=False):
        if self.root.exists() and not replace:
            names = [p.name for p in self.root.iterdir()]
            if names and not (names == [MARKER] and self.owned()):
                raise self.error("目标工作目录非空，未覆盖已有文件")
            if names:
                (self.root / MARKER).unlink()
            self.root.rmdir()
        self.init(files)
        if self.root.exists():
            # 换机「复制当前文件」即完全覆盖：原目录整体挪进暂存目录，随暂存目录一起删除。
            self.root.rename(files.parent / "replaced")
        files.rename(self.root)

    def finish(self):
        if self.owned():
            marker = marker_data(self.root)
            if marker.get("transfer_id") and marker["transfer_id"] == self.data.get("transfer_id"):
                return {"installed": True}
        stage = self.stage()
        files = stage / "files"
        record = json.loads((stage / "transfer.json").read_text())
        if (
            record["bot_id"] != self.bot
            or record["target"] != str(self.root)
            or ("manifest" in self.data and self.data["manifest"] != record["manifest"])
        ):
            raise self.error("迁移归属或清单无效")
        self.validate_manifest(record["manifest"], files, direct=record.get("direct") is True)
        for entry in record["manifest"]:
            self.deadline.check()
            if "link" in entry:
                continue
            p = self.path(entry["path"], files, transfer=True)
            if not verify_staged(self, stage, entry["path"], p, entry):
                raise self.error("迁移文件不完整或校验失败")
            p.chmod(int(entry.get("mode", 0o644)) & 0o777)
            if PurePosixPath(entry["path"]).parts[:1] == (STATE_DIR,):
                # 镜像目录只给本用户：解包时建的目录按默认权限，这里收紧。
                for parent in PurePosixPath(entry["path"]).parents:
                    if str(parent) != ".":
                        (files / parent).chmod(0o700)
        for entry in record["manifest"]:
            self.deadline.check()
            if "link" in entry:
                p = self.path(entry["path"], files, allow_link=True, transfer=True)
                p.parent.mkdir(parents=True, exist_ok=True)
                if p.is_symlink():
                    if os.readlink(p) != entry["link"]:
                        raise self.error("迁移链接发生变化")
                else:
                    p.symlink_to(entry["link"])
        self.restore_repos(stage, files)
        self.install(files, replace=self.data.get("replace") is True)
        # 目标目录已经替换到位，worktree 路径修复尽力而为；此时若到点只记一行日志，不能再报失败。
        try:
            self.repair_worktrees(record["manifest"])
        except self.error:
            LOG.info("worktree repair stopped: out of time")
        # 被替换的旧目录里可能有删不掉的只读目录；文件已经就位，清理失败不影响结果。
        clear_stage_verified(self.agent, stage)
        shutil.rmtree(stage, ignore_errors=True)
        return {"installed": True}

    def restore_repos(self, stage, files):
        """把暂存区克隆好的仓库放回清单复制的文件里：复制来的（改动、未跟踪）文件覆盖克隆结果，
        源上删掉的已跟踪文件也删掉。内层仓库先放，外层仓库再整体合并上去。"""
        repos = self.data.get("repos") or []
        if not isinstance(repos, list):
            raise self.error("迁移参数无效")
        for repo in sorted(repos, key=lambda r: -len(PurePosixPath(str(r.get("path"))).parts)):
            clone = self.repo_stage(stage, repo)
            if not (clone / ".git").is_dir() or (clone / ".git").is_symlink():
                raise self.error("仓库尚未克隆完成")
            rel = repo["path"]
            overlay = self.path(rel, files, transfer=True) if rel else files
            if overlay.is_symlink() or (overlay.exists() and not overlay.is_dir()):
                raise self.error("迁移清单目录冲突")
            if overlay.exists():
                merge_tree(overlay, clone)
            for name in repo.get("deleted") or []:
                try:
                    target = self.path(str(name), clone, allow_link=True, transfer=True)
                except self.error:
                    continue
                if target.is_symlink() or target.is_file():
                    target.unlink()
            if overlay.exists():
                shutil.rmtree(overlay)
            overlay.parent.mkdir(parents=True, exist_ok=True)
            clone.rename(overlay)

    @staticmethod
    def git_env():
        # Ignore inherited Git config, credential helpers and hooks, including repo config hooks.
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env.update(
            {
                "GIT_TERMINAL_PROMPT": "0",
                "GIT_LITERAL_PATHSPECS": "1",
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_CONFIG_GLOBAL": os.devnull,
                "GIT_SSH_COMMAND": "ssh -oBatchMode=yes",
                # 一律不联网；仓库配置里单独放开的传输方式也不认。
                "GIT_ALLOW_PROTOCOL": "",
            }
        )
        return env

    def check_git_config(self, path):
        """一份仓库配置里有执行类、凭证类设置就拒绝。内容交给 Git 自己解析：写法以它认的为准。"""
        # Existing repositories can contain local executable filters, includes or
        # alternate SSH/proxy programs. Never run admin Git with such configuration.
        # 不跟随链接、不在管道上等、有上限：读不了与读坏了一样当作配置无效。
        raw = read_small(path, GIT_CONFIG_LIMIT)
        if raw is None:
            raise self.error("Git 配置无效")
        try:
            # 从标准输入读、在根目录下跑：不会加载这个仓库的配置，也不跟随 include。
            listed = subprocess.run(
                ["git", "config", "--file", "-", "--no-includes", "--name-only", "-z", "--list"],
                input=raw,
                capture_output=True,
                cwd="/",
                env=self.git_env(),
                timeout=30,
                check=True,
            ).stdout
        except (OSError, subprocess.SubprocessError) as exc:
            raise self.error("Git 配置无效") from exc
        for name in filter(None, listed.decode(errors="replace").lower().split("\0")):
            if name.split(".", 1)[0] in {
                "include",
                "includeif",
                "filter",
                "credential",
                "alias",
                "url",
                "hook",
            }:
                raise self.error("Git 配置含不受支持的执行或凭证设置")
            if name.rsplit(".", 1)[-1] in {
                "sshcommand",
                "gitproxy",
                "askpass",
                "worktree",
                "pager",
                "editor",
                "uploadpack",
                "receivepack",
                "proxy",
            }:
                raise self.error("Git 配置含不受支持的执行设置")

    def git(self, args, repo=None):
        """只读查看工作目录的 Git 状态：不带凭证、不联网，仓库自带的执行类配置一律拒绝。"""
        repo = repo or self.root
        gitdir = repo / ".git"
        if (gitdir.exists() or gitdir.is_symlink()) and repo not in self.checked_repos:
            if not gitdir.is_dir() or gitdir.is_symlink():
                raise self.error("不支持链接或外部 Git 元数据目录")
            if (gitdir / "commondir").exists():
                raise self.error("不支持外部 Git 元数据目录")
            for parent, dirs, names in os.walk(gitdir):
                for name in dirs + names:
                    link = Path(parent) / name
                    if link.is_symlink():
                        LOG.warning(
                            "git metadata has a symlink: %s", link.relative_to(repo).as_posix()
                        )
                        raise self.error("Git 元数据包含不安全链接（是哪个见运行时日志）")
            # 主检出与每个链接 worktree 各自还可以有一份 config.worktree。
            extra = [gitdir / "config.worktree", *gitdir.glob("worktrees/*/config.worktree")]
            for path in [gitdir / "config", *(p for p in extra if os.path.lexists(p))]:
                self.check_git_config(path)
            self.checked_repos.add(repo)
        env = self.git_env()
        from .agent import run_command

        try:
            output = run_command(
                [
                    "git",
                    "-c",
                    "core.hooksPath=/dev/null",
                    "-c",
                    "credential.helper=",
                    "-c",
                    "core.fsmonitor=false",
                    "-c",
                    # 节点用户的全局忽略文件（~/.config/git/ignore）不该左右这里看到的变更。
                    "core.excludesFile=/dev/null",
                    "-c",
                    "protocol.allow=never",
                    *args,
                ],
                cwd=repo,
                env_override=env,
                stderr_to_stdout=False,
                timeout=120,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise self.error("Git 操作失败或超时") from exc
        return output.rstrip("\n")

    def optional(self, args, repo=None):
        try:
            return self.git(args, repo)
        except self.error:
            return ""

    def is_repo(self):
        gitdir = self.root / ".git"
        return gitdir.is_dir() and not gitdir.is_symlink()

    def git_status(self):
        """只读呈现：远端地址、分支、最近提交、未推送的提交数，以及有变化的文件。

        提交与推送由 AI 员工自己决定，这里只给管理员判断用。
        """
        if not self.is_repo():
            return {"initialized": False}
        # -z 保留中文与特殊字符路径；重命名项后面跟着一个原路径记录。未跟踪目录只列一项。
        raw = self.git(
            ["status", "--porcelain=v1", "-z", "--untracked-files=normal", SKIP_SUBMODULES]
        )
        entries, skip = [], False
        for line in raw.split("\0"):
            if skip:
                skip = False
                continue
            if len(line) < 4:
                continue
            status, name = line[:2], line[3:]
            skip = "R" in status or "C" in status
            if not forbidden(name.rstrip("/")):
                entries.append({"path": name, "status": status})
        head = self.optional(
            ["log", "-1", "--no-show-signature", "--format=%h%x00%s%x00%cI"]
        ).split("\0")
        ahead = self.optional(["rev-list", "--count", "@{upstream}..HEAD"])
        return {
            "initialized": True,
            "remote": redact(self.optional(["remote", "get-url", "origin"])),
            "branch": self.optional(["symbolic-ref", "--quiet", "--short", "HEAD"]),
            "upstream": self.optional(
                ["rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{upstream}"]
            ),
            "ahead": int(ahead) if ahead.isdigit() else None,
            "head": {"hash": head[0], "subject": head[1], "date": head[2]}
            if len(head) == 3
            else None,
            "files": entries[:1000],
            "truncated": len(entries) > 1000,
        }

    def git_diff(self):
        """单个文件相对最近一次提交的改动；未跟踪的文件按全部新增呈现。只读、限长。"""
        name = self.data.get("path")
        path = self.path(name, allow_link=True)
        if not self.is_repo():
            raise self.error("工作目录不是 Git 仓库")
        listing = ["status", "--porcelain=v1", "-z", "--untracked-files=all", SKIP_SUBMODULES]
        state = self.git([*listing, "--", name])
        if state.startswith("??"):
            text = untracked_diff(name, path)
        else:
            options = ["--no-ext-diff", "--no-textconv", "--no-color"]
            options += [SKIP_SUBMODULES, "--submodule=short"]
            if self.optional(["rev-parse", "--verify", "HEAD"]):
                text = self.git(["diff", *options, "HEAD", "--", name])
            else:
                text = "\n".join(
                    part
                    for part in (
                        self.git(["diff", "--cached", *options, "--", name]),
                        self.git(["diff", *options, "--", name]),
                    )
                    if part
                )
        raw = text.encode()
        return {
            "path": name,
            "diff": raw[:MAX_DIFF].decode(errors="ignore"),
            "truncated": len(raw) > MAX_DIFF,
        }

    def dispatch(self):
        name = self.data["type"].removeprefix("workspace-").replace("-", "_")
        if name == "import":
            name = "import_"
        if name not in {
            "info",
            "init",
            "list",
            "read",
            "write",
            "export",
            "import_",
            "pack",
            "unpack",
            "finish",
            "clone",
            "git_status",
            "git_diff",
            "probe",
            "remove",
            "retire",
            "delta",
            "skills",
            "env",
        }:
            raise self.error("不支持的工作区操作")
        try:
            return {"success": True, **getattr(self, name)()}
        except InstructionsConflict as exc:
            return {"success": False, "code": "instructions_conflict", "message": str(exc)}
        except self.error:
            raise
        except (OSError, ValueError, KeyError, TypeError, RuntimeError) as exc:
            raise self.error("工作区操作失败，请检查文件、目录及迁移参数") from exc
