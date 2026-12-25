"""个人助理的轮次：每一轮在沙箱里另起一个驱动，结束后上传转录、清空本轮目录。

平台在请求体里带 `sandbox: true` 与 `transcript: {"transfer": <32 位十六进制>, "restore": <布尔>}`。
这里的一切都与普通员工的轮次分开：不用常驻驱动、不占驱动锁、不改守护进程的环境；本模块的
任何失败只结束这一轮（或只影响下一次清扫），不会传到普通轮次。

一轮的顺序：
1. 本节点自检没通过、并发已满、拿不到模型凭证、转录取不下来：先告诉平台转录没动（`unchanged`，
   上一份照旧可续），再回 503 与原因代码，什么都不跑；
2. 建本轮目录，写 meta.json（清扫时靠它认出这是哪一轮），续聊时把转录还原进来；
3. 起本轮的放行代理，在 bubblewrap 里起驱动（sandbox.py），转发请求与流；
4. 流里最后的 `data: [DONE]` 先扣住：沙箱停掉、转录上传完，再放出去。平台见到 [DONE] 才收尾，
   所以下一轮开始时上一轮的转录一定已经落库（或已确定传不上去）；
5. 上传成功就删掉本轮目录；没成功的留给下一次清扫——清扫再传一次，然后无论如何都删除。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from runtime_daemon import (
    assistant_extensions,
    assistant_skill_run,
    egress,
    sandbox,
    transcripts,
    turn_credentials,
    workspace,
)

LOG = logging.getLogger("coreman-runtime")
DEFAULT_LIMIT = 8
SELF_TEST_SECONDS = 1800.0
SWEEP_SECONDS = 600.0
STOP_SECONDS = 10.0
# 守护进程关停时等助理侧收尾的上限（systemd 默认 90 秒、本服务 30 秒后强杀，普通驱动还要留出时间）。
SHUTDOWN_WAIT = 10.0
SOCKET_WAIT_SECONDS = 10.0
TRANSFER_TIMEOUT = 180.0
# 一次转录上传或下载的总时限（TRANSFER_TIMEOUT 只管 httpx 的每个阶段）：[DONE] 扣住的时间有上限。
TRANSFER_DEADLINE = 180.0
DONE = b"data: [DONE]"
# [DONE] 及其之后扣住的字节上限：再多的直接丢掉（驱动的输出可能受沙箱里的进程控制），
# 这一轮照常结束。
HELD_LIMIT = 64 * 1024
TRANSFER_ID = re.compile(r"[0-9a-f]{32}")
# 守护进程启动时定下的 AI 代理（daemon.apply_proxy 写进了环境）：模型接口经它出去。
PROXY_ENV_KEYS = ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy")
# 登录令牌快到期时当场刷新（一次最小的模型探测）最多等多久，等不到就拒绝这一轮。
REFRESH_DEADLINE = 60.0
# 拒绝时回给平台的说明（只给运维看；助理的所有者看到的是平台的固定文案）。
MESSAGES = {
    "sandbox_unavailable": "本节点不能在沙箱里运行个人助理",
    "sandbox_busy": "本节点的个人助理轮次已达并发上限",
    "sandbox_start_failed": "沙箱启动失败",
    "unsafe_mount": "只读挂载会把本轮目录、socket 目录或工作目录带进沙箱",
    "credential_missing": "节点上没有这种 AI 的登录",
    "credential_unreadable": "节点上的登录文件读不懂",
    "credential_expiring": "节点上的登录令牌即将到期，这次没能刷新，稍后再试",
    "transcript_unavailable": "取不到这个会话的转录",
    "extensions_unavailable": "无法加载本轮获批的技能",
    "workdir_missing": "工作目录已不在原处",
    "workdir_busy": "工作目录正在删除或存储没有响应，稍后再试",
}
# 准入在事件循环上取锁：删除线程可能卡在挂死的网络存储上改名、一直占着它，最多等这么久就拒绝这一轮。
ADMISSION_TIMEOUT = 5.0


def ai_proxy() -> str | None:
    return next((os.environ[k] for k in PROXY_ENV_KEYS if os.environ.get(k, "").strip()), None)


def _is_socket(path: Path) -> bool:
    """本轮 socket 目录在沙箱里可写：只认真正的 socket，不跟随里面的软链。

    驱动的 socket 在连上之前都先这样核对；连接发生在 CLI 启动之前（驱动收到请求才起 CLI），
    那时沙箱里只有发布目录里的驱动与转发口在跑，没有能换掉它的代码。
    """
    try:
        return stat.S_ISSOCK(os.lstat(path).st_mode)
    except OSError:
        return False


@contextlib.contextmanager
def _pinned(path: Path) -> Iterator[str]:
    """给定此刻这个 socket 的一个连接地址，之后路径上换成别的东西也还是连它。

    中途插话时 CLI 已经在跑，它能改写本轮的 socket 目录；路径不能再信。沙箱只在 Linux 上有。
    """
    if not hasattr(os, "O_PATH"):
        yield str(path)
        return
    fd = os.open(path, os.O_PATH | os.O_NOFOLLOW)
    try:
        yield f"/proc/self/fd/{fd}"
    finally:
        os.close(fd)


class Refused(Exception):
    """这一轮不跑；`code` 回给平台。"""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class TurnPlan:
    provider: str
    workdir: Path
    body: dict[str, Any]
    transfer: str
    restore: bool
    session_id: str
    skills: tuple[assistant_extensions.Skill, ...]


class DoneGate:
    """转发流里的字节，扣住 `data: [DONE]` 及其之后的部分，等 `release()` 再交出去。

    只认行首的标记（流的开头或紧跟换行）：模型在回答里写出这串字时，它在 JSON 字符串里，
    前面不会是原样的换行。扣住的部分最多 `HELD_LIMIT` 字节，超出的丢掉。
    """

    def __init__(self) -> None:
        self.pending = b""
        self.held = False
        # pending 的第一个字节是否在行首（流开头，或已交出的最后一个字节是换行）。
        self.line_start = True

    def _marker(self) -> int:
        index = self.pending.find(DONE)
        while index >= 0:
            if (index == 0 and self.line_start) or self.pending[index - 1 : index] == b"\n":
                return index
            index = self.pending.find(DONE, index + 1)
        return -1

    def feed(self, part: bytes) -> bytes:
        if self.held:
            room = HELD_LIMIT - len(self.pending)
            if room > 0:
                self.pending += part[:room]
            return b""
        self.pending += part
        index = self._marker()
        if index >= 0:
            out, self.held = self.pending[:index], True
            self.pending = self.pending[index : index + HELD_LIMIT]
            return out
        # 标记可能跨两段到达：末尾留一小截，等下一段再判断。
        keep = len(DONE) - 1
        out, self.pending = self.pending[:-keep], self.pending[-keep:]
        if out:
            self.line_start = out.endswith(b"\n")
        return out

    def release(self) -> bytes:
        out, self.pending = self.pending, b""
        return out


def _workdir(data: dict[str, Any], workspace_root: Path | None) -> Path:
    """本轮的工作目录：必须给出、真实存在，且（给了根目录时）严格在根目录之内，软链按真实位置算。"""
    raw = data.get("working_dir")
    if not isinstance(raw, str) or not raw:
        raise ValueError("working_dir 必须给出")
    workdir = Path(raw).resolve()
    if not workdir.is_dir():
        raise ValueError("working_dir 必须是已有的目录")
    if workspace_root is not None:
        root = Path(workspace_root).resolve()
        if workdir == root or not workdir.is_relative_to(root):
            raise ValueError("working_dir 必须在员工工作目录的根目录之内")
    return workdir


def plan_turn(
    provider: str, data: dict[str, Any], *, workspace_root: Path | None = None
) -> TurnPlan:
    """检查请求并改写成沙箱里的样子：工作目录换成 /work，去掉只给守护进程看的字段。

    `workspace_root`（守护进程的员工工作目录根）给出时，工作目录必须严格在它之内。

    Raises:
        ValueError: 请求不合规（按普通的请求失败处理）
    """
    if data.get("sandbox") is not True:
        raise ValueError("sandbox 只能是 true")
    transcript = data.get("transcript")
    if (
        not isinstance(transcript, dict)
        or not TRANSFER_ID.fullmatch(str(transcript.get("transfer", "")))
        or not isinstance(transcript.get("restore"), bool)
    ):
        raise ValueError("transcript 无效")
    if data.get("worktree") or data.get("add_dirs"):
        raise ValueError("个人助理的轮次不支持 worktree 与 add_dirs")
    workdir = _workdir(data, workspace_root)
    body = {
        k: v
        for k, v in data.items()
        if k
        not in ("sandbox", "transcript", "worktree", "assistant_extensions", "managed_assistant")
    }
    skills = assistant_extensions.parse(data.get("assistant_extensions"))
    body["managed_assistant"] = True

    body["working_dir"] = sandbox.INSIDE_WORK
    if body.get("system_prompt_file"):
        path = Path(body["system_prompt_file"]).resolve()
        if not path.is_relative_to(workdir):
            raise ValueError("system_prompt_file 必须在工作目录里")
        base = sandbox.INSIDE_FILES
        body["system_prompt_file"] = f"{base}/{path.relative_to(workdir).as_posix()}"
    if provider == "claude":
        # 查外部资料走平台的工具：CLI 自带的联网搜索与抓取一律关掉。
        settings = json.loads(body["settings"]) if body.get("settings") else {}
        if not isinstance(settings, dict):
            raise ValueError("settings 必须是 JSON 对象")
        permissions = settings.setdefault("permissions", {})
        if not isinstance(permissions, dict):
            raise ValueError("settings.permissions 必须是对象")
        deny = [*(permissions.get("deny") or []), "WebSearch", "WebFetch"]
        permissions["deny"] = list(dict.fromkeys(deny))
        settings = {
            "permissions": {"deny": permissions["deny"]},
            "disableAllHooks": True,
            "autoMemoryEnabled": False,
        }
        body["settings"] = json.dumps(settings)
    return TurnPlan(
        provider,
        workdir,
        body,
        str(transcript["transfer"]),
        bool(transcript["restore"]),
        str(data.get("session_id") or ""),
        skills,
    )


class AssistantTurns:
    """守护进程上的个人助理轮次：能力自检、并发、沙箱里的一轮、转录清扫。"""

    def __init__(self, daemon: Any) -> None:
        self.daemon = daemon
        self.ready: dict[str, bool] = dict.fromkeys(sandbox.PROVIDERS, False)
        self.extensions: set[str] = set()
        self.skill_run = False
        self.code = "not_tested"
        self.active: set[str] = set()
        self.file_turns: dict[str, tuple[str, Path, Path]] = {}
        # 在跑的轮次的驱动 socket，按（AI，会话）：中途插话送到那里。
        self.sockets: dict[tuple[str, str], str] = {}
        # 在跑的轮次各自的工作目录（主机上的真实路径）：删目录前核对没有轮次正在用它。
        self.workdirs: dict[str, Path] = {}
        # 轮次准入（登记工作目录并核对它还在原处）与删工作目录（核对 in_use 并改名进回收站）互斥：
        # 改名之后不会再有轮次挂上那棵树。只包住几次系统调用，不跨 await。
        self.admission = threading.Lock()
        # 当场刷新登录令牌一次只做一个（见 _credential）。
        self.refreshing = asyncio.Lock()
        self.loop_task: asyncio.Task | None = None
        self.background: set[asyncio.Task] = set()
        # background 里的收尾任务（_finish）：关停时从不取消。
        self.finishing: set[asyncio.Task] = set()

    # ---- 配置 ------------------------------------------------------------------

    @property
    def turns_dir(self) -> Path:
        return self.daemon.data_dir / "assistant-turns"

    @property
    def limit(self) -> int:
        return int(self.daemon.config.get("assistant_max_concurrent", DEFAULT_LIMIT))

    @property
    def release(self) -> Path:
        return Path(self.daemon.config.get("release", str(Path(__file__).resolve().parents[1])))

    def extra_ro(self) -> list[Path]:
        paths = self.daemon.config.get("assistant_sandbox_ro_paths") or []
        return [Path(p) for p in paths if isinstance(p, str) and Path(p).is_absolute()]

    def capability(self, provider: str) -> bool:
        """只有助理专用实例（assistant_only）且自检通过才算有能力：普通实例从不跑助理。"""
        return self.daemon.assistant_only is True and self.ready.get(provider, False)

    def private_paths(self) -> list[Path]:
        """自检时必须只有本用户能进的目录：家目录、本安装的数据目录、员工工作目录的上级。"""
        return [
            Path(self.daemon.config.get("home", str(Path.home()))),
            self.daemon.data_dir,
            Path(self.daemon.config["workspace_root"]),
        ]

    def hidden_paths(self) -> list[Path]:
        """自检时必须在沙箱里看不到的路径：员工工作目录、本安装的配置、各席位的登录目录。

        自检要求每一项在主机上存在；登录目录只列出存在的（没装或没登录的 AI 没有这个目录）。
        """
        home = Path(self.daemon.config.get("home", str(Path.home())))
        logins = [home / ".claude", home / ".codex"]
        for provider, key in sandbox.CONFIG_ENV.items():
            value = self.daemon.seats.env(provider, self.daemon.seats.active(provider)).get(key)
            if value:
                logins.append(Path(value))
        return [
            Path(self.daemon.config["workspace_root"]),
            self.daemon.data_dir / "config.json",
            *(p for p in logins if p.exists()),
        ]

    # ---- 后台：自检与清扫 -----------------------------------------------------

    def start(self) -> None:
        self.loop_task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        """关停：最多等 SHUTDOWN_WAIT 秒让后台工作做完。

        到时还在传转录的任务取消（转录留给下次启动的清扫），收尾任务（_finish）从不取消：
        它们照常在事件循环上做完，或随进程退出中断，留下的目录由下次启动的清扫处理。
        """
        if self.loop_task is not None:
            self.loop_task.cancel()
            await asyncio.gather(self.loop_task, return_exceptions=True)
        if self.background:
            await asyncio.wait(set(self.background), timeout=SHUTDOWN_WAIT)
        for task in self.background - self.finishing:
            task.cancel()

    async def _loop(self) -> None:
        await self._guard("sweep", self.sweep)
        next_test = 0.0
        while True:
            if time.monotonic() >= next_test:
                await self._guard("self_test", self.refresh_capability)
                next_test = time.monotonic() + SELF_TEST_SECONDS
            await asyncio.sleep(SWEEP_SECONDS)
            await self._guard("sweep", self.sweep)

    @staticmethod
    async def _guard(name: str, step: Any) -> None:
        try:
            await step()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 助理侧的后台工作不能拖垮守护进程
            LOG.warning("Assistant sandbox %s failed: %s", name, type(exc).__name__)

    async def refresh_capability(self) -> None:
        inputs = sandbox.SelfTestInputs(
            turns_dir=self.turns_dir,
            socket_dir=self.daemon.socket_dir,
            release=self.release,
            hidden=self.hidden_paths(),
            clis={p: sandbox.cli_mounts(p) for p in sandbox.PROVIDERS},
            private=self.private_paths(),
            extra_ro=self.extra_ro(),
            workspace_root=Path(self.daemon.config["workspace_root"]),
        )
        result = await asyncio.to_thread(sandbox.self_test, inputs)
        if result.providers != self.ready or result.code != self.code:
            LOG.warning(
                "Assistant sandbox: %s (%s)",
                ", ".join(f"{p}={'ready' if ok else 'no'}" for p, ok in result.providers.items()),
                result.code or "ok",
            )
        self.ready, self.code = result.providers, result.code
        self.extensions = result.extensions
        self.skill_run = bool(result.extensions) and await assistant_skill_run.probe()

    async def sweep(self) -> None:
        """上一轮异常退出、或传不上去留下的本轮目录：再传一次转录，然后无论如何都删除。

        `active` 在事件循环上取快照交给线程去列目录；删除或上传前在循环上再核对一次，
        列目录之后才登记的轮次不会被误删。每一项单独兜底：一项出错不挡后面的，也不挡它自己被删。
        """
        leftovers, runs = await asyncio.to_thread(self._leftovers, set(self.active))
        for entry in runs:
            if entry.name not in {f"a{turn[:10]}" for turn in self.active}:
                await asyncio.to_thread(sandbox.remove_tree, entry)
        for entry, meta in leftovers:
            if entry.name in self.active:
                continue
            try:
                if meta is not None:
                    await self._settle(
                        entry, meta["provider"], meta["transfer"], meta["session_id"]
                    )
            except Exception as exc:  # noqa: BLE001 一项出错不能让清扫永远卡在这里
                LOG.warning("Assistant sweep entry failed: %s", type(exc).__name__)
            finally:
                await asyncio.to_thread(sandbox.remove_tree, entry)
        await asyncio.to_thread(self.purge_trash)
        await asyncio.to_thread(
            workspace.purge_tombstones, Path(self.daemon.config["workspace_root"])
        )

    def purge_trash(self) -> None:
        """回收站里还没删完的助理工作目录（删除线程随守护进程退出而中断）：不跟随链接地删掉。

        回收站不是本用户的真实目录就不碰；每一项单独兜底。
        """
        root = Path(self.daemon.config["workspace_root"])
        try:
            trash = workspace.private_dir(root, workspace.TRASH_DIR, create=False)
        except OSError:
            return
        with os.scandir(trash) as entries:
            found = list(entries)
        for entry in found:
            try:
                if entry.is_dir(follow_symlinks=False):
                    sandbox.remove_tree(Path(entry.path))
                else:
                    os.unlink(entry.path)
            except OSError as exc:
                LOG.warning("Assistant trash entry failed: %s", type(exc).__name__)

    def _leftovers(
        self, active: set[str]
    ) -> tuple[list[tuple[Path, dict[str, str] | None]], list[Path]]:
        """不在跑的本轮目录及其 meta（读不懂的为 None），以及无主的 socket 目录。只读不删。"""
        found: list[tuple[Path, dict[str, str] | None]] = []
        runs: list[Path] = []
        if self.turns_dir.is_dir():
            for entry in sorted(self.turns_dir.iterdir()):
                if entry.name in active:
                    continue
                try:
                    raw = json.loads((entry / "meta.json").read_text())
                    meta = {k: str(raw.get(k, "")) for k in ("provider", "transfer", "session_id")}
                except (OSError, ValueError, AttributeError):
                    meta = None
                if meta is not None and (
                    meta["provider"] not in sandbox.PROVIDERS
                    or not TRANSFER_ID.fullmatch(meta["transfer"])
                ):
                    meta = None
                found.append((entry, meta))
        socket_dir = getattr(self.daemon, "socket_dir", None)
        active_runs = {f"a{turn[:10]}" for turn in active}
        if socket_dir is not None and socket_dir.is_dir():
            for entry in socket_dir.glob("a*"):
                if entry.name not in active_runs and entry.is_dir() and not entry.is_symlink():
                    runs.append(entry)
        return found, runs

    # ---- 与平台交换转录 --------------------------------------------------------

    async def download(self, transfer: str) -> bytes | None:
        """取续聊要用的转录；平台说没有（404）返回 None，其它失败拒绝这一轮。"""
        try:
            response = await asyncio.wait_for(
                self.daemon.http.get(
                    f"/api/runtime/assistant-transcripts/{transfer}", timeout=TRANSFER_TIMEOUT
                ),
                TRANSFER_DEADLINE,
            )
        except (httpx.HTTPError, asyncio.TimeoutError, TimeoutError):  # noqa: UP041 3.10
            raise Refused("transcript_unavailable") from None
        if response.status_code == 404:
            return None
        if response.status_code != 200:
            raise Refused("transcript_unavailable")
        return response.content

    async def upload(self, transfer: str, data: bytes | None, status: str) -> bool:
        """上传本轮转录；平台收下（200）或已不需要（410）都算办完。"""
        try:
            response = await asyncio.wait_for(
                self.daemon.http.put(
                    f"/api/runtime/assistant-transcripts/{transfer}",
                    content=data or b"",
                    headers={
                        "Content-Type": "application/octet-stream",
                        "X-Transcript-Status": status,
                    },
                    timeout=TRANSFER_TIMEOUT,
                ),
                TRANSFER_DEADLINE,
            )
        except (httpx.HTTPError, asyncio.TimeoutError, TimeoutError) as exc:  # noqa: UP041 3.10
            LOG.warning("Assistant transcript upload failed: %s", type(exc).__name__)
            return False
        if response.status_code in (200, 410):
            return True
        LOG.warning("Assistant transcript upload failed: HTTP %d", response.status_code)
        return False

    async def _settle(self, root: Path, provider: str, transfer: str, session_id: str) -> bool:
        """打包并上传一轮的转录，返回这个目录是否可以删了。

        平台已办完返回真；打包时的 OSError 或上传失败返回假（留给清扫再试一次）；打包出了别的
        异常（再试也一样）不上传、返回真：平台没收到转录，下一轮开新会话。
        """
        try:
            data = await asyncio.to_thread(transcripts.pack, root, provider, session_id)
            status = "ok" if data else "empty"
        except transcripts.TooLarge:
            data, status = None, "too_large"
        except OSError as exc:
            LOG.warning("Assistant transcript pack failed: %s", type(exc).__name__)
            return False
        except Exception as exc:  # noqa: BLE001 打包的意外不能让本轮目录留着
            LOG.warning("Assistant transcript pack failed: %s", type(exc).__name__)
            return True
        return await self.upload(transfer, data, status)

    # ---- 一轮 ------------------------------------------------------------------

    async def refuse(self, frames: Any, code: str, transfer: str | None = None) -> None:
        """不跑这一轮。先告诉平台转录没动（续聊照旧），再回 503：平台见到 503 才会结束这一轮。"""
        LOG.warning("Assistant turn refused: %s", code)
        if transfer is not None:
            await self.upload(transfer, None, "unchanged")
        body = {"error": {"code": code, "message": MESSAGES.get(code, code)}}
        await frames.add(
            json.dumps(body, ensure_ascii=False).encode(),
            status_code=503,
            content_type="application/json",
        )
        await frames.finish()

    def in_use(self, path: Path) -> bool:
        """有没有在跑的轮次用着这个目录、它下面的目录或它的上级目录。可以在线程里调用：先整体复制再看。"""
        return any(
            w == path or w.is_relative_to(path) or path.is_relative_to(w)
            for w in self.workdirs.copy().values()
        )

    def _admission(self, provider: str) -> str | None:
        if provider not in sandbox.PROVIDERS or not self.capability(provider):
            return "sandbox_unavailable"
        if len(self.active) >= self.limit:
            return "sandbox_busy"
        return None

    async def run(self, identity: str, provider: str, data: dict[str, Any], frames: Any) -> None:
        """跑一轮；回给平台的帧（含收尾帧）都在这里发。"""
        plan = plan_turn(provider, data, workspace_root=Path(self.daemon.config["workspace_root"]))
        refused = self._admission(provider)
        if provider not in self.extensions:
            refused = "sandbox_unavailable"
        if refused is not None:
            await self.refuse(frames, refused, plan.transfer)
            return
        layout = sandbox.TurnLayout.new(self.turns_dir, self.daemon.socket_dir)
        if not self.admission.acquire(timeout=ADMISSION_TIMEOUT):
            await self.refuse(frames, "workdir_busy", plan.transfer)
            return
        try:
            # 检查请求之后目录可能已被删除改名进回收站：在删除用的同一把锁里登记并核对。
            try:
                present = stat.S_ISDIR(os.lstat(plan.workdir).st_mode)
            except OSError:
                present = False
            if present:
                self.workdirs[layout.turn_id] = plan.workdir
        finally:
            self.admission.release()
        if not present:
            await self.refuse(frames, "workdir_missing", plan.transfer)
            return
        self.active.add(layout.turn_id)
        self.daemon.task_info[identity] = {
            "request_id": identity,
            "provider": provider,
            "bot_key": "",
            "user": "",
            "chat_id": "",
            "chat_type": "",
            "started_at": time.time(),
            "working_dir": "",
        }
        process: subprocess.Popen | None = None
        proxy: egress.Egress | None = None
        settled = handed_off = False
        try:
            meta = {
                "transfer": plan.transfer,
                "provider": provider,
                "session_id": plan.session_id,
                "started_at": time.time(),
            }
            try:
                layout.create()
                (layout.root / "skills").mkdir(mode=0o700)
                layout.meta.write_text(json.dumps(meta))
                layout.meta.chmod(0o600)
            except OSError as exc:
                # 异常信息里带路径：日志只记类型名。
                LOG.warning("Assistant turn layout failed: %s", type(exc).__name__)
                raise Refused("sandbox_start_failed") from None
            seat_env = self.daemon.seats.env(provider, self.daemon.seats.active(provider))
            home = Path(self.daemon.config.get("home", str(Path.home())))
            try:
                credential = await self._credential(provider, seat_env, home)
            except turn_credentials.Unavailable as exc:
                raise Refused(exc.code) from None
            try:
                credential_file = turn_credentials.write(layout.secrets, credential)
            except OSError as exc:
                LOG.warning("Assistant turn credential copy failed: %s", type(exc).__name__)
                raise Refused("sandbox_start_failed") from None
            if plan.restore:
                bundle = await self.download(plan.transfer)
                if bundle:
                    try:
                        await asyncio.to_thread(
                            transcripts.unpack, layout.root, provider, plan.session_id, bundle
                        )
                    except transcripts.BadBundle:
                        LOG.warning("Assistant transcript bundle rejected")
            if plan.skills:
                try:
                    await asyncio.wait_for(
                        assistant_extensions.prepare(
                            self.daemon.http, plan.transfer, plan.skills, layout.root / "skills"
                        ),
                        TRANSFER_DEADLINE,
                    )
                except Exception as exc:  # noqa: BLE001 任一下载、解压或校验失败都拒绝本轮。
                    LOG.warning("Assistant skills unavailable: %s", type(exc).__name__)
                    raise Refused("extensions_unavailable") from None
            if not sandbox.link_cli(layout, provider):
                raise Refused("sandbox_unavailable")
            policy = egress.turn_policy(
                provider=provider,
                api_url=str(self.daemon.config["api_url"]),
                env_vars=plan.body.get("env_vars") or {},
                model_hosts=(self.daemon.config.get("assistant_egress_hosts") or {}).get(provider),
                control_proxy=self.daemon.config.get("control_proxy"),
                ai_proxy=ai_proxy(),
            )
            proxy = egress.Egress(policy)
            await proxy.start(layout.egress_socket)
            process = self._launch(layout, plan, credential, credential_file)
            await self._wait_ready(layout, process)
            gate = DoneGate()
            self.file_turns[plan.transfer] = (provider, plan.workdir, layout.host("tmp"))
            try:
                await self._stream(layout, plan, frames, gate)
            finally:
                self.file_turns.pop(plan.transfer, None)
            await self._stop(process)
            self._drop_secrets(layout)
            settled = await self._settle(layout.root, provider, plan.transfer, plan.session_id)
            tail = gate.release()
            if tail:
                await frames.add(tail)
            await frames.finish()
        except Refused as exc:
            settled = True
            # 先同步删掉 meta.json：之后的收尾即使被打断，清扫也认不出这一轮、不会把它当转录上传。
            with contextlib.suppress(OSError):
                layout.meta.unlink()
            await self.refuse(frames, exc.code, plan.transfer)
        except asyncio.CancelledError:
            # 平台取消或守护进程退出：转录放到后台去传，传完再删本轮目录。
            handed_off = True
            self._drop_secrets(layout)
            task = asyncio.create_task(self._settle_later(layout, plan, process, proxy))
            self.background.add(task)
            task.add_done_callback(self.background.discard)
            raise
        except Exception:
            # 驱动或流出错：照样把已有的转录传上去，下一轮还能续上。
            self._drop_secrets(layout)
            await self._stop(process)
            if layout.meta.exists():
                with contextlib.suppress(Exception):
                    settled = await self._settle(
                        layout.root, provider, plan.transfer, plan.session_id
                    )
            raise
        finally:
            self.daemon.task_info.pop(identity, None)
            if not handed_off:
                await self._cleanup(layout, process, proxy, settled)

    async def _credential(
        self, provider: str, seat_env: dict[str, str], home: Path
    ) -> turn_credentials.Credential:
        """本轮的凭证副本。Claude 的令牌快到期时，先在沙箱外做一次模型探测让 CLI 刷新，再读一遍。

        同时来的几轮只探测一次：后到的等前一个做完，读到新令牌就直接用。

        Raises:
            turn_credentials.Unavailable: 没登录、文件读不懂，或刷新后仍然快到期
        """
        try:
            return turn_credentials.for_provider(provider, seat_env, home)
        except turn_credentials.Unavailable as exc:
            if provider != "claude" or exc.code != "credential_expiring":
                raise
        async with self.refreshing:
            try:
                return turn_credentials.for_provider(provider, seat_env, home)
            except turn_credentials.Unavailable as exc:
                if exc.code != "credential_expiring":
                    raise
            try:
                await asyncio.wait_for(
                    asyncio.to_thread(self.daemon.agents[provider].health_check), REFRESH_DEADLINE
                )
            except Exception as exc:  # noqa: BLE001 刷新不成就按读到的令牌判断
                LOG.warning("Assistant credential refresh failed: %s", type(exc).__name__)
            return turn_credentials.for_provider(provider, seat_env, home)

    async def _settle_later(
        self,
        layout: sandbox.TurnLayout,
        plan: TurnPlan,
        process: subprocess.Popen | None,
        proxy: egress.Egress | None,
    ) -> None:
        settled = False
        try:
            await self._stop(process)
            if layout.meta.exists():
                settled = await self._settle(
                    layout.root, plan.provider, plan.transfer, plan.session_id
                )
        finally:
            await self._cleanup(layout, process, proxy, settled)

    async def _cleanup(
        self,
        layout: sandbox.TurnLayout,
        process: subprocess.Popen | None,
        proxy: egress.Egress | None,
        settled: bool,
    ) -> None:
        """收尾。凭证副本先删（不经过任何 await）；其余步骤放进受 shield 保护、记在 background
        与 finishing 里的任务：这里被取消也照样做完（stop() 不取消它），取消随后照常抛出。"""
        self._drop_secrets(layout)
        remove_root = settled or not layout.meta.exists()
        task = asyncio.ensure_future(self._finish(layout, process, proxy, remove_root))
        self.background.add(task)
        self.finishing.add(task)
        task.add_done_callback(self.background.discard)
        task.add_done_callback(self.finishing.discard)
        await asyncio.shield(task)

    async def _finish(
        self,
        layout: sandbox.TurnLayout,
        process: subprocess.Popen | None,
        proxy: egress.Egress | None,
        remove_root: bool,
    ) -> None:
        """停沙箱、关放行代理、删 socket 目录与（要删时）本轮目录；每一步都不挡后面的。

        这两棵目录树沙箱里可写（可能极大、极深），在线程里删，不占事件循环。
        """
        try:
            try:
                await self._stop(process)
            except Exception as exc:  # noqa: BLE001 停不下来也要接着收尾
                LOG.warning("Assistant sandbox stop failed: %s", type(exc).__name__)
            if proxy is not None:
                try:
                    await proxy.close()
                except Exception as exc:  # noqa: BLE001
                    LOG.warning("Assistant egress close failed: %s", type(exc).__name__)
            await asyncio.to_thread(sandbox.remove_tree, layout.run)
            if remove_root:
                await asyncio.to_thread(sandbox.remove_tree, layout.root)
        finally:
            self.active.discard(layout.turn_id)
            self.workdirs.pop(layout.turn_id, None)

    @staticmethod
    def _drop_secrets(layout: sandbox.TurnLayout) -> None:
        """删本轮的凭证副本。secrets 不挂进沙箱、只有一个小文件，直接在循环上删。"""
        shutil.rmtree(layout.secrets, ignore_errors=True)

    def _launch(
        self,
        layout: sandbox.TurnLayout,
        plan: TurnPlan,
        credential: turn_credentials.Credential,
        credential_file: Path | None,
    ) -> subprocess.Popen:
        bwrap = shutil.which("bwrap")
        if not bwrap:
            raise Refused("sandbox_unavailable")
        binary = self.release / "runtime_daemon" / "bin" / ("runtime-" + plan.provider)
        bridge = self.release / "runtime_daemon" / "sandbox_bridge.py"
        launch = sandbox.Launch(
            bwrap=bwrap,
            layout=layout,
            workdir=plan.workdir,
            provider=plan.provider,
            env=sandbox.sandbox_env(plan.provider, os.environ, credential.env),
            ro_paths=[
                self.release,
                Path(sys.base_prefix),
                *sandbox.cli_mounts(plan.provider),
                *self.extra_ro(),
            ],
            credential=credential_file,
            managed=True,
            workspace_root=Path(self.daemon.config["workspace_root"]),
        )
        command = sandbox.bridge_command(sys.executable, bridge, sandbox.driver_command(binary))
        try:
            argv = sandbox.bwrap_argv(launch, command)
        except ValueError as exc:
            # 只读挂载会把本轮目录、socket 目录或工作目录带进沙箱：不起这一轮。
            code = "unsafe_mount" if str(exc) == "unsafe_mount" else "sandbox_start_failed"
            raise Refused(code) from None
        log = None
        try:
            log = (layout.root / "driver.log").open("ab")
            return subprocess.Popen(
                argv,
                env=dict(launch.env),
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        except OSError:
            raise Refused("sandbox_start_failed") from None
        finally:
            if log is not None:
                log.close()

    async def _wait_ready(self, layout: sandbox.TurnLayout, process: subprocess.Popen) -> None:
        deadline = time.monotonic() + SOCKET_WAIT_SECONDS
        while time.monotonic() < deadline:
            if process.poll() is not None:
                raise Refused("sandbox_start_failed")
            if _is_socket(layout.driver_socket):
                try:
                    async with httpx.AsyncClient(
                        transport=httpx.AsyncHTTPTransport(uds=str(layout.driver_socket)),
                        base_url="http://runtime",
                        timeout=5,
                    ) as client:
                        if (await client.get("/v1/models")).status_code == 200:
                            return
                except httpx.HTTPError:
                    pass
            await asyncio.sleep(0.1)
        raise Refused("sandbox_start_failed")

    async def _stream(
        self, layout: sandbox.TurnLayout, plan: TurnPlan, frames: Any, gate: DoneGate
    ) -> None:
        if not _is_socket(layout.driver_socket):
            raise Refused("sandbox_start_failed")
        key = (plan.provider, plan.session_id)
        with _pinned(layout.driver_socket) as address:
            self.sockets[key] = address
            try:
                await self._forward(address, plan, frames, gate)
            finally:
                del self.sockets[key]

    async def _forward(self, address: str, plan: TurnPlan, frames: Any, gate: DoneGate) -> None:
        async with httpx.AsyncClient(
            transport=httpx.AsyncHTTPTransport(uds=address),
            base_url="http://runtime",
            timeout=httpx.Timeout(120, connect=10),
        ) as local:
            async with local.stream("POST", "/v1/chat/completions", json=plan.body) as response:
                await frames.add(
                    status_code=response.status_code,
                    content_type=response.headers.get("content-type", "application/json"),
                )
                if plan.body.get("stream") and response.status_code == 200:
                    seat = self.daemon.seats.active(plan.provider)
                    chunk = {"x_runtime": {"seat_id": seat}, "choices": []}
                    await frames.add(("data: " + json.dumps(chunk) + "\n\n").encode())
                async for part in response.aiter_bytes():
                    out = gate.feed(part)
                    if out:
                        await frames.add(out)

    @staticmethod
    async def _stop(process: subprocess.Popen | None) -> None:
        """停掉沙箱：bwrap 是会话首进程，整组发信号；它一死，沙箱里的进程随之结束。"""
        if process is None or process.poll() is not None:
            return
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGTERM)
        try:
            await asyncio.wait_for(asyncio.to_thread(process.wait), STOP_SECONDS)
        except (asyncio.TimeoutError, TimeoutError):  # noqa: UP041 distinct on 3.10
            with contextlib.suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            await asyncio.to_thread(process.wait)
