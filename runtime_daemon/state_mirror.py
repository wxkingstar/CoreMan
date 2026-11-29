"""会话状态镜像：每轮结束把一个 relay 会话的原生文件留一份在员工工作目录的
`.coreman-state/<后端>/<relay 会话>/` 里。换到看得见同一份目录的实例、或目录随换机搬走之后，
下一轮开始前从这里恢复，驱动照常原生续聊。

「一个会话由哪些文件组成」沿用换机导出的定义（Agent.session_files），恢复时落到原生位置也走
换机导入的那套路径校验（Agent.session_path）。本机那份始终是工作副本，这里只是副本。

镜像目录里的东西：
- `files/<区域>/<相对路径>`：原生文件的副本。对话记录只追加，镜像时只补新增的字节。
- `manifest.json`：最近一次完整镜像的清单（各文件的字节数、是哪个实例写的）。恢复只认清单里的
  字节数，镜像到一半的内容不会被恢复出去。
- `turn.open`：这个会话有一轮开始了、它的镜像还没落好；内容是开这一轮的实例。别的实例看到它，
  就知道清单可能比实际的会话旧。

只在平台要求时工作（对话请求带 `state_mirror`）：平台没开时这里不起线程、不碰磁盘。
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import time
from pathlib import Path, PurePosixPath

from .agent import SESSION_ID, OperationError, atomic_write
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
# 一次镜像最多做这么久；没做完的部分下一轮接着补。
MIRROR_SECONDS = 60.0
# 开轮前看到别的实例留下的 turn.open 时，最多等这么久让那边镜像完。
RESTORE_WAIT = 5.0
RESTORE_POLL = 0.2
# 导出、查询前等刚结束的那一轮镜像完，最多这么久。
IDLE_WAIT = 30.0
DEFAULT_TTL_HOURS = 72
PRUNE_EVERY = 3600.0


class Expired(Exception):
    """镜像超过了时限：已写进去的部分留着（都是原生文件的前缀），下一轮接着补。"""


def session_dir(workspace: Path, provider: str, sid: str, *, create: bool = False) -> Path | None:
    """这个会话的镜像目录；路径上有链接、被文件占着，或还没有且不让建时返回 None。"""
    current = workspace
    for part in (STATE_DIR, provider, sid):
        current = current / part
        if current.is_symlink() or (current.exists() and not current.is_dir()):
            return None
        if not current.exists():
            if not create:
                return None
            current.mkdir(mode=0o700, exist_ok=True)
            if part == STATE_DIR:
                # 目录自带忽略规则：员工的仓库不管有没有自己的 .gitignore，都不会把镜像提交进去。
                atomic_write(current / ".gitignore", "*\n")
    return current


def inside(folder: Path, *parts: str) -> Path | None:
    """folder 下的一个路径；途中有链接就不用。"""
    current = folder
    for part in parts:
        current = current / part
        if current.is_symlink():
            return None
    return current


def read_manifest(folder: Path) -> dict | None:
    path = folder / MANIFEST
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > MANIFEST_LIMIT:
            return None
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    files = data.get("files") if isinstance(data, dict) else None
    if not isinstance(files, list) or len(files) > MAX_FILES:
        return None
    for item in files:
        size = item.get("size") if isinstance(item, dict) else None
        if (
            not isinstance(item, dict)
            or item.get("area") not in AREAS
            or not isinstance(item.get("path"), str)
            or not isinstance(size, int)
            or isinstance(size, bool)
            or size < 0
        ):
            return None
    return data


def read_mark(folder: Path) -> str | None:
    """turn.open 里记的实例；没有这个文件返回 None，读不出来按「别的实例」算。"""
    path = folder / OPEN_MARK
    if not path.exists() and not path.is_symlink():
        return None
    try:
        return path.read_text(errors="replace").strip()[:200] if path.is_file() else ""
    except OSError:
        return ""


def mark_open(agent, working_dir: str, sid: str) -> bool:
    """记下这个会话有一轮开始了。镜像目录用不了时返回 False，这一轮就不镜像。"""
    folder = session_dir(agent.workspace(working_dir), agent.provider, sid, create=True)
    if folder is None:
        return False
    atomic_write(folder / OPEN_MARK, agent.relay_id)
    return True


def same_prefix(src: Path, dst: Path, size: int) -> bool:
    """dst 的前 size 字节是不是和 src 的一样：只比末尾一小段，够认出「同一份文件接着写」。"""
    window = min(size, TAIL)
    with src.open("rb") as a, dst.open("rb") as b:
        a.seek(size - window)
        b.seek(size - window)
        return a.read(window) == b.read(window)


def sync_file(src: Path, dst: Path, size: int, deadline: float, invalidate) -> None:
    """把 src 的前 size 字节镜像到 dst：dst 已是它的前缀就只补后面的，否则整份重写。

    重写之前先调 invalidate()（作废清单）：重写到一半的文件不能按旧清单恢复出去。
    """
    have = dst.stat().st_size if dst.is_file() and not dst.is_symlink() else -1
    if 0 <= have <= size and same_prefix(src, dst, have):
        offset = have
    else:
        offset = 0
        invalidate()
        if dst.is_symlink() or dst.exists():
            dst.unlink()
    dst.parent.mkdir(parents=True, exist_ok=True)
    with src.open("rb") as reader, dst.open("ab") as writer:
        os.chmod(dst, 0o600)
        reader.seek(offset)
        left = size - offset
        while left > 0:
            if time.monotonic() > deadline:
                raise Expired
            chunk = reader.read(min(COPY_CHUNK, left))
            if not chunk:
                break
            writer.write(chunk)
            left -= len(chunk)


def drop(workspace: Path, provider: str, sid: str) -> None:
    folder = session_dir(workspace, provider, sid)
    if folder is not None:
        shutil.rmtree(folder, ignore_errors=True)


def mirror(
    agent,
    working_dir: str,
    sid: str,
    *,
    max_bytes: int = MAX_BYTES,
    seconds: float = MIRROR_SECONDS,
) -> str:
    """把会话的原生文件镜像到工作目录。返回 mirrored / absent（本机没有这个会话）/ oversized。

    超时抛 Expired：清单不更新、turn.open 留着，别的实例据此知道镜像不是最新的。
    """
    if agent.provider not in PROVIDERS or not SESSION_ID.fullmatch(sid):
        return "absent"
    deadline = time.monotonic() + seconds
    workspace = agent.workspace(working_dir)
    found = agent.session_files(working_dir, sid, with_worktree=True, export=False)
    if found is None:
        folder = session_dir(workspace, agent.provider, sid)
        if folder is not None and read_manifest(folder) is None:
            # 这一轮没留下原生会话，也没有更早的镜像：没有什么可过期的，不留标记。
            (folder / OPEN_MARK).unlink(missing_ok=True)
        return "absent"
    bases, candidates = found
    entries = [
        (area, path.relative_to(bases[area]).as_posix(), path, path.stat().st_size)
        for area, path in candidates
        # 驱动会话目录里还没导入的那份导出不算会话的一部分：镜像自己现导一份。
        if not (area == "relay" and path.name == OPENCODE_EXPORT)
    ]
    total = sum(size for _area, _rel, _path, size in entries)
    if len(entries) > MAX_FILES or total > max_bytes:
        drop(workspace, agent.provider, sid)
        return "oversized"
    folder = session_dir(workspace, agent.provider, sid, create=True)
    if folder is None:
        raise OperationError("会话状态镜像目录不可用")

    def invalidate() -> None:
        (folder / MANIFEST).unlink(missing_ok=True)

    listed = []
    for area, rel, path, size in entries:
        dst = inside(folder, FILES, area, *PurePosixPath(rel).parts)
        if dst is None:
            raise OperationError("会话状态镜像目录不可用")
        sync_file(path, dst, size, deadline, invalidate)
        listed.append({"area": area, "path": rel, "size": size})
    if agent.provider == "opencode":
        dst = inside(folder, FILES, "relay", sid, OPENCODE_EXPORT)
        invalidate()
        left = max(1.0, deadline - time.monotonic())
        if dst is None or not agent.opencode_export(sid, dst, timeout=left):
            raise OperationError("OpenCode 会话导出失败")
        size = dst.stat().st_size
        if total + size > max_bytes:
            drop(workspace, agent.provider, sid)
            return "oversized"
        listed.append({"area": "relay", "path": f"{sid}/{OPENCODE_EXPORT}", "size": size})
    # 清单之外的旧副本删掉（如换了 thread 之后原来那份 rollout）。
    keep = {(item["area"], item["path"]) for item in listed}
    root = folder / FILES
    for parent, dirs, names in os.walk(root, followlinks=False):
        dirs[:] = [d for d in dirs if not (Path(parent) / d).is_symlink()]
        for name in names:
            path = Path(parent) / name
            rel = path.relative_to(root).as_posix()
            area, _, rest = rel.partition("/")
            if (area, rest) not in keep:
                path.unlink(missing_ok=True)
    atomic_write(
        folder / MANIFEST,
        json.dumps(
            {
                "version": 1,
                "provider": agent.provider,
                "session": sid,
                "writer": agent.relay_id,
                "updated_at": int(time.time()),
                "files": listed,
            }
        ),
    )
    (folder / OPEN_MARK).unlink(missing_ok=True)
    return "mirrored"
