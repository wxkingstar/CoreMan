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
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import stat
import tempfile
import time
from collections.abc import Callable
from pathlib import Path, PurePosixPath

from .agent import SESSION_ID, OperationError
from .workspace import STATE_DIR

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
# 镜像目录里的目录最多这么深：员工造的深层目录不能把清理拖进无底的递归。
MAX_DEPTH = 64
# 一次镜像最多做这么久；没做完的部分下一轮接着补。
MIRROR_SECONDS = 60.0
# 开轮前看到别的实例留下的 turn.open 时，最多等这么久让那边镜像完。
RESTORE_WAIT = 5.0
RESTORE_POLL = 0.2
# 导出、查询前等刚结束的那一轮镜像完，最多这么久。
IDLE_WAIT = 30.0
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
    """工作目录下的 `.coreman-state/`。新建时放一份忽略规则：员工的仓库不管有没有自己的
    .gitignore，都不会把镜像提交进去。"""
    top = os.open(workspace, DIR_FLAGS)
    try:
        state, created = open_dir(top, STATE_DIR, create=create)
    finally:
        os.close(top)
    if created:
        try:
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


def replace_file(parent: int, name: str, data: bytes) -> None:
    """原子写 parent 下的一份文件（0600）：同目录里 O_EXCL 建临时文件，写完再改名替换。"""
    check_name(name)
    part = f".{name}.coreman-{os.urandom(8).hex()}"
    fd = os.open(
        part, os.O_WRONLY | os.O_CREAT | os.O_EXCL | NOFOLLOW | CLOEXEC, 0o600, dir_fd=parent
    )
    try:
        try:
            os.fchmod(fd, 0o600)
            write_at(fd, data, 0)
        finally:
            os.close(fd)
        os.replace(part, name, src_dir_fd=parent, dst_dir_fd=parent)
    except BaseException:
        try:
            os.unlink(part, dir_fd=parent)
        except OSError:
            pass
        raise


def unlink_quietly(parent: int, name: str) -> None:
    try:
        os.unlink(name, dir_fd=parent)
    except FileNotFoundError:
        pass


def remove_contents(fd: int, depth: int = 0) -> None:
    """删掉目录 fd 里的一切：只沿着打开的描述符往下走，链接只删链接本身。"""
    if depth > MAX_DEPTH:
        raise Refused("镜像目录过深")
    for entry in list(os.scandir(fd)):
        try:
            if entry.is_dir(follow_symlinks=False):
                child, _created = open_dir(fd, entry.name)
                try:
                    remove_contents(child, depth + 1)
                finally:
                    os.close(child)
                os.rmdir(entry.name, dir_fd=fd)
            else:
                os.unlink(entry.name, dir_fd=fd)
        except FileNotFoundError:
            continue


def remove_session(backend: int, sid: str, folder: int | None = None) -> None:
    """删掉一个会话的镜像：先撤清单，免得半删的目录还像一份完整的镜像。"""
    own = folder is None
    if folder is None:
        folder, _created = open_dir(backend, sid)
    try:
        unlink_quietly(folder, MANIFEST)
        remove_contents(folder)
    finally:
        if own:
            os.close(folder)
    os.rmdir(sid, dir_fd=backend)


# ---- 清单与标记 ----


def read_manifest(folder: int) -> dict | None:
    """会话镜像目录（描述符）里的清单；不像样（含重复的文件）时返回 None。"""
    try:
        data = json.loads(read_file(folder, (MANIFEST,), MANIFEST_LIMIT))
    except (OSError, ValueError):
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
    return data


def read_mark(folder: int) -> str | None:
    """turn.open 里记的实例；没有这个文件返回 None，读不出来（链接、过大）按「别的实例」算。"""
    try:
        return read_file(folder, (OPEN_MARK,), MARK_LIMIT).decode(errors="replace").strip()
    except FileNotFoundError:
        return None
    except OSError:
        return ""


def mark_open(agent, working_dir: str, sid: str) -> bool:
    """记下这个会话有一轮开始了。镜像目录用不了时返回 False，这一轮就不镜像。"""
    if not SUPPORTED or agent.provider not in PROVIDERS or not SESSION_ID.fullmatch(sid):
        return False
    try:
        folder = open_session(agent.workspace(working_dir), agent.provider, sid, create=True)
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
    """把 source 的前 size 字节镜像到 parent 下的 name：已是它的前缀就只补后面的，否则整份重写。

    重写之前先调 invalidate()（作废清单）：重写到一半的文件不能按旧清单恢复出去。返回镜像里
    真正落下的字节数（对话记录截到最后一个完整的行）；源文件比预期短（拷贝途中被截短）时返回 None。
    """
    target = open_target(parent, name)
    try:
        have = os.fstat(target).st_size
        if have <= size and same_prefix(source, target, have):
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


def open_source(path: Path, expected: os.stat_result) -> int | None:
    """本机的一份原生文件：不跟随链接，必须仍是列文件时 lstat 到的那份普通文件。"""
    try:
        fd = os.open(path, READ_FLAGS)
    except OSError:
        return None
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or (info.st_dev, info.st_ino) != (
        expected.st_dev,
        expected.st_ino,
    ):
        os.close(fd)
        return None
    return fd


def clean_files(
    fd: int, keep: set[tuple[str, ...]], before_remove: Callable[[], None], prefix=()
) -> None:
    """删掉 files/ 下清单之外的旧副本（如换了 thread 之后原来那份 rollout）。"""
    if len(prefix) > MAX_DEPTH:
        return
    for entry in list(os.scandir(fd)):
        rel = (*prefix, entry.name)
        try:
            if entry.is_dir(follow_symlinks=False):
                child, _created = open_dir(fd, entry.name)
                try:
                    clean_files(child, keep, before_remove, rel)
                finally:
                    os.close(child)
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


def drop(workspace: Path, provider: str, sid: str) -> None:
    try:
        state = open_state(workspace)
        try:
            backend = open_dirs(state, (provider,))
        finally:
            os.close(state)
        try:
            remove_session(backend, sid)
        finally:
            os.close(backend)
    except OSError:
        pass


def mirror(
    agent,
    working_dir: str,
    sid: str,
    *,
    max_bytes: int = MAX_BYTES,
    seconds: float = MIRROR_SECONDS,
) -> str:
    """把会话的原生文件镜像到工作目录。返回 mirrored / absent（本机没有这个会话，或镜像目录
    用不了）/ oversized / incomplete（源文件在拷贝途中变了、镜像目录里有东西被换掉：这一轮没镜像完，
    turn.open 留着，下一轮接着补）。

    超时抛 Expired：清单不更新、turn.open 留着，别的实例据此知道镜像不是最新的。除此之外不抛异常。
    """
    if not SUPPORTED or agent.provider not in PROVIDERS or not SESSION_ID.fullmatch(sid):
        return "absent"
    deadline = time.monotonic() + seconds
    try:
        workspace = agent.workspace(working_dir)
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
                unlink_quietly(folder, OPEN_MARK)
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
        if not stat.S_ISREG(info.st_mode):
            complete = False
            continue
        entries.append((area, rel, path, info))
    total = sum(info.st_size for _area, _rel, _path, info in entries)
    if len(entries) > MAX_FILES or total > max_bytes:
        drop(workspace, agent.provider, sid)
        return "oversized"
    try:
        folder = open_session(workspace, agent.provider, sid, create=True)
    except OSError:
        return "absent"
    try:
        return mirror_into(agent, workspace, folder, sid, entries, complete, max_bytes, deadline)
    except Expired:
        raise
    except (OSError, ValueError, OperationError) as exc:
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
    for area, rel, path, info in entries:
        parts = PurePosixPath(rel).parts
        source = open_source(path, info)
        if source is None:
            # 列文件之后变成了链接或不再是那份文件：不拷，这次也不算镜像完。
            complete = False
            continue
        try:
            parent = open_dirs(folder, (FILES, area, *parts[:-1]), create=True)
            try:
                size = sync_file(
                    source, parent, parts[-1], info.st_size, deadline, invalidate, area in LOG_AREAS
                )
            finally:
                os.close(parent)
        finally:
            os.close(source)
        if size is None:
            # 源文件在拷贝途中被截短：清单不能替没拷到的字节作保，下一轮重新来。
            invalidate()
            return "incomplete"
        total += size
        listed.append({"area": area, "path": rel, "size": size})
    if agent.provider == "opencode":
        invalidate()
        data = export_opencode(agent, sid, deadline, max_bytes - total)
        if data == b"":
            drop(workspace, agent.provider, sid)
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
        clean_files(files, keep, before_remove)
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
    unlink_quietly(folder, OPEN_MARK)
    return "mirrored"


# ---- 恢复 ----


def install(folder: int, area: str, parts, expected, target: Path, size: int) -> None:
    """把镜像里的一份文件（前 size 字节）装到原生位置：先写临时文件再原子替换，与换机导入一致。

    expected 是核对时那份文件的（设备，inode）：之后被换成别的文件就不装。
    """
    source = None
    *dirs, name = parts
    parent = open_dirs(folder, (FILES, area, *dirs))
    try:
        source = open_regular(parent, name)
    finally:
        os.close(parent)
    try:
        info = os.fstat(source)
        if (info.st_dev, info.st_ino) != expected or info.st_size < size:
            raise Refused("会话状态镜像在恢复途中被改动")
        target.parent.mkdir(parents=True, exist_ok=True)
        part = target.parent / f".{target.name}.coreman-{os.urandom(8).hex()}"
        fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL | NOFOLLOW | CLOEXEC, 0o600)
        try:
            try:
                position = 0
                while position < size:
                    chunk = os.pread(source, min(COPY_CHUNK, size - position), position)
                    if not chunk:
                        raise Refused("会话状态镜像不完整")
                    write_at(fd, chunk, position)
                    position += len(chunk)
                os.fchmod(fd, 0o600)
            finally:
                os.close(fd)
            os.replace(part, target)
        finally:
            part.unlink(missing_ok=True)
    finally:
        os.close(source)


def mirror_file(folder: int, area: str, parts) -> os.stat_result | None:
    """镜像里一份文件的 fstat；没有、是链接或不是普通文件时为 None。"""
    *dirs, name = parts
    try:
        parent = open_dirs(folder, (FILES, area, *dirs))
        try:
            fd = open_regular(parent, name)
        finally:
            os.close(parent)
    except OSError:
        return None
    try:
        return os.fstat(fd)
    finally:
        os.close(fd)


def restore(
    agent,
    working_dir: str,
    sid: str,
    *,
    has_fallback: bool = False,
    wait: float = RESTORE_WAIT,
) -> str:
    """开轮前：本机没有这个会话的原生文件、或比镜像短时，从镜像恢复。返回 none / restored / stale。

    - turn.open 是本实例留下的：本机上一轮之后还没镜像成，本机的原生文件才是最新的，不恢复。
    - 是别的实例留下的：那边可能正在镜像，等一小会儿。一直不消失就当镜像是旧的：本机什么都没有、
      平台又带了续接文本时不恢复（返回 stale，由驱动用文本开新会话，不悄悄丢掉最近几轮），
      其余情况恢复到清单为止（总比本机更旧的那份新）。
    """
    if not SUPPORTED or agent.provider not in PROVIDERS or not SESSION_ID.fullmatch(sid):
        return "none"
    try:
        folder = open_session(agent.workspace(working_dir), agent.provider, sid)
    except OSError:
        return "none"
    try:
        return restore_from(agent, working_dir, sid, folder, has_fallback, wait)
    finally:
        os.close(folder)


def restore_from(agent, working_dir, sid, folder, has_fallback, wait) -> str:
    mark = read_mark(folder)
    if mark == agent.relay_id:
        return "none"
    deadline = time.monotonic() + wait
    while mark is not None and time.monotonic() < deadline:
        time.sleep(RESTORE_POLL)
        mark = read_mark(folder)
    manifest = read_manifest(folder)
    if (
        manifest is None
        or manifest.get("provider") != agent.provider
        or manifest.get("session") != sid
    ):
        return "none"
    thread = ""
    if agent.provider == "codex":
        try:
            raw = read_file(folder, (FILES, "relay", sid, "codex_thread.txt"), MARK_LIMIT)
            thread = raw.decode(errors="replace").strip()
        except OSError:
            thread = ""
    plan = []
    for item in manifest["files"]:
        area, rel, size = item["area"], item["path"], item["size"]
        parts = PurePosixPath(rel).parts
        # 只恢复属于这个会话的文件：清单在员工写得到的目录里，不能凭它去动别的会话。
        if area == "codex":
            owned = bool(thread) and rel.endswith(f"-{thread}.jsonl")
        else:
            owned = parts[:1] in ((sid,), (f"{sid}.jsonl",))
        try:
            target = agent.session_path(working_dir, area, rel)
        except OperationError:
            return "none"
        info = mirror_file(folder, area, parts) if parts else None
        usable = info is not None and info.st_size >= size
        if not owned or not usable:
            if area in LOG_AREAS or not owned:
                return "none"
            continue
        plan.append((area, parts, (info.st_dev, info.st_ino), target, size))

    def short(target: Path, size: int) -> bool:
        return not target.is_file() or target.stat().st_size < size

    logs = [step for step in plan if step[0] in LOG_AREAS]
    if logs:
        behind = any(short(target, size) for _area, _parts, _ident, target, size in logs)
        empty = not any(target.is_file() for _area, _parts, _ident, target, _size in logs)
    else:
        # OpenCode 没有可比大小的原生文件：镜像是别的实例写的、或本机没有绑定，就算落后。
        bound = agent.opencode_session(sid) is not None
        behind = manifest.get("writer") != agent.relay_id or not bound
        empty = not bound
    if not plan or not behind:
        return "none"
    if mark is not None and has_fallback and empty:
        return "stale"
    for area, parts, ident, target, size in plan:
        if area in LOG_AREAS and not short(target, size):
            continue
        install(folder, area, parts, ident, target, size)
    return "restored"


# ---- 查询与清理 ----


def status(agent, working_dir: str, sids: list[str]) -> dict:
    """这些会话的镜像情况。会话列表不像样（不是列表、超过 500 个、有不是 uuid 的）时两项都为空。

    available：这个目录里有完整的镜像（有清单、没有未落好的一轮）。
    current：在此之上，镜像与本机的原生文件一致，换走时不用再逐个搬会话文件。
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
        workspace = agent.workspace(working_dir)
    except (OSError, OperationError):
        return result
    for sid in sids:
        try:
            folder = open_session(workspace, agent.provider, sid)
        except OSError:
            continue
        try:
            manifest = read_manifest(folder)
            mark = read_mark(folder)
        finally:
            os.close(folder)
        if (
            manifest is None
            or mark is not None
            or manifest.get("provider") != agent.provider
            or manifest.get("session") != sid
        ):
            continue
        available.append(sid)
        try:
            found = agent.session_files(working_dir, sid, with_worktree=True, export=False)
            if found is None:
                continue
            bases, candidates = found
            native = {
                (area, path.relative_to(bases[area]).as_posix()): path.stat().st_size
                for area, path in candidates
                if not (area == "relay" and path.name == OPENCODE_EXPORT)
            }
        except (OSError, ValueError, OperationError):
            continue
        listed = {
            (item["area"], item["path"]): item["size"]
            for item in manifest["files"]
            if not (item["area"] == "relay" and item["path"].endswith("/" + OPENCODE_EXPORT))
        }
        # OpenCode 的会话在数据库里比不了大小：清单是本实例写的、之后没有新的一轮，就是一致的。
        if native == listed and (
            agent.provider != "opencode" or manifest.get("writer") == agent.relay_id
        ):
            current.append(sid)
    return result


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
    """删掉闲置超过会话有效期的镜像：平台那边这些会话早已换新，留着只占地方。返回删了几个。"""
    if not SUPPORTED:
        return 0
    cutoff = (time.time() if now is None else now) - ttl_hours * 3600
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
                entries = list(os.scandir(backend))
            except OSError:
                os.close(backend)
                continue
            try:
                for entry in entries:
                    try:
                        if not SESSION_ID.fullmatch(entry.name) or not entry.is_dir(
                            follow_symlinks=False
                        ):
                            continue
                        folder, _created = open_dir(backend, entry.name)
                        try:
                            if idle_since(folder) >= cutoff:
                                continue
                            remove_session(backend, entry.name, folder)
                        finally:
                            os.close(folder)
                        removed += 1
                    except OSError:
                        continue
            finally:
                os.close(backend)
    finally:
        os.close(state)
    return removed
