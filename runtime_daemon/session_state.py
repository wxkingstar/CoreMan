"""会话状态存进平台对象存储：不放工作目录，换到别的实例后开轮前取回。

本机那份镜像（见 state_mirror）放在 `<数据目录>/session-state/<工作目录的哈希>/` 下。每轮镜像做完，
`push` 只把上次存过之后新增、改动的字节拼成一个对象传上去；开轮前 `pull` 发现平台存着的比本机这份新
（在别的实例上续过），就把缺的对象取回来应用到本机这份镜像上，再由 state_mirror.restore 照常恢复。

本机这份旁边的 `stored.json` 记着它与平台上哪一代对应：有哪些对象、各文件存了多长、内容的校验值。
对不上（被改过、中途断了）就重新取、重新存一份完整的。平台一侧见 coreman/core/session_states.py。

这里出任何问题都不影响这一轮对话：没存上的，平台按「不是最新」处理，换机时照旧从原节点搬。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from .agent import SESSION_ID

LOG = logging.getLogger("coreman-runtime")

ROOT = "session-state"
RECORD = "stored.json"
API = "/api/infra/session-states/"
CHUNK = 1024 * 1024
# 取回要赶在平台等首字节的时限（120 秒）之前；传完一个对象最多这么久。
PULL_SECONDS = 60.0
PUSH_SECONDS = 300.0
# 攒到这么多个对象，或对象总量超过文件总量的两倍再加这么多，就改传一份完整的。
MAX_BLOBS = 32
SLACK = 64 * 1024 * 1024
# 本机这份闲置这么久就删；平台那份按会话有效期自己到期。
IDLE_SECONDS = 7 * 24 * 3600


class Failed(Exception):
    """这一次没存上或没取到。"""


class Conflict(Failed):
    """平台上的内容与本机记的对不上：改传一份完整的。"""


@dataclass(frozen=True)
class Spec:
    """平台随开轮请求带来的：哪条记录、第几轮、平台上存到第几代、存的是不是到最近一轮为止。"""

    id: str
    turn: int
    generation: int
    latest: bool


def parse(value: object) -> Spec | None:
    if not isinstance(value, dict):
        return None
    turn, generation = value.get("turn"), value.get("generation")
    if (
        not isinstance(value.get("id"), str)
        or not SESSION_ID.fullmatch(value["id"])
        or type(turn) is not int
        or type(generation) is not int
        or turn < 1
        or generation < 0
    ):
        return None
    return Spec(value["id"], turn, generation, value.get("latest") is True)


def directory(data_dir: Path, workspace: Path, *, create: bool = False) -> Path:
    """workspace（解析过的绝对路径）的会话状态放在哪里。"""
    path = data_dir / ROOT / hashlib.sha256(str(workspace).encode()).hexdigest()[:12]
    if create:
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
    return path


# ---- 平台 ----


def call(agent, path: str, body: dict) -> dict:
    try:
        response = agent.http.post(
            agent.api_url + API + path,
            json={**body, "server_id": agent.relay_id},
            headers={"Authorization": "Bearer " + agent.token},
            timeout=30,
            allow_redirects=False,
        )
    except OSError as exc:
        raise Failed(type(exc).__name__) from None
    if response.status_code == 409:
        raise Conflict("conflict")
    if response.status_code != 200:
        raise Failed(f"HTTP {response.status_code}")
    try:
        data = response.json()["data"]
    except (ValueError, KeyError, TypeError):
        raise Failed("invalid response") from None
    if not isinstance(data, dict):
        raise Failed("invalid response")
    return data


# ---- 本机记的那一代 ----


def read_record(folder: int, state_id: str | None = None) -> dict | None:
    from . import state_mirror as mirror

    try:
        record = json.loads(mirror.read_file(folder, (RECORD,), mirror.MANIFEST_LIMIT))
    except (OSError, *mirror.JSON_ERRORS):
        return None
    if (
        not isinstance(record, dict)
        or not isinstance(record.get("files"), dict)
        or not isinstance(record.get("blobs"), list)
        or not isinstance(record.get("bytes"), int)
        or not isinstance(record.get("generation"), int)
        or (state_id is not None and record.get("id") != state_id)
    ):
        return None
    return record


def write_record(folder: int, state_id: str, generation: int, blobs, size: int, files) -> None:
    from . import state_mirror as mirror

    record = {
        "id": state_id,
        "generation": generation,
        "blobs": blobs,
        "bytes": size,
        "files": files,
    }
    mirror.replace_file(folder, RECORD, json.dumps(record).encode())


def fingerprint(folder: int, area: str, path: str, size: int) -> str:
    """这个文件前 size 字节的校验值：对话记录只追加，看末尾一段；别的文件看全文。"""
    from . import state_mirror as mirror

    fd = mirror.open_mirror_file(folder, area, PurePosixPath(path).parts)
    try:
        digest = hashlib.sha256()
        position = max(0, size - mirror.TAIL) if mirror.is_log(area, path) else 0
        while position < size:
            chunk = os.pread(fd, min(CHUNK, size - position), position)
            if not chunk:
                raise Failed("mirror is shorter than its manifest")
            digest.update(chunk)
            position += len(chunk)
        return digest.hexdigest()
    finally:
        os.close(fd)


def unchanged(folder: int, record: dict) -> bool:
    """本机这份里，record 记的内容都还在（对话记录可以更长）。"""
    from . import state_mirror as mirror

    try:
        for name, (size, mark) in record["files"].items():
            area, path = name.split("/", 1)
            fd = mirror.open_mirror_file(folder, area, PurePosixPath(path).parts)
            try:
                have = os.fstat(fd).st_size
            finally:
                os.close(fd)
            if have < size or (have != size and not mirror.is_log(area, path)):
                return False
            if fingerprint(folder, area, path, size) != mark:
                return False
    except (OSError, ValueError, TypeError, Failed):
        return False
    return True


# ---- 存 ----


class Payload:
    """要传的几段字节，首尾相接；带长度，requests 就不会用分块编码（预签名地址不收）。"""

    def __init__(self, folder: int, writes: list[dict], deadline: float) -> None:
        self.folder, self.writes, self.deadline = folder, writes, deadline
        self.size = sum(item["size"] for item in writes)
        self.chunks = self.iterate()

    def __len__(self) -> int:
        return self.size

    def __iter__(self):
        return self.iterate()

    def iterate(self):
        from . import state_mirror as mirror

        for item in self.writes:
            fd = mirror.open_mirror_file(
                self.folder, item["area"], PurePosixPath(item["path"]).parts
            )
            try:
                position, end = item["offset"], item["offset"] + item["size"]
                while position < end:
                    if time.monotonic() > self.deadline:
                        raise Failed("timed out")
                    chunk = os.pread(fd, min(CHUNK, end - position), position)
                    if not chunk:
                        raise Failed("mirror is shorter than its manifest")
                    yield chunk
                    position += len(chunk)
            finally:
                os.close(fd)

    def read(self, _size: int = -1) -> bytes:
        return next(self.chunks, b"")


def changes(folder: int, items: list[dict], record: dict | None) -> tuple[list[dict], dict]:
    """（上次存过之后要写的各段, 现在各文件的长度与校验值）。"""
    from . import state_mirror as mirror

    known = record["files"] if record is not None else {}
    writes, files = [], {}
    for item in items:
        area, path, size = item["area"], item["path"], item["size"]
        name = f"{area}/{path}"
        mark = fingerprint(folder, area, path, size)
        files[name] = [size, mark]
        start = 0
        if name in known:
            before, stamp = known[name]
            if (before, stamp) == (size, mark):
                continue
            if (
                mirror.is_log(area, path)
                and before <= size
                and fingerprint(folder, area, path, before) == stamp
            ):
                start = before
        writes.append({"area": area, "path": path, "offset": start, "size": size - start})
    return writes, files


def push(agent, root: Path, sid: str, spec: Spec, turn: int, ttl_hours: int) -> bool:
    """把本机这份镜像里还没存的部分存上去；turn 是它覆盖到的那一轮。失败只记日志，返回 False。"""
    from . import state_mirror as mirror

    started = time.monotonic()
    try:
        folder = mirror.open_session(root, agent.provider, sid)
    except OSError:
        return False
    try:
        try:
            size, full = push_from(agent, folder, spec, turn, ttl_hours, False)
        except Conflict:
            size, full = push_from(agent, folder, spec, turn, ttl_hours, True)
    except (OSError, Failed, *mirror.JSON_ERRORS) as exc:
        LOG.warning(
            "session state not stored: provider=%s session=%s %s: %s",
            agent.provider,
            sid,
            type(exc).__name__,
            exc if isinstance(exc, Failed) else "",
        )
        return False
    finally:
        os.close(folder)
    LOG.info(
        "session state stored: provider=%s session=%s bytes=%d full=%s seconds=%.2f",
        agent.provider,
        sid,
        size,
        full,
        time.monotonic() - started,
    )
    return True


def push_from(
    agent, folder: int, spec: Spec, turn: int, ttl_hours: int, full: bool
) -> tuple[int, bool]:
    from . import state_mirror as mirror

    manifest = mirror.read_manifest(folder)
    if manifest is None:
        raise Failed("no mirror")
    items = [{k: item[k] for k in ("area", "path", "size")} for item in manifest["files"]]
    record = None if full else read_record(folder, spec.id)
    writes, files = changes(folder, items, record)
    if record is not None:
        total = record["bytes"] + sum(item["size"] for item in writes)
        if (
            len(record["blobs"]) >= MAX_BLOBS
            or total > 2 * sum(item["size"] for item in items) + SLACK
        ):
            record = None
            writes, files = changes(folder, items, None)
    blob = None
    sent = 0
    if writes or record is None:
        payload = Payload(folder, writes, time.monotonic() + PUSH_SECONDS)
        digest = hashlib.sha256()
        for chunk in payload:
            digest.update(chunk)
        sent = len(payload)
        slot = call(agent, spec.id + "/upload", {"size": sent})
        url = slot.get("url")
        if not isinstance(url, str) or not url.startswith(("https://", "http://")):
            raise Failed("invalid upload url")
        try:
            response = agent.http.put(
                url, data=payload if sent else b"", timeout=(10, 60), allow_redirects=False
            )
        except OSError as exc:
            raise Failed("upload: " + type(exc).__name__) from None
        if response.status_code != 200:
            raise Failed(f"upload: HTTP {response.status_code}")
        blob = {"id": slot.get("id"), "size": sent, "sha256": digest.hexdigest(), "writes": writes}
    # 提交之前先撤掉本机的记录：提交成了却没收到回应时，下次重新存一份完整的。
    mirror.unlink_quietly(folder, RECORD)
    done = call(
        agent,
        spec.id + "/commit",
        {
            "turn": turn,
            "base": record["generation"] if record is not None else 0,
            "full": record is None,
            "ttl_hours": ttl_hours,
            "files": items,
            "blob": blob,
        },
    )
    generation, blobs = done.get("generation"), done.get("blobs")
    if not isinstance(generation, int) or not isinstance(blobs, list):
        raise Failed("invalid commit response")
    size = sent + (record["bytes"] if record is not None else 0)
    write_record(folder, spec.id, generation, blobs, size, files)
    return sent, record is None


# ---- 取 ----


def pull(agent, root: Path, sid: str, spec: Spec, max_bytes: int) -> bool:
    """让本机这份镜像不比平台存着的旧；本来就是同一代时不连平台。做不到返回 False。"""
    from . import state_mirror as mirror

    started = time.monotonic()
    try:
        folder = mirror.open_session(root, agent.provider, sid, create=True)
    except OSError:
        return False
    try:
        record = read_record(folder, spec.id)
        if record is not None and record["generation"] == spec.generation:
            return True
        size = pull_into(agent, folder, sid, spec, record, max_bytes, started + PULL_SECONDS)
    except (OSError, Failed, KeyError, TypeError, *mirror.JSON_ERRORS) as exc:
        LOG.warning(
            "session state not fetched: provider=%s session=%s %s: %s",
            agent.provider,
            sid,
            type(exc).__name__,
            exc if isinstance(exc, Failed) else "",
        )
        return False
    finally:
        os.close(folder)
    LOG.info(
        "session state fetched: provider=%s session=%s bytes=%d seconds=%.2f",
        agent.provider,
        sid,
        size,
        time.monotonic() - started,
    )
    return True


def pull_into(agent, folder, sid, spec, record, max_bytes, deadline) -> int:
    from . import state_mirror as mirror

    data = call(agent, spec.id + "/fetch", {})
    blobs, files, generation = data["blobs"], data["files"], data["generation"]
    if sum(item["size"] for item in files) > max_bytes or len(files) > mirror.MAX_FILES:
        raise Failed("too large")
    names = [item["id"] for item in blobs]
    if (
        record is not None
        and names[: len(record["blobs"])] == record["blobs"]
        and unchanged(folder, record)
    ):
        todo = blobs[len(record["blobs"]) :]
    else:
        record, todo = None, blobs
    temporary = Path(tempfile.mkdtemp(prefix="coreman-state-", dir=agent.data_dir))
    try:
        # 先全部下到临时目录、核对过，再动本机这份。
        with ThreadPoolExecutor(6) as pool:
            jobs = [
                pool.submit(download, agent, blob, temporary / str(index), deadline)
                for index, blob in enumerate(todo)
            ]
            for job in jobs:
                job.result()
        mirror.unlink_quietly(folder, mirror.MANIFEST)
        mirror.unlink_quietly(folder, RECORD)
        mirror.unlink_quietly(folder, mirror.OPEN_MARK)
        for index, blob in enumerate(todo):
            apply(folder, blob, temporary / str(index))
    finally:
        shutil.rmtree(temporary, ignore_errors=True)
    keep, stored = set(), {}
    for item in files:
        area, path, size = item["area"], item["path"], item["size"]
        parts = PurePosixPath(path).parts
        parent = mirror.open_dirs(folder, (mirror.FILES, area, *parts[:-1]))
        try:
            fd = mirror.open_target(parent, parts[-1])
            try:
                if os.fstat(fd).st_size < size:
                    raise Failed("stored state is incomplete")
                os.ftruncate(fd, size)
            finally:
                os.close(fd)
        finally:
            os.close(parent)
        keep.add((area, *parts))
        stored[f"{area}/{path}"] = [size, fingerprint(folder, area, path, size)]
    top = mirror.open_dirs(folder, (mirror.FILES,), create=True)
    try:
        mirror.clean_files(
            top, keep, lambda: None, mirror.Budget(time.monotonic() + mirror.PRUNE_SECONDS)
        )
    except mirror.Unfinished:
        raise Failed("could not clean the local copy") from None
    finally:
        os.close(top)
    manifest = {
        "version": 1,
        "provider": agent.provider,
        "session": sid,
        "writer": data["writer"],
        "updated_at": int(time.time()),
        "files": files,
    }
    mirror.replace_file(folder, mirror.MANIFEST, json.dumps(manifest).encode())
    write_record(folder, spec.id, generation, names, sum(b["size"] for b in blobs), stored)
    return sum(blob["size"] for blob in todo)


def download(agent, blob: dict, target: Path, deadline: float) -> None:
    digest = hashlib.sha256()
    size = 0
    try:
        with (
            agent.http.get(
                blob["url"], stream=True, timeout=(10, 30), allow_redirects=False
            ) as response,
            open(target, "wb") as handle,
        ):
            if response.status_code != 200:
                raise Failed(f"download: HTTP {response.status_code}")
            for chunk in response.iter_content(CHUNK):
                if time.monotonic() > deadline:
                    raise Failed("timed out")
                size += len(chunk)
                if size > blob["size"]:
                    raise Failed("stored object changed")
                digest.update(chunk)
                handle.write(chunk)
    except OSError as exc:
        raise Failed("download: " + type(exc).__name__) from None
    if size != blob["size"] or digest.hexdigest() != blob["sha256"]:
        raise Failed("stored object changed")


def apply(folder: int, blob: dict, source: Path) -> None:
    """把一个对象里的各段写进本机这份镜像。"""
    from . import state_mirror as mirror

    with open(source, "rb") as handle:
        for item in blob["writes"]:
            parts = PurePosixPath(item["path"]).parts
            if item["area"] not in mirror.AREAS or not parts or mirror.daemon_private(item["path"]):
                raise Failed("invalid stored path")
            parent = mirror.open_dirs(
                folder, (mirror.FILES, item["area"], *parts[:-1]), create=True
            )
            try:
                fd = mirror.open_target(parent, parts[-1])
                try:
                    if os.fstat(fd).st_size < item["offset"]:
                        raise Failed("stored state is incomplete")
                    os.ftruncate(fd, item["offset"])
                    position, end = item["offset"], item["offset"] + item["size"]
                    while position < end:
                        chunk = handle.read(min(CHUNK, end - position))
                        if not chunk:
                            raise Failed("stored object changed")
                        mirror.write_at(fd, chunk, position)
                        position += len(chunk)
                finally:
                    os.close(fd)
            finally:
                os.close(parent)


# ---- 查询与清理 ----


def current(agent, working_dir: str, sids: list[str]) -> list[str]:
    """这些会话里，存进平台的与本机原生文件一致的：换走时不用再逐个搬。"""
    from . import state_mirror as mirror
    from .agent import OperationError

    if agent.data_dir is None:
        return []
    try:
        root = directory(agent.data_dir, agent.workspace(working_dir))
    except (OSError, OperationError):
        return []
    found = []
    for sid in mirror.status(agent, working_dir, sids, root)["current"]:
        try:
            folder = mirror.open_session(root, agent.provider, sid)
        except OSError:
            continue
        try:
            manifest, record = mirror.read_manifest(folder), read_record(folder)
        finally:
            os.close(folder)
        if (
            manifest is not None
            and record is not None
            and {f"{item['area']}/{item['path']}": item["size"] for item in manifest["files"]}
            == {name: value[0] for name, value in record["files"].items()}
        ):
            found.append(sid)
    return found


def clean(data_dir: Path) -> None:
    """删掉各工作目录闲置的会话状态，包括已经换走、不会再开轮的那些。"""
    from . import state_mirror as mirror

    root = data_dir / ROOT
    if not root.is_dir():
        return
    for folder in root.iterdir():
        if folder.is_dir() and not folder.is_symlink():
            mirror.prune(folder, IDLE_SECONDS // 3600)
