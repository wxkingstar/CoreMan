"""交付物转存：员工工作目录根下 `outputs/`、`deliverables/`、`jobs/` 里旧的顶层条目传进平台对象存储
（保留 30 天），原位置换成一个说明文件，本地删掉。

- 条件：条目里最新的修改也在 IDLE_SECONDS 之前、至少 MIN_BYTES、不超过 MAX_BYTES。目录打成不压缩的
  tar（图片、视频、压缩包压不动），单个文件原样上传。工作目录本身是 Git 仓库时，
  含被跟踪文件的条目不动。
- 上传：向平台要预签名地址分片直传（见 coreman/core/workspace_archives.py），边读边打包边传，本地
  不落临时包；内存里只放一个分片。
- 删本地前：拿工作目录操作锁（拿不到就算了，下一轮再来）、确认没在增量同步、条目和开始时一模一样，
  才先写说明文件再删条目；否则作废这份转存，本地不动。上传不持锁：大文件要传很久，持锁会挡住换机。
- 失败：作废这份转存，本地不动，同一条目 RETRY_SECONDS 内不再试（记在工作目录的 STATE 里）。
  平台说没启用（404，含还没升级的平台）时 DISABLED_SECONDS 内整个不做。
- 每轮最多传 ROUND_BYTES、ROUND_SECONDS，剩下的下一轮接着来。
"""

from __future__ import annotations

import hashlib
import io
import json
import logging
import os
import shlex
import shutil
import tarfile
import tempfile
import time
from pathlib import Path

from .agent import OperationError
from .worktree import git

LOG = logging.getLogger("coreman-runtime")

ROOTS = ("outputs", "deliverables", "jobs")
IDLE_SECONDS = 7 * 24 * 3600
MIN_BYTES = 1024 * 1024
MAX_BYTES = 50 * 1024**3
MAX_FILES = 200_000
PART_SIZE = 32 * 1024 * 1024
ROUND_BYTES = 20 * 1024**3
ROUND_SECONDS = 2 * 3600
RETRY_SECONDS = 24 * 3600
DISABLED_SECONDS = 24 * 3600
PART_ATTEMPTS = 3
STUB_SUFFIX = ".archived.md"
STATE = ".coreman-archive.json"
API = "/api/infra/workspace-archives"


class Disabled(Exception):
    """平台没启用转存。"""


class Failed(Exception):
    """这一份没传成，本地不动。"""


class Round:
    def __init__(self) -> None:
        self.deadline = time.monotonic() + ROUND_SECONDS
        self.left = ROUND_BYTES

    def over(self) -> bool:
        return self.left <= 0 or time.monotonic() > self.deadline


def snapshot(entry: Path) -> tuple[float, int, int] | None:
    """(最新修改时间, 总字节, 文件数)；看不完（太多、读不了）返回 None。不跟随符号链接。"""
    try:
        info = entry.lstat()
    except OSError:
        return None
    if not entry.is_dir() or entry.is_symlink():
        return (info.st_mtime, info.st_size, 1)
    latest, size, count = info.st_mtime, 0, 0
    for parent, dirs, files in os.walk(entry):
        for name in dirs + files:
            count += 1
            if count > MAX_FILES:
                return None
            try:
                stat = os.lstat(os.path.join(parent, name))
            except OSError:
                return None
            latest = max(latest, stat.st_mtime)
            if name in files:
                size += stat.st_size
    return (latest, size, count)


def tracked(root: Path, relative: str) -> bool:
    """工作目录本身是 Git 仓库、条目里有被跟踪的文件：交给 Git 管，不动。"""
    if not os.path.lexists(root / ".git"):
        return False
    try:
        return bool(git(root, "ls-files", "-z", "--", relative))
    except OperationError:
        return True


def note_fits(entry: Path) -> bool:
    """说明文件的名字放得下（名字很长的条目加上后缀会超过文件系统的上限）。"""
    try:
        os.lstat(entry.parent / (entry.name + STUB_SUFFIX))
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return True


def candidates(root: Path, now: float, failed: dict) -> list[tuple[Path, tuple[float, int, int]]]:
    """可以转存的条目，最旧的在前。"""
    found = []
    for name in ROOTS:
        folder = root / name
        # 写不进去的目录留不下说明文件、也删不掉条目，不白传。
        if folder.is_symlink() or not folder.is_dir() or not os.access(folder, os.W_OK):
            continue
        try:
            entries = sorted(folder.iterdir())
        except OSError:
            continue
        for entry in entries:
            relative = f"{name}/{entry.name}"
            if (
                entry.name.endswith(STUB_SUFFIX)
                or entry.name.startswith(".coreman-")
                or entry.is_symlink()
                or not (entry.is_dir() or entry.is_file())
                or not note_fits(entry)
                or now - failed.get(relative, 0) < RETRY_SECONDS
            ):
                continue
            stamp = snapshot(entry)
            if (
                stamp is None
                or now - stamp[0] <= IDLE_SECONDS
                or not MIN_BYTES <= stamp[1] <= MAX_BYTES
                or tracked(root, relative)
            ):
                continue
            found.append((entry, stamp))
    found.sort(key=lambda item: item[1][0])
    return found


class Platform:
    """向平台申请、完成、作废转存；用实例令牌。"""

    def __init__(self, agent) -> None:
        self.agent = agent

    def call(self, path: str, body: dict) -> dict:
        agent = self.agent
        try:
            response = agent.http.post(
                agent.api_url + API + path,
                json={**body, "server_id": agent.relay_id},
                headers={"Authorization": "Bearer " + agent.token},
                timeout=60,
                allow_redirects=False,
            )
        except OSError as exc:
            raise Failed(type(exc).__name__) from None
        if response.status_code == 404 and path == "/begin":
            raise Disabled
        if response.status_code != 200:
            raise Failed(f"HTTP {response.status_code}")
        try:
            data = response.json()["data"]
        except (ValueError, KeyError, TypeError):
            raise Failed("invalid response") from None
        if not isinstance(data, dict):
            raise Failed("invalid response")
        return data

    def put(self, archive: str, number: int, chunk: bytes) -> str:
        """传一个分片，返回 ETag；每次重试都重新要地址。"""
        error = "unknown"
        for attempt in range(PART_ATTEMPTS):
            if attempt:
                time.sleep(2**attempt)
            url = self.call(f"/{archive}/part", {"number": number}).get("url")
            if not isinstance(url, str) or not url.startswith(("https://", "http://")):
                raise Failed("invalid part url")
            try:
                # 用文件对象才会一小块一小块地发：整段 bytes 一次发完，要赶在连接超时（10 秒）之内。
                response = self.agent.http.put(
                    url, data=io.BytesIO(chunk), timeout=(10, 600), allow_redirects=False
                )
            except OSError as exc:
                error = type(exc).__name__
                continue
            etag = response.headers.get("ETag")
            if response.status_code == 200 and etag:
                return etag
            error = f"HTTP {response.status_code}"
        raise Failed("part upload: " + error)


class Upload:
    """分片上传的写入端：tarfile 往里写，满一个分片就传。"""

    def __init__(self, platform: Platform, archive: str) -> None:
        self.platform, self.archive = platform, archive
        self.buffer = bytearray()
        self.parts: list[dict] = []
        self.size = 0
        self.digest = hashlib.sha256()

    def write(self, data: bytes) -> int:
        self.buffer += data
        self.size += len(data)
        self.digest.update(data)
        if self.size > MAX_BYTES + PART_SIZE:
            raise Failed("entry grew too large")
        while len(self.buffer) >= PART_SIZE:
            self.send(bytes(self.buffer[:PART_SIZE]))
            del self.buffer[:PART_SIZE]
        return len(data)

    def send(self, chunk: bytes) -> None:
        number = len(self.parts) + 1
        self.parts.append(
            {"number": number, "etag": self.platform.put(self.archive, number, chunk)}
        )

    def finish(self) -> None:
        if self.buffer or not self.parts:
            self.send(bytes(self.buffer))
            self.buffer.clear()


def stream(entry: Path, upload: Upload) -> None:
    if entry.is_dir():
        with tarfile.open(fileobj=upload, mode="w|", format=tarfile.PAX_FORMAT) as archive:
            archive.add(str(entry), arcname=entry.name)
    else:
        with open(entry, "rb") as source:
            while chunk := source.read(PART_SIZE):
                upload.write(chunk)
    upload.finish()


def human(size: int) -> str:
    value = float(size)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{size} B"


def stub(relative: str, is_dir: bool, size: int, url: str, expires_at: str, now: float) -> str:
    folder, name = relative.split("/", 1)
    shown = relative + ("/" if is_dir else "")
    day = time.strftime("%Y-%m-%d", time.localtime(now))
    until = expires_at[:10]
    if is_dir:
        restore = f"curl -fL {shlex.quote(url)} | tar -xf - -C {shlex.quote(folder)}"
        packed = f"（打包成 {name}.tar 下载）"
    else:
        restore = f"curl -fL -o {shlex.quote(relative)} {shlex.quote(url)}"
        packed = ""
    return (
        f"# 已转存：{shown}\n\n"
        f"`{shown}` 超过 7 天没有修改，{day} 转存到平台对象存储，本机上已删除以腾出磁盘空间。\n\n"
        f"- 大小：{human(size)}{packed}\n"
        f"- 保留到：{until}（之后彻底删除，无法找回）\n"
        f"- 下载：{url}\n\n"
        "在工作目录里执行下面的命令取回到原位置：\n\n"
        f"    {restore}\n\n"
        "取回后可以删掉这个说明文件。\n"
    )


def write_atomic(path: Path, content: str) -> None:
    fd, temporary = tempfile.mkstemp(prefix=".coreman-stub-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


def load_state(root: Path) -> dict:
    try:
        data = json.loads((root / STATE).read_text())
    except (OSError, ValueError):
        return {}
    failed = data.get("failed") if isinstance(data, dict) else None
    if not isinstance(failed, dict):
        return {}
    return {k: v for k, v in failed.items() if isinstance(k, str) and isinstance(v, (int, float))}


def save_state(root: Path, failed: dict, now: float) -> None:
    current = {k: v for k, v in failed.items() if now - v < RETRY_SECONDS}
    path = root / STATE
    if not current:
        path.unlink(missing_ok=True)
        return
    write_atomic(path, json.dumps({"failed": current}))


def archive_entry(
    agent, root: Path, directory: str, entry: Path, before: tuple, now: float
) -> bool:
    """转存一个条目；本地删掉了返回真。失败抛 Failed / Disabled。"""
    from .workspace import marker_data

    platform = Platform(agent)
    relative = f"{entry.parent.name}/{entry.name}"
    is_dir = entry.is_dir()
    data = platform.call(
        "/begin",
        {"working_dir": directory, "path": relative, "kind": "tar" if is_dir else "file"},
    )
    archive = data.get("id")
    if not isinstance(archive, str):
        raise Failed("invalid begin response")
    removed = False
    try:
        upload = Upload(platform, archive)
        try:
            stream(entry, upload)
        except (OSError, tarfile.TarError) as exc:
            raise Failed(type(exc).__name__) from None
        done = platform.call(
            f"/{archive}/complete",
            {"parts": upload.parts, "size": upload.size, "sha256": upload.digest.hexdigest()},
        )
        url, expires_at = done.get("url"), done.get("expires_at")
        if not isinstance(url, str) or not isinstance(expires_at, str):
            raise Failed("invalid complete response")
        if not agent.lock.acquire(blocking=False):
            return False
        try:
            if marker_data(root).get("syncing") or snapshot(entry) != before:
                return False
            try:
                write_atomic(
                    entry.parent / (entry.name + STUB_SUFFIX),
                    stub(relative, is_dir, before[1], url, expires_at, now),
                )
            except OSError as exc:
                raise Failed("note: " + type(exc).__name__) from None
            if is_dir:
                shutil.rmtree(entry, ignore_errors=True)
            else:
                entry.unlink(missing_ok=True)
            removed = True
        finally:
            agent.lock.release()
        return True
    finally:
        if not removed:
            try:
                platform.call(f"/{archive}/abort", {})
            except Failed:
                pass  # 平台一天后自己中止没完成的上传；已完成的到期删除


def run(agent, root: Path, directory: str, budget: Round, now: float | None = None) -> int:
    """转存一个员工工作目录里的旧交付物，返回删掉了几个。directory 是平台分配列表里的原样写法。"""
    now = time.time() if now is None else now
    failed = load_state(root)
    count = 0
    for entry, before in candidates(root, now, failed):
        if budget.over():
            break
        if before[1] > budget.left:
            continue
        relative = f"{entry.parent.name}/{entry.name}"
        try:
            if archive_entry(agent, root, directory, entry, before, now):
                count += 1
                failed.pop(relative, None)
            budget.left -= before[1]
        except Failed as exc:
            LOG.warning("deliverable archive failed: %s (%s)", relative, str(exc)[:200])
            failed[relative] = now
            budget.left -= before[1]
    try:
        save_state(root, failed, now)
    except OSError:
        pass
    if count:
        LOG.info("deliverable archive: moved %d entries from %s", count, root.name)
    return count
