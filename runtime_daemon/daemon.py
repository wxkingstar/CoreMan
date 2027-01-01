"""One user environment, two AI providers, no inbound network ports."""

from __future__ import annotations

import argparse
import asyncio
import base64
import contextlib
import fcntl
import functools
import getpass
import hashlib
import hmac
import json
import logging
import os
import platform
import re
import secrets
import shutil
import signal
import socket
import stat
import subprocess
import threading
import time
import unicodedata
import uuid
from pathlib import Path

import httpx

from runtime_daemon import (
    PROTOCOL_VERSION,
    __version__,
    assistant_skill_run,
    files,
    install_service,
    live,
    pkill_guard,
    scratch,
    steer,
    worktree,
)
from runtime_daemon import state_mirror as mirror_module
from runtime_daemon.agent import (
    COMMAND_CANCEL,
    SEAT_OPERATIONS,
    SEAT_QUOTA_PROBE,
    Agent,
    OperationError,
    atomic_write,
    operation_message,
)
from runtime_daemon.antigravity import antigravity_account, antigravity_usage, cli_binary
from runtime_daemon.assistant_turns import AssistantTurns
from runtime_daemon.devpreview import DevPreview, write_private
from runtime_daemon.direct_transfer import DirectTransfer
from runtime_daemon.lifecycle import (
    EXIT_SWITCH,
    SWITCH_LOCK,
    FatalConfigError,
    choose_socket_dir,
    ensure_private_dir,
    fatal_exit_status,
    lock_held,
    pending_path,
    read_prepared,
    record_fatal,
    switch_report,
    write_manage_command,
)
from runtime_daemon.live import LiveTable
from runtime_daemon.logs import (
    LogRotator,
    appended_stderr_file,
    configure_logging,
    rotate_copytruncate,
)
from runtime_daemon.sandbox import CAPABILITY as SANDBOX_CAPABILITY
from runtime_daemon.sandbox import EXTENSIONS, remove_tree
from runtime_daemon.seats import (
    CLAUDE_TOKEN,
    SeatLogins,
    Seats,
    cli_env,
    opencode_auth_file,
    opencode_generation,
)
from runtime_daemon.state_mirror import PROVIDERS as MIRROR_PROVIDERS
from runtime_daemon.state_mirror import MirrorQueue
from runtime_daemon.tls import build_trust_bundle, client_context
from runtime_daemon.workspace import MARKER, TRASH_DIR, TRASH_ENTRY_NAME, reserved, touch_marker

LOG = logging.getLogger("coreman-runtime")
CHUNK_SIZE = 48 * 1024
PROVIDERS = ("claude", "codex", "opencode", "antigravity")
# Only the driver's /health may grant these; anything but a literal true is false.
# The retired feishu_personal_restricted_v1 is never forwarded, so servers that
# still expect the restricted mode send no personal credentials to this node.
DRIVER_CAPABILITIES = {
    "claude": (
        "feishu_personal_tools_v1",
        "feishu_group_docs_v1",
        "feishu_work_docs_v1",
        "wecom_personal_tools_v1",
        "owner_session_view_v1",
        "systems_catalog_v1",
        "resume_fallback_v1",
        "system_mcp_v1",
        "session_fork_v1",
        "tool_trace_v1",
        "turn_steer_v1",
        "turn_steer_media_v1",
    ),
    "codex": (
        "feishu_personal_tools_v1",
        "feishu_group_docs_v1",
        "feishu_work_docs_v1",
        "wecom_personal_tools_v1",
        "owner_session_view_v1",
        "systems_catalog_v1",
        "resume_fallback_v1",
        "system_mcp_v1",
        "session_fork_v1",
        "turn_steer_v1",
        "turn_steer_media_v1",
    ),
    "opencode": (
        "feishu_personal_tools_v1",
        "feishu_group_docs_v1",
        "feishu_work_docs_v1",
        "wecom_personal_tools_v1",
        "owner_session_view_v1",
        "systems_catalog_v1",
        "resume_fallback_v1",
        "system_mcp_v1",
        "session_fork_v1",
        "turn_steer_v1",
        "turn_steer_media_v1",
        "custom_provider_v1",
    ),
    "antigravity": (
        "feishu_personal_tools_v1",
        "feishu_group_docs_v1",
        "feishu_work_docs_v1",
        "wecom_personal_tools_v1",
        "owner_session_view_v1",
        "systems_catalog_v1",
        "resume_fallback_v1",
        "system_mcp_v1",
        "session_fork_v1",
        "turn_steer_v1",
        "turn_steer_media_v1",
    ),
}
CONTROL_LEASE_SECONDS = 40.0
# Long enough to outlast a brief platform database outage: the platform waits up to 90 s for its
# database before giving up on a call (coreman.core.db.outage.WAIT_SECONDS).
FRAME_RETRY_SECONDS = 90.0
# The platform answers 503 with this header while its database is briefly unavailable: it is
# up, nobody can cancel anything, and frames are accepted again once the database is back.
UNAVAILABLE_HEADER = "X-CoreMan-Unavailable"
# While polls get that answer, running calls are kept up to this long after the last successful
# poll (instead of CONTROL_LEASE_SECONDS); heartbeats are retried after DB_OUTAGE_RETRY_SECONDS.
CONTROL_DB_OUTAGE_SECONDS = 120.0
DB_OUTAGE_RETRY_SECONDS = 2.0
POLL_WAIT_SECONDS = 20.0
# 平台一次领取、一次心跳收的上限（见 runtime_protocol）：超出时旧平台整条拒绝。
MAX_POLL_SLOTS = 32
MAX_MODELS = 100
# 有新版本等着切换时的长轮询时长：短一些，好在两次领取之间尽快看出空闲。
SWITCH_POLL_WAIT_SECONDS = 5.0
LEGACY_POLL_INTERVAL = 0.5
HEARTBEAT_SECONDS = 10.0
STATE_WRITE_SECONDS = 10.0
MAX_BATCH_FRAMES = 32
# Disabled node or revoked token: back off instead of retrying every few seconds.
REJECTED_STATUSES = {401, 403}
REJECTED_BACKOFF_MAX = 60.0
# Discovery rounds in a row a live driver's socket may refuse connections before a restart.
SOCKET_FAILURE_LIMIT = 2
# A freshly started driver needs a moment to bind its socket: about 3 seconds of retries.
DRIVER_CONNECT_ATTEMPTS = 30
DRIVER_CONNECT_RETRY_SECONDS = 0.1
# Discovery rounds a broken driver is kept for its in-flight streams before a forced restart.
HEAL_DEFER_ROUNDS = 30
# Enrollment rejections worth retrying; any other 4xx will not change with the same token.
RETRYABLE_ENROLL_STATUSES = {408, 429}

# 助理专用实例（config.json 里 assistant_only 为 true）只接这些节点命令：平台对助理所在节点会发的
# 探活、状态、额度、席位，开通与换运行时用到的目录检查与初始化，以及停用或换走之后删除助理的工作
# 目录。其余命令（读写或执行工作目录里的内容、导出内容、遍历所有工作目录）一律以固定代码拒绝。
# 经驱动的其它请求只留探活、模型列表与中途插话。
ASSISTANT_ONLY_OPERATIONS = frozenset(
    {
        "ping",
        "status",
        "health-check",
        "probe-rate-limits",
        "workspace-info",
        "workspace-probe",
        "workspace-init",
        "workspace-remove",
        "workspace-personal",
        assistant_skill_run.OPERATION,
        *SEAT_OPERATIONS,
        SEAT_QUOTA_PROBE,
    }
)
ASSISTANT_ONLY_PATHS = frozenset({("GET", "/health"), ("GET", "/v1/models"), steer.PATH})

# 出站代理变量：大小写两套都写，curl 等程序只认小写的那两个。HTTPS 在前，读取时优先它。
PROXY_ENV_KEYS: tuple[str, ...] = ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy")


def redact_proxy_url(url: str) -> str:
    """The proxy address without its credentials: only the host and port leave the node."""
    scheme, sep, rest = url.partition("://")
    if not sep:
        scheme, rest = "", url
    netloc, slash, path = rest.partition("/")
    if "@" in netloc:
        netloc = netloc.rsplit("@", 1)[1]
    return scheme + sep + netloc + slash + path


def redact_provider_config(data: dict) -> dict:
    """A log-safe copy of a chat request: provider_config secrets are masked.

    The daemon only forwards provider_config to the Go driver (never logs request
    bodies), but any future diagnostic log must go through this helper so a real
    API key or custom auth header can never reach the node log.
    """
    if not isinstance(data, dict) or not isinstance(data.get("provider_config"), dict):
        return data
    config = dict(data["provider_config"])
    if "api_key" in config:
        config["api_key"] = "[REDACTED]"
    if "extra_headers" in config:
        config["extra_headers"] = "[REDACTED]"
    return {**data, "provider_config": config}


# 运行时控制类环境变量黑名单，与 coreman/core/bots/env_policy.py 逐项一致（守护进程是独立包，
# 不能 import coreman；各条目的理由见那边的注释）。tests/unit/test_env_policy.py 校验两份相同。
# 请求 env 会原样并入免审批运行的 CLI 进程，命中任一条就拒绝整个请求。
BLOCKED_ENV_PREFIXES: tuple[str, ...] = (
    "ANTHROPIC_",
    "OPENAI_",
    "CLAUDE_",
    "CODEX_",
    "OPENCODE_",
    "AGY_",
    "ANTIGRAVITY_",
    "LD_",
    "DYLD_",
    "PYTHON",
    "NPM_CONFIG_",
    "CORECLR_",
    "OPENSSL_",
    "BASH_FUNC_",
    "GIT_",
    "SSH_",
    "SSL_",
    "XDG_",
)
BLOCKED_ENV_KEYS: frozenset[str] = frozenset(
    {
        "HOME",
        "PATH",
        "SHELL",
        "TMPDIR",
        "CLAUDECODE",
        "NODE_OPTIONS",
        "NODE_PATH",
        "BUN_OPTIONS",
        "PERL5OPT",
        "PERL5LIB",
        "PERLLIB",
        "PERL5DB",
        "RUBYOPT",
        "RUBYLIB",
        "JAVA_TOOL_OPTIONS",
        "JDK_JAVA_OPTIONS",
        "_JAVA_OPTIONS",
        "DOTNET_STARTUP_HOOKS",
        "GOFLAGS",
        "GCONV_PATH",
        "BASH_ENV",
        "ENV",
        "SHELLOPTS",
        "BASHOPTS",
        "PS4",
        "PROMPT_COMMAND",
        "ZDOTDIR",
        "EDITOR",
        "VISUAL",
        "PAGER",
        "MANPAGER",
        "BROWSER",
        "LESSOPEN",
        "LESSCLOSE",
        "SUDO_ASKPASS",
        "RIPGREP_CONFIG_PATH",
        "NODE_EXTRA_CA_CERTS",
        "NODE_TLS_REJECT_UNAUTHORIZED",
        "REQUESTS_CA_BUNDLE",
        "CURL_CA_BUNDLE",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "NO_PROXY",
        "FTP_PROXY",
        "COREMAN_AGENT_TOKEN",
        "COREMAN_NODE_TOKEN",
        "COREMAN_INSTALL_TOKEN",
    }
)
ALLOWED_ENV_KEYS: frozenset[str] = frozenset(
    {
        "GIT_AUTHOR_NAME",
        "GIT_AUTHOR_EMAIL",
        "GIT_COMMITTER_NAME",
        "GIT_COMMITTER_EMAIL",
        # 厂商 API key 与模型名只换凭据，不改变请求端点；端点类变量仍被前缀拦下。
        "ANTHROPIC_API_KEY",
        "OPENAI_API_KEY",
        "OPENAI_MODEL",
    }
)


def blocked_env_keys(keys) -> list[str]:
    """Sorted blocked key names; compared upper-case because curl also honours http_proxy."""
    found = set()
    for key in keys:
        name = str(key).upper()
        if name in ALLOWED_ENV_KEYS:
            continue
        if name in BLOCKED_ENV_KEYS or name.startswith(BLOCKED_ENV_PREFIXES):
            found.add(str(key))
    return sorted(found)


MACHINE_ID_FILES = ("/etc/machine-id", "/var/lib/dbus/machine-id")


def machine_fingerprint(files: tuple[str, ...] = MACHINE_ID_FILES) -> str:
    """本机的稳定指纹：机器编号的带前缀哈希，原值不出本机。读不到时为空串。

    平台用它认出同一台机器上的几个节点（个人助理要求助理节点与普通员工的节点用不同的系统用户）。
    """
    for name in files:
        try:
            value = Path(name).read_text().strip()
        except (OSError, ValueError):
            continue
        if value:
            return hashlib.sha256(b"coreman-machine-v1:" + value.encode()).hexdigest()
    return ""


def environment() -> str:
    container = os.environ.get("container", "")
    try:
        container = Path("/run/systemd/container").read_text().strip() or container
    except OSError:
        pass
    if container == "systemd-nspawn":
        return "nspawn"
    if platform.system() == "Linux":
        try:
            root, init_root = Path("/").stat(), Path("/proc/1/root").stat()
            if (root.st_dev, root.st_ino) != (init_root.st_dev, init_root.st_ino):
                return "chroot"
        except OSError:
            pass
    return "host"


def enrollment_rejection(response: httpx.Response) -> str:
    try:
        detail = str(response.json().get("message") or "")[:200]
    except (ValueError, AttributeError):
        detail = ""
    return (
        f"安装注册被 CoreMan 拒绝（HTTP {response.status_code}：{detail or '无详细信息'}）。"
        "重启服务无法解决：请在「运行时管理」重新生成安装链接，"
        "把安装命令末尾的 | sh 换成 | sh -s -- --replace 后重新安装。"
    )


async def optional_capabilities(client: httpx.AsyncClient) -> dict:
    """驱动 /health 声明的能力；请求失败、状态码或内容不对都当什么也没声明。"""
    try:
        response = await client.get("/health")
        declared = response.json().get("capabilities", {}) if response.status_code == 200 else {}
    except (httpx.HTTPError, ValueError, AttributeError):
        return {}
    return declared if isinstance(declared, dict) else {}


def opencode_auth(env: dict | None = None) -> dict:
    """OpenCode 的凭据（按服务商分键）；读不到时为空。

    1.x 存在 auth.json；2.x 存进 opencode.db、不再写 auth.json，这时按 `opencode auth list`
    里标 stored 的服务商算（环境变量提供的 Key 不算登录）。"""
    env = dict(os.environ if env is None else env)
    try:
        data = json.loads(opencode_auth_file(env).read_text())
    except (OSError, ValueError):
        data = {}
    if isinstance(data, dict) and data:
        return data
    return opencode_stored(env)


_ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def opencode_stored(env: dict) -> dict:
    """`opencode auth list` 里存了凭据的服务商；CLI 不在或出错时为空。"""
    path = shutil.which(cli_binary("opencode"))
    if not path:
        return {}
    try:
        proc = subprocess.run(
            [path, "auth", "list", *(["--standalone"] if opencode_generation() >= 2 else [])],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=15,
            env=cli_env(env),
        )
    except (OSError, subprocess.TimeoutExpired):
        return {}
    # 每行是「服务商  来源  类型」，类型只有 stored / environment。来源列按 28 字符补齐，
    # 来源（如邮箱）超长时和类型之间没有空格（2.x 的 `<邮箱>stored`），只看行尾。
    stored: dict = {}
    for line in _ANSI.sub("", proc.stdout).splitlines():
        if line.rstrip().endswith("stored"):
            stored.setdefault(re.split(r"\s{2,}", line.strip())[0], {})
    return stored


def login_account(provider: str, status: dict, env: dict | None = None) -> str:
    """CLI 当前登录的账号邮箱；读不到时为空，不影响登录状态。

    OpenCode 没有账号，显示已登录的服务商。"""
    env = os.environ if env is None else env
    if provider == "opencode":
        return ", ".join(sorted(str(k) for k in opencode_auth(env)))[:255]
    if provider == "antigravity":
        return antigravity_account(env)
    try:
        if provider == "claude":
            if status.get("email"):
                return str(status["email"])[:255]
            config_dir = env.get("CLAUDE_CONFIG_DIR")
            state = (
                Path(config_dir) / ".claude.json" if config_dir else Path.home() / ".claude.json"
            )
            data = json.loads(state.read_text())
            return str((data.get("oauthAccount") or {}).get("emailAddress") or "")[:255]
        codex_home = Path(env.get("CODEX_HOME") or Path.home() / ".codex")
        data = json.loads((codex_home / "auth.json").read_text())
        payload = ((data.get("tokens") or {}).get("id_token") or "").split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        return str(claims.get("email") or "")[:255]
    except (OSError, ValueError, IndexError, AttributeError):
        return ""


AUTH_FAILURE_MARKERS = (
    "not logged in",
    "authentication_error",
    "oauth token",
    "failed to authenticate",
    "oauth session expired",
    "session has expired",
    "session_expired",
    # 凭据文件还在、auth status 仍报已登录，但账号已不可用（令牌吊销、组织或账号停用、账号被暂停）。
    "/login",
    "invalid api key",
    "token revoked",
    "has been disabled",
    "account is on hold",
    "claude.ai/restricted",
    "api error: 401",
    "api error: 403",
)


def probe_error(status_code: int, body: object) -> str:
    """健康检查请求的失败原因；成功返回空串。只看错误本身，不拿模型的正常回复去匹配。"""
    if not isinstance(body, dict):
        return f"HTTP {status_code}"
    error = body.get("error")
    if error:
        message = error.get("message") if isinstance(error, dict) else None
        return str(message or error)
    if body.get("x_relay_error"):
        try:
            return str(body["choices"][0]["message"]["content"]) or "驱动返回错误"
        except (KeyError, IndexError, TypeError):
            return "驱动返回错误"
    return "" if status_code == 200 else f"HTTP {status_code}"


def cli_status(provider: str, env: dict | None = None) -> dict:
    """CLI 的安装与登录状态；env 给定时按该环境（席位）查登录。"""
    path = shutil.which(cli_binary(provider))
    result = {
        "installed": bool(path),
        "version": "",
        "account": "",
        "login": "unknown",
        "health": "unknown",
        "models": [],
        "detail": "",
    }
    if not path:
        result["detail"] = "未安装 CLI"
        return result
    try:
        version = subprocess.run([path, "--version"], capture_output=True, text=True, timeout=10)
        result["version"] = (version.stdout or version.stderr).strip()[:100]
        if provider == "opencode":
            # 登录即 auth.json 里有凭据（OpenCode Go 等的 API Key）；没有登录状态命令可问。
            result["login"] = "ready" if opencode_auth(env) else "required"
            if result["login"] == "ready":
                result["account"] = login_account(provider, {}, env)
            return result
        if provider == "antigravity":
            result["login"], _ = antigravity_usage(env)
            if result["login"] == "ready":
                result["account"] = login_account(provider, {}, env)
            return result
        command = (
            [path, "auth", "status", "--json"]
            if provider == "claude"
            else [path, "login", "status"]
        )
        proc = subprocess.run(command, capture_output=True, text=True, timeout=15, env=env)
        data = {}
        if provider == "claude":
            data = json.loads(proc.stdout)
            result["login"] = "ready" if data.get("loggedIn") else "required"
            plan = data.get("subscriptionType")
            if isinstance(plan, str) and re.fullmatch(r"[a-zA-Z0-9_.-]{1,40}", plan):
                result["plan_type"] = plan
            verified = data.get("accountVerified")
            if isinstance(verified, bool):
                result["account_verified"] = verified
        else:
            output = (proc.stdout + proc.stderr).lower()
            if proc.returncode == 0 and "logged in" in output:
                result["login"] = "ready"
            elif "not logged in" in output:
                result["login"] = "required"
        if result["login"] == "ready":
            result["account"] = login_account(provider, data, env)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        result["detail"] = "CLI 状态检测失败，请查看本机登录状态"
    return result


# 能按席位读额度的 AI（节点据此声明 seat_quota_probe_v1）；OpenCode 没有额度数据。
SEAT_QUOTA_PROVIDERS = ("claude", "codex")
# Claude 按席位读额度要发一次真实请求，最多等这么久（秒）。
SEAT_PROBE_TIMEOUT = 90


def claude_rate_limit_windows(output: str) -> dict:
    """从 CLI 的 stream-json 输出里取 rate_limit_event 带的两个窗口，口径与驱动一致
    （drivers/cmd/relay-claude/rate_limits.go）：utilization 是 0..1 的比例，resetsAt 是秒。"""
    out: dict = {}
    for line in output.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        info = event.get("rate_limit_info") if isinstance(event, dict) else None
        if not isinstance(info, dict):
            continue
        windows = {}
        if info.get("utilization") is not None:
            windows[info.get("rateLimitType")] = info
        if isinstance(info.get("unifiedWindows"), dict):
            windows.update(info["unifiedWindows"])
        for name, window in windows.items():
            if name not in ("five_hour", "seven_day") or not isinstance(window, dict):
                continue
            used = window.get("utilization")
            if isinstance(used, bool) or not isinstance(used, (int, float)):
                continue
            entry: dict = {"used_percentage": min(100.0, max(0.0, round(used * 1000) / 10))}
            resets = window.get("resetsAt")
            if isinstance(resets, int) and not isinstance(resets, bool) and resets > 0:
                entry["resets_at"] = resets
            out[name] = entry
    return out


def claude_seat_limits(env: dict, directory: Path, *, verify: bool = False) -> dict:
    """用给定席位的环境发一次最小请求，读它带回的额度。Claude 的额度只随真实请求返回；请求与
    健康检查同一种（只回 OK、不用工具、一轮），在健康检查目录里跑。"""
    path = shutil.which("claude")
    if not path:
        raise OperationError("未安装 CLI")
    directory.mkdir(exist_ok=True)
    command = [
        path,
        "-p",
        "Reply OK. Do not use any tools.",
        "--verbose",
        "--output-format",
        "stream-json",
        "--max-turns",
        "1",
        "--permission-mode",
        "plan",
    ]
    if verify:
        command.extend(["--tools", "", "--strict-mcp-config", "--no-session-persistence"])
    try:
        proc = subprocess.Popen(
            command,
            text=True,
            env=env,
            cwd=str(directory),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
    except OSError as exc:
        raise OperationError("额度请求没有完成") from exc
    try:
        stdout, _ = proc.communicate(timeout=SEAT_PROBE_TIMEOUT)
    except subprocess.TimeoutExpired as exc:
        # CLI 可能带起子进程：连整个进程组一起结束，免得留在节点上。
        with contextlib.suppress(OSError):
            os.killpg(proc.pid, signal.SIGKILL)
        proc.wait()
        raise OperationError("额度请求没有完成") from exc
    except OSError as exc:
        raise OperationError("额度请求没有完成") from exc
    if verify:
        # 额度事件也可能跟着失败响应返回，只有模型确实完成才替换原凭据。
        verified = False
        for line in stdout.splitlines():
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if isinstance(event, dict) and event.get("type") == "result":
                verified = (
                    event.get("subtype") == "success"
                    and not event.get("is_error")
                    and str(event.get("result", "")).strip().rstrip(".!。！").casefold() == "ok"
                )
        if proc.returncode != 0 or not verified:
            raise OperationError("Token 验证未通过，请检查令牌、账号额度和网络。原登录未更改")
    windows = claude_rate_limit_windows(stdout)
    if windows:
        return {**windows, "observed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    if proc.returncode != 0:
        raise OperationError("额度请求没有完成，请确认该席位已登录")
    # 请求成功但没有额度事件（按量计费的账号没有订阅窗口）。
    return {"read_status": "no_data"}


def assistant_only_refusal(
    method: str, path: str, data: dict, root: Path | None = None
) -> str | None:
    """助理专用实例对一条请求的裁决：不接就返回固定代码。

    聊天请求必须带 `sandbox: true`（只在沙箱里跑）；节点命令只接名单上的；经驱动的其它请求只留
    探活、模型列表与中途插话。给了工作目录根时，工作目录落在保留目录（健康探测目录、回收站）里的一律拒绝：
    沙箱里的助理能写自己的工作目录，探测在沙箱外跑。
    """
    if path == "/v1/chat/completions":
        refused = None if data.get("sandbox") is True else "assistant_only"
    elif path == "/":
        refused = None if data.get("type") in ASSISTANT_ONLY_OPERATIONS else "assistant_only"
    else:
        return None if (method, path) in ASSISTANT_ONLY_PATHS else "assistant_only"
    if refused is None and root is not None and reserved(root, data.get("working_dir")):
        return "reserved_directory"
    return refused


class AssistantOnlyRefused(Exception):
    """助理专用实例不接这条请求；`code` 回给平台。"""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class WorkspacePrepareFailed(Exception):
    """开轮前在本机准备工作目录失败（请求没有到驱动）；固定提示回给平台。"""


class RuntimeAgent(Agent):
    def __init__(self, daemon, provider: str, relay_id: str) -> None:
        token = hmac.new(
            daemon.config["node_token"].encode(), provider.encode(), hashlib.sha256
        ).hexdigest()
        super().__init__(
            root=Path(daemon.config["workspace_root"]),
            api_url=daemon.config["api_url"],
            token=token,
            relay_id=relay_id,
            provider=provider,
            home=Path(daemon.config.get("home", str(Path.home()))),
            git_hosts=tuple(daemon.git_hosts),
            sessions_dir=daemon.data_dir / "sessions" / provider,
            data_dir=daemon.data_dir,
            shared_delta_cache=daemon.shared_delta_cache,
        )
        self.daemon = daemon
        from runtime_daemon.browser_files import Files

        self.private_files = Files()
        # 助理专用实例不跑遍历所有工作目录的定时任务（回收记忆、刷新 worktree）。
        self.workspace_jobs = not daemon.assistant_only
        # 工作目录的删除（停用助理）只在助理专用实例上做，见 workspace.Workspace.remove。
        self.assistant_only = daemon.assistant_only
        # 服务端在心跳里给的检查模型（模型目录的默认模型）。驱动发现的列表只是默认值，
        # 第一个未必是账号能用的（ChatGPT 账号已用不了 gpt-5.5，驱动默认现为 gpt-6.2-sol）。
        # None 表示还没收到过心跳响应：定时检查先于第一次心跳启动，这时不能拿列表第一个去探测。
        self.probe_model: str | None = None
        self.lock = daemon.operations_lock
        self.direct = daemon.direct
        self.http.trust_env = False
        if daemon.trust_file:
            # Same chain as the control-plane client; proxy variables stay ignored.
            self.http.verify = str(daemon.trust_file)
        if daemon.config.get("control_proxy"):
            self.http.proxies.update(
                {"http": daemon.config["control_proxy"], "https": daemon.config["control_proxy"]}
            )

    def probe_model_known(self) -> bool:
        return self.probe_model is not None

    def dispatch(self, data: dict) -> dict:
        if data.get("type") == "workspace-personal":
            from runtime_daemon.workspace import Workspace

            try:
                if "assistant_turn" in data:
                    provider, workdir, root = self.daemon.assistant.file_turns[
                        data["assistant_turn"]
                    ]
                    if provider != self.provider or workdir != self.workspace(data["working_dir"]):
                        return {"success": False}
                elif self.assistant_only:
                    return {"success": False}
                else:
                    workspace = Workspace(self, data)
                    if not workspace.owned():
                        return {"success": False}
                    root = workspace.root
                self.private_files.sweep()
                return {"success": True, **self.private_files.run(root, data)}
            except (KeyError, TypeError, ValueError, OSError, OperationError):
                return {"success": False}
        if data.get("type") != assistant_skill_run.OPERATION:
            return super().dispatch(data)
        assistant = self.daemon.assistant
        if (
            not assistant.capability(self.provider)
            or self.provider not in assistant.extensions
            or not assistant.skill_run
        ):
            return {"success": True, "error": "sandbox_unavailable"}
        if not isinstance(data.get("env"), dict) or blocked_env_keys(data["env"]):
            return {"success": True, "error": "invalid_env"}
        return {"success": True, **assistant_skill_run.run(data, COMMAND_CANCEL.get())}

    @property
    def delta_sync(self) -> bool:
        """增量同步：助理专用实例不做；config.json 里 workspace_delta 设为 false 的节点不参与
        （平台对它照旧整包复制）。"""
        return self.daemon.delta_sync()

    @property
    def env_sync(self) -> bool:
        """依赖目录的带走：要先参与增量同步；config.json 里 workspace_env 设为 false 的节点
        不参与。"""
        return self.daemon.env_sync()

    def active_tasks(self) -> list[dict]:
        return [
            dict(v) for v in list(self.daemon.task_info.values()) if v["provider"] == self.provider
        ]

    def parking_busy(self) -> set[str] | None:
        """在跑的轮次、还在后台干活的会话、开着（或一天内起过）开发环境预览的 worktree 不碰；
        config.json 里 park_worktrees 设为 false 的节点一个都不收。"""
        if self.daemon.config.get("park_worktrees", True) is False:
            return None
        return self.daemon.busy_sessions()

    def live_sessions(self) -> list[str]:
        return self.daemon.live_table.ids() if self.provider == "claude" else []

    def state_mirror_idle(self, working_dir: str, timeout: float) -> bool:
        return self.daemon.state_mirror.wait_idle(str(self.workspace(working_dir)), timeout)

    def state_mirror_enabled(self) -> bool:
        return self.daemon.mirror_enabled(self.provider)

    def seat_operation(self, kind: str, data: dict) -> dict:
        """席位的增删、登录与切换（见 seats）。不占实例锁：等管理员授权期间其它操作照常。"""
        seats, provider = self.daemon.seats, self.provider
        if kind == "seat-login-refresh":
            seat_id = seats.active(provider)
            if provider == "antigravity":
                from .antigravity import forget_antigravity_usage

                forget_antigravity_usage()
            status = cli_status(provider)
            if status["login"] == "unknown":
                raise OperationError("未能确认登录状态，请稍后重试")
            if provider == "claude" and seats.claude_token(seat_id) is not None:
                status["account"] = ""
            with self.daemon.driver_lock:
                cap = self.daemon.capabilities[provider]
                if seat_id != seats.active(provider):
                    raise OperationError("当前席位已切换，请重试")
                for key in ("plan_type", "account_verified"):
                    cap.pop(key, None)
                    if key in status:
                        cap[key] = status[key]
                cap.update(login=status["login"], account=status.get("account", ""))
                # 只更新当前席位。替换清单引用，避免并发的周期发现用旧结果覆盖它。
                cap["seats"] = [
                    {**s, "login": cap["login"], "account": cap["account"]} if s["active"] else s
                    for s in cap["seats"]
                ]
                return {"success": True, "seats": cap["seats"]}
        if kind == "seat-login-verify":
            if (
                seats.active(provider) != data.get("seat_id")
                or self.daemon.capabilities[provider]["login"] != "ready"
            ):
                raise OperationError("当前席位登录状态已变化，请重试")
            if self.health_check() not in (None, "auth_fail"):
                self.probe_rate_limits(standby=False)
            return {"success": True}
        if kind == "seat-create":
            seat_id = seats.create(provider, data.get("label"))
            result = {"success": True, "seat_id": seat_id}
        elif kind == "seat-login-start":
            seat_id = seats.require(provider, data.get("seat_id"))
            deliver = on_token = None
            if provider == "antigravity":

                def deliver(token: Path, seat_id: str = seat_id) -> None:
                    seats.save_antigravity_token(seat_id, token)

            if provider == "claude":

                def on_token(token: str | None, seat_id: str = seat_id) -> None:
                    had = seats.claude_token(seat_id) is not None
                    seats.save_claude_token(seat_id, token)
                    if seat_id == seats.active(provider) and (token is not None or had):
                        # 驱动启动时带着当时的环境；换了登录方式要重启它才生效。
                        self.daemon.rotate_driver(provider)

            result = self.daemon.seat_logins.start(
                provider,
                seat_id,
                seats.env(provider, seat_id),
                self.home,
                deliver,
                method=str(data.get("method") or "oauth"),
                on_token=on_token,
            )
        elif kind == "seat-login-complete":
            seat_id = seats.require(provider, data.get("seat_id"))
            if data.get("method") == "import_token":
                return self.import_claude_token(seat_id, data.get("token"))
            result = self.daemon.seat_logins.complete(
                str(data.get("session_id", "")), provider, seat_id, data.get("code")
            )
        elif kind == "seat-activate":
            seat_id = seats.require(provider, data.get("seat_id"))
            if seat_id == seats.active(provider):
                return {
                    "success": True,
                    "message": "已是当前席位",
                    "seats": self.daemon.seat_states(provider),
                }
            status = cli_status(provider, seats.env(provider, seat_id))
            if provider == "claude" and seats.claude_token(seat_id) is not None:
                status["account"] = ""  # 长期令牌读不到账号（见 seat_states）
            if status["login"] != "ready":
                raise OperationError("该席位未登录，请先登录")
            with self.daemon.driver_lock:
                seats.activate(provider, seat_id)
                cap = self.daemon.capabilities[provider]
                for key in ("plan_type", "account_verified"):
                    cap.pop(key, None)
                # 当前席位的账号与登录状态立刻换成新席位的：等下一次发现要一分钟，这期间管理台
                # 显示的是旧账号，平台也会按旧账号处理额度。
                cap["account"], cap["login"] = status.get("account", ""), status["login"]
                for key in ("plan_type", "account_verified"):
                    if key in status:
                        cap[key] = status[key]
                self.daemon.rotate_driver(provider)
            with self.background_lock:
                self.mcp_logins = None  # MCP 授权跟着 CLI 的当前席位走
            result = {"success": True, "message": "已切换"}
        else:
            seats.remove(provider, seats.require(provider, data.get("seat_id")))
            result = {"success": True, "message": "已移除"}
        # 结果带上最新的席位状态，管理台不必等下一次心跳。
        states = self.daemon.seat_states(provider)
        with self.daemon.driver_lock:
            self.daemon.capabilities[provider]["seats"] = states
        return {**result, "seats": states}

    def import_claude_token(self, seat_id: str, token: object) -> dict:
        import tempfile

        if (
            self.provider != "claude"
            or not isinstance(token, str)
            or not CLAUDE_TOKEN.fullmatch(token)
        ):
            raise OperationError("请粘贴 Claude Code 的完整长期令牌")
        seats = self.daemon.seats
        # 用干净的配置目录验证，避免因席位原有的 API Key 或其他账号仍有效而误判。
        with tempfile.TemporaryDirectory(prefix="coreman-claude-") as tmp:
            env = {
                k: v
                for k, v in os.environ.items()
                if k
                in (
                    "PATH",
                    "LANG",
                    "HTTPS_PROXY",
                    "HTTP_PROXY",
                    "NO_PROXY",
                    "NODE_EXTRA_CA_CERTS",
                    "https_proxy",
                    "http_proxy",
                    "no_proxy",
                    "SSL_CERT_FILE",
                    "TMPDIR",
                )
            }
            env.update(HOME=tmp, CLAUDE_CONFIG_DIR=tmp, CLAUDE_CODE_OAUTH_TOKEN=token)
            limits = claude_seat_limits(env, Path(tmp), verify=True)
        with self.daemon.seat_logins.lock:
            self.daemon.seat_logins.close_seat("claude", seat_id)
        with self.daemon.driver_lock:
            seats.require("claude", seat_id)
            try:
                seats.save_claude_token(seat_id, token, imported=True)
            except OSError:
                raise OperationError("无法保存长期令牌") from None
            cap = self.daemon.capabilities["claude"]
            if seat_id == seats.active("claude"):
                cap.update(account="", login="ready")
                cap.pop("plan_type", None)
                cap.pop("account_verified", None)
                self.daemon.rotate_driver("claude")
            states = [
                {**s, "login": "ready", "account": "", "auth": "token", "token_expires_at": None}
                if s["id"] == seat_id
                else s
                for s in cap["seats"]
            ]
            cap["seats"] = states
        return {"success": True, "seats": states, "rate_limits": limits}

    def claude_limits(self, socket_path: Path | None = None) -> dict | None:
        path = socket_path or self.daemon.socket_path(self.provider)
        with httpx.Client(
            transport=httpx.HTTPTransport(uds=str(path)),
            base_url="http://runtime",
            timeout=10,
        ) as client:
            try:
                response = client.get("/v1/stats")
                response.raise_for_status()
                data = response.json().get("rate_limits")
            except (httpx.HTTPError, ValueError, AttributeError) as exc:
                raise OperationError("读取驱动额度失败") from exc
        return data if isinstance(data, dict) else None

    def health_check(self) -> str | None:
        start = time.monotonic()
        status, detail = "unknown", ""
        kind, verified, actual_model = "driver", False, None
        driver_status = None
        model = self.probe_model or self.model
        with self.daemon.driver_lock:
            generation = self.daemon.driver_gen[self.provider]
            seat_id = self.daemon.driver_seats.get(
                (self.provider, generation), self.daemon.seats.active(self.provider)
            )
            socket_path = self.daemon.socket_path(self.provider, generation)
        try:
            with httpx.Client(
                transport=httpx.HTTPTransport(uds=str(socket_path)),
                base_url="http://runtime",
                timeout=90,
            ) as client:
                health = client.get("/health")
                if health.status_code == 200:
                    driver_status, status = "healthy", "healthy"
                if health.status_code != 200:
                    status, detail = "down", f"驱动 /health 返回 HTTP {health.status_code}"
                elif model:
                    kind = "model"
                    # Probe stays under the selected project root and cannot execute tools.
                    directory = self.root / ".coreman-health"
                    directory.mkdir(exist_ok=True)
                    probe = {
                        "stream": False,
                        "session_id": "",
                        "working_dir": str(directory),
                        "max_turns": 1,
                        "permission_mode": "plan" if self.provider == "claude" else "read-only",
                        "messages": [
                            {"role": "user", "content": "Reply OK. Do not use any tools."}
                        ],
                    }
                    # Claude 用驱动的默认模型：模型列表第一个未必是账号能直接用的
                    # （如需要额外付费的模型），检查失败就拿不到额度。
                    if self.provider != "claude":
                        probe["model"] = model
                    response = client.post("/v1/chat/completions", json=probe)
                    body = response.json()
                    error = probe_error(response.status_code, body)
                    if not error:
                        try:
                            content = body["choices"][0]["message"]["content"]
                            # Tolerate presentation punctuation/case, but never
                            # a sentence, extra words, or Unicode lookalikes.
                            normalized = (
                                content.strip()
                                if isinstance(content, str) and len(content) <= 128
                                else ""
                            )
                            while normalized and unicodedata.category(normalized[0]).startswith(
                                "P"
                            ):
                                normalized = normalized[1:].lstrip()
                            while normalized and unicodedata.category(normalized[-1]).startswith(
                                "P"
                            ):
                                normalized = normalized[:-1].rstrip()
                            verified = (
                                normalized.isascii() and normalized.strip().casefold() == "ok"
                            )
                        except (KeyError, IndexError, TypeError):
                            verified = False
                        status, detail = (
                            ("healthy", "")
                            if verified
                            else (
                                "unknown",
                                "模型回复未通过探活校验",
                            )
                        )
                        candidate = body.get("x_actual_model") if isinstance(body, dict) else None
                        if isinstance(candidate, str) and re.fullmatch(
                            r"[A-Za-z0-9._:/-]{1,150}", candidate
                        ):
                            actual_model = candidate
                    elif response.status_code in {401, 403} or any(
                        x in error.lower() for x in AUTH_FAILURE_MARKERS
                    ):
                        status, detail = "auth_fail", error
                    else:
                        status, detail = "down", error
        except httpx.TimeoutException:
            status, detail = "timeout", "检查请求超时"
        except (httpx.HTTPError, OSError, ValueError) as exc:
            status, detail = "down", f"{type(exc).__name__}: {exc}"
        if self.daemon.driver_gen[self.provider] != generation:
            return
        self.report(
            "relay/health",
            {
                "status": status,
                "detail": detail[:255] or None,
                "latency_ms": int((time.monotonic() - start) * 1000),
                "check_kind": kind,
                "requested_model": (model or None) if self.provider != "claude" else None,
                "model": actual_model,
                "reply_verified": verified,
                "seat_id": seat_id,
                "driver_status": driver_status,
            },
        )
        if self.daemon.driver_gen[self.provider] == generation:
            self.last_model_check = time.time()
            return status
        return None

    def codex_limits(self, env: dict[str, str] | None = None) -> dict:
        """带上读额度时登录的账号：平台按它记账，不靠可能已经过期的心跳。"""
        account = login_account("codex", {}, env)
        limits = super().codex_limits(env)
        return {**limits, "account": account} if account else limits

    def probe_rate_limits(self, *, standby: bool = True) -> None:
        with self.daemon.driver_lock:
            generation = self.daemon.driver_gen[self.provider]
            seat_id = self.daemon.driver_seats.get(
                (self.provider, generation), self.daemon.seats.active(self.provider)
            )
            socket_path = self.daemon.socket_path(self.provider, generation)

        def read_limits() -> dict | None:
            if self.provider == "codex":
                return self.codex_limits(env=self.daemon.seats.env(self.provider, seat_id))
            if self.provider == "antigravity":
                return self.antigravity_limits()
            if self.provider == "opencode":
                return self.opencode_limits(env=self.daemon.seats.env(self.provider, seat_id))
            return self.claude_limits(socket_path)

        cap = self.daemon.capabilities.get(self.provider) or {}
        context = {
            "seat_id": seat_id,
            **{
                key: cap[key]
                for key in ("plan_type", "account_verified")
                if cap.get(key) is not None
            },
        }
        try:
            self._probe_rate_limits(
                context,
                read_limits,
                generation=generation,
                is_current=lambda: self.daemon.driver_gen[self.provider] == generation,
            )
        finally:
            if standby and self.provider == "codex":
                self.probe_standby_seats(seat_id)

    def probe_standby_seats(self, current: str) -> None:
        """Codex 按席位的环境读额度不消耗模型用量：其余已登录的席位也各读一次，带席位号上报。
        备用席位读不到不上报失败（实例上显示的不是它），也不影响别的席位。"""
        seats = self.daemon.seats
        for seat in (self.daemon.capabilities.get(self.provider) or {}).get("seats") or []:
            seat_id = seat.get("id")
            if (
                seat_id == current
                or seat.get("login") != "ready"
                or seat_id not in seats.ids(self.provider)
            ):
                continue
            try:
                limits = self.codex_limits(env=seats.env(self.provider, seat_id))
                self.report(
                    "relay/rate-limits",
                    {"rate_limits": {**limits, "seat_id": seat_id, "source": "probe"}},
                )
            except (OperationError, OSError, ValueError):
                continue

    def seat_limits(self, seat_id: str) -> dict:
        """按席位读一次额度：Codex 问 app-server、OpenCode 问 Go 的用量接口（都不消耗模型用量），
        Claude 发一次最小请求。"""
        env = self.daemon.seats.env(self.provider, seat_id)
        if self.provider == "codex":
            return self.codex_limits(env=env)
        if self.provider == "opencode":
            return self.opencode_limits(env=env)
        if self.provider == "claude":
            return claude_seat_limits(env, self.root / ".coreman-health")
        raise OperationError("这种 AI 没有额度数据")

    def seat_quota_probe(self, data: dict) -> dict:
        """平台点名读某个席位的额度（不要求是当前席位）；结果随操作返回，由平台按账号保存。"""
        seat_id = self.daemon.seats.require(self.provider, data.get("seat_id"))
        if self.provider == "claude":
            # Claude 读额度要发一次真实请求：没登录的席位先拒绝，不白花这一次。
            env = self.daemon.seats.env(self.provider, seat_id)
            if cli_status(self.provider, env)["login"] != "ready":
                raise OperationError("该席位未登录，请先登录")
        limits = self.seat_limits(seat_id)
        return {
            "success": True,
            "seat_id": seat_id,
            "rate_limits": {**limits, "seat_id": seat_id, "source": "probe"},
        }


def database_unavailable(response: httpx.Response) -> bool:
    """平台回的 503 是不是「库暂时不可用」（平台本身在）。"""
    return response.status_code == 503 and response.headers.get(UNAVAILABLE_HEADER) == "database"


class FrameBatcher:
    """Coalesces one call's response bytes: flush at 16 KiB or 50 ms after the first byte.

    Frames keep consecutive sequence numbers. Frames whose send failed are kept and
    resent with the next flush; the API skips sequence numbers it already stored.
    """

    MAX_DELAY = 0.05
    MAX_BYTES = 16 * 1024

    def __init__(self, send) -> None:
        self._send = send
        self._buffer = bytearray()
        self._meta: dict = {}
        self._unsent: list[dict] = []
        self._seq = 0
        self._lock = asyncio.Lock()
        self._timer: asyncio.Task | None = None
        self._error: BaseException | None = None

    async def add(self, data: bytes = b"", **meta) -> None:
        if self._error is not None:
            error, self._error = self._error, None
            raise error
        self._meta.update(meta)
        self._buffer.extend(data)
        if len(self._buffer) >= self.MAX_BYTES:
            await self.flush()
        elif self._timer is None:
            self._timer = asyncio.create_task(self._flush_later())

    async def finish(self, **final) -> None:
        timer, self._timer = self._timer, None
        if timer is not None:
            timer.cancel()
            await asyncio.gather(timer, return_exceptions=True)
        self._error = None
        await self.flush(done=True, **final)

    def discard(self) -> None:
        if self._timer is not None:
            self._timer.cancel()

    async def flush(self, **final) -> None:
        async with self._lock:
            data, meta = bytes(self._buffer), self._meta
            self._buffer.clear()
            self._meta = {}
            if data or meta or final:
                pieces = [data[pos : pos + CHUNK_SIZE] for pos in range(0, len(data), CHUNK_SIZE)]
                pieces = pieces or [b""]
                for index, piece in enumerate(pieces):
                    frame = {"seq": self._seq, "data": base64.b64encode(piece).decode()}
                    if index == 0:
                        frame.update(meta)
                    if index == len(pieces) - 1:
                        frame.update(final)
                    self._unsent.append(frame)
                    self._seq += 1
            if self._unsent:
                await self._send(list(self._unsent))
                self._unsent.clear()

    async def _flush_later(self) -> None:
        try:
            await asyncio.sleep(self.MAX_DELAY)
            self._timer = None
            await self.flush()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # surfaced by the next add()
            self._error = exc


class Daemon:
    def __init__(self, config_path: Path) -> None:
        self.config_path = config_path
        self.config = json.loads(config_path.read_text())
        self.data_dir = config_path.parent
        self.drivers: dict[str, subprocess.Popen] = {}
        # 换席位时起新驱动接新对话；旧驱动等它手上的对话结束再停（见 rotate_driver）。
        self.driver_gen = {p: 0 for p in PROVIDERS}
        self.driver_seats: dict[tuple[str, int], str] = {}
        self.retired: list[tuple[str, int, subprocess.Popen]] = []
        self.driver_lock = threading.RLock()
        # 同台守护进程下所有 provider 共用一份增量同步哈希缓存，避免按后端重复加载 25 万条。
        self.shared_delta_cache: tuple[threading.Lock, dict, dict, dict[str, bool]] = (
            threading.Lock(),
            {},
            {},
            {"loaded": False},
        )
        self.seats = Seats(
            self.data_dir, self.config, self.save, Path(self.config.get("home", str(Path.home())))
        )
        self.seat_logins = SeatLogins()
        self.agents: dict[str, RuntimeAgent] = {}
        # 会话状态镜像（见 state_mirror）：对话请求带 state_mirror 时才工作。
        self.state_mirror = MirrorQueue(
            self.agents,
            self.config.get("state_mirror_max_bytes"),
            self.mirror_enabled,
            self.data_dir,
        )
        self.tasks: dict[str, asyncio.Task] = {}
        self.task_info: dict[str, dict] = {}
        # claude 各代驱动手上的后台阶段会话（见 live），以及正在转发的 /live/* 调用（不占槽位）。
        self.live_table = LiveTable()
        self.live_calls: set[str] = set()
        # 开发模式的一轮从备 worktree 起就记下会话（task_info 要到备好之后才有），见 busy_sessions。
        self.worktree_sessions: dict[str, str] = {}
        self.busy_server: asyncio.Server | None = None
        self.capabilities = {p: {"installed": False} for p in PROVIDERS}
        self.operations_lock = threading.Lock()
        # 局域网直连换机：配了 network_zone 与 direct_address 才有，各实例共用一个下载口。
        self.direct = DirectTransfer.from_config(self.config, self.data_dir)
        # 开发环境预览：配了 dev_preview 才有；配置写错只关掉这项，不影响守护进程。
        try:
            self.dev_preview = DevPreview.from_config(self.config, self.data_dir)
        except (TypeError, ValueError) as exc:
            LOG.warning("dev_preview 配置无效，开发环境预览不启用：%s", exc)
            self.dev_preview = None
        self.stopping = asyncio.Event()
        self.http = None
        self.lock_file = None
        self.control_deadline = float("inf")
        # 上一次轮询成功的时刻：平台报库暂时不可用时，控制租约从它起最多放宽到
        # CONTROL_DB_OUTAGE_SECONDS。
        self.control_ok_at = time.monotonic()
        # 轮询连不上平台的起始时刻与最近一次原因（只记类型或状态码），控制租约过期时写进日志。
        self.poll_failing_since: float | None = None
        self.poll_error = ""
        self.lease_lost = False
        self.abandoned: set[str] = set()
        # 在跑的节点操作（换机的打包、比对、落位等；对话不算）：关停时交还给平台，见 stop_work。
        self.operations: set[str] = set()
        self.cancel_requested: set[str] = set()
        # 槽位空出时被新一轮顶替、还没返回的长轮询（见 poll_once）。
        self.late_polls: set[asyncio.Future] = set()
        self.slots_freed = asyncio.Event()
        self.server_protocol = 1
        self.state_online: bool | None = None
        # 已决定在空闲时退出、让安装器切换版本（见 leave_for_switch）。
        self.leaving = False
        self.state_written = 0.0
        self.state_failing = False
        self.trust_file: Path | None = None
        self.tls_context = None
        self.log_rotator = LogRotator()
        self.socket_failures: dict[str, int] = {}
        self.heal_deferrals: dict[str, int] = {}
        # 生效中的出站代理（prepare 时确定，重启才会变），供心跳上报与管理台展示。
        self.proxy: dict[str, str | bool] = {"source": "none", "url": "", "pending": False}
        # 个人助理的轮次（沙箱、转录、自检）：与上面这些普通轮次的状态完全分开。
        self.assistant = AssistantTurns(self)
        # 助理专用实例：只声明沙箱能力的就是它，它也只跑沙箱里的轮次与名单上的节点命令。
        self.assistant_only = self.config.get("assistant_only") is True
        try:
            self.machine = machine_fingerprint()
        except Exception:  # noqa: BLE001 助理侧的信息读不到不能拦住守护进程启动
            self.machine = ""

    def socket_path(self, provider: str, gen: int | None = None) -> Path:
        # Keep under Unix's 104-byte sockaddr limit, including long macOS home paths.
        gen = self.driver_gen[provider] if gen is None else gen
        return self.socket_dir / (provider + (f"-{gen}" if gen else "") + ".sock")

    def busy_sessions(self) -> set[str] | None:
        """worktree 眼下不能碰的会话：在跑的轮次、还在后台干活的、开着（或一天内起过）开发环境
        预览的。看不清楚返回 None。"""
        busy = {str(info.get("session_id")) for info in list(self.task_info.values())}
        busy.update(list(self.worktree_sessions.values()))
        busy.update(self.live_table.ids())
        state = self.data_dir / "dev-preview" / "state.json"
        if state.exists():
            try:
                previews = json.loads(state.read_text())["previews"]
                busy.update(
                    Path(tree).name
                    for tree, entry in previews.items()
                    if entry["running"] or time.time() - entry["last_up"] < 24 * 3600
                )
            except (OSError, ValueError, KeyError, TypeError):
                LOG.warning("dev preview state unreadable, worktrees left alone")
                return None
        return busy

    async def serve_busy(self) -> None:
        """在本机 socket 上回答 busy_sessions：coreman-worktree 在对话进程里跑，看不到守护进程的
        状态。连上就回一个 JSON 然后断开。"""

        async def answer(_reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            with contextlib.suppress(OSError):
                busy = self.busy_sessions()
                writer.write(json.dumps(None if busy is None else sorted(busy)).encode())
                await writer.drain()
            writer.close()

        path = self.socket_dir / "busy.sock"
        try:
            path.unlink(missing_ok=True)
            self.busy_server = await asyncio.start_unix_server(answer, str(path))
        except OSError as exc:
            LOG.warning("Busy session socket unavailable: %s", type(exc).__name__)

    def save(self) -> None:
        atomic_write(self.config_path, json.dumps(self.config, indent=2), durable=True)

    def apply_proxy(self) -> None:
        """Decide the outbound proxy once, before any driver inherits the environment.

        The configured proxy wins and overwrites the four variables; without one the
        service environment's own proxy is kept and only reported. Everything the CLIs
        do inherits this environment, so the choice cannot change without a restart.
        """
        configured = str(self.config.get("proxy") or "").strip()
        if configured:
            for key in PROXY_ENV_KEYS:
                os.environ[key] = configured
            shown = redact_proxy_url(configured)
            self.proxy = {"source": "coreman", "url": shown, "pending": False}
            return
        values = (os.environ.get(key, "").strip() for key in PROXY_ENV_KEYS)
        inherited = next((value for value in values if value), "")
        self.proxy = {
            "source": "environment" if inherited else "none",
            "url": redact_proxy_url(inherited),
            "pending": False,
        }

    def proxy_state(self) -> dict[str, str | bool]:
        """The applied proxy, flagged as pending when config.json has been edited since."""
        configured = str(self.config.get("proxy") or "").strip()
        with contextlib.suppress(OSError, ValueError):
            on_disk = str(json.loads(self.config_path.read_text()).get("proxy") or "").strip()
            return {**self.proxy, "pending": on_disk != configured}
        return dict(self.proxy)

    def apply_root_change(self, change: dict | None) -> None:
        """Durable acknowledgement: retries/restarts never reapply a completed request.

        Called on the event loop without awaits, so poll cannot start work between
        the idle check and replacing the agents' root. No existing files are moved.
        """
        if not change or change.get("status") != "pending":
            return
        if self.config.get("root_change_result", {}).get("id") == change.get("id"):
            return
        if any(not task.done() for task in self.tasks.values()):
            return
        if not self.operations_lock.acquire(blocking=False):
            return
        previous = self.config.copy()
        try:
            result = {"id": change["id"], "path": change["path"], "status": "applied"}
            try:
                root = Path(change["path"])
                if not root.is_absolute() or root == Path("/") or ".." in root.parts:
                    raise ValueError("invalid root")
                if root.resolve() != root:
                    raise ValueError("symlink root")
                root.mkdir(parents=True, exist_ok=True)
                import tempfile

                with tempfile.TemporaryFile(dir=root):
                    pass
            except (OSError, ValueError, RuntimeError):
                result["status"] = "failed"
            else:
                self.config["workspace_root"] = str(root)
            self.config["root_change_result"] = result
            try:
                self.save()
            except OSError:
                self.config = previous
                return  # no acknowledgement until the configuration is durable
            if result["status"] == "applied":
                for agent in self.agents.values():
                    agent.root = root
        finally:
            self.operations_lock.release()

    def prepare(self) -> None:
        self.lock_file = (self.data_dir / "daemon.lock").open("a")
        fcntl.flock(self.lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        # 在任何平台调用之前：令牌被吊销、每次启动都在登记处退出的节点也要清掉助理的残留。
        self.start_leftover_cleanup()
        if self.config.get("release"):
            # Releases switched by an installer that predates the command still get one.
            try:
                write_manage_command(self.config_path, Path(self.config["release"]))
            except OSError as exc:
                LOG.warning("无法写入本机管理命令：%s", exc)
        root = Path(self.config["workspace_root"])
        if not root.is_absolute() or root == Path("/") or ".." in root.parts:
            raise ValueError("项目主目录必须是绝对路径")
        root.mkdir(parents=True, exist_ok=True)
        if root.resolve() != root:
            raise ValueError("项目主目录不能通过符号链接指向其它目录")
        import tempfile

        with tempfile.TemporaryFile(dir=root):
            pass
        self.config.setdefault("node_id", str(uuid.uuid4()))
        self.config.setdefault("node_token", secrets.token_urlsafe(32))
        self.save()  # durable before enrollment: response loss is safely retryable
        # XDG_RUNTIME_DIR or the data directory; /tmp cleaners age out idle sockets.
        self.socket_dir = ensure_private_dir(
            choose_socket_dir(self.data_dir, self.config["node_id"])
        )
        self.trust_file = build_trust_bundle(self.data_dir, self.config.get("ca_file"))
        self.tls_context = client_context(self.trust_file)
        self.log_rotator.start()
        configured_path = self.config.get("path") or os.environ.get("PATH", "")
        bin_dir = self.data_dir / "cli-bin"
        bin_dir.mkdir(exist_ok=True)
        for provider in PROVIDERS:
            custom = self.config.get(provider + "_path")
            link = bin_dir / cli_binary(provider)
            if link.is_symlink():
                link.unlink()  # 上次启动建的：路径可能已改掉或清空
            if custom:
                executable = Path(custom)
                if not executable.is_file() or not os.access(executable, os.X_OK):
                    raise ValueError(f"{provider} CLI 路径不可执行")
                link.symlink_to(executable)
        os.environ["PATH"] = str(bin_dir) + os.pathsep + configured_path
        release = Path(self.config.get("release", str(Path(__file__).resolve().parents[1])))
        if self.dev_preview is not None:
            self.dev_preview.write_command(bin_dir, self.config_path, release)
        else:
            (bin_dir / "coreman-dev").unlink(missing_ok=True)
        # 开发模式的多仓库工作区：给本会话要改的仓库建 worktree（见 worktree.main）。
        scripts = {
            "coreman-worktree": worktree.command_script(release),
            # 员工把要留的文件存进平台对象存储（见 files）。
            "coreman-files": files.command_script(self.config_path, release),
        }
        # 拦住会误伤整台机器的 pkill（见 pkill_guard）。
        if guard := pkill_guard.command_script(os.getpid(), configured_path):
            scripts["pkill"] = guard
        for name, script in scripts.items():
            command = bin_dir / name
            with contextlib.suppress(OSError):
                if command.read_text() == script:
                    continue
            write_private(command, script)
            command.chmod(0o700)
        self.apply_proxy()
        for provider in PROVIDERS:
            self.seats.apply_env(provider)

    async def api(
        self, path: str, body: dict, *, retry: bool = False, budget: float | None = None
    ) -> dict:
        deadline = time.monotonic() + (FRAME_RETRY_SECONDS if retry else (budget or 15))
        options = {"timeout": budget} if budget else {}
        delay = 0.5
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise httpx.ReadTimeout("control/frame deadline exceeded")
            try:
                # wait_for rather than asyncio.timeout: the daemon supports Python 3.10.
                response = await asyncio.wait_for(
                    self.http.post(path, json=body, **options), timeout=remaining
                )
                if retry and response.status_code in {429, 502, 503, 504}:
                    try:
                        wait = max(delay, float(response.headers.get("retry-after", "0")))
                    except ValueError:
                        wait = delay
                else:
                    response.raise_for_status()
                    return response.json()["data"]
            except (TimeoutError, asyncio.TimeoutError) as exc:  # noqa: UP041 distinct on 3.10
                raise httpx.ReadTimeout("control/frame deadline exceeded") from exc
            except httpx.TransportError:
                if not retry:
                    raise
                wait = delay
            await asyncio.sleep(min(wait, max(0, deadline - time.monotonic())))
            delay = min(delay * 2, 4.0)

    async def watch_control_lease(self) -> None:
        while not self.stopping.is_set():
            if time.monotonic() >= self.control_deadline:
                if not self.lease_lost:
                    self.lease_lost = True
                    LOG.warning(
                        "Control lease lost: no successful poll for %.0fs (last error: %s); "
                        "cancelling %d running request(s)",
                        time.monotonic() - self.control_ok_at,
                        self.poll_error or "poll pending",
                        len(self.tasks),
                    )
                self.abandoned.update(self.tasks)
                await self.cancel_all()
            await asyncio.sleep(0.25)

    async def enroll(self) -> None:
        if "backends" in self.config:
            return
        machine = {"x86_64": "amd64", "aarch64": "arm64", "arm64": "arm64"}.get(platform.machine())
        payload = {
            "install_token": self.config["install_token"],
            "node_id": self.config["node_id"],
            "node_token": self.config["node_token"],
            "hostname": socket.gethostname(),
            "username": getpass.getuser(),
            "platform": platform.system().lower(),
            "architecture": machine,
            "environment": (
                environment()
                if self.config.get("environment", "auto") == "auto"
                else self.config["environment"]
            ),
            "version": __version__,
            "protocol": PROTOCOL_VERSION,
            "workspace_root": self.config["workspace_root"],
        }
        try:
            result = await self.api("/api/runtime/enroll", payload, retry=True)
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code
            if 400 <= status < 500 and status not in RETRYABLE_ENROLL_STATUSES:
                # Expired, revoked or reused links: stop instead of crash-looping forever.
                raise FatalConfigError(enrollment_rejection(exc.response)) from exc
            raise
        self.config["backends"] = result["backends"]
        self.config.pop("install_token", None)
        self.save()

    def start_driver(self, provider: str) -> None:
        with self.driver_lock:
            self._start_driver(provider)

    def _start_driver(self, provider: str) -> None:
        self.driver_seats[(provider, self.driver_gen[provider])] = self.seats.active(provider)
        existing = self.drivers.get(provider)
        if existing and existing.poll() is None:
            return
        # Cleaners may remove the whole directory, not only the socket file.
        ensure_private_dir(self.socket_dir)
        path = self.socket_path(provider)
        path.unlink(missing_ok=True)
        release = Path(self.config.get("release", str(Path(__file__).resolve().parents[1])))
        binary = release / "runtime_daemon/bin" / ("runtime-" + provider)
        session_dir = self.data_dir / "sessions" / provider
        session_dir.mkdir(parents=True, exist_ok=True)
        log_path = self.data_dir / (provider + ".log")
        rotate_copytruncate(log_path)
        env = {k: v for k, v in os.environ.items() if not k.startswith("COREMAN_")}
        # The driver appends to this file for its whole life. A pipe would kill it with
        # SIGPIPE before it reaps its CLI process groups if the daemon died first, so the
        # rotator copy-truncates the O_APPEND file on a timer instead.
        arguments = []
        if provider == "codex" and self.config.get("codex_keep_idle", True) is False:
            arguments = ["--keep-idle", "0"]
        with log_path.open("ab") as log_handle:
            os.chmod(log_path, 0o600)
            self.drivers[provider] = subprocess.Popen(
                [
                    str(binary),
                    "--parent-pid",
                    str(os.getpid()),
                    "--socket",
                    str(path),
                    "--sessions-dir",
                    str(session_dir),
                    "--log-file",
                    "-",
                    *arguments,
                ],
                env=env,
                stdout=log_handle,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        self.log_rotator.watch(log_path)
        self.socket_failures[provider] = 0
        self.heal_deferrals[provider] = 0

    def rotate_driver(self, provider: str) -> None:
        """换席位：新驱动（继承新席位的环境）在新 socket 上接新请求，在途请求留在旧驱动上跑完。"""
        with self.driver_lock:
            process = self.drivers.pop(provider, None)
            if process is not None and process.poll() is None:
                self.retired.append((provider, self.driver_gen[provider], process))
                if provider == "codex":
                    # 旧席位的驱动马上关掉闲置着的 Codex 进程，之后也不再保留（见驱动的 warm.go）。
                    process.send_signal(signal.SIGUSR1)
            self.driver_gen[provider] += 1
            if provider in self.agents:
                self.agents[provider].last_model_check = 0
            self._start_driver(provider)
        self.socket_failures[provider] = 0
        self.reap_retired()

    def reap_retired(self) -> None:
        """停掉已经没有在途请求的旧驱动。"""
        with self.driver_lock:
            busy = {
                (info["provider"], info.get("driver_gen")) for info in list(self.task_info.values())
            }
            keep = []
            for provider, gen, process in self.retired:
                # 后台阶段的会话也算在途：进程还活着就等它们结束。
                held = provider == "claude" and self.live_table.holds(gen)
                if ((provider, gen) in busy or held) and process.poll() is None:
                    keep.append((provider, gen, process))
                    continue
                if provider == "claude":
                    self.live_table.forget(gen)
                if process.poll() is None:
                    process.terminate()
                    threading.Thread(
                        target=self.finish_process, args=(process,), daemon=True
                    ).start()
                self.socket_path(provider, gen).unlink(missing_ok=True)
            self.retired = keep

    @staticmethod
    def finish_process(process: subprocess.Popen, timeout: float = 15) -> None:
        try:
            process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()

    def seat_states(self, provider: str, cap: dict | None = None) -> list[dict]:
        """各席位的账号与登录状态；当前席位直接用发现时查到的结果。"""
        if cap is None:
            cap = self.capabilities[provider]
        active = self.seats.active(provider)
        states = []
        for seat_id in self.seats.ids(provider):
            if seat_id == active:
                status = {"account": cap.get("account", ""), "login": cap.get("login", "unknown")}
            elif provider == "antigravity" and not self.seats.antigravity_token(seat_id).is_file():
                # 备用席位只用独立的令牌文件。空席位跑 /usage 会等登录直到超时。
                status = {"login": "required"}
            else:
                env = self.seats.env(provider, seat_id)
                status = cli_status(provider, env)
                if provider == "antigravity" and status["login"] == "unknown":
                    # 额度查询尚未确认登录时也能认出刚授权的邮箱，仍按未确认处理。
                    status["account"] = antigravity_account(env)
            state = {
                "id": seat_id,
                "label": self.seats.label(provider, seat_id),
                "account": status.get("account", ""),
                "login": status.get("login", "unknown"),
                "active": seat_id == active,
            }
            saved = self.seats.claude_token(seat_id) if provider == "claude" else None
            if saved is not None:
                # 长期令牌读不到账号；配置目录里留下的旧账号不一定是它，不报。
                state.update(account="", auth="token", token_expires_at=saved["expires_at"])
            states.append(state)
        return states

    def driver_fault(self, provider: str) -> str:
        """Why a live driver can no longer be reached; empty when fine or not running."""
        process = self.drivers.get(provider)
        if process is None or process.poll() is not None:
            return ""
        if not self.socket_path(provider).is_socket():
            return "socket missing"
        if self.socket_failures.get(provider, 0) >= SOCKET_FAILURE_LIMIT:
            return "socket unreachable"
        return ""

    def stop_driver(self, provider: str, timeout: float = 15) -> None:
        process = self.drivers.get(provider)
        if process is None or process.poll() is not None:
            return
        process.terminate()
        try:
            process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()

    async def heal_driver(self, provider: str) -> None:
        """Terminate a live driver whose socket is gone so ``start_driver`` recreates it."""
        reason = self.driver_fault(provider)
        if not reason:
            return
        busy = any(info["provider"] == provider for info in list(self.task_info.values()))
        deferred = self.heal_deferrals.get(provider, 0)
        if busy and deferred < HEAL_DEFER_ROUNDS:
            # Connected streams outlive an unlinked socket; let them finish first.
            self.heal_deferrals[provider] = deferred + 1
            LOG.warning("%s driver %s; restart deferred for running requests", provider, reason)
            return
        LOG.warning("Restarting %s driver: %s", provider, reason)
        await asyncio.to_thread(self.stop_driver, provider)

    def delta_sync(self) -> bool:
        """本节点是否参与增量同步：助理专用实例不参与，config.json 可以单独关掉一台，缺少按目录
        描述符操作接口的平台上不做。能力位与每个请求都按它判断。"""
        from runtime_daemon import delta

        return (
            delta.SUPPORTED
            and not self.assistant_only
            and self.config.get("workspace_delta", True) is not False
        )

    def env_sync(self) -> bool:
        """本节点是否参与依赖目录的带走：参与增量同步的才行，config.json 可以单独关掉。"""
        return self.delta_sync() and self.config.get("workspace_env", True) is not False

    async def discover(self) -> None:
        for provider in PROVIDERS:
            previous_seats = self.capabilities[provider].get("seats")
            metadata_seat = self.seats.active(provider)
            cap = await asyncio.to_thread(cli_status, provider)
            if provider == "claude" and self.seats.claude_token(metadata_seat) is not None:
                cap["account"] = ""  # 长期令牌读不到账号（见 seat_states）
            # 守护进程自己的能力，不看驱动：记忆在工作目录的 .coreman-memory/，两种后端共用。
            cap["memory_layout_v1"] = True
            # 也是守护进程自己的能力：每轮结束把会话状态镜像到工作目录、开轮前恢复（见
            # state_mirror）。Antigravity 的会话不随换机迁移；助理专用实例只跑沙箱里的轮次；
            # 缺少逐级打开目录所需接口的平台上镜像不工作；config.json 里 state_mirror 设为
            # false 的节点不参与（平台就不会向它要镜像）。
            cap["state_mirror_v1"] = self.mirror_enabled(provider)
            # 会话状态可以存进平台对象存储、开轮前取回，不放工作目录（见 session_state）。
            cap["session_state_store_v1"] = self.mirror_enabled(provider)
            # 每轮都给临时区和 coreman-files（见 scratch、files）；沙箱里的助理轮次没有。
            cap["workspace_files_v1"] = not self.assistant_only
            # 也是守护进程自己的能力，只跟工作目录有关，不分后端：换运行时可以只收有变化的文件
            # （见 delta.py）。
            cap["workspace_delta_v1"] = self.delta_sync()
            # 同上：能找出依赖目录、增量同步时可原样带走平台点名的（见 envsync.py）。
            cap["workspace_env_v1"] = self.env_sync()
            # 开发环境预览：隧道在跑才声明，平台据此在开发模式的提示词里加预览规则。
            cap["dev_preview_v1"] = self.dev_preview is not None and self.dev_preview.capability()
            # 搭建约定由 `coreman-dev guide` 打印，提示词里不用再写全。
            cap["dev_preview_guide_v1"] = cap["dev_preview_v1"]
            # 守护进程自检的结果：只有声明了它的节点才会收到个人助理的轮次。
            try:
                cap[SANDBOX_CAPABILITY] = self.assistant.capability(provider) is True
            except Exception:  # noqa: BLE001 自检结果出错按不支持处理，不影响普通轮次
                cap[SANDBOX_CAPABILITY] = False
            cap[EXTENSIONS] = cap[SANDBOX_CAPABILITY] and provider in self.assistant.extensions
            cap[assistant_skill_run.CAPABILITY] = cap[EXTENSIONS] and self.assistant.skill_run
            if cap["installed"]:
                try:
                    await self.heal_driver(provider)
                    self.start_driver(provider)
                    async with httpx.AsyncClient(
                        transport=httpx.AsyncHTTPTransport(uds=str(self.socket_path(provider))),
                        base_url="http://runtime",
                        timeout=10,
                    ) as client:
                        for attempt in range(DRIVER_CONNECT_ATTEMPTS):
                            try:
                                response = await client.get("/v1/models")
                                break
                            except httpx.ConnectError:
                                if attempt == DRIVER_CONNECT_ATTEMPTS - 1:
                                    raise
                                await asyncio.sleep(DRIVER_CONNECT_RETRY_SECONDS)
                        response.raise_for_status()
                        models = [r["id"] for r in response.json()["data"]]
                        cap["models"] = [
                            m for m in models if isinstance(m, str) and 0 < len(m) <= 150
                        ][:MAX_MODELS]
                        if provider == "claude":
                            health = await client.get("/health")
                            health.raise_for_status()
                            health_body = health.json()
                            declared = health_body.get("capabilities", {})
                            # 后台阶段会话：驱动 /health 顶层的 live_sessions 为 true 才声明。
                            cap[live.CAPABILITY] = health_body.get("live_sessions") is True
                        else:
                            # Codex 以前不读 /health：读不到只是不声明能力，不影响可用性。
                            declared = await optional_capabilities(client)
                        for flag in DRIVER_CAPABILITIES[provider]:
                            cap[flag] = isinstance(declared, dict) and declared.get(flag) is True
                    self.socket_failures[provider] = 0
                except httpx.ConnectError:
                    self.socket_failures[provider] = self.socket_failures.get(provider, 0) + 1
                    cap["detail"] = "AI API 启动中或不可用"
                except (httpx.HTTPError, OSError, ValueError):
                    cap["detail"] = "AI API 启动中或不可用"
                # 注册之后才支持的后端（如 OpenCode）要等服务端在心跳里补建 relay。
                if provider not in self.agents and provider in self.config["backends"]:
                    agent = RuntimeAgent(
                        self, provider, self.config["backends"][provider]["relay_id"]
                    )
                    self.agents[provider] = agent
                    agent.model = (cap["models"] or [""])[0]
                    if self.config.get("schedules", True):
                        agent.start_schedules()
                if provider in self.agents:
                    self.agents[provider].model = (cap["models"] or [""])[0]
            if self.assistant_only:
                # Personal-assistant sandboxes must never receive external
                # provider credentials or report the capability.
                cap["custom_provider_v1"] = False
            if self.seats.active(provider) != metadata_seat:
                for key in ("plan_type", "account_verified"):
                    cap.pop(key, None)
            if cap["installed"]:
                cap["seat_switch_v1"] = True
                cap["login_refresh_v1"] = True
                # 能按席位读额度（seat-quota-probe），Codex 还会定时读所有已登录的席位。
                cap["seat_quota_probe_v1"] = provider in SEAT_QUOTA_PROVIDERS
                cap["claude_setup_token_v1"] = provider == "claude"
                cap["claude_token_import_v1"] = provider == "claude"
                cap["seats"] = await asyncio.to_thread(self.seat_states, provider, cap)
            # 心跳只能看到完整的清单。检查期间有席位操作完成时，保留操作返回的新状态。
            with self.driver_lock:
                if self.capabilities[provider].get("seats") is previous_seats:
                    self.capabilities[provider] = cap

    def mirror_enabled(self, provider: str) -> bool:
        """本节点在这个后端上参与会话状态镜像：能力位与每个请求都按它判断。"""
        return (
            mirror_module.SUPPORTED
            and provider in MIRROR_PROVIDERS
            and not self.assistant_only
            and self.config.get("state_mirror", True) is not False
        )

    def validate_command(self, command: dict) -> dict:
        provider = command["provider"]
        if provider not in PROVIDERS or provider not in self.agents:
            raise ValueError("AI 未安装")
        method, path = command["method"], command["path"]
        import re

        session_events = method == "GET" and bool(
            re.fullmatch(r"/session/[A-Za-z0-9_-]{1,200}/events", path)
        )
        # 后台阶段会话只有 claude 驱动有。
        live_path = (method, path) in live.PATHS and provider == "claude"
        steer_path = (method, path) == steer.PATH
        if not (session_events or live_path or steer_path) and (method, path) not in {
            ("GET", "/health"),
            ("GET", "/v1/models"),
            ("GET", "/v1/stats"),
            ("GET", "/sessions"),
            ("POST", "/v1/chat/completions"),
            ("POST", "/"),
        }:
            raise ValueError("请求路径不支持")
        raw = base64.b64decode(command["body"], validate=True)
        if len(raw) > 64 * 1024 * 1024:
            raise ValueError("请求过大")
        data = json.loads(raw) if raw else {}
        if isinstance(data, dict) and data.get("provider_config") is not None:
            if path != "/v1/chat/completions" or not isinstance(data["provider_config"], dict):
                raise ValueError("provider_config 无效")
            if self.assistant_only or data.get("sandbox") is True:
                raise ValueError("个人助理沙箱不支持自定义模型供应商")
            if provider != "opencode":
                raise ValueError("该实例不支持自定义模型供应商")
            # Only an external-provider turn carries the node's merged trust
            # chain, and it travels with the request (never in driver/CLI env),
            # so nodes without external providers behave exactly as before.
            if self.trust_file:
                data["provider_config"]["ca_file"] = str(self.trust_file)
        if self.assistant_only:
            refused = assistant_only_refusal(
                method, path, data, Path(self.config["workspace_root"])
            )
            if refused is not None:
                raise AssistantOnlyRefused(refused)
        if live_path:
            return live.validate(path, data)
        if steer_path:
            return steer.validate(data)
        if path == "/v1/chat/completions":
            if "assistant_extensions" in data and data.get("sandbox") is not True:
                raise ValueError("受管助理必须在沙箱中运行")
            joining = data.get("live_join", False)
            if joining is not False:
                # 写进已在后台阶段的会话：驱动只用会话标识和消息，进程形态的字段（工作目录、
                # 环境变量等）一律忽略，平台可以不带。会话不在后台阶段时驱动回 409 not_live。
                sid = data.get("session_id")
                if joining is not True or provider != "claude":
                    raise ValueError("live_join 无效")
                if not isinstance(sid, str) or not live.SESSION_ID.fullmatch(sid):
                    raise ValueError("会话标识无效")
            if joining is True and not data.get("working_dir"):
                data.pop("working_dir", None)
                data.pop("worktree", None)
            else:
                directory = self.agents[provider].workspace(data.get("working_dir", ""))
                directory.mkdir(parents=True, exist_ok=True)
                # 平台登记的写法留一份：coreman-files 报给平台时要用它，解析后的路径可能对不上。
                data["configured_dir"] = data["working_dir"]
                data["working_dir"] = str(directory)
            if not isinstance(data.get("worktree", False), bool):
                raise ValueError("worktree 必须是布尔值")
            if not isinstance(data.get("worktree_on_demand", False), bool):
                raise ValueError("worktree_on_demand 必须是布尔值")
            # API inputs are rooted; CLI tools retain their original permission semantics.
            for extra in data.get("add_dirs") or []:
                self.agents[provider].workspace(extra)
            if data.get("system_prompt_file"):
                self.agents[provider].workspace(data["system_prompt_file"])
            sid = data.get("session_id", "")
            if sid:
                import re

                if not re.fullmatch(r"[A-Za-z0-9_-]{1,200}", sid):
                    raise ValueError("会话标识无效")
            env = data.get("env_vars") or {}
            if not isinstance(env, dict):
                raise ValueError("env_vars 必须是对象")
            blocked = blocked_env_keys(env)
            if blocked:
                # Only key names: values may carry the bot's secrets.
                raise ValueError(
                    "请求包含运行时控制类环境变量（模型端点、代码加载、凭据或运行时身份），"
                    f"已拒绝执行：{', '.join(blocked)}；请在机器人或技能环境配置中删除"
                )
        return data

    async def attach_memory(self, provider: str, data: dict) -> None:
        """聊天前确保员工的记忆布局（首次会把 Claude 原来的记忆迁过来），Claude 再用
        autoMemoryDirectory 指向它。在换成开发模式 worktree 之前做，各 worktree 共用主目录这份。
        布局异常时不拦聊天，Claude 退回原来的记忆位置。"""
        agent = self.agents[provider]
        try:
            directory = await asyncio.to_thread(agent.ensure_memory_layout, data["working_dir"])
        except (OperationError, OSError) as exc:
            LOG.warning("memory layout unavailable: %s", operation_message(exc))
            return
        if provider != "claude":
            return
        settings = json.loads(data["settings"]) if data.get("settings") else {}
        if not isinstance(settings, dict):
            raise ValueError("settings 必须是 JSON 对象")
        data["settings"] = json.dumps({**settings, "autoMemoryDirectory": str(directory)})

    async def execute(self, command: dict) -> None:
        identity, provider = command["id"], command["provider"]
        frames = FrameBatcher(lambda batch: self.send_frames(identity, batch))
        operation_name = ""
        chat_gen = None
        mirror_turn = None
        prepare = None

        try:
            data = self.validate_command(command)
            if (command["method"], command["path"]) in live.PATHS:
                # 后台阶段的观察与控制：不记在途对话（会话本身已按后台会话计数）。
                await self.execute_live(command, data, frames)
                return
            if (command["method"], command["path"]) == steer.PATH:
                await self.execute_steer(provider, data, frames)
                return
            configured_dir = data.pop("configured_dir", "")
            # 会话状态镜像的要求只给守护进程看，不转给驱动。
            mirror_spec = (
                data.pop("state_mirror", None)
                if command["path"] == "/v1/chat/completions"
                else None
            )
            if command["path"] == "/v1/chat/completions" and "sandbox" in data:
                # 个人助理的一轮：在沙箱里另起驱动（见 assistant_turns），帧与收尾都在里面发。
                await self.assistant.run(identity, provider, data, frames)
                return
            live_join = command["path"] == "/v1/chat/completions" and data.get("live_join") is True
            if live_join:
                # 写进后台阶段的会话：会话已按后台会话占了槽位，这条调用不再另占。
                self.live_calls.add(identity)
            if command["path"] == "/v1/chat/completions" and not live_join:
                await self.attach_memory(provider, data)
            if mirror_spec is not None:
                mirror_turn = self.state_mirror.admit(
                    provider, data.get("working_dir"), data.get("session_id"), mirror_spec
                )
            if mirror_turn is not None:
                # 开轮前先从镜像恢复（本机没有这个会话的原生文件、或比镜像旧），再记下这一轮开始了。
                # 写进后台阶段的进程时不恢复：那个进程正写着本机的文件。
                # 请求在这里被取消时线程还会跑完（可能写下 turn.open）：用 shield 留着它，
                # 收尾时等它做完再排镜像，免得留下没人清的标记。
                prepare = asyncio.get_running_loop().run_in_executor(
                    None,
                    functools.partial(
                        self.state_mirror.prepare,
                        mirror_turn,
                        restore_first=not live_join,
                        has_fallback=bool(data.get("resume_fallback")),
                    ),
                )
                await asyncio.shield(prepare)
            if command["path"] == "/v1/chat/completions" and data.get("working_dir"):
                touch_marker(data["working_dir"])
            if command["path"] == "/v1/chat/completions" and data.get("working_dir"):
                # 临时区与工具缓存放在工作目录之外（见 scratch）；换成 worktree 之前算，各会话共用。
                try:
                    data["env_vars"] = {
                        **(data.get("env_vars") or {}),
                        **scratch.turn_env(
                            self.data_dir,
                            self.agents[provider].workspace(data["working_dir"]),
                            configured_dir,
                            provider,
                        ),
                    }
                except OSError as exc:
                    LOG.warning("scratch directory unavailable: %s", type(exc).__name__)
            on_demand = data.pop("worktree_on_demand", False)
            if command["path"] == "/v1/chat/completions" and data.pop("worktree", False):
                # 开发模式：工作目录是 Git 仓库时换成本会话的 worktree（建时要拉远端，放线程里）。
                self.worktree_sessions[identity] = data.get("session_id", "")
                try:
                    data["working_dir"] = str(
                        await asyncio.to_thread(
                            worktree.ensure,
                            Path(data["working_dir"]),
                            data.get("session_id", ""),
                            str((data.get("env_vars") or {}).get(worktree.GROUP_ENV, "")),
                            self.busy_sessions,
                            on_demand,
                        )
                    )
                except OperationError as exc:
                    raise WorkspacePrepareFailed(operation_message(exc)) from exc
                if data.get("session_id"):
                    # 多仓库工作区、定时任务：会话留在工作目录，要改仓库再用 coreman-worktree 建。
                    data["env_vars"] = {
                        **(data.get("env_vars") or {}),
                        worktree.SESSION_ENV: data["session_id"],
                        worktree.BUSY_ENV: str(self.socket_dir / "busy.sock"),
                    }
            env = data.get("env_vars") or {}
            self.task_info[identity] = {
                "request_id": identity,
                "provider": provider,
                "bot_key": env.get("COREMAN_BOT_KEY") or env.get("BOT_KEY", ""),
                "user": env.get("COREMAN_USER_LOGIN") or env.get("BOT_USER_LOGIN", ""),
                "chat_id": env.get("COREMAN_CHAT_ID", ""),
                "chat_type": env.get("COREMAN_CHAT_TYPE", ""),
                "started_at": time.time(),
                "working_dir": data.get("working_dir", ""),
            }
            gen = self.driver_gen[provider]
            if command["path"] == "/v1/chat/completions":
                # 会话在旧驱动上处于后台阶段时，新消息要写进那个进程，不能在新驱动上另起一个。
                gen = await self.driver_gen_for(provider, data.get("session_id", ""))
                self.task_info[identity]["session_id"] = data.get("session_id", "")
                chat_gen = gen
            if command["path"] != "/":
                # 经驱动的请求记下驱动代次：换席位后旧驱动等这些请求结束才停。
                self.task_info[identity]["driver_gen"] = gen
            if command["path"] == "/":
                operation_name = str(data.get("type"))[:40]
                self.operations.add(identity)
                if data.get("type") in {"status", "ping"}:
                    self.task_info.pop(identity, None)
                cancelled = threading.Event()
                token = COMMAND_CANCEL.set(cancelled)
                operation = asyncio.create_task(
                    asyncio.to_thread(self.agents[provider].dispatch, data)
                )
                try:
                    result = await asyncio.shield(operation)
                except asyncio.CancelledError:
                    cancelled.set()
                    # Cancel Git process groups before releasing the operation lock.
                    with contextlib.suppress(Exception):
                        await asyncio.wait_for(asyncio.shield(operation), timeout=5)
                    raise
                except OperationError as exc:
                    # Fixed prompts only (at most an exit code, HTTP status or count), never
                    # command output or credentials: safe to log and to hand back. Older
                    # platforms read any unsuccessful result as a failed operation.
                    message = operation_message(exc)
                    LOG.warning("Operation %s failed: %s", operation_name, message)
                    result = {"success": False, "code": "operation_failed", "message": message}
                finally:
                    COMMAND_CANCEL.reset(token)
                await frames.add(json.dumps(result).encode(), status_code=200)
            else:
                async with httpx.AsyncClient(
                    transport=httpx.AsyncHTTPTransport(uds=str(self.socket_path(provider, gen))),
                    base_url="http://runtime",
                    timeout=httpx.Timeout(120, connect=10),
                ) as local:
                    async with local.stream(
                        command["method"],
                        command["path"],
                        json=data if command["method"] == "POST" else None,
                    ) as response:
                        await frames.add(
                            status_code=response.status_code,
                            content_type=response.headers.get("content-type", "application/json"),
                        )
                        if (
                            command["path"] == "/v1/chat/completions"
                            and data.get("stream")
                            and response.status_code == 200
                        ):
                            seat = self.driver_seats.get(
                                (provider, gen), self.seats.active(provider)
                            )
                            runtime: dict = {"seat_id": seat}
                            if mirror_turn is not None and mirror_turn.marked:
                                # 告诉平台：这一轮结束后会把会话状态镜像到工作目录。
                                runtime["state_mirror"] = True
                            await frames.add(
                                (
                                    "data: "
                                    + json.dumps({"x_runtime": runtime, "choices": []})
                                    + "\n\n"
                                ).encode()
                            )
                        async for part in response.aiter_bytes():
                            await frames.add(part)
            await frames.finish()
        except asyncio.CancelledError:
            # Closing the local stream reaches the Go driver's disconnect watcher.
            frames.discard()
            raise
        except AssistantOnlyRefused as exc:
            LOG.warning("Request refused on an assistant-only node: %s", command["path"][:40])
            body = {"error": {"code": exc.code, "message": "本节点只运行沙箱里的个人助理轮次"}}
            with contextlib.suppress(Exception):
                await frames.add(
                    json.dumps(body, ensure_ascii=False).encode(),
                    status_code=403,
                    content_type="application/json",
                )
                await frames.finish()
        except WorkspacePrepareFailed as exc:
            # The turn never started: answer with the reason instead of a broken call, so the
            # platform does not report a lost connection and retry the same failure.
            LOG.warning("Session worktree could not be prepared: %s", exc)
            body = {"error": {"code": "workspace_prepare_failed", "message": str(exc)}}
            with contextlib.suppress(Exception):
                await frames.add(
                    json.dumps(body, ensure_ascii=False).encode(),
                    status_code=500,
                    content_type="application/json",
                )
                await frames.finish()
        except Exception as exc:
            # Other exception types may carry paths or response text: log the type only.
            reason = type(exc).__name__
            if isinstance(exc, OperationError):
                reason += ": " + operation_message(exc)
            if operation_name:
                reason = f"{operation_name}: {reason}"
            LOG.warning("Request failed: %s", reason)
            with contextlib.suppress(Exception):
                await frames.finish(error="execution_failed")
        finally:
            self.operations.discard(identity)
            if mirror_turn is not None:
                # 响应已经发完（或这一轮已失败、被取消）：排队镜像，不等它。准备步骤还在线程里
                # 跑时（取消得早）等它跑完再排，这样 finish 看到的 marked 是最终值。
                if prepare is not None and not prepare.done():
                    prepare.add_done_callback(
                        lambda _done, turn=mirror_turn: self.state_mirror.finish(turn)
                    )
                else:
                    self.state_mirror.finish(mirror_turn)
            self.task_info.pop(identity, None)
            self.live_calls.discard(identity)
            self.worktree_sessions.pop(identity, None)
            if provider == "claude" and chat_gen is not None:
                # 这轮可能让会话进入了后台阶段：这代驱动要等下一次读到会话表后才能回收。
                self.live_table.call_ended[chat_gen] = time.monotonic()
            self.slots_freed.set()
            if self.retired:
                self.reap_retired()

    async def execute_live(self, command: dict, data: dict, frames: FrameBatcher) -> None:
        """/live/*：列表由守护进程合并各代驱动的结果，其余按会话所在的驱动原样转发、流式回传。"""
        if command["path"] == "/live/list":
            await self.refresh_live(force=True)
            sessions = [
                item
                for gen in sorted(self.live_table.sessions)
                for item in self.live_table.sessions[gen]
            ]
            await frames.add(
                json.dumps({"sessions": sessions}, ensure_ascii=False).encode(),
                status_code=200,
                content_type="application/json",
            )
            await frames.finish()
            return
        gen = await self.driver_gen_for("claude", data["session_id"])
        # attach 可以连几个小时：驱动每 20 秒发一行保活，120 秒读超时只拦真断了的连接。
        async with httpx.AsyncClient(
            transport=httpx.AsyncHTTPTransport(uds=str(self.socket_path("claude", gen))),
            base_url="http://runtime",
            timeout=httpx.Timeout(120, connect=10),
        ) as local:
            async with local.stream(command["method"], command["path"], json=data) as response:
                await frames.add(
                    status_code=response.status_code,
                    content_type=response.headers.get("content-type", "application/json"),
                )
                async for part in response.aiter_bytes():
                    await frames.add(part)
        await frames.finish()

    async def execute_steer(self, provider: str, data: dict, frames: FrameBatcher) -> None:
        """给会话正在跑的那一轮补一句话。那一轮可能还在换代前的旧驱动上，按它登记的代次转发；
        个人助理的一轮在自己的沙箱里。本机没有这个会话在跑的一轮就回 404，这句话留给下一轮。"""
        gen = next(
            (
                info["driver_gen"]
                for info in list(self.task_info.values())
                if info.get("provider") == provider
                and info.get("session_id") == data["session_id"]
                and "driver_gen" in info
            ),
            None,
        )
        socket = (
            self.assistant.sockets.get((provider, data["session_id"]))
            if gen is None
            else str(self.socket_path(provider, gen))
        )
        if socket is None:
            await frames.add(status_code=404, content_type="application/json")
            await frames.finish()
            return
        async with httpx.AsyncClient(
            transport=httpx.AsyncHTTPTransport(uds=socket),
            base_url="http://runtime",
            timeout=steer.TIMEOUT,
        ) as local:
            response = await local.post(steer.PATH[1], json=data)
        await frames.add(
            response.content,
            status_code=response.status_code,
            content_type=response.headers.get("content-type", "application/json"),
        )
        await frames.finish()

    async def driver_gen_for(self, provider: str, session_id: str) -> int:
        """会话该走哪代驱动：在某代驱动上处于后台阶段就走那代，否则走当前这代。"""
        current = self.driver_gen[provider]
        if provider != "claude" or not session_id:
            return current
        if any(p == "claude" for p, _, _ in list(self.retired)):
            # 换代期间旧驱动上可能刚有会话进入后台阶段，缓存不够新。
            await self.refresh_live(force=True)
        gen = self.live_table.gen_of(session_id)
        return current if gen is None else gen

    def live_gens(self) -> list[int]:
        """还在跑的 claude 驱动代次：当前这代和还没回收的旧驱动。"""
        gens = [
            gen
            for p, gen, process in list(self.retired)
            if p == "claude" and process.poll() is None
        ]
        process = self.drivers.get("claude")
        if process is not None and process.poll() is None:
            gens.append(self.driver_gen["claude"])
        return gens

    async def fetch_live(self, gen: int) -> list[dict]:
        async with httpx.AsyncClient(
            transport=httpx.AsyncHTTPTransport(uds=str(self.socket_path("claude", gen))),
            base_url="http://runtime",
            timeout=live.LIST_TIMEOUT,
        ) as client:
            response = await client.get("/live/list")
        if response.status_code == 404:
            # 还没有后台阶段的旧驱动。
            return []
        response.raise_for_status()
        return live.parse_sessions(response.json())

    async def refresh_live(self, *, force: bool = False) -> None:
        """读各代 claude 驱动的后台阶段会话（缓存 LIST_TTL 秒）。读不到按没有处理，不抛错。"""
        table = self.live_table
        before = self.occupied_slots()
        async with table.lock:
            if not force and time.monotonic() - table.checked < live.LIST_TTL:
                return
            gens = self.live_gens()
            for gen in [g for g in table.sessions if g not in gens]:
                # 进程已经退出：它手上的后台会话都没了。
                table.sessions.pop(gen, None)
            for gen in gens:
                started = time.monotonic()
                try:
                    sessions = await self.fetch_live(gen)
                except (httpx.HTTPError, OSError, ValueError) as exc:
                    failures = table.failures.get(gen, 0) + 1
                    table.failures[gen] = failures
                    if failures == 1:
                        LOG.warning("claude driver live list unavailable: %s", type(exc).__name__)
                    if failures < live.FAILURE_LIMIT:
                        continue
                    sessions = []
                else:
                    table.failures.pop(gen, None)
                table.sessions[gen] = sessions
                table.fetched[gen] = started
            table.checked = time.monotonic()
        if self.occupied_slots() < before:
            self.slots_freed.set()
        if self.retired:
            self.reap_retired()

    def occupied_slots(self) -> int:
        """占用的槽位：在跑的调用（/live/* 与 live_join 不算）加上后台阶段会话，每会话一个。"""
        calls = [
            k for k, t in list(self.tasks.items()) if not t.done() and k not in self.live_calls
        ]
        # 普通对话恰好续的是后台阶段的会话：已按调用计过，会话不再重复计。
        held = {
            info.get("session_id")
            for identity, info in list(self.task_info.items())
            if identity not in self.live_calls
            and info.get("provider") == "claude"
            and info.get("session_id")
        }
        return len(calls) + len([s for s in self.live_table.ids() if s not in held])

    @property
    def max_concurrent(self) -> int:
        return int(self.config.get("max_concurrent", 10))

    @property
    def git_hosts(self) -> list[str]:
        """Hosts the Agent may use for Git; changed in config.json, applied on restart."""
        return list(self.config.get("git_hosts", ["github.com"]))

    async def pause(self, seconds: float) -> None:
        with contextlib.suppress(TimeoutError, asyncio.TimeoutError):
            await asyncio.wait_for(self.stopping.wait(), timeout=seconds)

    def write_state(self, online: bool, *, force: bool = False) -> bool:
        """Local status for the service installer: on change, otherwise at most every 10 s.

        The first successful contact after start always writes (the state changes), which
        the installer compares against the service start time.

        Returns whether the file is up to date. A failed write (disk full) is only logged:
        nothing but the installer reads the file, so work and heartbeats go on.
        """
        clock = time.monotonic()
        if (
            not force
            and online == self.state_online
            and clock - self.state_written < STATE_WRITE_SECONDS
        ):
            return True
        try:
            atomic_write(
                self.data_dir / "state.json",
                json.dumps(
                    {
                        "online": online,
                        "updated_at": time.time(),
                        "node_id": self.config["node_id"],
                        # 安装器据此知道本进程会在空闲时让位（--activate）。
                        "idle_switch": True,
                        "leaving": self.leaving,
                    }
                ),
            )
        except OSError as exc:
            if not self.state_failing:
                self.state_failing = True
                LOG.warning("State file not written: %s", type(exc).__name__)
            return False
        self.state_failing = False
        self.state_online, self.state_written = online, clock
        return True

    def switch_requested(self) -> bool:
        """后台进程正等着切换到准备好的版本（见 install_service.wait_to_switch）。"""
        return lock_held(self.data_dir / SWITCH_LOCK)

    def ensure_switch_waiter(self) -> None:
        """安排过切换、等它的后台进程却不在了（机器重启过，或它意外退出）：补起一个。"""
        if not pending_path(self.data_dir).exists() or self.switch_requested():
            return
        release = read_prepared(self.data_dir)
        if release is None:
            return
        try:
            install_service.spawn_waiter(
                self.config_path, release, install_service.manager_of(self.config)
            )
        except (OSError, subprocess.SubprocessError) as exc:
            LOG.warning("Release switch waiter not started: %s", type(exc).__name__)

    async def leave_for_switch(self) -> bool:
        """有人等着切换版本且手上没有任何工作时返回 True，随后主循环退出。

        只在两次领取之间调用：此时没有未返回的长轮询，不会有刚领到的调用被丢下。
        """
        if (
            not self.switch_requested()
            or any(not task.done() for task in self.tasks.values())
            # 正在准备另一个版本：等它做完，免得停下来之后还要等。
            or lock_held(self.data_dir / "install.lock")
        ):
            return False
        # 刚结束的一轮可能留下了后台阶段的会话，重新读一次再判断。
        await self.refresh_live(force=True)
        if (
            any(not task.done() for task in self.tasks.values())
            or self.late_polls
            or self.occupied_slots()
            # 这一次没读到会话表：刚结束的一轮留没留下后台任务还不知道，等读到再说。
            or any(self.live_table.holds(gen) for gen in self.live_gens())
            or self.state_mirror.busy()
            or (self.direct is not None and self.direct.busy())
            or not self.switch_requested()
        ):
            return False
        self.leaving = True
        if not self.write_state(False, force=True):
            # 等着切换的进程只认这条记录：没写进去就退出，它不会来换版本。
            self.leaving = False
            return False
        LOG.info("Idle: exiting so the installer can switch releases")
        return True

    def heartbeat_body(self) -> dict:
        return {
            **self.capabilities,
            "version": __version__,
            "protocol": PROTOCOL_VERSION,
            "service_status": self.config.get("service_status", "foreground"),
            # Shown in the console so an overloaded node is visible before calls time out.
            "max_concurrent": self.max_concurrent,
            # 后台阶段的会话各占一个槽位，一并算进去。
            "active_calls": self.occupied_slots(),
            # claude 各代驱动上处于后台阶段的会话；平台据此认定哪些后台会话已丢失。
            "live_sessions": self.live_table.ids(),
            # Read-only in the console, so a rejected Git source can be explained there.
            "git_hosts": self.git_hosts,
            # Which proxy the CLIs inherit, so the console can warn when there is none.
            "proxy": self.proxy_state(),
            "root_edit_supported": True,
            "root_change_result": self.config.get("root_change_result"),
            # 上一次安排的版本切换：在等、已切换、失败或到期；平台据此通知管理员。
            "release_switch": switch_report(self.data_dir),
            # 同一台机器上的节点靠这两项区分系统用户（个人助理的助理池准入用）。
            "machine": self.machine,
            "uid": os.getuid(),
        }

    def add_backends(self, backends: object) -> None:
        """服务端为节点补建的 relay（注册后才装的后端）记进 config；下一轮发现时启用。"""
        if not isinstance(backends, dict):
            return
        added = {
            provider: {"relay_id": str(item["relay_id"])}
            for provider, item in backends.items()
            if provider in PROVIDERS
            and provider not in self.config["backends"]
            and isinstance(item, dict)
            and item.get("relay_id")
        }
        if added:
            previous = self.config["backends"]
            self.config["backends"] = {**previous, **added}
            try:
                self.save()
            except OSError as exc:
                # 没落盘就当没收到，下一次心跳再记。
                self.config["backends"] = previous
                LOG.warning("Added backends not saved: %s", type(exc).__name__)

    def apply_probe_models(self, models: object) -> None:
        """服务端给的健康检查模型（模型目录的默认模型）；旧服务端不下发时沿用驱动发现的第一个。"""
        if not isinstance(models, dict):
            for agent in self.agents.values():
                if getattr(agent, "probe_model", "") is None:
                    agent.probe_model = ""
            return
        for provider, agent in self.agents.items():
            model = models.get(provider)
            agent.probe_model = model if isinstance(model, str) else ""

    def apply_model_activity(self, activity: object) -> None:
        if not isinstance(activity, dict):
            return
        from datetime import datetime

        for provider, value in activity.items():
            agent = self.agents.get(provider)
            if (
                agent is None
                or not isinstance(value, dict)
                or value.get("seat_id") != self.seats.active(provider)
            ):
                continue
            try:
                checked = datetime.fromisoformat(
                    str(value.get("observed_at")).replace("Z", "+00:00")
                ).timestamp()
            except (ValueError, TypeError):
                continue
            if checked <= time.time() + 30:
                agent.last_model_check = max(getattr(agent, "last_model_check", 0), checked)

    async def heartbeat_loop(self) -> None:
        while not self.stopping.is_set():
            delay = HEARTBEAT_SECONDS
            await self.refresh_live()
            try:
                result = await self.api("/api/runtime/heartbeat", self.heartbeat_body())
                self.apply_root_change(result.get("root_change"))
                self.add_backends(result.get("backends"))
                self.apply_probe_models(result.get("probe_models"))
                self.apply_model_activity(result.get("model_activity"))
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code in REJECTED_STATUSES:
                    delay = REJECTED_BACKOFF_MAX
                elif database_unavailable(exc.response):
                    # 库一恢复就补上心跳：平台按心跳判节点在不在线。
                    delay = DB_OUTAGE_RETRY_SECONDS
            except (httpx.HTTPError, KeyError, ValueError):
                pass
            else:
                # A long poll can outlast the installer's freshness check; heartbeats keep it fresh.
                self.write_state(True)
            await self.pause(delay)

    async def send_frames(self, identity: str, frames: list[dict]) -> None:
        path = f"/api/runtime/calls/{identity}/frames"
        if self.server_protocol >= 2:
            try:
                for start in range(0, len(frames), MAX_BATCH_FRAMES):
                    batch = frames[start : start + MAX_BATCH_FRAMES]
                    await self.api(path, {"frames": batch}, retry=True)
                return
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code != 422:
                    raise
                # An older API replica during a rolling upgrade: resend frame by frame.
                self.server_protocol = 1
        for frame in frames:
            await self.api(path, frame, retry=True)

    async def poll_once(self) -> dict | None:
        """One claim round; None when a wait with no free slots was interrupted."""
        self.tasks = {k: t for k, t in self.tasks.items() if not t.done()}
        self.cancel_requested.intersection_update(self.tasks)
        self.live_calls.intersection_update(self.tasks)
        await self.refresh_live()
        abandoned = set(self.abandoned)
        slots = max(0, self.max_concurrent - self.occupied_slots())
        body = {
            "running": [k for k in self.tasks if k not in self.cancel_requested],
            "abandoned": list(abandoned),
            "slots": min(slots, MAX_POLL_SLOTS),
            "wait": SWITCH_POLL_WAIT_SECONDS if self.switch_requested() else POLL_WAIT_SECONDS,
        }
        self.slots_freed.clear()
        request = asyncio.ensure_future(
            self.api("/api/runtime/poll", body, budget=POLL_WAIT_SECONDS + 15)
        )
        watchers = [asyncio.ensure_future(self.stopping.wait())]
        if slots == 0:
            watchers.append(asyncio.ensure_future(self.slots_freed.wait()))
        try:
            await asyncio.wait({request, *watchers}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for watcher in watchers:
                watcher.cancel()
        if not request.done() and slots == 0:
            # 槽位空出来了：马上按新的槽位数再领一轮。这一轮不能丢——平台在 0 个槽位时也会领
            # 不占槽位的调用（/live/*、live_join），领了就已记为在跑，所以让它在后台跑完照常处理。
            late = asyncio.ensure_future(self.finish_late_poll(request, abandoned))
            self.late_polls.add(late)
            late.add_done_callback(self.late_polls.discard)
            return None
        # With free slots the round is always finished, so claimed commands are never lost.
        result = await request
        return await self.accept_poll(result, abandoned)

    async def finish_late_poll(self, request: asyncio.Future, abandoned: set[str]) -> None:
        """等被新一轮顶替的长轮询返回，执行它已经领到的调用；失败由下一轮轮询照常处理。"""
        try:
            result = await request
            await self.accept_poll(result, abandoned)
        except (httpx.HTTPError, KeyError, ValueError) as exc:
            LOG.warning("Superseded control poll failed: %s", type(exc).__name__)

    async def accept_poll(self, result: dict, abandoned: set[str]) -> dict:
        """处理一轮领取的结果：续上控制租约，取消平台已收尾的调用，启动领到的调用。"""
        self.server_protocol = int(result.get("protocol") or 1)
        last_success, self.control_ok_at = self.control_ok_at, time.monotonic()
        self.control_deadline = self.control_ok_at + CONTROL_LEASE_SECONDS
        if self.poll_failing_since is not None or self.lease_lost:
            LOG.warning(
                "Control poll recovered: %.0fs since the previous successful poll (last error: %s)",
                time.monotonic() - last_success,
                self.poll_error or "poll pending",
            )
        self.poll_failing_since, self.poll_error, self.lease_lost = None, "", False
        self.write_state(True)
        self.abandoned.difference_update(abandoned)
        for identity in result["cancelled"]:
            if identity in self.tasks:
                self.cancel_requested.add(identity)
                self.tasks[identity].cancel()
        if self.stopping.is_set():
            # Shutting down: hand claimed commands straight back instead of starting them.
            self.abandoned.update(command["id"] for command in result["commands"])
            if self.abandoned:
                with contextlib.suppress(httpx.HTTPError, KeyError, ValueError):
                    await self.api(
                        "/api/runtime/poll", {"abandoned": list(self.abandoned), "slots": 0}
                    )
            return result
        for command in result["commands"]:
            if (command.get("method"), command.get("path")) in live.PATHS | {steer.PATH}:
                self.live_calls.add(command["id"])
            self.tasks[command["id"]] = asyncio.create_task(self.execute(command))
        return result

    def note_poll_failure(self, reason: str) -> None:
        """记下轮询失败的原因：只在连续失败的第一次写日志，恢复时再写一条。"""
        if self.poll_failing_since is None:
            self.poll_failing_since = time.monotonic()
            LOG.warning("Control poll failed: %s", reason)
        self.poll_error = reason

    def hold_control_lease(self) -> None:
        """平台在、只是库暂时不可用：在跑的调用先不取消，从上次轮询成功起最多保留
        CONTROL_DB_OUTAGE_SECONDS（平台那边的消费者同样在等库恢复）。"""
        self.control_deadline = max(
            self.control_deadline, self.control_ok_at + CONTROL_DB_OUTAGE_SECONDS
        )

    def start_leftover_cleanup(self) -> None:
        """普通实例每次启动清一次助理的残留（prepare 拿到数据目录锁后立即调用），在后台线程里做。"""
        if not self.assistant_only:
            # 从助理专用实例改回普通实例的节点：本轮目录里可能还有没传上去的明文转录，回收站里
            # 可能还有没删完的助理工作目录。
            threading.Thread(target=self.clear_assistant_leftovers, daemon=True).start()

    def start_assistant(self) -> None:
        if not self.assistant_only:
            return
        try:
            self.assistant.start()
        except Exception as exc:  # noqa: BLE001 助理侧起不来，普通轮次照常
            LOG.warning("Assistant sandbox start failed: %s", type(exc).__name__)

    def clear_assistant_leftovers(self) -> None:
        """普通实例启动时删掉助理的本轮目录，再清掉回收站里助理专用实例留下的条目（都不跟随链接）。
        在线程里跑，失败只记一笔。"""
        try:
            turns = self.assistant.turns_dir
            if turns.is_symlink():
                turns.unlink()
            elif turns.is_dir():
                LOG.warning("Removing assistant turn leftovers")
                remove_tree(turns)
        except Exception as exc:  # noqa: BLE001 清不掉不能影响普通轮次
            LOG.warning("Assistant leftovers cleanup failed: %s", type(exc).__name__)
        try:
            self.clear_removed_workspaces()
        except Exception as exc:  # noqa: BLE001
            LOG.warning("Assistant trash cleanup failed: %s", type(exc).__name__)

    def clear_removed_workspaces(self) -> None:
        """普通实例只删回收站里 Workspace.remove 写进去的条目（名字是 32 位小写十六进制）。

        普通实例上 `.coreman-trash` 不是保留名，可能就是某个员工的工作目录：不改它的权限、不建它、
        带所有权标记就整个不碰、其中名字对不上的东西不碰。它是链接（或不是目录）时也不碰——
        那可能是用户自己的链接，不能当守护进程的东西去删。
        """
        root = Path(str(self.config.get("workspace_root") or ""))
        if not root.is_absolute():
            return
        trash = root / TRASH_DIR
        try:
            if not stat.S_ISDIR(os.lstat(trash).st_mode):
                return
        except FileNotFoundError:
            return
        if os.path.lexists(trash / MARKER):
            return
        with os.scandir(trash) as entries:
            found = [e for e in entries if TRASH_ENTRY_NAME.fullmatch(e.name)]
        for entry in found:
            try:
                if entry.is_dir(follow_symlinks=False):
                    remove_tree(Path(entry.path))
                else:
                    os.unlink(entry.path)
            except OSError as exc:
                LOG.warning("Assistant trash entry failed: %s", type(exc).__name__)

    async def stop_assistant(self) -> None:
        try:
            await self.assistant.stop()
        except Exception as exc:  # noqa: BLE001 不能挡住后面停驱动的收尾
            LOG.warning("Assistant sandbox stop failed: %s", type(exc).__name__)

    async def cancel_all(self) -> None:
        current, self.tasks = self.tasks, {}
        for task in current.values():
            task.cancel()
        await asyncio.gather(*current.values(), return_exceptions=True)

    async def hand_back(self, calls: set[str]) -> None:
        """把不做了的调用交还给平台；这一问又领到的（不占槽位的照领）也一起交还。"""
        while calls:
            result = await self.api("/api/runtime/poll", {"abandoned": sorted(calls), "slots": 0})
            calls = {command["id"] for command in result["commands"]}

    async def stop_work(self) -> None:
        """关停时停下所有工作：取消在跑的请求，然后助理侧的收尾与普通驱动的终止同时进行——
        助理侧等多久（或失败）都不推迟、不跳过普通驱动的终止。"""
        calls = {identity for identity, task in self.tasks.items() if not task.done()}
        operations = self.operations & calls
        await self.cancel_all()
        if operations:
            # 告诉平台这些操作不做了：不说的话平台要等到超时（打包、导出最多十几分钟）才知道。
            with contextlib.suppress(Exception):
                await asyncio.wait_for(self.hand_back(operations), 5)
        assistant = asyncio.ensure_future(self.stop_assistant())
        try:
            if hasattr(self, "discovery_task"):
                self.discovery_task.cancel()
                await asyncio.gather(self.discovery_task, return_exceptions=True)
            for agent in self.agents.values():
                agent.stop.set()
            for proc in [*self.drivers.values(), *(p for _, _, p in self.retired)]:
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        await asyncio.to_thread(proc.wait, timeout=15)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        await asyncio.to_thread(proc.wait)
        finally:
            await assistant
        if calls - operations:
            # 其余的（正在答的对话等）同样告诉平台，不说的话要等到流静默超时。驱动退出前会先停掉
            # 自己起的 CLI，所以到这里才说：不能平台已经报了中断，本机还在改文件。
            with contextlib.suppress(Exception):
                await asyncio.wait_for(self.hand_back(calls - operations), 5)

    async def run(self) -> None:
        self.prepare()
        async with httpx.AsyncClient(
            base_url=self.config["api_url"],
            timeout=15,
            follow_redirects=False,
            trust_env=False,
            verify=self.tls_context or True,
            proxy=self.config.get("control_proxy") or None,
            headers={
                "X-Runtime-ID": self.config["node_id"],
                "Authorization": "Bearer " + self.config["node_token"],
            },
        ) as client:
            self.http = client
            await self.enroll()
            await self.discover()
            self.start_assistant()
            await self.serve_busy()
            if self.dev_preview is not None:
                self.dev_preview.start()
            next_discovery = time.monotonic() + 60
            next_waiter_check = time.monotonic()
            self.control_ok_at = time.monotonic()
            self.control_deadline = self.control_ok_at + CONTROL_LEASE_SECONDS
            lease_watch = asyncio.create_task(self.watch_control_lease())
            beats = asyncio.create_task(self.heartbeat_loop())
            rejected_backoff = 0.0
            try:
                while not self.stopping.is_set():
                    if await self.leave_for_switch():
                        break
                    if time.monotonic() >= next_waiter_check:
                        await asyncio.to_thread(self.ensure_switch_waiter)
                        next_waiter_check = time.monotonic() + 60
                    if time.monotonic() >= next_discovery:
                        # Run probes separately so cancellation remains responsive.
                        if not hasattr(self, "discovery_task") or self.discovery_task.done():
                            self.discovery_task = asyncio.create_task(self.discover())
                        next_discovery = time.monotonic() + 60
                    try:
                        result = await self.poll_once()
                    except httpx.HTTPStatusError as exc:
                        self.note_poll_failure(f"HTTP {exc.response.status_code}")
                        if database_unavailable(exc.response):
                            self.hold_control_lease()
                        # The independent lease watchdog owns cancellation.
                        if exc.response.status_code in REJECTED_STATUSES:
                            rejected_backoff = min(
                                max(rejected_backoff * 2, 2.0), REJECTED_BACKOFF_MAX
                            )
                            await self.pause(rejected_backoff)
                        else:
                            await self.pause(2)
                        continue
                    except (httpx.HTTPError, KeyError, ValueError) as exc:
                        self.note_poll_failure(type(exc).__name__)
                        await self.pause(2)
                        continue
                    rejected_backoff = 0.0
                    if result is not None and int(result.get("protocol") or 1) < 2:
                        # An API without long polling answers at once: keep the old cadence.
                        await self.pause(LEGACY_POLL_INTERVAL)
            finally:
                # 不管为什么退出，从这里起领到的调用都只交还、不再开始。
                self.stopping.set()
                for watcher in (beats, lease_watch):
                    watcher.cancel()
                await asyncio.gather(beats, lease_watch, return_exceptions=True)
                self.write_state(False, force=True)
                # 先停工作再等被顶替的长轮询：它最长要等一个轮询周期，服务管理器可能先强杀本进程。
                await self.stop_work()
                # 它可能已经领到调用：等它返回，按关停交还（见 accept_poll）。
                await asyncio.gather(*self.late_polls, return_exceptions=True)
                # 它返回时又记了一次在线。
                self.write_state(False, force=True)
                if self.dev_preview is not None:
                    self.dev_preview.stop()
                self.log_rotator.stop()
                if self.busy_server is not None:
                    self.busy_server.close()
                (self.socket_dir / "busy.sock").unlink(missing_ok=True)
                for provider in PROVIDERS:
                    self.socket_path(provider).unlink(missing_ok=True)
                for provider, gen, _ in self.retired:
                    self.socket_path(provider, gen).unlink(missing_ok=True)


def main() -> None:
    parser = argparse.ArgumentParser(description="CoreMan Runtime Daemon")
    parser.add_argument("--config", type=Path, required=True)
    args = parser.parse_args()
    data_dir = args.config.parent
    configure_logging(data_dir)
    daemon = Daemon(args.config)
    service_log = appended_stderr_file(data_dir / "service.log")
    if service_log:
        # launchd and the chroot supervisor append stderr here for the service's lifetime.
        rotate_copytruncate(service_log)
        daemon.log_rotator.watch(service_log)

    async def start():
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, daemon.stopping.set)
        await daemon.run()

    try:
        asyncio.run(start())
    except FatalConfigError as exc:
        LOG.error("%s", exc)
        record_fatal(data_dir, str(exc))
        raise SystemExit(fatal_exit_status(daemon.config.get("service_status", ""))) from None
    except Exception:
        LOG.exception("Runtime stopped unexpectedly")
        raise SystemExit(1) from None
    if daemon.leaving:
        raise SystemExit(EXIT_SWITCH)


if __name__ == "__main__":
    main()
