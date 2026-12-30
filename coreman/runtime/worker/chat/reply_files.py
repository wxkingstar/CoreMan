"""回复里的文件：模型用 `[文件名](路径)` 链接工作目录里的文件，平台把它作为飞书文件消息发出。

文件只在 Runtime 节点上。收尾时 worker 经节点的工作区通道（`workspace-read`，与管理台查看文件
同一条通道、同一套路径限制：不出工作目录、不跟链接、凭据名文件不给）分块读回来，用机器人自己的
飞书凭证上传换 file_key，再排一条出站文件消息，引用提问那条消息。正文里的链接换成一行说明，
卡片上不再留一个用户点不开的本地路径。

开发模式的员工每个会话在工作目录下自己的 worktree（`.coreman-worktrees/<会话 id>`）里跑，模型说的
相对路径是相对 worktree 的；节点按工作目录读时 `.coreman-` 开头的路径一律不给。所以开发模式先把
worktree 当作工作目录去读，读不到（仓库还没有提交、没建 worktree）再按工作目录读。

开发模式下讲改动时常顺手给代码文件加上链接，那是提到、不是交付（内容在 PR 里看）：代码和配置文件
不发，链接换成文件名。没发出去的本地链接（带行号的、超过个数的、重复的）用户点不开，也换成文件名。

只处理飞书的普通 AI 员工：个人助理的工作目录不经守护进程读（会照办助理放进去的链接）。
不需要升级节点：用的是节点早已支持的读文件操作。
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import posixpath
import re
from dataclasses import dataclass
from pathlib import PurePosixPath
from urllib.parse import unquote

from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.assistants.records import is_assistant
from coreman.core.bots.secrets import CREDENTIALS_AAD, decrypt_json
from coreman.core.bus import outbox
from coreman.core.crypto import Cipher
from coreman.core.db.models import Bot, RelayServer
from coreman.core.logging import get_logger
from coreman.core.platforms.feishu import FeishuClient, FeishuError
from coreman.core.relay.agent_client import AgentError, call_agent

log = get_logger(__name__)

# 飞书上传文件接口上限 30 MB。
MAX_BYTES = 30 * 1024 * 1024
MAX_FILES = 5
# 老节点读文件每次最多 256KB；报了 workspace_chunk 的按它读（最多 2MB）。
DEFAULT_CHUNK = 256 * 1024
MAX_CHUNK = 2 * 1024 * 1024
# 一个文件从读到上传完最多等这么久，超了这一个就算失败，回复照常发出。
FILE_SECONDS = 90.0
# 不带感叹号的 Markdown 链接；目标不是网址（file:// 除外），最后一段带扩展名才算文件。
_LINK = re.compile(r"(?<!!)\[([^\]\n]{1,200})\]\(\s*<?([^\s<>()]{1,1024})>?\s*\)")
_SCHEME = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")
_EXT = re.compile(r"\.[A-Za-z0-9]{1,8}$")
_UNSAFE_NAME = re.compile(r"[\[\]\n\r]")
# 链接末尾的行号：`a.py#L10-L20`、`/ws/a.py:10`。
_LINES = re.compile(r"(?:#L?\d+(?:-L?\d+)?|:\d+(?:[:-]\d+)?)$")
# 开发模式下不当附件发的代码和配置文件。json、csv、md、html、patch 常是交付物，不在内。
CODE_SUFFIXES = frozenset(
    "py pyi sql yaml yml toml ini cfg conf js jsx mjs cjs ts tsx vue svelte css scss less "
    "go rs java kt swift c h cc cpp hpp cs php rb lua sh bash zsh ps1 proto graphql tf".split()
)
# 开发模式会话 worktree 所在的目录（与节点 runtime_daemon/worktree.py 的 DIRECTORY 一致）。
WORKTREES = ".coreman-worktrees"
_SESSION = re.compile(r"[A-Za-z0-9_-]{1,200}")
# 读写文件的工具：调用对象就是文件路径（Claude 的 Read / Write / Edit 等）。
FILE_TOOLS = {"Read", "Write", "Edit", "MultiEdit", "NotebookEdit"}
MAX_TOUCHED = 200
# 飞书文件消息的 file_type：这些扩展名有专门类型，其余一律 stream。
_FILE_TYPES = {
    "pdf": "pdf",
    "doc": "doc",
    "docx": "doc",
    "xls": "xls",
    "xlsx": "xls",
    "csv": "xls",
    "ppt": "ppt",
    "pptx": "ppt",
    "mp4": "mp4",
    "opus": "opus",
}


@dataclass(frozen=True)
class FileLink:
    start: int
    end: int
    label: str
    path: str


def _local_target(raw: str) -> str | None:
    """链接目标指向本地时返回路径（去掉 file://），网址和锚点返回 None。"""
    target = unquote(raw)
    if target.startswith("file://"):
        return target.removeprefix("file://")
    if _SCHEME.match(target) or target.startswith("#"):
        return None
    return target


def unlink(text: str, *, code_only: bool = False) -> str:
    """把指向本地文件的链接换成文件名。`code_only` 时只换代码和配置文件的。"""

    def name_only(match: re.Match[str]) -> str:
        target = _local_target(match.group(2))
        if target is None:
            return match.group(0)
        path = PurePosixPath(_LINES.sub("", target))
        if code_only:
            if path.suffix[1:].lower() not in CODE_SUFFIXES:
                return match.group(0)
        elif not _EXT.search(path.name) and not match.group(2).startswith("file://"):
            return match.group(0)
        label = match.group(1).strip()
        name = _UNSAFE_NAME.sub(" ", path.name).strip()
        if not name or "`" in label:
            return label
        return f"`{label}`" if name in label else f"{label}（`{name}`）"

    return _LINK.sub(name_only, text)


def file_links(text: str) -> list[FileLink]:
    """正文里指向本地文件的链接（去重后最多 MAX_FILES 个；同一个文件只算第一次）。"""
    out: list[FileLink] = []
    seen: set[str] = set()
    for match in _LINK.finditer(text):
        target = _local_target(match.group(2))
        if target is None or not _EXT.search(target) or target in seen:
            continue
        seen.add(target)
        out.append(FileLink(match.start(), match.end(), match.group(1).strip(), target))
        if len(out) >= MAX_FILES:
            break
    return out


def touched(paths: list[str], tool: str, target: str) -> None:
    """记下这一轮读写过的文件（绝对路径，去重，最多 MAX_TOUCHED 个，新的在后）。

    模型常先 `cd` 进子目录再按 shell 当前目录写相对链接（`PR-A.png`），平台不知道它的当前目录；
    按它这一轮实际读写过的文件找，才能对上。
    """
    if tool not in FILE_TOOLS or not target.startswith("/") or "\n" in target:
        return
    path = posixpath.normpath(target)
    if path in paths:
        paths.remove(path)
    paths.append(path)
    del paths[:-MAX_TOUCHED]


def relative_path(target: str, working_dir: str) -> str | None:
    """链接里的路径 → 相对工作目录的路径；认不出（不在工作目录里）返回 None。

    相对路径按工作目录算。绝对路径要能在里面找到工作目录：员工的工作目录配置成绝对路径时按前缀
    比；配置成相对名字时（节点按自己的根目录解析，平台不知道绝对位置）找路径里的这一段。
    绝对的工作目录比前缀时不分大小写：Mac 节点的文件系统不分，配置里写 `/users/...`、模型看到的是
    `/Users/...`；换算出的路径仍由节点按真实目录核对，不会读到工作目录外面。
    """
    path = posixpath.normpath(target)
    if not path.startswith("/"):
        rel = path
    else:
        root = posixpath.normpath(working_dir).rstrip("/")
        if root.startswith("/"):
            prefix = path[: len(root) + 1]
            if prefix.lower() != (root + "/").lower():
                return None
            rel = path[len(root) + 1 :]
        else:
            marker = "/" + root.strip("/") + "/"
            index = path.rfind(marker)
            if not root.strip("/") or index < 0:
                return None
            rel = path[index + len(marker) :]
    parts = PurePosixPath(rel).parts
    if not parts or rel.startswith("/") or ".." in parts or parts == (".",):
        return None
    return PurePosixPath(*parts).as_posix()


class ReplyFiles:
    """一轮回复一份：读文件、上传、排出站，返回换掉链接后的正文。"""

    def __init__(
        self,
        bot: Bot,
        relay: RelayServer,
        cipher: Cipher,
        *,
        session_id: str = "",
        touched: list[str] | None = None,
    ) -> None:
        """`session_id`：开发模式（请求带 worktree）这一轮的会话 id，按它找会话自己的 worktree。
        `touched`：这一轮读写过的文件（见 `touched()`），相对链接先按它对。"""
        self.bot, self.relay, self.cipher = bot, relay, cipher
        self._client: FeishuClient | None = None
        self._chunk: int | None = None
        self._attempts: list[str] = []
        self._touched = list(touched or [])
        root = (bot.working_dir or "").rstrip("/")
        self.worktree = (
            f"{root}/{WORKTREES}/{session_id}" if root and _SESSION.fullmatch(session_id) else None
        )

    @staticmethod
    def applies(bot: Bot) -> bool:
        return bot.platform == "feishu" and not is_assistant(bot)

    async def attach(
        self,
        session: AsyncSession,
        text: str,
        *,
        task_id: int,
        chat_id: str,
        reply_to: str | None,
    ) -> str:
        """把正文里的本地文件发出去；调用方在自己的事务里提交排好的出站。"""
        if self.worktree is not None:
            text = unlink(text, code_only=True)
        links = file_links(text)
        if not links:
            return unlink(text)
        notes: list[str] = []
        try:
            for index, link in enumerate(links):
                name = _UNSAFE_NAME.sub(" ", PurePosixPath(link.path).name).strip() or "文件"
                sources = self._sources(link.path)
                if not sources:
                    notes.append(f"📎 {name}（不在工作目录里，发不出来）")
                    continue
                try:
                    key, size, media = await asyncio.wait_for(
                        self._upload(sources, name), FILE_SECONDS
                    )
                except _TooLarge:
                    notes.append(f"📎 {name}（超过 30MB，飞书发不了，可以让我压缩或拆分）")
                    continue
                except (AgentError, FeishuError, TimeoutError, ValueError) as exc:
                    log.warning(
                        "reply_file_failed",
                        error=type(exc).__name__,
                        code=getattr(exc, "code", None),
                        detail=getattr(exc, "detail", None),
                        attempts=self._attempts,
                        worktree=self.worktree is not None,
                    )
                    notes.append(f"📎 {name}（文件发送失败）")
                    continue
                await outbox.add(
                    session,
                    bot_id=self.bot.id,
                    platform="feishu",
                    kind="send",
                    dedupe_key=f"{task_id}:file:{index}",
                    target={"chat_id": chat_id, "message_id": reply_to},
                    payload={
                        "_file": {"file_key": key, "name": name, "size": size, "media": media}
                    },
                )
                what = {"video": "视频", "audio": "音频"}.get(media or "", "文件")
                notes.append(f"📎 **{name}**（已作为{what}发送，见下方）")
        finally:
            if self._client is not None:
                await self._client.aclose()
        out, last = [], 0
        for link, note in zip(links, notes, strict=True):
            out.append(text[last : link.start])
            out.append(note)
            last = link.end
        out.append(text[last:])
        return unlink("".join(out))

    async def _chunk_size(self) -> int:
        if self._chunk is None:
            info = await call_agent(self.relay, self.cipher, "ping")
            if info.get("workspace_protocol") != 1:
                raise AgentError("节点不支持读工作目录")
            raw = info.get("workspace_chunk")
            self._chunk = min(raw, MAX_CHUNK) if isinstance(raw, int) and raw > 0 else DEFAULT_CHUNK
        return self._chunk

    def _sources(self, target: str) -> list[tuple[str, str]]:
        """依次尝试的 (工作目录, 相对路径)：相对链接先对这一轮读写过的同名文件（最近的在前），
        再按开发模式的会话 worktree、员工工作目录解释。"""
        out: list[tuple[str, str]] = []
        path = posixpath.normpath(target)
        if not path.startswith("/") and path not in (".", ".."):
            suffix = "/" + path
            for seen in reversed(self._touched):
                if seen.endswith(suffix):
                    out.extend(self._roots(seen))
        out.extend(self._roots(target))
        return list(dict.fromkeys(out))

    def _roots(self, target: str) -> list[tuple[str, str]]:
        out: list[tuple[str, str]] = []
        if self.worktree is not None:
            rel = relative_path(target, self.worktree)
            if rel is not None:
                out.append((self.worktree, rel))
        rel = relative_path(target, self.bot.working_dir or "")
        if rel is not None:
            out.append((self.bot.working_dir or "", rel))
        return out

    async def _read_any(self, sources: list[tuple[str, str]]) -> bytes:
        """按顺序读，第一个读得到的为准；都读不到时报最后一个的错。每次失败的原因记在
        `_attempts`（worktree / 工作目录各一条），失败日志里一起打出来。"""
        self._attempts = []
        for index, (working_dir, rel) in enumerate(sources):
            try:
                return await self._read(working_dir, rel)
            except (AgentError, ValueError) as exc:
                where = "worktree" if working_dir == self.worktree else "working_dir"
                self._attempts.append(f"{where}: {getattr(exc, 'detail', None) or exc}")
                if index == len(sources) - 1:
                    raise
        raise ValueError("没有可读的位置")

    async def _read(self, working_dir: str, rel: str) -> bytes:
        chunk = await self._chunk_size()
        data = bytearray()
        while True:
            result = await call_agent(
                self.relay,
                self.cipher,
                "workspace-read",
                {
                    "path": rel,
                    "offset": len(data),
                    "length": chunk,
                    "working_dir": working_dir,
                    "bot_id": str(self.bot.id),
                },
            )
            size = result.get("size")
            if isinstance(size, int) and size > MAX_BYTES:
                raise _TooLarge
            try:
                data += base64.b64decode(str(result.get("data") or ""), validate=True)
            except binascii.Error as exc:
                raise ValueError("读回的内容无效") from exc
            if len(data) > MAX_BYTES:
                raise _TooLarge
            if result.get("eof") or not result.get("data"):
                break
        if not data:
            raise ValueError("空文件")
        return bytes(data)

    async def _upload(
        self, sources: list[tuple[str, str]], name: str
    ) -> tuple[str, int, str | None]:
        """返回 (file_key, 字节数, video|audio|None)：MP4、OPUS 读得出时长的，卡片里直接播放。"""
        data = await self._read_any(sources)
        if self._client is None:
            creds = decrypt_json(self.cipher, self.bot.credentials_enc, CREDENTIALS_AAD)
            self._client = FeishuClient(creds.get("app_id", ""), creds.get("app_secret", ""))
        ext = PurePosixPath(name).suffix.lstrip(".").lower()
        form: dict[str, str] = {"file_type": _FILE_TYPES.get(ext, "stream"), "file_name": name}
        media = MEDIA_KINDS.get(ext)
        duration = media[1](data) if media else None
        if duration:
            form["duration"] = str(duration)
        result = await self._client.call(
            "POST",
            "/open-apis/im/v1/files",
            data=form,
            files={"file": (name, data, "application/octet-stream")},
        )
        key = (result.get("data") or {}).get("file_key")
        if not isinstance(key, str) or not re.fullmatch(r"file_[A-Za-z0-9_-]{1,240}", key):
            raise FeishuError(-2, "invalid file key")
        return key, len(data), (media[0] if media and duration else None)


class _TooLarge(Exception):
    pass


def mp4_duration_ms(data: bytes) -> int | None:
    """MP4 的时长（毫秒）：moov/mvhd 里的 duration ÷ timescale。认不出返回 None。"""

    def boxes(buf: bytes, start: int, end: int) -> list[tuple[bytes, int, int]]:
        out, pos = [], start
        while pos + 8 <= end:
            size = int.from_bytes(buf[pos : pos + 4], "big")
            kind = buf[pos + 4 : pos + 8]
            header = 8
            if size == 1 and pos + 16 <= end:
                size, header = int.from_bytes(buf[pos + 8 : pos + 16], "big"), 16
            elif size == 0:
                size = end - pos
            if size < header or pos + size > end:
                break
            out.append((kind, pos + header, pos + size))
            pos += size
        return out

    for kind, body, end in boxes(data, 0, len(data)):
        if kind != b"moov":
            continue
        for inner, start, stop in boxes(data, body, end):
            if inner != b"mvhd" or stop - start < 32:
                continue
            if data[start] == 1:
                scale = int.from_bytes(data[start + 20 : start + 24], "big")
                length = int.from_bytes(data[start + 24 : start + 32], "big")
            else:
                scale = int.from_bytes(data[start + 12 : start + 16], "big")
                length = int.from_bytes(data[start + 16 : start + 20], "big")
            return length * 1000 // scale if scale else None
    return None


def opus_duration_ms(data: bytes) -> int | None:
    """Ogg Opus 的时长（毫秒）：末页 granule position 减 OpusHead 的 pre-skip，按 48kHz 算。"""
    head = data.find(b"OpusHead")
    last = data.rfind(b"OggS")
    if head < 0 or last < 0 or last + 14 > len(data) or head + 12 > len(data):
        return None
    granule = int.from_bytes(data[last + 6 : last + 14], "little")
    pre_skip = int.from_bytes(data[head + 10 : head + 12], "little")
    return max(0, granule - pre_skip) * 1000 // 48000 or None


# 能放进卡片直接播放的格式：飞书视频组件只认 MP4，音频组件只认 OPUS。
MEDIA_KINDS = {"mp4": ("video", mp4_duration_ms), "opus": ("audio", opus_duration_ms)}
