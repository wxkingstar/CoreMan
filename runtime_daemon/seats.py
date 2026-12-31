"""席位：同一节点上同一种 AI 登录的多个账号，管理员在管理台切换当前用哪个。

默认席位就是 CLI 原来的位置（`~/.claude` / `~/.codex`，或服务环境里给定的目录）；其它席位各占
一个配置目录，经 `CLAUDE_CONFIG_DIR` / `CODEX_HOME` 交给 CLI。凭据与账号状态各席位分开，会话、
插件、技能、设置等用软链指回默认席位，换席位后员工的会话照常续上。

OpenCode 席位的 Key 存在席位目录的 `opencode/auth.json`，席位目录放在 `OPENCODE_SEAT_HOME`。1.x 从
数据目录（`$XDG_DATA_HOME/opencode/auth.json`）读凭据，整台节点改 XDG_DATA_HOME 会连带别的程序，
所以只在运行 opencode 时换成席位目录（`cli_env`，驱动里同样处理），会话库用 OPENCODE_DB 固定在默认
位置，各席位共用。2.x 把凭据存进会话库，由驱动把当前席位的 Key 导入库里并设为当前凭据。

Antigravity 的 CLI 没有换配置目录的办法，登录令牌是 HOME 下的一个文件
（`~/.gemini/antigravity-cli/antigravity-oauth-token`，实测 1.5.19）。当前席位的令牌放在这个
默认位置，其它席位的令牌各自收在席位目录里；切换席位就是把两个文件对调，员工跑命令时的 HOME
不变，会话等其余数据本来就共用。查别的席位的登录状态、额度时，才把 HOME 指到席位目录。

当前席位写进守护进程自己的环境变量：之后启动的驱动、健康检查、技能安装、MCP 授权都用它。
浏览器登录由节点上的 CLI 完成。手动导入的令牌经管理 API 转交节点，保存在席位目录。

Claude 席位还可以用长期令牌登录（`claude setup-token`，有效 1 年、只有推理权限、不能刷新）：
令牌存在席位目录的 `CLAUDE_TOKEN_FILE` 里，以这个席位运行 CLI 时经 `CLAUDE_CODE_OAUTH_TOKEN`
交给它（环境变量优先于配置目录里的登录文件）。这种登录读不到账号邮箱。
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
import secrets
import select
import shutil
import signal
import struct
import subprocess
import tempfile
import termios
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from .agent import OperationError
from .antigravity import ANTIGRAVITY_TOKEN, forget_antigravity_usage, no_browser_env

DEFAULT = "default"
SEAT_ID = re.compile(r"(?:default|[a-f0-9]{12})")
SEAT_HOME_ENV = "OPENCODE_SEAT_HOME"
# Antigravity 的席位不靠环境变量切换（见模块说明）；这个变量只为让各处按后端取键时有值，CLI 不读它。
ANTIGRAVITY_SEAT_ENV = "COREMAN_ANTIGRAVITY_SEAT"
ENV_KEY = {
    "claude": "CLAUDE_CONFIG_DIR",
    "codex": "CODEX_HOME",
    "opencode": SEAT_HOME_ENV,
    "antigravity": ANTIGRAVITY_SEAT_ENV,
}
# 指回默认席位的条目：（名字，是否目录）。目录先在默认席位建好，免得 CLI 在新席位里另建一份。
SHARED = {
    "claude": (
        ("projects", True),
        ("plugins", True),
        ("skills", True),
        ("agents", True),
        ("commands", True),
        ("hooks", True),
        ("settings.json", False),
        ("CLAUDE.md", False),
    ),
    "codex": (
        ("sessions", True),
        ("archived_sessions", True),
        ("prompts", True),
        ("skills", True),
        ("config.toml", False),
        ("AGENTS.md", False),
    ),
    # 会话库经 OPENCODE_DB 共用，席位目录里只有各自的凭据（auth.json、mcp-auth.json）。
    "opencode": (),
    "antigravity": (),
}
# Claude 的长期令牌（setup-token）：存放的文件、交给 CLI 的环境变量、有效天数（CLI 自己说 1 年）。
CLAUDE_TOKEN_FILE = "coreman-oauth-token.json"
CLAUDE_TOKEN_ENV = "CLAUDE_CODE_OAUTH_TOKEN"
CLAUDE_TOKEN_DAYS = 365
CLAUDE_TOKEN = re.compile(r"sk-ant-oat\d{2}-[A-Za-z0-9_-]{40,}")
# OpenCode Go 的 API Key 在控制台生成；管理员贴回来写进席位的 auth.json。
OPENCODE_KEYS_URL = "https://opencode.ai/auth"
OPENCODE_PROVIDER = "opencode-go"


def opencode_data_home(env: dict) -> Path:
    """OpenCode 默认的数据根目录（不含席位）：XDG_DATA_HOME 或 ~/.local/share。"""
    base = env.get("XDG_DATA_HOME")
    return Path(base) if base else Path(env.get("HOME") or Path.home()) / ".local/share"


# OpenCode 2.x 仍叫 `opencode`，但命令与数据布局变了（实测 2.4.0）：凭据存进 opencode.db，
# 数据目录里的旧 auth.json 会被复制进库；不加 --standalone 时命令会连到（必要时拉起）常驻的
# 后台服务；会话的导出导入挪到 `session export/import`。节点在升级 CLI 之前仍可能是 1.x，两代都认。
OPENCODE_GENERATION_TTL = 300.0
_opencode_generation = {"value": 0, "at": 0.0}
_opencode_generation_lock = threading.Lock()


def opencode_generation() -> int:
    """装着的 OpenCode CLI 的大版本：1 或 2（更新的也算 2）。

    读不到时沿用上次的结果，从没读到过算 2（按新版写的命令跑，CLI 不在时命令自己会失败）；
    结果缓存 5 分钟，节点升级 CLI 后自动跟上。"""
    with _opencode_generation_lock:
        cached = _opencode_generation["value"]
        if cached and time.monotonic() - _opencode_generation["at"] < OPENCODE_GENERATION_TTL:
            return cached
        try:
            out = subprocess.run(
                ["opencode", "--version"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=15,
            ).stdout
        except (OSError, subprocess.SubprocessError):
            out = ""
        match = re.search(r"(\d+)\.\d+", out)
        if not match:
            return cached or 2
        value = 1 if match.group(1) == "1" else 2
        _opencode_generation.update(value=value, at=time.monotonic())
        return value


def opencode_command(*args: str) -> list[str]:
    """守护进程自己跑的 opencode 维护命令：2.x 起一个私有服务（--standalone），不去碰常驻服务。"""
    return ["opencode", *args, *(["--standalone"] if opencode_generation() >= 2 else [])]


def cli_env(env: dict[str, str]) -> dict[str, str]:
    """运行 opencode 的环境。

    1.x：席位目录换成它的 XDG_DATA_HOME，会话库仍用默认位置。2.x：数据目录不动（换成席位目录
    会把席位的 auth.json 复制进共用的库），席位的 Key 由驱动导入库里并设为当前凭据。
    默认关闭 opencode 文件监听，避免短生命周期子进程在 inotify 实例耗尽时触发 watcher 死锁。"""
    seat = env.get(SEAT_HOME_ENV)
    out = {k: v for k, v in env.items() if k != SEAT_HOME_ENV} if seat else dict(env)
    if "OPENCODE_DISABLE_FILEWATCHER" not in out and "OPENCODE_FILEWATCHER_DISABLE" not in out:
        out["OPENCODE_DISABLE_FILEWATCHER"] = "1"
    if not seat or opencode_generation() >= 2:
        return out
    out["OPENCODE_DB"] = str(opencode_data_home(env) / "opencode/opencode.db")
    out["XDG_DATA_HOME"] = seat
    return out


def opencode_auth_file(env: dict) -> Path:
    """该环境（席位）下 OpenCode Go 的 Key 所在的 auth.json：席位目录，默认席位是默认数据目录。"""
    seat = env.get(SEAT_HOME_ENV)
    return Path(seat or opencode_data_home(env)) / "opencode/auth.json"


def save_opencode_key(env: dict, key: str) -> None:
    """把 OpenCode Go 的 API Key 写进该席位的 auth.json，保留其它服务商的凭据。"""
    path = opencode_auth_file(env)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    data[OPENCODE_PROVIDER] = {"type": "api", "key": key}
    tmp = path.with_name(f".auth-{secrets.token_hex(4)}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as handle:
        json.dump(data, handle)
    os.replace(tmp, path)


MAX_SEATS = 20
MAX_LABEL = 60


def clean_label(value: object) -> str:
    label = "".join(c for c in str(value or "") if c.isprintable()).strip()[:MAX_LABEL]
    if not label:
        raise OperationError("请填写席位名称")
    return label


class Seats:
    """席位清单在 config.json 的 seats 里：{provider: {"active": id, "items": {id: {"label"}}}}。"""

    def __init__(self, data_dir: Path, config: dict, save, home: Path | None = None) -> None:
        self.data_dir, self.config, self.save = data_dir, config, save
        self.home = home or Path.home()
        # 服务环境原来给的目录就是默认席位，切回默认时还原它。
        self.base = {key: os.environ.get(key) for key in (*ENV_KEY.values(), CLAUDE_TOKEN_ENV)}
        self.lock = threading.Lock()

    def state(self, provider: str) -> dict:
        seats = self.config.setdefault("seats", {})
        return seats.setdefault(provider, {"active": DEFAULT, "items": {}})

    def default_dir(self, provider: str) -> Path:
        base = self.base[ENV_KEY[provider]]
        if base:
            return Path(base)
        if provider == "opencode":
            return opencode_data_home({**os.environ, "HOME": str(self.home)})
        if provider == "antigravity":
            return self.home / ".gemini"
        return self.home / (".claude" if provider == "claude" else ".codex")

    def directory(self, provider: str, seat_id: str) -> Path | None:
        """席位的配置目录；默认席位返回 None（CLI 用原来的位置）。"""
        if seat_id == DEFAULT:
            return None
        return self.data_dir / "seats" / provider / seat_id

    def ids(self, provider: str) -> list[str]:
        return [DEFAULT, *self.state(provider)["items"]]

    def label(self, provider: str, seat_id: str) -> str:
        return str(self.state(provider)["items"].get(seat_id, {}).get("label", ""))

    def active(self, provider: str) -> str:
        seat = str(self.state(provider).get("active") or DEFAULT)
        return seat if seat in self.ids(provider) else DEFAULT

    def require(self, provider: str, seat_id: object) -> str:
        if not isinstance(seat_id, str) or not SEAT_ID.fullmatch(seat_id):
            raise OperationError("席位标识无效")
        if seat_id not in self.ids(provider):
            raise OperationError("席位不存在")
        return seat_id

    def env(self, provider: str, seat_id: str) -> dict[str, str]:
        """以该席位运行 CLI 的环境（守护进程环境去掉 COREMAN_ 变量）。"""
        env = {k: v for k, v in os.environ.items() if not k.startswith("COREMAN_")}
        if provider == "antigravity" and seat_id != self.active(provider):
            # 不是当前席位：令牌在席位目录里，把 HOME 指过去查它的登录状态和额度。
            env["HOME"] = str(self.antigravity_home(seat_id))
        key, directory = ENV_KEY[provider], self.directory(provider, seat_id)
        value = str(directory) if directory is not None else self.base[key]
        if value:
            env[key] = value
        else:
            env.pop(key, None)
        if provider == "claude":
            # 席位有长期令牌就用它；没有就还原服务环境原来给的（节点整体用令牌登录时）。
            saved = self.claude_token(seat_id)
            token = saved["token"] if saved else self.base[CLAUDE_TOKEN_ENV]
            if token:
                env[CLAUDE_TOKEN_ENV] = token
            else:
                env.pop(CLAUDE_TOKEN_ENV, None)
        return env

    def apply_env(self, provider: str) -> None:
        """把当前席位写进守护进程环境；之后启动的 CLI 与驱动都继承它。"""
        env = self.env(provider, self.active(provider))
        keys = (
            (ENV_KEY[provider], CLAUDE_TOKEN_ENV) if provider == "claude" else (ENV_KEY[provider],)
        )
        for key in keys:
            value = env.get(key)
            if value:
                os.environ[key] = value
            else:
                os.environ.pop(key, None)

    def config_dir(self, provider: str, seat_id: str) -> Path:
        directory = self.directory(provider, seat_id)
        return directory if directory is not None else self.default_dir(provider)

    def claude_token(self, seat_id: str) -> dict | None:
        """该席位存的长期令牌：{"token", "created_at"（秒）}；没有或读不懂时为 None。"""
        try:
            data = json.loads((self.config_dir("claude", seat_id) / CLAUDE_TOKEN_FILE).read_text())
        except (OSError, ValueError):
            return None
        if not isinstance(data, dict):
            return None
        token, created = data.get("token"), data.get("created_at")
        if not isinstance(token, str) or not CLAUDE_TOKEN.fullmatch(token):
            return None
        if not isinstance(created, int | float) or isinstance(created, bool):
            return None
        expires = None if data.get("imported") is True else int(created) + CLAUDE_TOKEN_DAYS * 86400
        return {"token": token, "created_at": created, "expires_at": expires}

    def claude_token_expires(self, seat_id: str) -> int | None:
        """长期令牌预计到期的时间（秒）；不是长期令牌登录时为 None。"""
        saved = self.claude_token(seat_id)
        return saved["expires_at"] if saved else None

    def save_claude_token(self, seat_id: str, token: str | None, *, imported: bool = False) -> None:
        """存下席位的长期令牌（0600）；None 表示改回浏览器登录，删掉令牌文件。"""
        path = self.config_dir("claude", seat_id) / CLAUDE_TOKEN_FILE
        with self.lock:
            if token is None:
                path.unlink(missing_ok=True)
            else:
                path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
                tmp = path.with_name(f".{path.name}.{secrets.token_hex(4)}")
                fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, "w") as handle:
                    json.dump(
                        {"token": token, "created_at": int(time.time()), "imported": imported},
                        handle,
                    )
                os.replace(tmp, path)
            if seat_id == self.active("claude"):
                self.apply_env("claude")

    def antigravity_home(self, seat_id: str) -> Path:
        """席位不是当前席位时收令牌的目录（当作 HOME 用）；默认席位也有一个。"""
        return self.data_dir / "seats" / "antigravity" / seat_id

    def antigravity_token(self, seat_id: str) -> Path:
        """该席位的令牌文件现在所在的位置：当前席位在默认位置，其它在各自的席位目录。"""
        home = (
            self.home if seat_id == self.active("antigravity") else self.antigravity_home(seat_id)
        )
        return home / ANTIGRAVITY_TOKEN

    def save_antigravity_token(self, seat_id: str, source: Path) -> None:
        """把刚登录得到的令牌文件放到该席位的位置。"""
        with self.lock:
            target = self.antigravity_token(seat_id)
            target.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
            # 跨文件系统时 move 边建边写：先写在旁边再换名，写到一半失败不碰原来的令牌。
            fresh = target.with_name(target.name + ".new")
            try:
                shutil.move(str(source), str(fresh))
                fresh.chmod(0o600)
                fresh.replace(target)
            except OSError:
                fresh.unlink(missing_ok=True)
                raise
        forget_antigravity_usage()

    def swap_antigravity_token(self, seat_id: str) -> None:
        """把当前席位的令牌收回它的席位目录，再把 seat_id 的令牌放到默认位置。调用方持锁。"""
        real = self.home / ANTIGRAVITY_TOKEN
        park = self.antigravity_home(self.active("antigravity")) / ANTIGRAVITY_TOKEN
        store = self.antigravity_home(seat_id) / ANTIGRAVITY_TOKEN
        if not store.is_file():
            raise OperationError("该席位未登录，请先登录")
        parked = placing = False
        try:
            if real.is_file() or real.is_symlink():
                park.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
                shutil.move(str(real), str(park))
                parked = True
            real.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
            placing = True
            shutil.move(str(store), str(real))
        except OSError:
            # 跨文件系统时 move 边建边写：只写了一半的先清掉，才放得回原来的令牌，也免得下次切换
            # 把它当成令牌收走、盖掉收着的那份。
            with contextlib.suppress(OSError):
                if placing:
                    real.unlink(missing_ok=True)
                if parked:
                    try:
                        shutil.move(str(park), str(real))
                    except OSError:
                        real.unlink(missing_ok=True)
            raise OperationError("无法切换 Antigravity 的登录令牌") from None
        forget_antigravity_usage()

    def link_shared(self, provider: str, directory: Path) -> None:
        source = self.default_dir(provider)
        source.mkdir(parents=True, exist_ok=True)
        for name, is_dir in SHARED[provider]:
            target, link = source / name, directory / name
            if is_dir:
                target.mkdir(exist_ok=True)
            elif not target.exists():
                continue
            if link.is_symlink() or link.exists():
                continue
            link.symlink_to(target)

    def create(self, provider: str, label: object) -> str:
        name = clean_label(label)
        with self.lock:
            items = self.state(provider)["items"]
            if len(items) >= MAX_SEATS:
                raise OperationError("席位数量已达上限")
            seat_id = secrets.token_hex(6)
            directory = self.directory(provider, seat_id)
            assert directory is not None
            directory.mkdir(parents=True, mode=0o700)
            self.link_shared(provider, directory)
            items[seat_id] = {"label": name}
            self.save()
        return seat_id

    def activate(self, provider: str, seat_id: str) -> None:
        with self.lock:
            directory = self.directory(provider, seat_id)
            if directory is not None:
                # 默认席位后来才有的设置文件，这时补上软链。
                self.link_shared(provider, directory)
            if provider == "antigravity" and seat_id != self.active(provider):
                self.swap_antigravity_token(seat_id)
            self.state(provider)["active"] = seat_id
            self.save()
            self.apply_env(provider)

    def remove(self, provider: str, seat_id: str) -> None:
        if seat_id == DEFAULT:
            raise OperationError("默认席位不能移除")
        with self.lock:
            if seat_id == self.active(provider):
                raise OperationError("当前席位不能移除，请先切换到其它席位")
            directory = self.directory(provider, seat_id)
            assert directory is not None
            # OpenCode 的 API Key 没有远端会话可注销，删掉目录就没了。
            command = {"claude": ["claude", "auth", "logout"], "codex": ["codex", "logout"]}
            try:
                if provider in command:
                    subprocess.run(
                        command[provider],
                        env=self.env(provider, seat_id),
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        timeout=30,
                        start_new_session=True,
                    )
            except (OSError, subprocess.SubprocessError):
                pass  # 删掉目录令牌也就没了；远端会话随令牌过期
            # 软链指向默认席位的共用内容：只删链接本身，不进去删。
            for entry in directory.iterdir() if directory.is_dir() else ():
                if entry.is_symlink():
                    entry.unlink()
            shutil.rmtree(directory, ignore_errors=True)
            self.state(provider)["items"].pop(seat_id, None)
            self.save()


SESSION_TTL = 900  # Codex 的设备码 15 分钟过期
START_TIMEOUT = 30
COMPLETE_TIMEOUT = 60
MAX_SESSIONS = 10
MAX_OUTPUT = 64 * 1024
ESCAPES = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b\[[0-9;?]*[ -/]*[@-~]")
CLAUDE_URL = re.compile(r"https://\S+/oauth/authorize\?\S+")
CODEX_URL = re.compile(r"https://\S+/device\b\S*")
CODEX_CODE = re.compile(r"\b[A-Z0-9]{4}-[A-Z0-9]{4,6}\b")
CODE = re.compile(r"[A-Za-z0-9_\-.~#=+/]{8,2000}")
# Antigravity：未登录时先出登录方式菜单（第一项 Google OAuth），选中后给授权链接并等授权码。
ANTIGRAVITY_MENU = re.compile(r"Select login method|accounts\.google\.com/o/oauth2/")
ANTIGRAVITY_URL = re.compile(r"https://accounts\.google\.com/o/oauth2/\S+")
ANTIGRAVITY_PROMPT = re.compile(r"authorization code", re.I)
ANTIGRAVITY_FAILED = re.compile(r"Got an error|token exchange failed", re.I)


@dataclass
class LoginSession:
    proc: subprocess.Popen
    master: int
    provider: str
    seat_id: str
    created: float = field(default_factory=time.monotonic)
    output: bytearray = field(default_factory=bytearray)
    # Antigravity：登录用的临时 HOME，以及登录成功后收走令牌文件的函数。
    scratch: Path | None = None
    deliver: Callable[[Path], None] | None = None
    # Claude：oauth（浏览器登录，令牌在 .credentials.json）或 token（setup-token 长期令牌）；
    # 登录成功后交出长期令牌，浏览器登录交 None（删掉旧的长期令牌）。
    method: str = "oauth"
    on_token: Callable[[str | None], None] | None = None
    # 会话可能在另一个线程还在读终端时被作废；描述符关掉后号码会给别人用，读写与关闭要互斥。
    io: threading.Lock = field(default_factory=threading.Lock)
    closed: bool = False


class SeatLogins:
    """在 pty 里跑 CLI 的登录命令，把授权链接交给管理台，再把认证码送回 CLI。

    Claude：浏览器授权后页面给出认证码，贴回来写进 CLI 的输入；Codex：设备码登录，浏览器里输入
    一次性代码即完成，这边只等 CLI 退出。OpenCode：没有登录命令可驱动，管理员在 OpenCode 控制台
    生成 OpenCode Go 的 API Key 贴回来，直接写进席位的 auth.json（只落在节点上）。
    Antigravity：没有单独的登录命令，在一个临时 HOME 里起 `agy`，选 Google OAuth 拿到授权链接，
    授权码贴回来写进它的输入；令牌文件出现后收到该席位的位置。临时 HOME 保证已登录的席位也能
    重新登录，且登录到一半不影响正在用的令牌。
    """

    def __init__(self) -> None:
        self.sessions: dict[str, LoginSession] = {}
        # OpenCode 等 API Key 的登录：key → (席位, 运行环境, 开始时间)。
        self.pending_keys: dict[str, tuple[str, dict[str, str], float]] = {}
        self.lock = threading.Lock()

    def close(self, key: str) -> None:
        session = self.sessions.pop(key, None)
        if session is None:
            return
        if session.proc.poll() is None:
            try:
                os.killpg(session.proc.pid, signal.SIGTERM)
                session.proc.wait(timeout=3)
            except (OSError, subprocess.TimeoutExpired):
                try:
                    os.killpg(session.proc.pid, signal.SIGKILL)
                except OSError:
                    pass
        with session.io:
            session.closed = True
            try:
                os.close(session.master)
            except OSError:
                pass
        if session.scratch is not None:
            shutil.rmtree(session.scratch, ignore_errors=True)

    def close_seat(self, provider: str, seat_id: str) -> None:
        """持锁调用。重新登录或导入令牌后，同一席位的旧授权会话作废。"""
        for key, session in list(self.sessions.items()):
            if session.provider == provider and session.seat_id == seat_id:
                self.close(key)

    def reap(self) -> None:
        # 已退出的进程不在这里清：Codex 的设备码登录在浏览器授权后自己退出，要留给 complete 读结果。
        now = time.monotonic()
        for key, session in list(self.sessions.items()):
            if now - session.created > SESSION_TTL:
                self.close(key)

    def expire(self, key: str, session: LoginSession) -> None:
        with self.lock:
            if self.sessions.get(key) is session:
                self.close(key)

    def read(self, session: LoginSession, deadline: float, *until: re.Pattern) -> str:
        """读 CLI 输出直到每个 until 都出现、进程退出或超时；返回去掉控制序列的文本。"""
        while time.monotonic() < deadline:
            text = ESCAPES.sub("", session.output.decode(errors="replace"))
            if until and all(p.search(text) for p in until):
                return text
            with session.io:
                if session.closed:
                    break
                ready, _, _ = select.select([session.master], [], [], 0.2)
                if ready:
                    try:
                        chunk = os.read(session.master, 4096)
                    except OSError:
                        chunk = b""
                    if not chunk:
                        break
                    if len(session.output) < MAX_OUTPUT:
                        session.output += chunk
                elif session.proc.poll() is not None:
                    break
        return ESCAPES.sub("", session.output.decode(errors="replace"))

    def send(self, session: LoginSession, text: str) -> None:
        """写进 CLI 的终端。CLI 已经退出时 macOS 上会写失败：不在这里报，随后读输出就能看出来。"""
        with session.io:
            if not session.closed:
                with contextlib.suppress(OSError):
                    os.write(session.master, text.encode())

    def start_key_login(self, seat_id: str, env: dict[str, str]) -> dict:
        now = time.monotonic()
        with self.lock:
            for key, (seat, _, created) in list(self.pending_keys.items()):
                if seat == seat_id or now - created > SESSION_TTL:
                    self.pending_keys.pop(key)
            if len(self.pending_keys) >= MAX_SESSIONS:
                raise OperationError("进行中的登录过多，请稍后再试")
            key = secrets.token_urlsafe(24)
            self.pending_keys[key] = (seat_id, env, now)
        return {
            "success": True,
            "session_id": key,
            "authorization_url": OPENCODE_KEYS_URL,
            "user_code": "",
            "needs_code": True,
            "expires_in": SESSION_TTL,
        }

    def complete_key_login(self, key: str, seat_id: str, code: object) -> dict:
        with self.lock:
            pending = self.pending_keys.get(key)
            if (
                pending is None
                or pending[0] != seat_id
                or time.monotonic() - pending[2] > SESSION_TTL
            ):
                raise OperationError("登录已过期，请重新开始")
        text = str(code or "").strip()
        if not CODE.fullmatch(text):
            raise OperationError("API Key 格式不对，请复制 OpenCode 控制台里的完整 Key")
        try:
            save_opencode_key(pending[1], text)
        except OSError:
            raise OperationError("无法写入 OpenCode 凭据") from None
        with self.lock:
            self.pending_keys.pop(key, None)
        return {"success": True, "message": "登录完成"}

    def launch(
        self, command: list[str], env: dict[str, str], cwd: Path, provider: str, seat_id: str
    ) -> LoginSession:
        """在 pty 里启动登录命令。持锁调用。"""
        scratch = None
        if provider == "antigravity":
            scratch = Path(tempfile.mkdtemp(prefix="coreman-agy-login-"))
            env = no_browser_env({**env, "HOME": str(scratch)})
        master, slave = os.openpty()
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 50, 4000, 0, 0))
        try:
            proc = subprocess.Popen(
                command,
                cwd=cwd,
                env=env,
                stdin=slave,
                stdout=slave,
                stderr=slave,
                start_new_session=True,
            )
        except OSError:
            os.close(master)
            if scratch is not None:
                shutil.rmtree(scratch, ignore_errors=True)
            raise OperationError("无法启动 CLI 登录") from None
        finally:
            os.close(slave)
        return LoginSession(proc, master, provider, seat_id, scratch=scratch)

    def start(
        self,
        provider: str,
        seat_id: str,
        env: dict[str, str],
        cwd: Path,
        deliver: Callable[[Path], None] | None = None,
        method: str = "oauth",
        on_token: Callable[[str | None], None] | None = None,
    ) -> dict:
        if provider == "opencode":
            return self.start_key_login(seat_id, env)
        if method not in ("oauth", "token") or (method == "token" and provider != "claude"):
            raise OperationError("不支持的登录方式")
        command = {
            "claude": (
                ["claude", "setup-token"] if method == "token" else ["claude", "auth", "login"]
            ),
            "codex": ["codex", "login", "--device-auth"],
            "antigravity": ["agy"],
        }[provider]
        extra = {"TERM": "dumb", "NO_COLOR": "1", "BROWSER": "true"}
        # 席位已有的长期令牌不带进登录命令，免得 CLI 以为已经登录。
        env = {k: v for k, v in env.items() if k != CLAUDE_TOKEN_ENV}
        if provider == "antigravity":
            # 它是全屏界面，TERM=dumb 下不画；强制把令牌存成文件（macOS 默认存钥匙串）。
            extra = {
                "TERM": "xterm-256color",
                "BROWSER": "true",
                "AGY_CLI_DISABLE_AUTO_UPDATE": "true",
                "AGY_CLI_FORCE_FILE_TOKEN_STORAGE": "true",
            }
        # 链接很长，终端放宽，免得折行；BROWSER 设成 true，CLI 不在节点上尝试打开浏览器。
        # agy 不认 BROWSER、直接调 open / xdg-open，所以再换掉 PATH 上的这两个命令。
        launch_env = {**env, **extra}
        with self.lock:
            # 作废旧会话、核对数量、启动并登记新会话是一步：同时发起的几次登录最后只留一个进程。
            self.reap()
            self.close_seat(provider, seat_id)
            if len(self.sessions) >= MAX_SESSIONS:
                raise OperationError("进行中的登录过多，请稍后再试")
            session = self.launch(command, launch_env, cwd, provider, seat_id)
            session.deliver, session.method, session.on_token = deliver, method, on_token
            key = secrets.token_urlsafe(24)
            self.sessions[key] = session
        timer = threading.Timer(SESSION_TTL, self.expire, args=(key, session))
        timer.daemon = True
        timer.start()
        patterns: tuple[re.Pattern, ...]
        deadline = time.monotonic() + START_TIMEOUT
        if provider == "antigravity":
            patterns = (ANTIGRAVITY_URL, ANTIGRAVITY_PROMPT)
            if not ANTIGRAVITY_URL.search(self.read(session, deadline, ANTIGRAVITY_MENU)):
                self.send(session, "\r")  # 菜单默认停在 Google OAuth
        else:
            patterns = (CLAUDE_URL,) if provider == "claude" else (CODEX_URL, CODEX_CODE)
        text = self.read(session, deadline, *patterns)
        url = patterns[0].search(text)
        code = CODEX_CODE.search(text) if provider == "codex" else None
        if url is None or (provider == "codex" and code is None):
            with self.lock:
                if session.closed:
                    raise OperationError("这个席位又发起了一次登录，请用最新的登录链接")
                self.close(key)
            raise OperationError("CLI 没有给出登录链接，请确认 CLI 版本后重试")
        return {
            "success": True,
            "session_id": key,
            "authorization_url": url.group(0),
            "user_code": code.group(0) if code else "",
            "needs_code": provider in ("claude", "antigravity"),
            "expires_in": SESSION_TTL,
        }

    def complete(self, key: str, provider: str, seat_id: str, code: object) -> dict:
        if provider == "opencode":
            return self.complete_key_login(key, seat_id, code)
        with self.lock:
            self.reap()
            session = self.sessions.get(key)
        if session is None or session.provider != provider or session.seat_id != seat_id:
            raise OperationError("登录已过期，请重新开始")
        if provider == "antigravity":
            return self.complete_antigravity(key, session, code)
        if provider == "claude":
            text = str(code or "").strip()
            if text.startswith("sk-ant-") or CLAUDE_TOKEN_ENV in text:
                raise OperationError("这里需要浏览器认证码，已有长期令牌请使用「粘贴 Token」")
            if not CODE.fullmatch(text):
                raise OperationError("认证码格式不对，请复制浏览器页面上的完整认证码")
            self.send(session, text + "\r")
            deadline = time.monotonic() + COMPLETE_TIMEOUT
            if session.method == "token":
                return self.complete_token(key, session, deadline)
        else:
            # 设备码：浏览器里完成后 CLI 自己退出；还在等就说明没完成，会话留着可以再点。
            deadline = time.monotonic() + 5
        self.read(session, deadline)
        try:
            status = session.proc.wait(timeout=max(0.1, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            status = None
        if status is None and provider == "codex":
            raise OperationError("还没有在浏览器里完成授权，完成后再确认")
        with self.lock:
            self.close(key)
        if status != 0:
            raise OperationError("CLI 未能完成登录，请重新开始")
        if session.on_token is not None:
            try:
                session.on_token(None)
            except OSError:
                raise OperationError("无法清除该席位原来的长期令牌") from None
        return {"success": True, "message": "登录完成"}

    def complete_token(self, key: str, session: LoginSession, deadline: float) -> dict:
        """setup-token：令牌只打印在输出里，不落盘；取出来交给席位保存。"""
        text = self.read(session, deadline, CLAUDE_TOKEN)
        found = CLAUDE_TOKEN.findall(text)
        try:
            if found and session.on_token is not None:
                session.on_token(found[-1])
        except OSError:
            raise OperationError("无法保存长期令牌") from None
        finally:
            with self.lock:
                self.close(key)
        if not found:
            raise OperationError("CLI 未能生成长期令牌，请重新开始")
        return {"success": True, "message": "登录完成"}

    def complete_antigravity(self, key: str, session: LoginSession, code: object) -> dict:
        text = str(code or "").strip()
        if not CODE.fullmatch(text):
            raise OperationError("授权码格式不对，请复制浏览器页面上的完整授权码")
        assert session.scratch is not None
        token = session.scratch / ANTIGRAVITY_TOKEN
        self.send(session, text + "\r")
        deadline = time.monotonic() + COMPLETE_TIMEOUT
        done = False
        while time.monotonic() < deadline and not done:
            output = self.read(session, time.monotonic() + 1)
            try:
                done = isinstance(json.loads(token.read_text()), dict)
            except (OSError, ValueError):
                pass  # 还没写出来，或只写了一半
            if not done and (
                ANTIGRAVITY_FAILED.search(output[len(output) - 2000 :])
                or session.proc.poll() is not None
            ):
                break
        try:
            if done and session.deliver is not None:
                session.deliver(token)
        except OSError:
            raise OperationError("无法保存 Antigravity 的登录令牌") from None
        finally:
            with self.lock:
                self.close(key)
        if not done:
            raise OperationError("授权码不对或已失效，请重新开始")
        return {"success": True, "message": "登录完成"}
