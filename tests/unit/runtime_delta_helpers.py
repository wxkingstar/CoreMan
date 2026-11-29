"""增量同步节点测试共用的助手：一个节点上的两个目录扮演源与目标，`sync` 走一遍平台做的那几步。"""

import base64
import os
import subprocess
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


def sync(agent, source, target, *, final=True, tolerant=False, between=None, **flags):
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
            agent, "pack", source, action="create", transfer_id=transfer, manifest=need, **flags
        )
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
            **flags,
        )
        call(agent, "pack", source, action="remove", transfer_id=transfer, **flags)
    applied = call(
        agent, "delta", target, action="apply", transfer_id=transfer, final=final, **flags
    )
    return planned, applied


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
