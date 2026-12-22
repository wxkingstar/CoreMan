"""增量同步节点测试共用的助手：一个节点上的两个目录扮演源与目标，`sync` 走一遍平台做的那几步。"""

import base64
import os
import subprocess
import threading
import uuid

from runtime_daemon.agent import Agent


def make_agent(tmp_path):
    root = tmp_path / "workspaces"
    root.mkdir()
    return Agent(
        root=root,
        home=tmp_path / "home",
        api_url="https://example.com",
        token="synthetic-test-token-123456789",
        relay_id="test",
        sessions_dir=tmp_path / "relay-sessions",
    )


def call(agent, kind, working_dir, **kw):
    return agent.dispatch(
        {"type": "workspace-" + kind, "working_dir": working_dir, "bot_id": "b1", **kw}
    )


def git(cwd, *args):
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def sync(
    agent, source, target, *, final=True, tolerant=False, between=None, refresh=False, **flags
):
    """平台做的那几步：源出清单 → 目标比对 → 只把要传的打包送过去 → 目标就地落位。

    `between(export)` 在出完清单、打包之前调用，用来模拟员工这时还在改文件。
    """
    transfer = str(uuid.uuid4())
    flags = {"delta": True, **({"tolerant": True} if tolerant else {}), **flags}
    export = call(agent, "export", source, **flags)
    planned = call(
        agent,
        "delta",
        target,
        action="plan",
        transfer_id=transfer,
        manifest=export["manifest"],
        final=final,
        **flags,
    )
    wanted = set(planned["need"])
    need = [entry for entry in export["manifest"] if entry["path"] in wanted]
    if between is not None:
        between(export)
    if any("link" not in entry for entry in need):
        packed = call(
            agent,
            "pack",
            source,
            action="create",
            transfer_id=transfer,
            manifest=need,
            **({"refresh": True} if refresh else {}),
            **flags,
        )
        if packed.get("unsettled"):
            return planned, packed
        offset = 0
        while True:
            chunk = call(
                agent, "pack", source, action="read", transfer_id=transfer, offset=offset, **flags
            )
            call(
                agent,
                "unpack",
                target,
                action="write",
                transfer_id=transfer,
                offset=offset,
                data=chunk["data"],
                **flags,
            )
            offset += len(base64.b64decode(chunk["data"]))
            if chunk["eof"]:
                break
        call(
            agent,
            "unpack",
            target,
            action="extract",
            transfer_id=transfer,
            size=packed["size"],
            hash=packed["hash"],
            **{key: packed[key] for key in ("refreshed", "gone") if key in packed},
            **flags,
        )
        call(agent, "pack", source, action="remove", transfer_id=transfer, **flags)
    applied = call(
        agent, "delta", target, action="apply", transfer_id=transfer, final=final, **flags
    )
    return planned, applied


def bounded(fn, *, release=None, timeout=5.0):
    """在线程里跑 fn，最多等 timeout 秒：卡住的调用让测试失败，而不是让整个测试集挂住。

    返回 {"result": ...} 或 {"error": 异常}。卡住时先调 release()（例如打开管道的写端）放开它，
    再断言失败。
    """
    box = {}

    def go():
        try:
            box["result"] = fn()
        except BaseException as exc:  # noqa: BLE001 — 交给调用方断言
            box["error"] = exc

    thread = threading.Thread(target=go, daemon=True)
    thread.start()
    thread.join(timeout)
    hung = thread.is_alive()
    if hung and release is not None:
        release()
        thread.join(timeout)
    assert not hung, "调用卡住了"
    return box


def open_fifo_writer(path):
    """放开卡在读一个管道上的调用：打开写端再关上，读的一方读到文件尾。没人在读时什么都不做。"""
    try:
        fd = os.open(path, os.O_WRONLY | os.O_NONBLOCK)
    except OSError:
        return
    os.close(fd)


def snapshot(folder):
    """目录里随同步走的内容：{相对路径: 内容或链接指向}（不含平台自己的文件）。"""
    found = {}
    for parent, dirs, files in os.walk(folder):
        dirs[:] = [d for d in dirs if d not in {"node_modules", ".venv"}]
        for name in dirs + files:
            path = os.path.join(parent, name)
            rel = os.path.relpath(path, folder)
            if rel.split(os.sep)[0].startswith(".coreman-") or name.startswith(".env"):
                continue
            if os.path.islink(path):
                found[rel] = "-> " + os.readlink(path)
            elif os.path.isfile(path):
                with open(path, "rb") as f:
                    found[rel] = f.read()
    return found
