"""平台读 GitHub 用的令牌：一条固定的只读令牌，或者按仓库现取的短期令牌。

- `WORK_TASK_GITHUB_CREDENTIAL_HELPER`：一条命令，按 git 凭据助手的格式取令牌
  （https://git-scm.com/docs/gitcredentials）。命令后面加上 `get` 运行，标准输入给 `protocol`、
  `host`、`path`（`owner/name.git`），从标准输出读 `password`、`password_expiry_utc`。适合令牌由别的
  系统按仓库发、很快过期的部署。命令不经 shell 运行。
- `WORK_TASK_GITHUB_TOKEN`：一条固定的令牌，所有仓库共用。两个都配时用上面那个。

命令正常结束、没给 `password`：这个仓库没有令牌可用，按没有权限算。命令出错、超时：这次没取到，
过一会儿再来（`Unavailable`）。取到的令牌只留在内存里，不进日志。
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import shlex
import signal
import time
from dataclasses import dataclass, field

from coreman.core.logging import get_logger

log = get_logger(__name__)

TIMEOUT = 15.0
# 离到期不到这么久就换新的。
MARGIN = 300.0
# 没说什么时候到期的、这个仓库没有令牌的，留这么久。
KEEP = 300.0
# 出错了隔这么久再运行，免得一直打发令牌的系统。
RETRY = 30.0


@dataclass(frozen=True)
class Helper:
    command: tuple[str, ...]


Token = str | Helper


class Unavailable(Exception):
    """命令出错、超时：不等于没有令牌，过一会儿再取。"""


@dataclass(frozen=True)
class _Kept:
    value: str | None = field(repr=False)
    until: float
    failed: bool = False


_kept: dict[tuple[Helper, str], _Kept] = {}
_running: dict[tuple[Helper, str], asyncio.Task[_Kept]] = {}


def configured() -> Token | None:
    """部署配的令牌；都没配、读不到配置（如测试环境）返回 None。"""
    try:
        from coreman.core.config import get_settings

        settings = get_settings()
        command = shlex.split(settings.work_task_github_credential_helper)
        secret = settings.work_task_github_token
    except Exception:  # noqa: BLE001 拿不到配置就当没配
        return None
    if command:
        return Helper(tuple(command))
    return (secret.get_secret_value() or None) if secret else None


def _repo(path: str) -> str:
    """`/repos/<组织>/<仓库>/…` 里的 `<组织>/<仓库>`（小写）；不是某个仓库的返回空。"""
    parts = path.partition("?")[0].split("/")
    return "/".join(parts[2:4]).lower() if parts[:2] == ["", "repos"] and len(parts) > 3 else ""


async def value(token: Token | None, path: str) -> str | None:
    """读 `path`（`/repos/<组织>/<仓库>/…`）用的令牌；没有返回 None，这次没取到抛 `Unavailable`。"""
    if not isinstance(token, Helper):
        return token
    repo = _repo(path)
    if not repo:
        return None
    key = (token, repo)
    kept = _kept.get(key)
    if kept is None or kept.until <= time.time():
        # 同时要同一个仓库的只运行一次；一个不等了（取消），不影响其余的。
        task = _running.get(key)
        if task is None or task.done() or task.get_loop() is not asyncio.get_running_loop():
            task = _running[key] = asyncio.create_task(_fetch(token, repo))
        kept = _kept[key] = await asyncio.shield(task)
        if _running.get(key) is task:
            del _running[key]
    if kept.failed:
        raise Unavailable("credential helper failed")
    return kept.value


def forget(token: Token | None, path: str) -> None:
    """GitHub 说这条令牌失效了：下次重新取。"""
    if isinstance(token, Helper):
        _kept.pop((token, _repo(path)), None)


async def _fetch(helper: Helper, repo: str) -> _Kept:
    now = time.time()
    try:
        out = await _run(helper, f"protocol=https\nhost=github.com\npath={repo}.git\n\n")
    except (OSError, TimeoutError, Unavailable) as exc:
        log.warning("github_credential_helper_failed", repo=repo, error=type(exc).__name__)
        return _Kept(None, now + RETRY, failed=True)
    found = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
    password = found.get("password")
    if not password:
        log.warning("github_credential_helper_no_token", repo=repo)
        return _Kept(None, now + KEEP)
    try:
        until = float(int(found["password_expiry_utc"])) - MARGIN
    except (KeyError, ValueError):
        until = now + KEEP
    return _Kept(password, until)


async def _run(helper: Helper, said: str) -> str:
    process = await asyncio.create_subprocess_exec(
        *helper.command,
        "get",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        # 命令写到标准错误的话可能带着令牌，不收、不记。
        stderr=asyncio.subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        out, _ = await asyncio.wait_for(process.communicate(said.encode()), TIMEOUT)
    except BaseException:
        # 连同它起的子进程一起停掉。
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        await process.wait()
        raise
    if process.returncode:
        raise Unavailable(f"exit {process.returncode}")
    return out.decode(errors="replace")
