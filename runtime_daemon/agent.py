"""运行时节点上的实例操作：工作区、Git 仓库、记忆、技能安装与额度/健康探测。

由 runtime_daemon 按 AI 类型各持有一个实例，经反向通道接收 CoreMan 的管理命令；
本模块不监听任何端口，也不单独部署。
"""

from __future__ import annotations

import base64
import contextlib
import contextvars
import hashlib
import json
import math
import os
import re
import select
import shutil
import signal
import socket
import stat
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable
from pathlib import Path, PurePosixPath
from urllib.parse import urlsplit

import requests

from .antigravity import antigravity_limits, antigravity_usage
from .workspace import CHUNK as WORKSPACE_CHUNK
from .workspace import as_text, cached_digest, digest, read_small, repair_skills_link

MAX_BODY = 4 * 1024 * 1024
MAX_MEMORY = 256 * 1024
# 工作目录占用的测量间隔（见 usage.py）。
USAGE_INTERVAL = 6 * 3600
# Claude 健康检查间隔；对话在这段时间内已带回额度时跳过本次检查。
CLAUDE_CHECK_INTERVAL = 15 * 60
# 换机带走的会话文件：单个会话的对话记录、子代理与附件，总量与个数都有上限。超限的那个会话
# 不带（平台改为文本续接），其余照常带走；整次导出另有总上限。
SESSION_CHUNK = 2 * 1024 * 1024
SESSION_TOTAL = 512 * 1024 * 1024
SESSION_FILES = 5000
SESSION_ONE_TOTAL = 256 * 1024 * 1024
SESSION_ONE_FILES = 1000
# 一次最多点名删除这么多个会话的记录。
SESSION_PURGE_MAX = 50
SESSION_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
# Codex 把一个 thread 的完整记录存在 sessions/年/月/日/rollout-<开始时间>-<thread>.jsonl。
CODEX_ROLLOUT = re.compile(
    r"\d{4}/\d{2}/\d{2}/rollout-[0-9T-]{1,40}-(" + SESSION_ID.pattern + r")\.jsonl"
)
# 开发模式每个会话在工作目录的这个子目录里有自己的 worktree（见 worktree.py，那边会反向导入本模块，
# 这里不 import），Claude 的对话记录按 worktree 路径存。
WORKTREES = ".coreman-worktrees"
# OpenCode 的会话 ID，如 ses_e68056cc4ffeIw6ZYIMfdVNORM。
OPENCODE_SESSION = re.compile(r"ses_[A-Za-z0-9]{10,60}")


COMMAND_CANCEL = contextvars.ContextVar("coreman_command_cancel", default=None)
# 席位的增删、登录与切换，见 RuntimeAgent.seat_operation 与 seats.py。
SEAT_OPERATIONS = frozenset(
    {
        "seat-login-refresh",
        "seat-login-verify",
        "seat-create",
        "seat-login-start",
        "seat-login-complete",
        "seat-activate",
        "seat-remove",
    }
)
# 按席位读一次额度，见 RuntimeAgent.seat_quota_probe。
SEAT_QUOTA_PROBE = "seat-quota-probe"
# 守护进程写进 cli-bin、AI 照提示词会调的命令；ping 报出 PATH 里找得到哪些，巡检据此认出漏升的节点。
CLI_COMMANDS = ("coreman-worktree", "coreman-dev", "coreman-files")
# 发布包根目录里的源码摘要清单（见 build.py）；从源码直接跑时没有。
SOURCE_MANIFEST = Path(__file__).resolve().parents[1] / "SOURCE-MANIFEST.json"


class OperationError(Exception):
    """Messages are fixed prompts, at most with an exit code, HTTP status or count.

    They never carry command output, paths or credentials, so they may be logged and
    returned to the platform (tests/unit/test_runtime_daemon_errors.py checks this).
    """


def operation_message(exc: OperationError) -> str:
    return str(exc)[:200]


# 服务器不认令牌时，有的直接回 401，有的让 Git 再要用户名，而终端提示已关闭。
GIT_AUTH_FAILURE_MARKERS = (
    b"401",
    b"http basic: access denied",
    b"authentication failed",
    b"could not read username",
    b"could not read password",
    b"terminal prompts disabled",
)
GIT_AUTH_FAILURE = "Git 认证失败，请检查技能来源的 token 与 Git 用户名"


def git_askpass(directory: Path, token: str, username: str = "oauth2") -> dict[str, str]:
    """令牌经 GIT_ASKPASS 交给 Git：只在环境变量里，不进命令行。

    不用 GIT_CONFIG_COUNT 注入请求头：它要 Git 2.31+，旧版静默忽略，克隆就不带令牌。
    用户名默认 oauth2（GitLab 约定）；云效 Codeup 等要填令牌所属账号名。
    """
    script = directory / "askpass"
    script.write_text(
        '#!/bin/sh\ncase "$1" in *Username*) printf "%s\\n" "$COREMAN_GIT_USERNAME";; '
        '*) printf "%s\\n" "$COREMAN_GIT_TOKEN";; esac\n'
    )
    script.chmod(0o700)
    return {
        "GIT_ASKPASS": str(script),
        "COREMAN_GIT_USERNAME": username,
        "COREMAN_GIT_TOKEN": token,
    }


def signal_group(proc: subprocess.Popen, number: int) -> None:
    """给子进程的进程组发信号；它恰好刚退出时不算错（只剩僵尸的进程组，macOS 报没有权限）。"""
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(proc.pid, number)


def run_command(
    command: list[str],
    cwd: Path | None = None,
    timeout: int = 300,
    *,
    env_override: dict[str, str] | None = None,
    stderr_to_stdout: bool = True,
    git_auth: bool = False,
) -> str:
    """不通过 shell；超时终止整个进程组，不把命令输出（可能有凭证）放进异常。

    git_auth 时输出里有 Git 认证失败的特征，就报固定的认证失败提示，而不是退出码。
    """
    with tempfile.TemporaryFile() as output:
        proc = subprocess.Popen(
            command,
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            stdout=output,
            stderr=subprocess.STDOUT if stderr_to_stdout else subprocess.DEVNULL,
            start_new_session=True,
            # 第三方安装器与探针不需要 Agent 的服务端身份或服务端配置。
            env=env_override
            if env_override is not None
            else {
                key: value for key, value in os.environ.items() if not key.startswith("COREMAN_")
            },
        )
        try:
            deadline = time.monotonic() + timeout
            cancelled = COMMAND_CANCEL.get()
            while True:
                if cancelled is not None and cancelled.is_set():
                    raise subprocess.TimeoutExpired(command, timeout)
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(command, timeout)
                try:
                    rc = proc.wait(timeout=min(0.2, remaining))
                    break
                except subprocess.TimeoutExpired:
                    continue
        except subprocess.TimeoutExpired as exc:
            signal_group(proc, signal.SIGTERM)
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                signal_group(proc, signal.SIGKILL)
                proc.wait(timeout=3)
            raise OperationError("操作超时，子进程已停止") from exc
        if rc:
            if git_auth and stderr_to_stdout:
                output.seek(0)
                diagnostic = output.read(MAX_BODY).lower()
                if any(marker in diagnostic for marker in GIT_AUTH_FAILURE_MARKERS):
                    raise OperationError(GIT_AUTH_FAILURE)
            raise OperationError(f"操作失败（退出码 {rc}）")
        output.seek(0)
        return output.read(MAX_BODY).decode(errors="replace")


def atomic_write(path: Path, content: str, *, durable: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=path.parent, delete=False
    ) as tmp:
        temp_path = Path(tmp.name)
        try:
            tmp.write(content)
            tmp.flush()
            if durable:
                os.fsync(tmp.fileno())
            os.chmod(temp_path, 0o600)
            os.replace(temp_path, path)
        except OSError:
            # 磁盘满时会反复写不成：不留下半截的临时文件。
            temp_path.unlink(missing_ok=True)
            raise
    if durable:
        parent_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(parent_fd)
        finally:
            os.close(parent_fd)


def package_digest() -> str | None:
    """本机装的发布包的源码摘要，与平台下发的发布包清单比对即知是否最新；读不到返回 None。"""
    try:
        value = json.loads(SOURCE_MANIFEST.read_text())["source_digest"]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return value if isinstance(value, str) else None


# 不修改工作目录的只读/探测类工作区操作：不抢节点全局操作锁，避免被大目录换机阻塞。
UNLOCKED_WORKSPACE_OPS = frozenset(
    {
        "workspace-info",
        "workspace-probe",
        "workspace-skills",
        "workspace-list",
        "workspace-read",
        "workspace-env",
    }
)


class Agent:
    # 是否跑遍历所有工作目录的定时任务；助理专用实例关掉（见 daemon.RuntimeAgent）。
    workspace_jobs = True
    # 是否接受增量同步（workspace-delta）；守护进程按 config.json 与实例类型定（见
    # daemon.RuntimeAgent）。
    delta_sync = True
    # 是否参与依赖目录的带走（workspace-env、增量同步的 carry）；同上由守护进程定。
    env_sync = True

    def __init__(
        self,
        *,
        root: Path,
        api_url: str,
        token: str,
        relay_id: str,
        provider: str = "claude",
        model: str = "",
        git_hosts: tuple[str, ...] = ("github.com",),
        home: Path | None = None,
        sessions_dir: Path | None = None,
        data_dir: Path | None = None,
        shared_delta_cache: tuple[threading.Lock, dict, dict, dict[str, bool]] | None = None,
    ) -> None:
        if len(token) < 24 or not relay_id:
            raise ValueError("必须配置实例 ID 与 Agent 令牌")
        if urlsplit(api_url).scheme not in {"http", "https"}:
            raise ValueError("COREMAN_API_URL 必须是 HTTP(S) 地址")
        self.root, self.home = root.resolve(), home or Path.home()
        self.api_url, self.token, self.relay_id = api_url.rstrip("/"), token, relay_id
        self.provider, self.model = provider, model
        # 驱动按会话存的附件与用量基线（<sessions_dir>/<会话>/）；不在守护进程里跑时为空。
        self.sessions_dir = sessions_dir
        self.data_dir = data_dir
        if shared_delta_cache is not None:
            (
                self.cache_lock,
                self.delta_digests,
                self._delta_digests_dirty,
                self._delta_digests_state,
            ) = shared_delta_cache
        else:
            self.cache_lock = threading.Lock()
            # 增量同步两遍之间免去重算的哈希缓存：单独一份，普通读取按小上限清缓存时不受牵连。
            self.delta_digests = {}
            self._delta_digests_dirty = {}
            self._delta_digests_state = {"loaded": False}
        self.digests: dict = {}
        # unpack 边解包边算过哈希的暂存文件：apply/finish 核对 inode/size/mtime/ctime 后免重读。
        self.stage_verified: dict[str, dict[str, tuple[int, int, int, int, str]]] = {}
        # 做完的增量同步最后一遍（暂存目录路径）：平台重发时据此答「做完了」（见 delta.apply）。
        self.delta_applied: set[str] = set()
        # 局域网直连换机（runtime_daemon/direct_transfer.py）；守护进程按 config.json 配置。
        self.direct = None
        self.git_hosts = set(git_hosts)
        self.lock = threading.Lock()
        # 记忆目录迁移另用一把锁：聊天前也要确保布局，不能等工作目录操作的长锁。
        self.memory_lock = threading.Lock()
        self.stop = threading.Event()
        self.background: set[str] = set()
        self.background_lock = threading.Lock()
        self.mcp_logins = None
        self.mcp_exports = None
        self._claude_quota_cursor: tuple[int | None, str | None] | None = None
        self.http = requests.Session()
        self.http.trust_env = False

    def workspace(self, raw: str) -> Path:
        if not raw or "\x00" in raw:
            raise OperationError("需要工作目录")
        path = Path(raw).expanduser()
        if not path.is_absolute():
            path = self.root / path
        resolved = path.resolve()
        if resolved == self.root or not resolved.is_relative_to(self.root):
            raise OperationError("工作目录不在允许范围内")
        return resolved

    def git_source(self, raw: str, *, any_host: bool = False) -> tuple[str, str | None]:
        url, sep, skill = raw.partition(".git@")
        if sep:
            url += ".git"
        else:
            url = raw
        if url.startswith("git@"):
            match = re.fullmatch(r"git@([A-Za-z0-9.-]+):([A-Za-z0-9_./-]+)\.git", url)
            if not match:
                raise OperationError("Git 地址格式不正确")
            host = match.group(1)
        else:
            parts = urlsplit(url)
            if (
                parts.scheme != "https"
                or parts.username
                or parts.password
                or parts.query
                or parts.fragment
            ):
                raise OperationError("Git 来源必须使用允许的 HTTPS 或 SSH 地址")
            host = parts.hostname
            if not host:
                raise OperationError("Git 地址格式不正确")
        if not any_host and host not in self.git_hosts:
            raise OperationError("Git 来源不在白名单内")
        if skill and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,99}", skill):
            raise OperationError("Skill 名称不合法")
        return url, skill or None

    def report(self, endpoint: str, body: dict) -> dict:
        response = self.http.post(
            self.api_url + "/api/infra/" + endpoint,
            json={**body, "server_id": self.relay_id},
            headers={"Authorization": "Bearer " + self.token},
            timeout=30,
            allow_redirects=False,
        )
        if response.status_code != 200:
            raise OperationError(f"上报失败（HTTP {response.status_code}）")
        data = response.json()
        if data.get("code") != 0:
            raise OperationError("上报被拒绝")
        return data

    def active_tasks(self) -> list[dict]:
        """本实例正在执行的任务；由运行时守护进程按其在途调用提供。"""
        return []

    def live_sessions(self) -> list[str]:
        """本实例处于后台阶段的会话（进程长驻、后台任务还在跑）；由运行时守护进程提供。"""
        return []

    def state_mirror_idle(self, working_dir: str, timeout: float) -> bool:
        """等这个工作目录里刚结束的轮次把会话状态镜像完（见 state_mirror）；由守护进程提供。"""
        return True

    def state_mirror_enabled(self) -> bool:
        """本节点参与会话状态镜像（见 state_mirror）；由守护进程按配置提供。"""
        return True

    def project_dir_for(self, path: Path) -> Path:
        """Claude Code 按目录存会话与记忆的位置：路径里非字母数字的字符都换成 -。"""
        base = (self.home / ".claude/projects").resolve()
        name = re.sub(r"[^A-Za-z0-9]", "-", str(path))
        # 超长路径 Claude Code 会截断再加哈希，这里推算不出来。
        if len(name) > 200:
            raise OperationError("工作目录路径过长")
        project = base / name
        if not project.resolve().is_relative_to(base):
            raise OperationError("记忆路径不合法")
        return project

    def claude_project_dir(self, working_dir: str) -> Path:
        """会话记录按 Claude 的启动目录存。"""
        return self.project_dir_for(self.workspace(working_dir))

    def memory_dir(self, working_dir: str) -> Path:
        """员工的记忆在工作目录的 .coreman-memory/，Claude 与 Codex 读写同一份。"""
        return self.ensure_memory_layout(working_dir)

    def legacy_memory_dir(self, workspace: Path) -> Path:
        """Claude Code 自带记忆的位置：在 Git 仓库里按仓库根目录推算（各 worktree 共用），
        否则按工作目录本身。只在工作区根以内找仓库。"""
        current = workspace
        while current != self.root and current.is_relative_to(self.root):
            if (current / ".git").exists():
                return self.project_dir_for(current) / "memory"
            current = current.parent
        return self.project_dir_for(workspace) / "memory"

    def ensure_memory_layout(self, working_dir: str) -> Path:
        """建中立记忆目录；Claude 原来的记忆目录合并进来后改名留底，原位置换成指向这里的链接。

        链接是兜底：新守护进程给 Claude 传 autoMemoryDirectory，用不到它；退回旧版 Agent、
        守护进程或 Claude Code 时，沿链接读写的仍是同一份。可重复执行。
        """
        from .workspace import MEMORY_DIR, exclude_private

        workspace = self.workspace(working_dir)
        target = workspace / MEMORY_DIR
        try:
            legacy = self.legacy_memory_dir(workspace)
        except OperationError:
            legacy = None
        if (
            target.is_dir()
            and not target.is_symlink()
            and (legacy is None or (legacy.is_symlink() and legacy.resolve() == target))
        ):
            return target
        with self.memory_lock:
            if target.is_symlink() or (target.exists() and not target.is_dir()):
                raise OperationError("记忆目录不能是链接或文件")
            target.mkdir(exist_ok=True)
            exclude_private(workspace)
            # 路径过长推算不出 Claude 的目录：只跳过兜底链接，记忆照常读写。
            if legacy is None:
                return target
            if legacy.is_symlink():
                if legacy.resolve() == target:
                    return target
                raise OperationError("Claude 记忆目录已链接到别处，请核对后处理")
            if legacy.is_dir():
                self.merge_legacy_memory(legacy, target)
                legacy.rename(legacy.with_name(f"memory.migrated-{int(time.time())}"))
            elif legacy.exists():
                raise OperationError("Claude 记忆目录位置被文件占用，请核对后处理")
            legacy.parent.mkdir(parents=True, exist_ok=True)
            legacy.symlink_to(target, target_is_directory=True)
            return target

    def merge_legacy_memory(self, legacy: Path, target: Path) -> None:
        """Claude 原来记忆目录里的 *.md 合并进中立记忆目录（较新的才覆盖，内容一样的不动）。

        中立记忆目录在工作目录里，员工写得到：经不跟随链接打开的目录描述符读写，文件不在管道上
        等，写是同目录临时文件再改名（0600，修改时间照原文件）。
        """
        from .workspace import (
            NOFOLLOW_DIR,
            TEXT_LIMIT,
            as_text,
            entry_at,
            read_regular_at,
            read_small,
            replace_at,
        )

        try:
            folder = os.open(target, NOFOLLOW_DIR)
        except OSError as exc:
            raise OperationError("记忆目录不能是链接或文件") from exc
        try:
            for path in legacy.glob("*.md"):
                if path.is_symlink() or not path.is_file():
                    continue
                raw = read_small(path, TEXT_LIMIT)
                if raw is None:
                    continue
                source = path.stat()
                dest = entry_at(folder, path.name)
                newer = source.st_mtime > dest.st_mtime if dest is not None else True
                if not newer:
                    continue
                if dest is not None and stat.S_ISREG(dest.st_mode):
                    if read_regular_at(folder, path.name) == raw:
                        continue
                replace_at(
                    folder,
                    path.name,
                    as_text(raw, "utf-8").encode("utf-8"),
                    mode=0o600,
                    times=(source.st_atime, source.st_mtime),
                )
        finally:
            os.close(folder)

    def codex_sessions_dir(self) -> Path:
        """Codex 存 thread 记录的目录；驱动与 Codex CLI 继承守护进程的环境，同样认 CODEX_HOME。"""
        home = os.environ.get("CODEX_HOME")
        return (Path(home) if home else self.home / ".codex") / "sessions"

    def session_areas(self, working_dir: str) -> dict[str, Path]:
        if self.provider == "codex":
            areas = {"codex": self.codex_sessions_dir()}
        elif self.provider in ("opencode", "antigravity"):
            # OpenCode 的会话在它的数据库里：导出成驱动会话目录里的文件随之搬走
            # （见 opencode_export）。Antigravity 的会话不随换机迁移，目标机用文本续接。
            areas = {}
        else:
            areas = {"project": self.claude_project_dir(working_dir)}
        if self.sessions_dir is not None:
            areas["relay"] = self.sessions_dir
        return areas

    def codex_rollout(self, sid: str) -> Path | None:
        """relay 会话绑定的 Codex thread 记录：驱动把 thread id 记在 <会话>/codex_thread.txt。

        实测 Codex CLI 0.160 / 0.163：目标机只要有这份 rollout（相对路径不变）就能 resume，
        状态库里的 thread 行由 Codex 按 thread id 扫 sessions 目录自行补上，不用动 state_5.sqlite。
        """
        if self.sessions_dir is None:
            return None
        marker = self.sessions_dir / sid / "codex_thread.txt"
        if not marker.is_file() or marker.is_symlink():
            return None
        thread = marker.read_text(errors="replace").strip()
        if not SESSION_ID.fullmatch(thread):
            return None
        base = self.codex_sessions_dir()
        matches = [
            path
            for path in base.glob(f"*/*/*/rollout-*-{thread}.jsonl")
            if CODEX_ROLLOUT.fullmatch(path.relative_to(base).as_posix())
            and path.is_file()
            and not path.is_symlink()
        ]
        return matches[0] if len(matches) == 1 else None

    def opencode_session(self, sid: str) -> str | None:
        """relay 会话绑定的 OpenCode 会话 ID（驱动记在 <会话>/opencode_session.txt）；没有或不合法
        时为 None。"""
        if self.sessions_dir is None:
            return None
        folder = self.sessions_dir / sid
        marker = folder / "opencode_session.txt"
        if folder.is_symlink() or not marker.is_file() or marker.is_symlink():
            return None
        session = marker.read_text(errors="replace").strip()
        return session if OPENCODE_SESSION.fullmatch(session) else None

    def opencode_export(self, sid: str, dest: Path | None = None, timeout: float = 120) -> bool:
        """把 relay 会话绑定的 OpenCode 会话导出到 <会话>/opencode_import.json；目标节点的驱动
        下一轮续聊前导入（实测 opencode import 保留会话 ID；1.x 已有同 ID 会话时合并不丢消息，
        2.x 跳过，驱动先删本机旧副本再导入）。

        给了 dest 就导出到那里：会话状态镜像用，不落在驱动的会话目录里，免得驱动下一轮白导入一次。
        """
        session = self.opencode_session(sid)
        if session is None or self.sessions_dir is None:
            return False
        from .seats import cli_env, opencode_command, opencode_generation

        command = ["session", "export"] if opencode_generation() >= 2 else ["export"]
        try:
            result = subprocess.run(
                opencode_command(*command, session),
                cwd=self.home,
                env=cli_env(dict(os.environ)),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=timeout,
            )
        except (OSError, subprocess.SubprocessError):
            return False
        if result.returncode != 0 or not result.stdout.strip().startswith(b"{"):
            return False
        atomic_write(
            dest or self.sessions_dir / sid / "opencode_import.json",
            result.stdout.decode(errors="replace"),
        )
        return True

    def worktree_project_dir(self, working_dir: str, sid: str) -> Path:
        """开发模式下这个会话的 Claude 对话记录目录：按它的 worktree 路径推算（目录不必存在）。"""
        return self.project_dir_for(self.workspace(working_dir) / WORKTREES / sid)

    def session_path(self, working_dir: str, area: object, name: object) -> Path:
        """会话文件只能是 <会话>.jsonl、<会话>/ 下的普通文件或 Codex 的 rollout，不跟随链接。

        area 为 worktree 时是开发模式会话的对话记录，目录按路径里的会话 id 推算。
        """
        areas = self.session_areas(working_dir)
        worktree = area == "worktree" and "project" in areas
        if not (area in areas or worktree) or not isinstance(name, str):
            raise OperationError("会话文件路径无效")
        if "\x00" in name or "\\" in name:
            raise OperationError("会话文件路径无效")
        rel = PurePosixPath(name)
        first = rel.parts[0] if rel.parts else ""
        if area == "codex":
            valid = bool(CODEX_ROLLOUT.fullmatch(name))
        else:
            valid = (
                len(rel.parts) == 1
                and area in ("project", "worktree")
                and name.endswith(".jsonl")
                and bool(SESSION_ID.fullmatch(name.removesuffix(".jsonl")))
            ) or (len(rel.parts) > 1 and bool(SESSION_ID.fullmatch(first)))
        if rel.is_absolute() or ".." in rel.parts or str(rel) != name or not valid:
            raise OperationError("会话文件路径无效")
        if worktree:
            base = self.worktree_project_dir(working_dir, first.removesuffix(".jsonl"))
        else:
            base = areas[str(area)]
        current = base
        for part in rel.parts:
            current = current / part
            if current.is_symlink():
                raise OperationError("会话文件不能是链接")
        return current

    def session_files(
        self, working_dir: str, sid: str, *, with_worktree: bool, export: bool = True
    ) -> tuple[dict[str, Path], list[tuple[str, Path]]] | None:
        """一个 relay 会话由哪些文件组成：Claude 的对话记录与子代理记录（Codex 是 thread 的
        rollout），以及驱动存的附件、用量基线与 thread 绑定。换机导出与会话状态镜像共用这一份定义。

        返回（各区域的根目录，[(区域, 文件)]）；本机没有这个会话时返回 None。

        with_worktree 为真时也看开发模式的 worktree：会话在自己的 worktree 里跑，对话记录按
        worktree 路径存，主目录下没有；两处都有时取最近写过的那份。export=False 时不现导出
        OpenCode 会话（镜像自己导出到镜像目录）。
        """
        bases = self.session_areas(working_dir)
        if self.provider == "codex":
            rollout = self.codex_rollout(sid)
            if rollout is None:
                return None
            candidates = [("codex", rollout)]
        elif self.provider == "antigravity":
            return None
        elif self.provider == "opencode":
            if not (self.opencode_export(sid) if export else self.opencode_session(sid)):
                return None
            candidates = []
        else:
            found = [("project", self.claude_project_dir(working_dir))]
            if with_worktree:
                found.append(("worktree", self.worktree_project_dir(working_dir, sid)))
            found = [
                (area, base)
                for area, base in found
                if (base / f"{sid}.jsonl").is_file() and not (base / f"{sid}.jsonl").is_symlink()
            ]
            if not found:
                return None
            area, base = max(found, key=lambda item: (item[1] / f"{sid}.jsonl").stat().st_mtime)
            # 子代理记录跟对话记录在同一个项目目录（主目录的或 worktree 的）。
            del bases["project"]
            bases[area] = base
            candidates = [(area, base / f"{sid}.jsonl")]
        for area, base in bases.items():
            folder = base / sid
            if not folder.is_dir() or folder.is_symlink():
                continue
            for parent, dirs, names in os.walk(folder, followlinks=False):
                dirs[:] = [d for d in dirs if not (Path(parent) / d).is_symlink()]
                candidates += [
                    (area, Path(parent) / n)
                    for n in names
                    if (Path(parent) / n).is_file() and not (Path(parent) / n).is_symlink()
                ]
        return bases, candidates

    def session_export(self, data: dict) -> dict:
        """列出要带走的会话文件（哪些文件见 session_files），每项带上所属 relay 会话。

        平台确认目标节点认得 worktree 区域时传 worktree=true。
        """
        working_dir = str(data.get("working_dir") or "")
        with_worktree = data.get("worktree") is True
        wanted = data.get("sessions")
        if not isinstance(wanted, list) or len(wanted) > 500:
            raise OperationError("会话列表无效")
        files, total, skipped = [], 0, []
        for sid in wanted:
            if not isinstance(sid, str) or not SESSION_ID.fullmatch(sid):
                raise OperationError("会话列表无效")
            found = self.session_files(working_dir, sid, with_worktree=with_worktree)
            if found is None:
                continue
            bases, candidates = found
            sizes = [(area, path, path.stat().st_size) for area, path in candidates]
            size = sum(n for _area, _path, n in sizes)
            # 一个超大的会话（长会话的 rollout 可达数百 MB）不能拖垮其他会话：只跳过它自己。
            if (
                len(sizes) > SESSION_ONE_FILES
                or size > SESSION_ONE_TOTAL
                or len(files) + len(sizes) > SESSION_FILES
                or total + size > SESSION_TOTAL
            ):
                skipped.append({"session": sid, "size": size, "files": len(sizes)})
                continue
            total += size
            for area, path, n in sizes:
                files.append(
                    {
                        "session": sid,
                        "area": area,
                        "path": path.relative_to(bases[area]).as_posix(),
                        "size": n,
                        "hash": cached_digest(self.digests, path),
                    }
                )
        return {"success": True, "files": files, "skipped": skipped}

    def session_mirror_status(self, data: dict) -> dict:
        """这些会话在工作目录里的镜像情况（见 state_mirror.status）。"""
        from . import state_mirror

        working_dir = str(data.get("working_dir") or "")
        wanted = data.get("sessions")
        if (
            not isinstance(wanted, list)
            or len(wanted) > 500
            or any(not isinstance(sid, str) or not SESSION_ID.fullmatch(sid) for sid in wanted)
        ):
            raise OperationError("会话列表无效")
        # 刚结束的那一轮可能还在镜像：等它落好再看。
        self.state_mirror_idle(working_dir, state_mirror.IDLE_WAIT)
        if data.get("stored") is True:
            # 平台问的是存进对象存储的那份，不是工作目录里的镜像。
            from . import session_state

            return {"success": True, "current": session_state.current(self, working_dir, wanted)}
        return {"success": True, **state_mirror.status(self, working_dir, wanted)}

    def session_read(self, data: dict) -> dict:
        path = self.session_path(
            str(data.get("working_dir") or ""), data.get("area"), data.get("path")
        )
        offset, length = int(data.get("offset", 0)), int(data.get("length", SESSION_CHUNK))
        if not path.is_file() or offset < 0 or not 0 < length <= SESSION_CHUNK:
            raise OperationError("会话文件不存在或读取范围无效")
        with path.open("rb") as f:
            f.seek(offset)
            raw = f.read(length)
        return {
            "success": True,
            "data": base64.b64encode(raw).decode(),
            "hash": cached_digest(self.digests, path),
            "size": path.stat().st_size,
        }

    def session_import(self, data: dict) -> dict:
        """按块写到临时文件，收齐并核对哈希后原子替换；目标上的同名旧会话以源为准。"""
        path = self.session_path(
            str(data.get("working_dir") or ""), data.get("area"), data.get("path")
        )
        transfer = str(data.get("transfer_id") or "")
        size, expected = data.get("size"), str(data.get("hash") or "")
        if (
            not re.fullmatch(r"[a-fA-F0-9-]{16,64}", transfer)
            or not isinstance(size, int)
            or not 0 <= size <= SESSION_TOTAL
            or not re.fullmatch("[a-f0-9]{64}", expected)
        ):
            raise OperationError("会话迁移参数无效")
        raw = base64.b64decode(str(data.get("data") or ""), validate=True)
        part = path.parent / f".{path.name}.coreman-{transfer}"
        offset = int(data.get("offset", 0))
        path.parent.mkdir(parents=True, exist_ok=True)
        received = part.stat().st_size if part.exists() else 0
        if len(raw) > SESSION_CHUNK or offset != received or received + len(raw) > size:
            raise OperationError("会话分块大小或顺序不正确")
        with part.open("ab") as f:
            f.write(raw)
        received += len(raw)
        if received < size:
            return {"success": True, "received": received}
        if digest(part) != expected:
            part.unlink()
            raise OperationError("会话文件校验失败")
        part.chmod(0o600)
        os.replace(part, path)
        return {"success": True, "received": received, "installed": True}

    def session_purge(self, data: dict) -> dict:
        """删掉点名的会话留在本机的记录：CLI 的对话记录，和驱动按会话存的目录。

        给平台自己起的一次性回合用（知识库的抽取回合）：材料不该留在节点上。只删点名的会话，
        不跟随链接；记录本来就不在的不算错。
        """
        sessions = data.get("sessions")
        if (
            not isinstance(sessions, list)
            or not 1 <= len(sessions) <= SESSION_PURGE_MAX
            or not all(isinstance(sid, str) and SESSION_ID.fullmatch(sid) for sid in sessions)
        ):
            raise OperationError("会话标识无效")
        workspace = self.workspace(str(data.get("working_dir") or ""))
        project = self.project_dir_for(workspace) if self.provider == "claude" else None
        if self.provider == "opencode":
            from .seats import opencode_generation

            if opencode_generation() < 2:
                raise OperationError("当前 OpenCode 版本不支持删除会话记录")
        removed = 0
        for sid in sessions:
            targets: list[Path] = []
            if self.provider == "codex":
                # 先找 rollout：它靠驱动会话目录里记的 thread id 定位，那个目录下面就要删。
                rollout = self.codex_rollout(sid)
                if rollout is not None:
                    targets.append(rollout)
            elif self.provider == "opencode":
                # 会话记录在 OpenCode 自己的库里：先按绑定删掉库里的会话，再删本机目录。
                from . import state_mirror
                from .seats import cli_env, opencode_command

                session = self.opencode_session(sid)
                if session is not None:
                    try:
                        result = subprocess.run(
                            opencode_command("session", "delete", session),
                            cwd=self.home,
                            env=cli_env(dict(os.environ)),
                            stdin=subprocess.DEVNULL,
                            capture_output=True,
                            timeout=60,
                        )
                    except (OSError, subprocess.SubprocessError) as exc:
                        raise OperationError("删除会话记录失败") from exc
                    if result.returncode == 0:
                        removed += 1
                    elif not state_mirror.missing_session(
                        result.returncode, result.stdout, result.stderr, session
                    ):
                        raise OperationError("删除会话记录失败")
            if project is not None:
                targets += [project / f"{sid}.jsonl", project / sid]
            if self.sessions_dir is not None:
                targets += [self.sessions_dir / f"{sid}.jsonl", self.sessions_dir / sid]
            for target in targets:
                try:
                    if target.is_symlink() or target.is_file():
                        target.unlink()
                    elif target.is_dir():
                        shutil.rmtree(target)
                    else:
                        continue
                except OSError as exc:
                    raise OperationError("删除会话记录失败") from exc
                removed += 1
        return {"success": True, "removed": removed}

    def assigned_workspaces(self) -> list[str]:
        directories = []
        for page in range(1, 101):
            with self.http.get(
                self.api_url + "/api/infra/memories/workspaces",
                params={"server_id": self.relay_id, "page": page},
                headers={"Authorization": "Bearer " + self.token},
                timeout=30,
                allow_redirects=False,
                stream=True,
            ) as response:
                if response.status_code != 200:
                    raise OperationError("无法读取本实例的记忆目录分配")
                raw = bytearray()
                for part in response.iter_content(65536):
                    raw.extend(part)
                    if len(raw) > MAX_BODY:
                        raise OperationError("目录分配响应过大")
                body = json.loads(raw)
                data = body.get("data", {})
                if body.get("code") != 0 or not isinstance(data.get("working_dirs"), list):
                    raise OperationError("目录分配响应无效")
                batch = data["working_dirs"]
                if len(batch) > 500 or any(not isinstance(item, str) for item in batch):
                    raise OperationError("目录分配响应无效")
                directories.extend(batch)
                if not data.get("has_more"):
                    return list(dict.fromkeys(directories))
        raise OperationError("本实例目录数量超过上限")

    def report_memory(self, working_dir: str | None) -> dict:
        directories = [working_dir] if working_dir else self.assigned_workspaces()
        count, failed = 0, 0
        for directory in directories:
            try:
                with self.lock:
                    memories = self.collect_memory(directory)
                # 网络上报在锁外，避免与 CoreMan 换机事务相互等待。
                self.report("memories/collect", {"memories": memories})
                count += len(memories)
            except Exception:
                failed += 1
        if failed:
            raise OperationError(
                f"已回收 {count} 个文件，{failed} 个目录失败，请检查分配与文件状态"
            )
        return {"success": True, "message": "记忆已回收", "count": count}

    def collect_memory(self, working_dir: str | None) -> list[dict]:
        folders = (
            [self.workspace(working_dir)]
            if working_dir
            else [p for p in self.root.iterdir() if p.is_dir() and not p.is_symlink()]
        )
        result = []
        for folder in folders:
            if not folder.is_dir():
                raise OperationError("记忆工作目录不存在")
            for path in self.memory_dir(str(folder)).glob("*.md"):
                # 链接、管道、超过上限的都跳过；核对与读取在同一个描述符上。
                raw = read_small(path, MAX_MEMORY)
                if raw is None:
                    continue
                content = as_text(raw, "utf-8")
                if not content.strip():
                    continue
                result.append(
                    {
                        "working_dir": str(folder),
                        "project_dir_name": str(folder).replace("/", "-"),
                        "file_name": path.name,
                        "content": content,
                        "content_hash": hashlib.sha256(content.encode()).hexdigest(),
                        "file_mtime": int(path.stat().st_mtime),
                    }
                )
                if len(json.dumps(result).encode()) > MAX_BODY - 1024:
                    raise OperationError("记忆总量过大，请按工作目录分别回收")
        return result

    def deploy_memory(
        self, memories: list[dict], protocol_version: int = 1, overwrite: bool = False
    ) -> int:
        targets, directories = [], {}
        for row in memories:
            name, content = str(row.get("file_name", "")), str(row.get("content", ""))
            if (
                Path(name).name != name
                or not name.endswith(".md")
                or len(content.encode()) > MAX_MEMORY
            ):
                raise OperationError("记忆文件名或大小不合法")
            working_dir = str(row.get("working_dir", ""))
            if working_dir not in directories:
                directories[working_dir] = self.memory_dir(working_dir)
            directory = directories[working_dir]
            target = directory / name
            if target.is_symlink():
                raise OperationError("记忆目标不能是符号链接")
            deleted = row.get("deleted", False)
            mtime = row.get("file_mtime")
            original = target.stat().st_mtime_ns if target.exists() else None
            if protocol_version == 2:
                if (
                    not isinstance(deleted, bool)
                    or isinstance(mtime, bool)
                    or not isinstance(mtime, (int, float))
                    or not math.isfinite(mtime)
                    or not 0 < mtime <= time.time() + 300
                    or row.get("content_hash") != hashlib.sha256(content.encode()).hexdigest()
                ):
                    raise OperationError("记忆快照字段或校验值不合法")
                # overwrite：换机时以源记忆为准，目标上较新的同名文件也覆盖。
                if target.exists() and not overwrite:
                    if target.stat().st_size > MAX_MEMORY:
                        raise OperationError("目标记忆文件过大，不能覆盖")
                    if target.stat().st_mtime > mtime + 0.001 and (
                        deleted
                        or (current := read_small(target, MAX_MEMORY)) is None
                        or as_text(current, "utf-8") != content
                    ):
                        raise OperationError("目标记忆更新，请先回收核对，不能覆盖")
            targets.append((target, content, deleted, mtime, original))
        for target, content, deleted, mtime, original in targets:
            if protocol_version == 2 and (
                (target.stat().st_mtime_ns if target.exists() else None) != original
            ):
                raise OperationError("部署期间目标记忆已变更，请重新回收")
            if protocol_version == 2 and deleted:
                target.unlink(missing_ok=True)
                continue
            atomic_write(target, content)
            if protocol_version == 2:
                os.utime(target, (mtime, mtime))
        return len(targets)

    def prepare_workspace(self, directory: Path) -> None:
        for relative in ("CLAUDE.md", "AGENTS.md", ".git/info/exclude"):
            if not (directory / relative).resolve().is_relative_to(directory):
                raise OperationError("仓库文件链接指向工作区外")
        from .workspace import as_text, read_instruction_file, remove_legacy_instruction_excludes

        if not (directory / "AGENTS.md").exists():
            # 读之前确认是普通文件、不在管道上等、不超过上限：员工随时可能把它换成管道或大文件。
            raw = read_instruction_file(directory / "CLAUDE.md")
            if raw is not None:
                atomic_write(directory / "AGENTS.md", as_text(raw))
        remove_legacy_instruction_excludes(directory)

    def pull(self, data: dict) -> dict:
        url, _ = self.git_source(str(data.get("git_url", "")))
        name = url.rstrip("/").rsplit("/", 1)[-1].removesuffix(".git")
        path = self.workspace(str(data.get("working_dir") or name))
        path.parent.mkdir(parents=True, exist_ok=True)
        if (path / ".git").exists():
            remote = run_command(["git", "remote", "get-url", "origin"], path).strip()
            if remote != url:
                raise OperationError("工作目录的 origin 与请求来源不一致")
            if run_command(["git", "status", "--porcelain"], path).strip():
                raise OperationError("工作目录存在未提交改动，请先提交或另行处理")
            run_command(
                ["git", "-c", "protocol.file.allow=never", "pull", "--ff-only", "origin"],
                path,
                timeout=900,
            )
        else:
            if path.exists() and any(path.iterdir()):
                raise OperationError("目标目录非空，不能克隆覆盖")
            run_command(
                ["git", "-c", "protocol.file.allow=never", "clone", "--", url, str(path)],
                timeout=900,
            )
        self.prepare_workspace(path)
        return {"success": True, "message": "仓库已更新", "working_dir": str(path)}

    def link_claude_skills(
        self, path: Path, skill: str | None, *, validate_only: bool = False
    ) -> None:
        # 换机后只剩断链的工作目录先补上目标目录，免得一直报「技能目录链接已失效」。
        repair_skills_link(path)
        canonical = path / ".agents/skills"
        aliases = path / ".claude/skills"
        for directory in (path / ".agents", canonical, path / ".claude", aliases):
            if not directory.resolve().is_relative_to(path):
                raise OperationError("技能目录链接指向工作区外")
            if directory.exists() and not directory.is_dir():
                raise OperationError("技能目录路径被文件占用")
            if directory.is_symlink() and not directory.exists():
                raise OperationError("技能目录链接已失效")
        sources = (
            [canonical / skill]
            if skill
            else sorted(canonical.iterdir())
            if canonical.is_dir()
            else []
        )
        if not sources and not validate_only:
            raise OperationError("安装后未找到 .agents/skills 技能目录")
        links = []
        for source in sources:
            if not source.resolve().is_relative_to(canonical.resolve()):
                raise OperationError("技能内容链接指向目录外")
            target = aliases / source.name
            if target.is_symlink():
                if target.resolve() != source.resolve():
                    raise OperationError("Claude 技能同名链接指向其他位置，请先处理冲突")
            elif target.exists() and target.resolve() != source.resolve():
                raise OperationError("Claude 技能同名目录或文件已存在，不能覆盖")
            if validate_only:
                continue
            manifest = source / "SKILL.md"
            if not source.is_dir() or not manifest.is_file():
                raise OperationError("安装后未找到技能 SKILL.md")
            if not manifest.resolve().is_relative_to(canonical.resolve()):
                raise OperationError("技能内容链接指向目录外")
            if not target.exists():
                links.append((source, target))
        if not validate_only:
            aliases.mkdir(parents=True, exist_ok=True)
            for source, target in links:
                target.symlink_to(os.path.relpath(source, aliases), target_is_directory=True)

    def install_skill(self, data: dict) -> dict:
        path = self.workspace(str(data.get("project_dir", "")))
        if not path.is_dir():
            raise OperationError("工作目录不存在")
        if data.get("install_type") == "mcp":
            name, config = data.get("skill_name"), data.get("mcp_config")
            # 需要 OAuth 的服务按 AI 员工取名：CLI 的令牌按服务名存放，同节点的员工各用各的授权。
            server = data.get("server_name", name)
            # 平台统一授权（账号池）的技能由平台每轮挂载代理，工作目录里不留直连的这一项。
            remove = data.get("mcp_remove") is True
            if (
                not isinstance(name, str)
                or not isinstance(server, str)
                or not all(
                    re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,99}", value)
                    for value in (name, server)
                )
                or not (remove or isinstance(config, dict))
            ):
                raise OperationError("MCP 配置不合法")
            target = path / ".mcp.json"
            if target.is_symlink():
                raise OperationError("MCP 配置不能是符号链接")
            from .delta import MCP_CONFIG_LIMIT

            current = {}
            if target.exists():
                # 不在管道上等、不读超大的文件：读不了就报错，不覆盖。
                raw = read_small(target, MCP_CONFIG_LIMIT)
                if raw is None:
                    raise OperationError("MCP 配置无法读取")
                current = json.loads(as_text(raw))
            servers = current.setdefault("mcpServers", {})
            if server != name or remove:
                servers.pop(name, None)
            if remove:
                servers.pop(server, None)
            else:
                servers[server] = config
            atomic_write(target, json.dumps(current, ensure_ascii=False, indent=2))
        else:
            # 技能来源由技能管理员在 CoreMan 目录登记，不再受节点 Git 主机白名单限制；
            # 白名单只约束机器人工作区的拉取、推送与备份。
            url, skill = self.git_source(str(data.get("git_url", "")), any_host=True)
            requested_skill = data.get("skill_name")
            if requested_skill is not None:
                if not isinstance(requested_skill, str) or not re.fullmatch(
                    r"[A-Za-z0-9][A-Za-z0-9_-]{0,99}", requested_skill
                ):
                    raise OperationError("Skill 名称不合法")
                if skill and skill != requested_skill:
                    raise OperationError("Skill 名称不匹配")
                skill = requested_skill
            self.link_claude_skills(path, skill, validate_only=True)
            command = ["npx", "--yes", "skills", "add", url]
            if skill:
                command += ["--skill", skill]
            access_token = data.get("git_access_token")
            if access_token:
                username = data.get("git_username") or "oauth2"
                if (
                    not isinstance(access_token, str)
                    or len(access_token) > 2000
                    or any(c.isspace() or ord(c) < 32 for c in access_token)
                    or not url.startswith("https://")
                ):
                    raise OperationError("Git token 或 HTTPS 仓库地址无效")
                if (
                    not isinstance(username, str)
                    or len(username) > 200
                    or ":" in username
                    or any(c.isspace() or ord(c) < 32 for c in username)
                ):
                    raise OperationError("Git 用户名无效")
                env = {
                    key: value
                    for key, value in os.environ.items()
                    if not key.startswith(("COREMAN_", "GIT_")) and "proxy" not in key.lower()
                }
                env.update(
                    GIT_CONFIG_NOSYSTEM="1",
                    GIT_CONFIG_GLOBAL=os.devnull,
                    GIT_TERMINAL_PROMPT="0",
                    GIT_LFS_SKIP_SMUDGE="1",
                    # 报错按英文识别，中文环境下的 Git 会把 "Authentication failed" 等译掉。
                    LANGUAGE="en",
                )
                # Git 2.32 以前不认 GIT_CONFIG_GLOBAL、仍读 ~/.gitconfig，这里的设置都放在
                # 命令行里压过它；http.proxy 置空，令牌不经代理。
                config = [
                    "credential.helper=",
                    "http.proxy=",
                    "http.followRedirects=false",
                    "http.sslVerify=true",
                    f"core.hooksPath={os.devnull}",
                    "protocol.file.allow=never",
                    "protocol.ext.allow=never",
                ]
                options = [arg for item in config for arg in ("-c", item)]
                # The installer sees a local checkout, never the repository token.
                with tempfile.TemporaryDirectory(prefix="coreman-skill-") as directory:
                    env.update(git_askpass(Path(directory), access_token, username))
                    checkout = str(Path(directory) / "repo")
                    run_command(
                        ["git", *options, "clone", "--depth", "1", "--template=", "--"]
                        + [url, checkout],
                        path,
                        timeout=180,
                        env_override=env,
                        git_auth=True,
                    )
                    command[4] = checkout
                    run_command(command + ["-y"], path, timeout=300)
            else:
                run_command(command + ["-y"], path, timeout=300)
            self.link_claude_skills(path, skill)
        return {"success": True, "message": "Skill 已安装"}

    def mcp_login(self, kind: str, data: dict) -> dict:
        """MCP 技能的 OAuth 授权，由本实例的 CLI 完成（见 mcp_oauth）。不占实例锁：等用户授权期间
        其它操作照常进行。"""
        from .mcp_oauth import MCPLogins

        path = self.workspace(str(data.get("project_dir", "")))
        name = data.get("server_name")
        if not isinstance(name, str):
            raise OperationError("MCP 服务名不合法")
        with self.background_lock:
            if self.mcp_logins is None:
                env = {k: v for k, v in os.environ.items() if not k.startswith("COREMAN_")}
                self.mcp_logins = MCPLogins(self.provider, env)
            logins = self.mcp_logins
        if kind == "mcp-login-start":
            return logins.start(path, name)
        if kind == "mcp-login-complete":
            return logins.complete(
                str(data.get("session_id", "")), path, name, str(data.get("callback_url", ""))
            )
        return logins.logout(path, name)

    def mcp_pool_supported(self) -> bool:
        from .mcp_oauth import export_supported

        return export_supported()

    def mcp_pool_login(self, kind: str, data: dict) -> dict:
        """替平台的 MCP 账号池登录一个账号（见 mcp_oauth.MCPExports），不占实例锁。"""
        from .mcp_oauth import MCPExports

        with self.background_lock:
            if self.mcp_exports is None:
                env = {k: v for k, v in os.environ.items() if not k.startswith("COREMAN_")}
                self.mcp_exports = MCPExports(env)
            exports = self.mcp_exports
        if kind == "mcp-pool-login-start":
            return exports.start(str(data.get("url", "")))
        return exports.complete(str(data.get("session_id", "")), str(data.get("callback_url", "")))

    def seat_operation(self, kind: str, data: dict) -> dict:
        """席位管理；由运行时守护进程实现。"""
        raise OperationError("当前环境不支持席位管理")

    def seat_quota_probe(self, data: dict) -> dict:
        """按席位读一次额度；由运行时守护进程实现。"""
        raise OperationError("当前环境不支持席位管理")

    def start_background(self, name: str, function) -> dict:
        with self.background_lock:
            if name in self.background:
                return {"success": True, "message": "同类任务已在运行"}
            self.background.add(name)

        def work():
            try:
                function()
            except Exception as exc:
                event = {
                    "event": "agent_operation_failed",
                    "operation": name,
                    "error": type(exc).__name__,
                }
                if isinstance(exc, OperationError):
                    # 本模块的 OperationError 都是固定提示（最多带退出码或 HTTP 状态码），
                    # 不含命令输出与凭证；其它异常可能带路径或响应内容，只记类型。
                    event["message"] = operation_message(exc)
                print(json.dumps(event, ensure_ascii=False), flush=True)
            finally:
                with self.background_lock:
                    self.background.discard(name)

        threading.Thread(target=work, daemon=True, name=name).start()
        return {"success": True, "message": "任务已启动"}

    def refresh_worktrees(self) -> None:
        """开发模式的仓库：拉取主干、快进主检出、清理闲置 worktree；一个目录失败不影响其它。"""
        from . import worktree

        assigned = self.assigned_workspaces()
        for directory in assigned:
            try:
                worktree.refresh(self.workspace(directory))
            except (OperationError, OSError) as exc:
                event = {"event": "worktree_refresh_failed", "error": type(exc).__name__}
                if isinstance(exc, OperationError):
                    event["message"] = operation_message(exc)
                print(json.dumps(event, ensure_ascii=False), flush=True)
        self.park_worktrees(assigned)
        self.clean_stale_worktrees(assigned)
        self.tidy_workspaces(assigned)

    def parking_busy(self) -> set[str] | None:
        """要不要收起闲置的会话 worktree：不收返回 None，要收返回眼下不能碰的会话 id。由运行时
        守护进程实现。"""
        return None

    def park_worktrees(self, assigned: list[str]) -> None:
        """收起闲置的会话 worktree（见 parking）。换机导出、导入正在进行时不做；锁一个 worktree 拿
        一次，不让别的操作久等。"""
        from . import parking
        from .workspace import marker_data

        for directory in assigned:
            busy = self.parking_busy()
            if busy is None:
                return
            try:
                path = self.workspace(directory)
                found = parking.session_trees(path)
            except OperationError:
                continue
            except OSError as exc:
                event = {"event": "worktree_parking_failed", "message": type(exc).__name__}
                print(json.dumps(event, ensure_ascii=False), flush=True)
                continue
            count = freed = 0
            for repo, trees in found:
                for tree in trees:
                    if tree.name in busy:
                        continue
                    if not self.lock.acquire(blocking=False):
                        return
                    try:
                        if marker_data(path).get("syncing"):
                            return
                        size = parking.park(repo, tree)
                    except (OperationError, OSError, ValueError) as exc:
                        event = {"event": "worktree_parking_failed", "message": str(exc)[:200]}
                        print(json.dumps(event, ensure_ascii=False), flush=True)
                        continue
                    finally:
                        self.lock.release()
                    if size is not None:
                        count += 1
                        freed += size
            if count:
                event = {"event": "worktrees_parked", "count": count, "freed_mb": freed // 10**6}
                print(json.dumps(event, ensure_ascii=False), flush=True)

    def tidy_workspaces(self, assigned: list[str]) -> None:
        """本实例在用的员工目录做定期清理（见 housekeeping）。会删整个临时克隆、挪走 tmp/ 里的
        旧文件，所以拿不到工作目录操作锁（换机导出、导入正在进行）或增量同步写到一半时跳过。"""
        if getattr(self, "assistant_only", False):
            return
        from . import housekeeping
        from .workspace import marker_data

        for directory in assigned:
            try:
                path = self.workspace(directory)
            except OperationError:
                continue
            if path.is_symlink() or not path.is_dir():
                continue
            closed = self.closed_tasks(sorted({n for _, n in housekeeping.task_dirs(path)}))
            if not self.lock.acquire(blocking=False):
                return
            try:
                if not marker_data(path).get("syncing"):
                    housekeeping.tidy(path, closed=closed)
            except (OperationError, OSError) as exc:
                event = {"event": "workspace_cleanup_failed", "error": type(exc).__name__}
                print(json.dumps(event, ensure_ascii=False), flush=True)
            finally:
                self.lock.release()

    def closed_tasks(self, numbers: list[int]) -> dict[int, float]:
        """这些任务号里已经关闭（完成或取消）的任务和关闭时间。问不到（平台版本较旧没有这个接口、
        网络不通、回答不对）时当作都没关闭：任务目录照普通临时位置的规矩清。"""
        closed: dict[int, float] = {}
        try:
            for start in range(0, len(numbers), 500):
                data = self.report(
                    "workspaces/closed-tasks", {"numbers": numbers[start : start + 500]}
                )
                for number, stamp in data["data"]["closed"].items():
                    closed[int(number)] = float(stamp)
        except (OperationError, OSError, ValueError, KeyError, TypeError, AttributeError):
            return {}
        return closed

    def archive_deliverables(self) -> None:
        """把员工目录里旧的交付物转存到平台对象存储（见 archive）。平台没启用时一天后再问。"""
        if getattr(self, "assistant_only", False):
            return
        if time.time() < getattr(self, "archive_disabled_until", 0):
            return
        from . import archive
        from .workspace import marker_data

        try:
            assigned = self.assigned_workspaces()
        except (OperationError, OSError, ValueError):
            return
        budget = archive.Round()
        for directory in assigned:
            if budget.over():
                return
            try:
                path = self.workspace(directory)
            except OperationError:
                continue
            if path.is_symlink() or not path.is_dir() or marker_data(path).get("syncing"):
                continue
            try:
                archive.run(self, path, directory, budget)
            except archive.Disabled:
                self.archive_disabled_until = time.time() + archive.DISABLED_SECONDS
                return
            except (OperationError, OSError) as exc:
                event = {"event": "deliverable_archive_failed", "error": type(exc).__name__}
                print(json.dumps(event, ensure_ascii=False), flush=True)

    def clean_node(self) -> None:
        """节点级的清理（见 nodecache）：Go 构建缓存的容量上限、过期的原生会话记录、中断的换机
        留下的暂存目录。同一台节点上几个实例里只有一个会真的做。"""
        if getattr(self, "assistant_only", False):
            return
        from . import nodecache, scratch, session_state

        if self.data_dir is not None:
            scratch.clean(self.data_dir)
            session_state.clean(self.data_dir)
        nodecache.run(
            self.home, self.root, self.home / ".claude" / "projects", self.codex_sessions_dir()
        )

    def report_usage(self) -> None:
        """量本实例各员工工作目录的占用、找出换走之后留下的旧副本，报给平台（见 usage）。平台版本
        较旧没有这个接口时上报失败，下一轮再试。"""
        if getattr(self, "assistant_only", False):
            return
        from . import usage

        try:
            assigned = self.assigned_workspaces()
        except (OperationError, OSError, ValueError):
            return
        items, current = [], set()
        for directory in assigned:
            try:
                path = self.workspace(directory)
            except OperationError:
                continue
            current.add(path)
            if path.is_symlink() or not path.is_dir():
                continue
            items.append({"working_dir": directory, **usage.measure(path)})
        try:
            for start in range(0, len(items), usage.REPORT_BATCH):
                self.report(
                    "workspaces/usage", {"workspaces": items[start : start + usage.REPORT_BATCH]}
                )
            self.report("workspaces/usage", {"strays": usage.strays(self.root, current)})
        except (OperationError, OSError, ValueError) as exc:
            event = {"event": "workspace_usage_report_failed", "error": type(exc).__name__}
            print(json.dumps(event, ensure_ascii=False), flush=True)

    def clean_stale_worktrees(self, assigned: list[str]) -> None:
        """员工换走后旧目录原样留在本节点（换回来时当增量同步的基准），不再分配给本实例就没人清理，
        worktree 里装的依赖会一直占着盘。工作目录根下带员工标记、又不在本实例分配里的目录，删闲置
        worktree 里被忽略的目录；目录本身和 worktree 都不动。增量同步写到一半的、正在做工作目录
        操作的（拿不到操作锁）都跳过，下一轮再说。"""
        if getattr(self, "assistant_only", False):
            return
        from . import worktree
        from .workspace import marker_data

        current = set()
        for directory in assigned:
            try:
                current.add(self.workspace(directory))
            except OperationError:
                pass
        try:
            entries = sorted(self.root.iterdir())
        except OSError:
            return
        for path in entries:
            if path in current or path.is_symlink() or not path.is_dir():
                continue
            if not marker_data(path).get("bot_id"):
                continue
            if not self.lock.acquire(blocking=False):
                return
            try:
                if not marker_data(path).get("syncing"):
                    worktree.clean_idle(path)
            except OSError as exc:
                event = {"event": "stale_worktree_cleanup_failed", "error": type(exc).__name__}
                print(json.dumps(event, ensure_ascii=False), flush=True)
            finally:
                self.lock.release()

    def health_check(self) -> None:
        """探测 AI 接口并上报；由运行时守护进程经本机 socket 实现。"""
        raise OperationError("当前环境不支持健康检查")

    def claude_limits(self) -> dict | None:
        """返回驱动记下的最新 Claude 额度；由运行时守护进程经本机 socket 实现。"""
        raise OperationError("当前环境不支持 Claude 额度采集")

    def probe_rate_limits(self) -> None:
        read_limits = {
            "codex": self.codex_limits,
            "antigravity": self.antigravity_limits,
            "opencode": self.opencode_limits,
        }.get(self.provider, self.claude_limits)
        self._probe_rate_limits({}, read_limits)

    def _probe_rate_limits(
        self,
        context: dict,
        read_limits: Callable[[], dict | None],
        *,
        generation: int | None = None,
        is_current: Callable[[], bool] | None = None,
    ) -> None:
        def publish(limits: dict) -> bool:
            if is_current is not None and not is_current():
                return False
            self.report("relay/rate-limits", {"rate_limits": {**context, **limits}})
            return True

        try:
            limits = read_limits()
        except OperationError:
            publish({"source": "probe", "read_status": "error", "error_code": "quota_read_failed"})
            raise
        if self.provider == "claude" and not limits:
            publish({"source": "driver_cache", "read_status": "no_data"})
            return
        if not isinstance(limits, dict):
            raise OperationError("额度数据格式不正确")
        if self.provider in ("codex", "antigravity", "opencode"):
            publish({**limits, "source": "probe"})
            return
        cursor = (generation, limits.get("observed_at"))
        if cursor == self._claude_quota_cursor:
            return
        fields = (
            "five_hour",
            "seven_day",
            "observed_at",
            "plan_type",
            "account_verified",
            "window_applicability",
        )
        data = {k: limits[k] for k in fields if limits.get(k) is not None}
        if publish({**data, "source": "driver_cache"}):
            self._claude_quota_cursor = cursor

    def check_claude(self) -> None:
        """空闲兜底检查顺带读取额度；调度器用真实会话观测时间决定是否跳过。"""
        self.health_check()
        self.probe_rate_limits()

    def opencode_limits(self, env: dict[str, str] | None = None) -> dict:
        """OpenCode Go 的额度：用席位的 API Key 问官方用量接口（见 opencode_usage）。"""
        from .opencode_usage import opencode_go_limits

        return opencode_go_limits(dict(os.environ if env is None else env))

    def antigravity_limits(self) -> dict:
        login, data = antigravity_usage(max_age=60)
        if login != "ready":
            raise OperationError("Antigravity 未返回额度数据")
        limits = antigravity_limits(data)
        if not limits:
            return {"read_status": "no_data"}
        return limits

    def codex_limits(self, env: dict[str, str] | None = None) -> dict:
        proc = subprocess.Popen(
            ["codex", "app-server"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            env=env,
        )
        result = None
        try:
            messages = [
                {
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "clientInfo": {"name": "coreman-agent", "version": "1"},
                        "capabilities": {},
                    },
                },
                {"method": "initialized", "params": {}},
                {"id": 3, "method": "account/rateLimits/read", "params": {}},
            ]
            for message in messages:
                proc.stdin.write((json.dumps(message) + "\n").encode())
            proc.stdin.flush()
            deadline, buf, answered = time.monotonic() + 15, b"", False
            while time.monotonic() < deadline and not answered:
                ready, _, _ = select.select(
                    [proc.stdout], [], [], max(0, deadline - time.monotonic())
                )
                if not ready:
                    break
                chunk = os.read(proc.stdout.fileno(), 65536)
                if not chunk:
                    break
                buf += chunk
                if len(buf) > MAX_BODY:
                    raise OperationError("额度响应过大")
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    try:
                        message = json.loads(line)
                    except ValueError:
                        continue
                    if message.get("id") == 3:
                        # 回的是错误时没有 result：同样是答完了，不再等。
                        answered, result = True, message.get("result")
                        break
        finally:
            if proc.poll() is None:
                signal_group(proc, signal.SIGTERM)
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                signal_group(proc, signal.SIGKILL)
                proc.wait(timeout=3)
            proc.stdin.close()
            proc.stdout.close()
        if not isinstance(result, dict):
            raise OperationError("Codex 未返回额度数据")
        buckets = result.get("rateLimitsByLimitId") or {}
        data = buckets.get("codex") or result.get("rateLimits") or {}
        out = {}
        plan = data.get("planType") or result.get("planType")
        if isinstance(plan, str) and re.fullmatch(r"[a-zA-Z0-9_.-]{1,40}", plan):
            out["plan_type"] = plan
        for key in ("primary", "secondary"):
            window = data.get(key) or {}
            duration = window.get("windowDurationMins")
            name = {300: "five_hour", 10080: "seven_day"}.get(duration)
            if name and window.get("usedPercent") is not None:
                out[name] = {
                    "used_percentage": window["usedPercent"],
                    "resets_at": window.get("resetsAt"),
                }
        if not any(name in out for name in ("five_hour", "seven_day")):
            if out.get("plan_type"):
                out["read_status"] = "no_data"
                return out
            raise OperationError("Codex 额度窗口缺失")
        return out

    def initialize_repo(self, data: dict) -> dict:
        url, _ = self.git_source(str(data.get("git_url", "")))
        remote_path = (
            url.split(":", 1)[1] if url.startswith("git@") else urlsplit(url).path.lstrip("/")
        )
        repo = remote_path.removesuffix(".git")
        try:
            run_command(["git", "ls-remote", "--", url], timeout=30)
        except OperationError:
            if (
                url.split(":", 1)[0].removeprefix("git@")
                if url.startswith("git@")
                else urlsplit(url).hostname
            ) == "github.com":
                run_command(["gh", "repo", "create", repo, "--private"], timeout=60)
            else:
                group, _, name = repo.rpartition("/")
                if not group or not name:
                    raise OperationError("初始化需要 Git 命名空间") from None
                run_command(
                    [
                        "glab",
                        "repo",
                        "create",
                        name,
                        "--group",
                        group,
                        "--private",
                        "--defaultBranch",
                        "main",
                    ],
                    timeout=60,
                )
        result = self.pull(data)
        directory = self.workspace(result["working_dir"])
        content = str(data.get("content", ""))
        if len(content.encode()) > MAX_MEMORY:
            raise OperationError("初始化内容过大")
        if content:
            if (directory / "CLAUDE.md").exists() or (directory / "AGENTS.md").exists():
                raise OperationError("CLAUDE.md 已存在，不能初始化覆盖")
            atomic_write(directory / "CLAUDE.md", content)
            atomic_write(directory / "AGENTS.md", content)
            run_command(["git", "add", "-f", "--", "CLAUDE.md", "AGENTS.md"], directory)
            run_command(["git", "commit", "-m", "初始化机器人工作说明"], directory)
            run_command(["git", "push", "-u", "origin", "HEAD"], directory)
        return {"success": True, "message": "仓库已初始化"}

    def create_pr(self, data: dict) -> dict:
        url, _ = self.git_source(str(data.get("git_url", "")))
        name = url.rsplit("/", 1)[-1].removesuffix(".git")
        directory = self.workspace(str(data.get("working_dir") or name))
        if run_command(["git", "remote", "get-url", "origin"], directory).strip() != url:
            raise OperationError("工作目录与 Git 来源不一致")
        title = str(data.get("title") or "更新机器人工作区")
        if len(title) > 200:
            raise OperationError("标题过长")
        run_command(["git", "fetch", "origin"], directory)
        base = (
            run_command(["git", "symbolic-ref", "refs/remotes/origin/HEAD"], directory)
            .strip()
            .removeprefix("refs/remotes/origin/")
        )
        branch = run_command(["git", "branch", "--show-current"], directory).strip()
        if branch in {"main", "master", base, ""}:
            branch = "coreman/update-" + str(time.time_ns())
            run_command(["git", "switch", "-c", branch], directory)
        files = data.get("files")
        if files:
            if not isinstance(files, list):
                raise OperationError("files 必须是文件列表")
            for file in files:
                target = (directory / str(file)).resolve()
                if not target.is_relative_to(directory) or any(
                    p in {".git", ".env"} for p in target.relative_to(directory).parts
                ):
                    raise OperationError("提交文件不在允许范围内")
            run_command(["git", "add", "--", *map(str, files)], directory)
        else:
            run_command(["git", "add", "-u"], directory)
        staged = run_command(["git", "diff", "--cached", "--name-only"], directory).splitlines()
        if any(Path(p).name == ".env" or Path(p).suffix in {".pem", ".key"} for p in staged):
            raise OperationError("暂存区含敏感配置，不创建 PR")
        if staged:
            run_command(["git", "commit", "-m", title], directory)
        if (
            run_command(["git", "rev-list", "--count", f"origin/{base}..HEAD"], directory).strip()
            == "0"
        ):
            raise OperationError("没有可提交的变更")
        run_command(["git", "push", "-u", "origin", branch], directory)
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8") as body_file:
            body_file.write(str(data.get("body", "")))
            body_file.flush()
            if (
                url.split(":", 1)[0].removeprefix("git@")
                if url.startswith("git@")
                else urlsplit(url).hostname
            ) == "github.com":
                output = run_command(
                    [
                        "gh",
                        "pr",
                        "create",
                        "--base",
                        base,
                        "--head",
                        branch,
                        "--title",
                        title,
                        "--body-file",
                        body_file.name,
                    ],
                    directory,
                )
            else:
                output = run_command(
                    [
                        "glab",
                        "mr",
                        "create",
                        "--target-branch",
                        base,
                        "--source-branch",
                        branch,
                        "--title",
                        title,
                        "--description",
                        str(data.get("body", "")),
                        "--yes",
                    ],
                    directory,
                )
        urls = re.findall(r"https://[^\s]+", output)
        return {"success": True, "message": "PR 已创建", "url": urls[-1] if urls else None}

    def probe_model_known(self) -> bool:
        """非 Claude 的定时检查要等知道用哪个模型才做；守护进程里要等第一次心跳。"""
        return True

    def start_schedules(self) -> None:
        def loop():
            # 从负无穷起算：monotonic 是开机时长，刚开机的主机也要在启动后立即跑第一轮。
            last_quota, last_memory, last_claude = -math.inf, -math.inf, -math.inf
            last_health = ""
            last_worktrees = -math.inf
            last_archive = -math.inf
            last_node = -math.inf
            # 占用测量要把每个工作目录走一遍：启动 10 分钟后才做第一次，之后每 6 小时一次。
            last_usage = time.monotonic() - USAGE_INTERVAL + 600
            while not self.stop.is_set():
                now = time.monotonic()
                # Claude 的额度由 check_claude 随健康检查上报。
                if (
                    self.provider in ("codex", "antigravity", "opencode")
                    and now - last_quota >= 3600
                ):
                    self.start_background("probe-rate-limits", self.probe_rate_limits)
                    last_quota = now
                if (
                    self.workspace_jobs
                    and os.environ.get("COREMAN_MEMORY_SYNC", "1") == "1"
                    and now - last_memory >= 3600
                ):
                    self.start_background(
                        "collect-memory", lambda: self.dispatch({"type": "collect-memory"})
                    )
                    last_memory = now
                if self.workspace_jobs and now - last_worktrees >= 1800:
                    self.start_background("refresh-worktrees", self.refresh_worktrees)
                    last_worktrees = now
                if self.workspace_jobs and now - last_archive >= 3600:
                    self.start_background("archive-deliverables", self.archive_deliverables)
                    last_archive = now
                if self.workspace_jobs and now - last_node >= 3600:
                    self.start_background("node-cleanup", self.clean_node)
                    last_node = now
                if self.workspace_jobs and now - last_usage >= USAGE_INTERVAL:
                    self.start_background("workspace-usage", self.report_usage)
                    last_usage = now
                recent_model = getattr(self, "last_model_check", 0)
                if self.provider == "claude" and (
                    now - last_claude >= CLAUDE_CHECK_INTERVAL
                    and time.time() - recent_model >= CLAUDE_CHECK_INTERVAL
                ):
                    self.start_background(
                        "health-check",
                        self.check_claude,
                    )
                    last_claude = now
                elif self.provider != "claude" and self.probe_model_known():
                    local = time.localtime()
                    slot = time.strftime("%Y-%m-%d-%H", local)
                    if (
                        9 <= local.tm_hour <= 23
                        and slot != last_health
                        and time.time() - recent_model >= 3600
                    ):
                        self.start_background("health-check", self.health_check)
                        last_health = slot
                self.stop.wait(10)

        threading.Thread(target=loop, daemon=True, name="coreman-agent-schedules").start()

    def dispatch(self, data: dict) -> dict:
        cancelled = COMMAND_CANCEL.get()
        if cancelled is not None and cancelled.is_set():
            raise OperationError("操作已取消")
        kind = data.get("type")
        if kind == "ping":
            from . import delta, envsync, state_mirror
            from .seats import opencode_generation

            return {
                "success": True,
                "message": "pong",
                "memory_protocol": 2,
                "memory_read": True,
                "workspace_protocol": 1,
                # 换机复制可整体替换已有目录、带上 .git，记忆部署可强制覆盖目标。
                "workspace_replace": True,
                # 换机可在目标节点重新克隆仓库、按 2MB 分块，Claude 会话文件可随之迁移。
                "workspace_git": 1,
                "workspace_chunk": WORKSPACE_CHUNK,
                # 换机可整包传：源节点 workspace-pack 打包，目标节点 workspace-unpack 解开。
                "workspace_pack": 1,
                # 直连换机支持不压缩 tar 打包/解包与解包内联哈希校验（避免无谓 gzip 与整包重读）。
                "workspace_pack_raw": 1,
                # 换机中途能接着做：打包时变了的文件重取一份（refresh），直连拉取断了从断点续传，
                # 重启后按平台的要求重新开放已打好的包（workspace-pack serve）。
                "workspace_resume": 1,
                # 换机读取只回 base64，不再附原文：平台可按 workspace_chunk 整块读文本文件。
                "workspace_read_raw": 1,
                "session_transfer": 1 if self.provider == "claude" else 0,
                # 开发模式会话按 worktree 路径存的 Claude 对话记录也能导出、导入（area=worktree）。
                "session_worktree": 1 if self.provider == "claude" else 0,
                # Codex 会话（thread 的 rollout 与绑定）也能随换机迁移，目标机原生续聊。
                "session_transfer_codex": 1 if self.provider == "codex" else 0,
                # OpenCode 会话导出成文件随换机迁移，目标机驱动导入后原生续聊。
                "session_transfer_opencode": 1 if self.provider == "opencode" else 0,
                # 换机前可探测两台节点是否共用同一个工作目录（共享盘），是就不复制文件。
                "workspace_probe": 1,
                # 员工换走之后留下的旧副本可按平台的登记瘦身、删除（workspace-retire）。
                "workspace_retire": 0 if getattr(self, "assistant_only", False) else 1,
                # 换机时会话 worktree 没提交的改动存成提交随 .git 走，目标用到时放回：增量同步可以
                # 把有改动的 worktree 也只带 .git（平台传 worktree_uncommitted）。
                "worktree_uncommitted": 1,
                # 换机可只传有变化的文件（workspace-delta、workspace-skills）：目标留着上次的副本
                # 当基准。
                "workspace_delta": 1 if delta.SUPPORTED and self.delta_sync is True else 0,
                # 能找出工作目录里的依赖目录（workspace-env），增量同步时可原样带走平台点名的
                # （carry）；platform 是本机的平台标签，平台据此判断带过去能不能用。
                "workspace_env": (
                    1
                    if delta.SUPPORTED and self.delta_sync is True and self.env_sync is True
                    else 0
                ),
                "platform": envsync.platform_tag(),
                # 换机复制可带上工作目录里的会话状态镜像（.coreman-state/），平台要求时才带。
                "workspace_state": 1
                if state_mirror.SUPPORTED and self.state_mirror_enabled()
                else 0,
                # 能报告各会话的镜像是否与本机一致（session-mirror-status），一致的不用再逐个搬。
                "session_mirror": (
                    1
                    if state_mirror.SUPPORTED
                    and self.provider in state_mirror.PROVIDERS
                    and self.state_mirror_enabled()
                    else 0
                ),
                # Antigravity 的 MCP 授权只能在 CLI 的交互面板里做，管理台发起不了。
                "mcp_oauth": 0 if self.provider == "antigravity" else 1,
                # 能替平台的 MCP 账号池授权（Linux 上的 Claude Code，令牌交回平台）。
                "mcp_pool_login": 1 if self.mcp_pool_supported() else 0,
                # 记忆放在工作目录的 .coreman-memory/，Claude 与 Codex 共用。
                "memory_layout": 2,
                # 能按会话删掉一次性回合留下的对话记录（知识库的抽取回合用）。
                "session_purge": (
                    1
                    if self.provider in ("claude", "codex")
                    or (self.provider == "opencode" and opencode_generation() >= 2)
                    else 0
                ),
                # 本机发布包的源码摘要与 cli-bin 里找得到的命令：巡检用来核对节点是否升到最新包。
                "source_digest": package_digest(),
                "cli_commands": [name for name in CLI_COMMANDS if shutil.which(name)],
                # 同一网络区的节点之间，换机压缩包可由目标节点直接拉取，不经平台中转。
                **(
                    {"workspace_direct": direct}
                    if self.direct is not None and (direct := self.direct.capability())
                    else {}
                ),
            }
        if kind == "status":
            tasks = self.active_tasks()
            # 后台阶段的会话也是在途工作：升级、换席位前要等它们结束。
            live = self.live_sessions()
            return {
                "success": True,
                "hostname": socket.gethostname(),
                "user": self.home.name,
                "active_tasks": tasks,
                "processes": tasks,
                "live_sessions": live,
                "live_count": len(live),
                "active": bool(tasks or live),
                "count": len(tasks) + len(live),
            }
        if kind == "probe-rate-limits":
            return self.start_background(kind, self.probe_rate_limits)
        if kind == "health-check":
            return self.start_background(kind, self.health_check)
        if kind == "collect-memory":
            return self.report_memory(data.get("working_dir"))
        if kind in {"mcp-login-start", "mcp-login-complete", "mcp-logout"}:
            return self.mcp_login(kind, data)
        if kind in {"mcp-pool-login-start", "mcp-pool-login-complete"}:
            return self.mcp_pool_login(kind, data)
        if kind == SEAT_QUOTA_PROBE:
            return self.seat_quota_probe(data)
        if kind in SEAT_OPERATIONS:
            return self.seat_operation(kind, data)
        received = None
        if isinstance(kind, str) and kind.startswith("workspace-"):
            from . import workspace

            # 平台给的时限从收到请求算起：排在操作锁后面等的时间也算。
            received = workspace.now()
            if kind in UNLOCKED_WORKSPACE_OPS:
                if cancelled is not None and cancelled.is_set():
                    raise OperationError("操作已取消")
                return workspace.Workspace(self, data, received).dispatch()
        with self.lock:
            if cancelled is not None and cancelled.is_set():
                raise OperationError("操作已取消")
            if isinstance(kind, str) and kind.startswith("workspace-"):
                from .workspace import Workspace

                return Workspace(self, data, received).dispatch()
            if kind == "init":
                return self.initialize_repo(data)
            if kind == "pr":
                return self.create_pr(data)
            if kind == "pull":
                return self.pull(data)
            if kind == "install-skill":
                return self.install_skill(data)
            if kind == "session-purge":
                return self.session_purge(data)
            if kind in {
                "session-export",
                "session-read",
                "session-import",
                "session-mirror-status",
            }:
                from .workspace import Workspace

                # 只为本员工自己的工作目录读写会话。
                Workspace(self, data)
                if kind == "session-mirror-status":
                    return self.session_mirror_status(data)
                if kind == "session-export":
                    return self.session_export(data)
                if kind == "session-read":
                    return self.session_read(data)
                return self.session_import(data)
            if kind in {"read-memory", "deploy-memory"} and data.get("bot_id") is not None:
                from .workspace import Workspace

                if kind == "read-memory":
                    Workspace(self, data)
                else:
                    for row in data.get("memories", []):
                        Workspace(self, {**data, "working_dir": row.get("working_dir")})
            if kind == "read-memory":
                if not isinstance(data.get("working_dir"), str) or not data["working_dir"]:
                    raise OperationError("快照必须指定工作目录")
                return {"success": True, "memories": self.collect_memory(data["working_dir"])}
            if kind == "deploy-memory":
                return {
                    "success": True,
                    "protocol_version": 2,
                    "count": self.deploy_memory(
                        data.get("memories", []),
                        data.get("protocol_version", 1),
                        overwrite=data.get("overwrite") is True,
                    ),
                }
        raise OperationError("不支持的操作")
