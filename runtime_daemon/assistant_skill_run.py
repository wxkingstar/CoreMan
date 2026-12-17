"""受管技能执行。只挂载单个已核验的版本，不复用助理轮次的文件、凭据或出网权限。"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import os
import re
import shutil
import signal
import tempfile
import threading
from pathlib import Path

from runtime_daemon import assistant_extensions, egress, sandbox

OPERATION = "assistant-skill-run"
CAPABILITY = "assistant_skill_run_v1"
MAX_ARCHIVE = 4 * 1024 * 1024
MAX_OUTPUT = 32 * 1024
TIMEOUT = 30
PYTHON = "/usr/bin/python3"
_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_ENTRY = re.compile(r"tools/[A-Za-z0-9_][A-Za-z0-9_-]{0,99}\.py")
_SYSTEM = (
    "/usr/lib",
    "/usr/lib64",
    "/lib",
    "/lib64",
    "/etc/ssl/certs",
    "/usr/share/ca-certificates",
    "/etc/pki/tls/certs",
    "/etc/pki/ca-trust/extracted",
)


def _policy(domains: list[str]) -> egress.Policy:
    if not isinstance(domains, list) or len(domains) > 200:
        raise ValueError
    for host in domains:
        labels = host.split(".")
        if (
            len(host) > 253
            or len(labels) < 2
            or labels[-1].isdigit()
            or not all(_LABEL.fullmatch(label) for label in labels)
        ):
            raise ValueError
    return egress.Policy(frozenset((host, 443) for host in domains), public_only=True)


def _prepare(root: Path, data: dict) -> Path:
    args, env, archive = data["args"], data["env"], data["archive"]
    if (
        not _ENTRY.fullmatch(data["entrypoint"])
        or not isinstance(args, list)
        or len(args) > 64
        or any(not isinstance(a, str) or "\0" in a for a in args)
        or sum(map(len, args)) > 8192
        or not isinstance(env, dict)
        or len(env) > 100
        or any(
            not re.fullmatch(r"[A-Z][A-Z0-9_]{0,63}", k)
            or k.startswith(("COREMAN_", "BOT_TOKEN_"))
            or k == "BOT_SYSTEMS_CONFIG"
            or k.endswith("_PROXY")
            or not isinstance(v, str)
            or "\0" in v
            or len(v) > 16000
            for k, v in env.items()
        )
        or sum(len(k) + len(v.encode()) + 2 for k, v in env.items()) > 96 * 1024
        or not isinstance(archive, str)
        or len(archive) > (MAX_ARCHIVE + 2) // 3 * 4
    ):
        raise ValueError
    raw = base64.b64decode(archive, validate=True)
    if len(raw) > MAX_ARCHIVE:
        raise ValueError
    item = {key: data[key] for key in ("release_id", "name", "sha256")}
    item["size"] = len(raw)
    (skill,) = assistant_extensions.parse({"version": 1, "skills": [item]})
    assistant_extensions.extract(root, skill, raw, assistant_extensions.MAX_TOTAL)
    package = root / skill.name
    if not (package / data["entrypoint"]).is_file():
        raise ValueError
    return package


def _argv(package: Path, run_dir: Path) -> list[str]:
    bwrap = shutil.which("bwrap")
    if not bwrap:
        raise ValueError
    bridge = Path(__file__).with_name("sandbox_bridge.py")
    entry = Path(__file__).with_name("skill_entry.py")
    command = sandbox.bridge_command(PYTHON, Path("/bridge.py"), [PYTHON, "-I", "-S", "/entry.py"])
    return [
        bwrap,
        "--die-with-parent",
        "--new-session",
        "--unshare-all",
        "--cap-drop",
        "ALL",
        *sandbox.system_mounts(_SYSTEM),
        "--ro-bind",
        str(Path(PYTHON).resolve()),
        PYTHON,
        "--ro-bind",
        str(bridge),
        "/bridge.py",
        "--ro-bind",
        str(entry),
        "/entry.py",
        "--ro-bind",
        str(package),
        "/skill",
        "--ro-bind",
        str(run_dir),
        sandbox.INSIDE["run"],
        "--size",
        str(32 * 1024 * 1024),
        "--tmpfs",
        "/tmp",
        "--remount-ro",
        "/",
        "--chdir",
        "/skill",
        "--",
        *command,
    ]


async def _collect(process: asyncio.subprocess.Process, request: dict) -> dict:
    try:
        process.stdin.write(json.dumps(request).encode())
        await process.stdin.drain()
    finally:
        # bwrap 可能在读取请求前就失败，取走管道关闭异常，避免事件循环另行记录。
        process.stdin.close()
        await process.stdin.wait_closed()
    try:
        await process.stdout.readexactly(MAX_OUTPUT + 1)
    except asyncio.IncompleteReadError as exc:
        output = exc.partial.decode()
    else:
        return {"error": "output_too_large"}
    if await process.wait() != 0:
        return {"error": "skill_failed"}
    # 整份丢弃，避免截断、相互重叠的值或 JSON 转义留下部分明文。
    for value in request["env"].values():
        if value and (value in output or json.dumps(value)[1:-1] in output):
            return {"error": "sensitive_output"}
    return {"ok": True, "output": output}


async def _execute(
    package: Path,
    policy: egress.Policy,
    request: dict,
    cancelled: threading.Event | None,
) -> dict:
    proxy = egress.Egress(policy)
    with tempfile.TemporaryDirectory(dir="/tmp") as run:
        run_dir = Path(run)
        try:
            await proxy.start(run_dir / sandbox.EGRESS_SOCKET)
            process = await asyncio.create_subprocess_exec(
                *_argv(package, run_dir),
                env={
                    "HOME": "/tmp",
                    "LANG": "C.UTF-8",
                    "HTTPS_PROXY": sandbox.PROXY_URL,
                    "https_proxy": sandbox.PROXY_URL,
                },
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                start_new_session=True,
            )
            result = asyncio.create_task(_collect(process, request))
            try:
                deadline = asyncio.get_running_loop().time() + TIMEOUT
                while not result.done():
                    if cancelled is not None and cancelled.is_set():
                        return {"error": "cancelled"}
                    if asyncio.get_running_loop().time() >= deadline:
                        return {"error": "skill_timeout"}
                    await asyncio.wait({result}, timeout=0.1)
                return result.result()
            finally:
                if process.returncode is None:
                    with contextlib.suppress(ProcessLookupError):
                        os.killpg(process.pid, signal.SIGKILL)
                result.cancel()
                await asyncio.gather(result, return_exceptions=True)
                # 超限时读端可能已暂停，清掉缓冲才可以等子进程回收。
                while await process.stdout.read(MAX_OUTPUT):
                    pass
                await process.wait()
        finally:
            await proxy.close()


def run(data: dict, cancelled: threading.Event | None) -> dict:
    try:
        policy = _policy(data["domains"])
        with tempfile.TemporaryDirectory() as root:
            package = _prepare(Path(root), data)
            if cancelled is not None and cancelled.is_set():
                return {"error": "cancelled"}
            request = {key: data[key] for key in ("entrypoint", "args", "env")}
            return asyncio.run(_execute(package, policy, request, cancelled))
    except Exception:
        # 解包错误、异常文本及输出都可能含敏感内容。
        return {"error": "skill_failed"}


async def probe() -> bool:
    """用相同的启动路径证明本机系统 Python、只读挂载和资源限制可用。"""
    try:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "probe.py").write_text(
                "import os, resource, socket, ssl\n"
                "assert os.statvfs('/skill').f_flag & os.ST_RDONLY\n"
                "assert resource.getrlimit(resource.RLIMIT_NPROC) == (0, 0)\n"
                "assert all(name == 'lo' for _, name in socket.if_nameindex())\n"
                f"with socket.create_connection(('127.0.0.1', {sandbox.BRIDGE_PORT}), 3) as s:\n"
                "    s.sendall(b'CONNECT probe.invalid:443 HTTP/1.1\\r\\n\\r\\n')\n"
                "    assert s.recv(64).startswith(b'HTTP/1.1 403')\n"
                "assert not any(os.path.exists(p) for p in ('/files', '/work', '/turn/config'))\n"
                "print('isolated')\n"
            )
            request = {"entrypoint": "probe.py", "args": [], "env": {}}
            result = await _execute(root, _policy([]), request, None)
            return result.get("output") == "isolated\n"
    except Exception:
        return False
