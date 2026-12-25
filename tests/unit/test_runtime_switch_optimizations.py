"""切换运行时流畅度与传输优化专项单测：无锁只读、直连无压缩 tar、磁盘缓存与会话过滤。"""

from __future__ import annotations

import base64
import os
import tarfile
import threading
import uuid
from pathlib import Path

import pytest

from coreman.core.api_tasks import service as api_task_service
from coreman.core.bots import workspace_delta, workspace_transfer
from coreman.core.db.models import Bot, ChatSession, RelayServer
from coreman.core.relay.agent_client import AgentError
from runtime_daemon import workspace as daemon_ws
from runtime_daemon.agent import Agent


def _make_agent(root: Path, data_dir: Path | None = None) -> Agent:
    return Agent(
        root=root,
        api_url="http://127.0.0.1:1",
        token="x" * 32,
        relay_id=str(uuid.uuid4()),
        provider="claude",
        data_dir=data_dir,
    )


def test_readonly_workspace_ops_do_not_block_on_global_operations_lock(tmp_path: Path):
    root = tmp_path / "ws"
    bot_dir = root / "demo-bot"
    bot_dir.mkdir(parents=True)
    bot_id = str(uuid.uuid4())
    agent = _make_agent(root)
    agent.dispatch(
        {"type": "workspace-init", "working_dir": str(bot_dir), "bot_id": bot_id, "content": "# hi"}
    )

    # 模拟另一个重操作（如 workspace-pack）正占着节点全局锁。
    acquired = agent.lock.acquire(blocking=False)
    assert acquired
    results: dict[str, dict] = {}
    errors: list[BaseException] = []

    def run_info() -> None:
        try:
            results["info"] = agent.dispatch(
                {"type": "workspace-info", "working_dir": str(bot_dir), "bot_id": bot_id}
            )
            token = uuid.uuid4().hex
            results["probe"] = agent.dispatch(
                {
                    "type": "workspace-probe",
                    "working_dir": str(bot_dir),
                    "bot_id": bot_id,
                    "token": token,
                    "action": "check",
                }
            )
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    try:
        thread = threading.Thread(target=run_info)
        thread.start()
        thread.join(timeout=2.0)
        assert not thread.is_alive(), "只读操作被全局 operations_lock 堵住了"
    finally:
        agent.lock.release()

    assert not errors
    assert results["info"]["success"] is True and results["info"]["owned"] is True
    assert results["probe"]["success"] is True and results["probe"]["found"] is False


def test_raw_tar_pack_and_inline_unpack_verification(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    src_root = tmp_path / "src_root"
    dst_root = tmp_path / "dst_root"
    src_dir = src_root / "demo-bot"
    dst_dir = dst_root / "demo-bot"
    src_dir.mkdir(parents=True)
    dst_dir.mkdir(parents=True)
    bot_id = str(uuid.uuid4())
    transfer_id = str(uuid.uuid4())

    src_agent = _make_agent(src_root)
    dst_agent = _make_agent(dst_root)
    assert src_agent.dispatch({"type": "ping"})["workspace_pack_raw"] == 1

    src_agent.dispatch(
        {"type": "workspace-init", "working_dir": str(src_dir), "bot_id": bot_id, "content": "# hi"}
    )
    (src_dir / "hello.txt").write_bytes(b"hello uncompressed tar\n")

    exported = src_agent.dispatch(
        {"type": "workspace-export", "working_dir": str(src_dir), "bot_id": bot_id}
    )
    manifest = exported["manifest"]

    packed = src_agent.dispatch(
        {
            "type": "workspace-pack",
            "action": "create",
            "working_dir": str(src_dir),
            "bot_id": bot_id,
            "transfer_id": transfer_id,
            "manifest": manifest,
            "compress": False,
            "skip_pack_hash": True,
        }
    )
    assert packed["success"] is True
    assert packed["hash"] is None

    # 确认生成的是未压缩的纯 tar 包（非 gzip 魔数 1f 8b）。
    src_stage = daemon_ws.Workspace(
        src_agent, {"working_dir": str(src_dir), "bot_id": bot_id, "transfer_id": transfer_id}
    ).stage()
    pack_file = src_stage / daemon_ws.PACK_NAME
    assert pack_file.read_bytes()[:2] != b"\x1f\x8b"
    with tarfile.open(pack_file, "r") as tf:
        assert "hello.txt" in tf.getnames()

    dst_agent.dispatch(
        {
            "type": "workspace-import",
            "working_dir": str(dst_dir),
            "bot_id": bot_id,
            "transfer_id": transfer_id,
            "manifest": manifest,
        }
    )
    dst_stage = daemon_ws.Workspace(
        dst_agent, {"working_dir": str(dst_dir), "bot_id": bot_id, "transfer_id": transfer_id}
    ).stage()
    (dst_stage / daemon_ws.PACK_NAME).write_bytes(pack_file.read_bytes())

    unpacked = dst_agent.dispatch(
        {
            "type": "workspace-unpack",
            "action": "extract",
            "working_dir": str(dst_dir),
            "bot_id": bot_id,
            "transfer_id": transfer_id,
            "size": packed["size"],
            "hash": None,
            "compress": False,
            "skip_pack_hash": True,
        }
    )
    assert unpacked["success"] is True
    assert str(dst_stage) in dst_agent.stage_verified

    # finish 时已内联校验过的暂存文件不应再调用 digest() 重读磁盘。
    def forbid_digest(*args, **kwargs):
        raise AssertionError("unpack 已内联校验，finish 不应重复读盘算哈希")

    monkeypatch.setattr(daemon_ws, "digest", forbid_digest)
    finished = dst_agent.dispatch(
        {
            "type": "workspace-finish",
            "working_dir": str(dst_dir),
            "bot_id": bot_id,
            "transfer_id": transfer_id,
            "manifest": manifest,
            "content": "# hi",
            "replace": True,
        }
    )
    assert finished["success"] is True
    assert (dst_dir / "hello.txt").read_bytes() == b"hello uncompressed tar\n"
    assert str(dst_stage) not in dst_agent.stage_verified


def test_inline_unpack_rejects_corrupted_file_without_pack_hash(tmp_path: Path):
    src_root = tmp_path / "src_root"
    dst_root = tmp_path / "dst_root"
    src_dir = src_root / "demo-bot"
    dst_dir = dst_root / "demo-bot"
    src_dir.mkdir(parents=True)
    dst_dir.mkdir(parents=True)
    bot_id = str(uuid.uuid4())
    transfer_id = str(uuid.uuid4())

    src_agent = _make_agent(src_root)
    dst_agent = _make_agent(dst_root)
    src_agent.dispatch(
        {"type": "workspace-init", "working_dir": str(src_dir), "bot_id": bot_id, "content": "# hi"}
    )
    (src_dir / "a.txt").write_bytes(b"original-data")
    manifest = src_agent.dispatch(
        {"type": "workspace-export", "working_dir": str(src_dir), "bot_id": bot_id}
    )["manifest"]
    src_agent.dispatch(
        {
            "type": "workspace-pack",
            "action": "create",
            "working_dir": str(src_dir),
            "bot_id": bot_id,
            "transfer_id": transfer_id,
            "manifest": manifest,
            "compress": False,
            "skip_pack_hash": True,
        }
    )
    src_stage = daemon_ws.Workspace(
        src_agent, {"working_dir": str(src_dir), "bot_id": bot_id, "transfer_id": transfer_id}
    ).stage()
    raw_bytes = (src_stage / daemon_ws.PACK_NAME).read_bytes()
    corrupted = raw_bytes.replace(b"original-data", b"tampered-data")

    dst_agent.dispatch(
        {
            "type": "workspace-import",
            "working_dir": str(dst_dir),
            "bot_id": bot_id,
            "transfer_id": transfer_id,
            "manifest": manifest,
        }
    )
    dst_stage = daemon_ws.Workspace(
        dst_agent, {"working_dir": str(dst_dir), "bot_id": bot_id, "transfer_id": transfer_id}
    ).stage()
    (dst_stage / daemon_ws.PACK_NAME).write_bytes(corrupted)

    with pytest.raises(Exception, match="迁移文件不完整或校验失败"):
        dst_agent.dispatch(
            {
                "type": "workspace-unpack",
                "action": "extract",
                "working_dir": str(dst_dir),
                "bot_id": bot_id,
                "transfer_id": transfer_id,
                "size": len(corrupted),
                "hash": None,
                "compress": False,
                "skip_pack_hash": True,
            }
        )


def test_delta_digest_cache_persists_across_agent_restarts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    root = tmp_path / "ws"
    data_dir = tmp_path / "data"
    bot_dir = root / "demo-bot"
    bot_dir.mkdir(parents=True)
    bot_id = str(uuid.uuid4())
    f = bot_dir / "stable.txt"
    f.write_bytes(b"stable-content")

    # 拨快 wall_ns 避开 2 秒 racy 保护窗口，使缓存可写入并落盘。
    future_ns = f.stat().st_mtime_ns + daemon_ws.RACY_MARGIN_NS + 10**9
    monkeypatch.setattr(daemon_ws, "wall_ns", lambda: future_ns)

    agent1 = _make_agent(root, data_dir=data_dir)
    agent1.dispatch(
        {"type": "workspace-init", "working_dir": str(bot_dir), "bot_id": bot_id, "content": "# hi"}
    )
    res1 = agent1.dispatch(
        {"type": "workspace-export", "working_dir": str(bot_dir), "bot_id": bot_id, "delta": True}
    )
    assert any(e["path"] == "stable.txt" for e in res1["manifest"])
    assert (data_dir / daemon_ws.DELTA_DIGEST_DB).is_file()

    # 模拟守护进程重启：新建 Agent 实例，第二次导出命中磁盘缓存，不再调 hash_fd 读盘。
    agent2 = _make_agent(root, data_dir=data_dir)
    hashed: list[int] = []
    real_hash_fd = daemon_ws.hash_fd

    def spy_hash_fd(fd, size, deadline=None):
        hashed.append(size)
        return real_hash_fd(fd, size, deadline)

    monkeypatch.setattr(daemon_ws, "hash_fd", spy_hash_fd)
    res2 = agent2.dispatch(
        {"type": "workspace-export", "working_dir": str(bot_dir), "bot_id": bot_id, "delta": True}
    )
    assert any(e["path"] == "stable.txt" for e in res2["manifest"])
    assert hashed == []


def test_failure_message_reports_timeout_step_without_leaking_raw_text():
    exc = AgentError("Agent 连接失败（ReadTimeout）", code="timeout")
    msg = workspace_transfer.failure_message(exc, phase="准备目标工作文件：扫描源文件清单")
    assert "迁移超时" in msg
    assert "准备目标工作文件：扫描源文件清单" in msg
    assert "ReadTimeout" not in msg


async def test_copy_sessions_skips_finished_api_but_keeps_active_api(
    monkeypatch: pytest.MonkeyPatch,
):
    bot = Bot(id=uuid.uuid4(), bot_key="demo", name="demo", working_dir="/ws/demo")
    src = RelayServer(
        id=uuid.uuid4(), runtime_node_id=uuid.uuid4(), model_provider="claude", is_active=True
    )
    dst = RelayServer(
        id=uuid.uuid4(), runtime_node_id=uuid.uuid4(), model_provider="claude", is_active=True
    )
    chat_sid = uuid.uuid4()
    done_api_sid = uuid.uuid4()
    active_api_sid = uuid.uuid4()
    done_key = f"api:{uuid.uuid4()}"
    active_key = f"api:{uuid.uuid4()}"

    async def fake_list_for_bot(_session, _bot_id):
        return [
            ChatSession(
                bot_id=bot.id,
                session_key="oc_chat_1",
                relay_session_id=chat_sid,
                backend="claude",
            ),
            ChatSession(
                bot_id=bot.id,
                session_key=done_key,
                relay_session_id=done_api_sid,
                backend="claude",
            ),
            ChatSession(
                bot_id=bot.id,
                session_key=active_key,
                relay_session_id=active_api_sid,
                backend="claude",
            ),
        ]

    async def fake_active_keys(_session, _bot_id, keys):
        key_set = set(keys)
        assert done_key in key_set and active_key in key_set
        return {active_key}

    exported_sessions: list[list[str]] = []

    async def fake_call_agent(_relay, _cipher, operation, payload=None):
        if operation == "ping":
            return {"session_transfer": 1, "session_mirror": 0}
        if operation == "session-export":
            exported_sessions.append(list((payload or {}).get("sessions") or []))
            return {"files": []}
        return {"success": True}

    monkeypatch.setattr(workspace_transfer.sessions, "list_for_bot", fake_list_for_bot)
    monkeypatch.setattr(workspace_transfer, "active_client_session_keys", fake_active_keys)
    monkeypatch.setattr(workspace_transfer, "call_agent", fake_call_agent)

    await workspace_transfer.copy_sessions(None, bot, src, dst, "/ws/demo", "/ws/demo", None)  # type: ignore[arg-type]
    assert exported_sessions == [[str(chat_sid), str(active_api_sid)]]


async def test_active_client_session_keys_keeps_pending_confirm_and_skips_finished():
    bot_id = uuid.uuid4()
    pending_key = f"api:{uuid.uuid4()}"
    finished_key = f"api:{uuid.uuid4()}"

    class _FakeResult:
        def __init__(self, rows):
            self._rows = rows

        def all(self):
            return list(self._rows)

    class _FakeSession:
        def __init__(self):
            self._scalar_calls = 0

        async def execute(self, _stmt):
            # 两条 API 会话的 Task 均已 succeeded，但 pending_key 有待确认的写操作卡。
            return _FakeResult(
                [
                    (101, pending_key, "succeeded", None),
                    (102, finished_key, "succeeded", None),
                ]
            )

        async def scalars(self, _stmt):
            self._scalar_calls += 1
            if self._scalar_calls == 1:
                return []  # ChatLog ask_user
            if self._scalar_calls == 2:
                return []  # CredentialRequest open/submitted
            return ["101"]  # InteractionState open (待确认卡)

    active = await api_task_service.active_client_session_keys(
        _FakeSession(),  # type: ignore[arg-type]
        bot_id,
        ["oc_chat_1", pending_key, finished_key],
    )
    assert active == {pending_key}


def test_verify_staged_rejects_tampered_file_even_with_restored_mtime(tmp_path: Path):
    src_root = tmp_path / "src_root"
    dst_root = tmp_path / "dst_root"
    src_dir = src_root / "demo-bot"
    dst_dir = dst_root / "demo-bot"
    src_dir.mkdir(parents=True)
    dst_dir.mkdir(parents=True)
    bot_id = str(uuid.uuid4())
    transfer_id = str(uuid.uuid4())

    src_agent = _make_agent(src_root)
    dst_agent = _make_agent(dst_root)
    src_agent.dispatch(
        {"type": "workspace-init", "working_dir": str(src_dir), "bot_id": bot_id, "content": "# hi"}
    )
    (src_dir / "note.txt").write_bytes(b"12345678")
    manifest = src_agent.dispatch(
        {"type": "workspace-export", "working_dir": str(src_dir), "bot_id": bot_id}
    )["manifest"]
    packed = src_agent.dispatch(
        {
            "type": "workspace-pack",
            "action": "create",
            "working_dir": str(src_dir),
            "bot_id": bot_id,
            "transfer_id": transfer_id,
            "manifest": manifest,
            "compress": False,
            "skip_pack_hash": True,
        }
    )
    src_stage = daemon_ws.Workspace(
        src_agent, {"working_dir": str(src_dir), "bot_id": bot_id, "transfer_id": transfer_id}
    ).stage()
    dst_agent.dispatch(
        {
            "type": "workspace-import",
            "working_dir": str(dst_dir),
            "bot_id": bot_id,
            "transfer_id": transfer_id,
            "manifest": manifest,
        }
    )
    dst_stage = daemon_ws.Workspace(
        dst_agent, {"working_dir": str(dst_dir), "bot_id": bot_id, "transfer_id": transfer_id}
    ).stage()
    (dst_stage / daemon_ws.PACK_NAME).write_bytes((src_stage / daemon_ws.PACK_NAME).read_bytes())
    dst_agent.dispatch(
        {
            "type": "workspace-unpack",
            "action": "extract",
            "working_dir": str(dst_dir),
            "bot_id": bot_id,
            "transfer_id": transfer_id,
            "size": packed["size"],
            "hash": None,
            "compress": False,
            "skip_pack_hash": True,
        }
    )

    # 同大小原地覆盖暂存文件，并把 mtime 拨回原值；ctime 无法伪造，finish 必须拒绝。
    staged = dst_stage / "files" / "note.txt"
    orig_stat = os.lstat(staged)
    with staged.open("r+b") as f:
        f.write(b"87654321")
    os.utime(staged, ns=(orig_stat.st_atime_ns, orig_stat.st_mtime_ns))

    with pytest.raises(Exception, match="迁移文件不完整或校验失败"):
        dst_agent.dispatch(
            {
                "type": "workspace-finish",
                "working_dir": str(dst_dir),
                "bot_id": bot_id,
                "transfer_id": transfer_id,
                "manifest": manifest,
                "content": "# hi",
                "replace": True,
            }
        )


def test_finish_does_not_fail_when_repair_worktrees_times_out_after_install(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    src_root = tmp_path / "src_root"
    dst_root = tmp_path / "dst_root"
    src_dir = src_root / "demo-bot"
    dst_dir = dst_root / "demo-bot"
    src_dir.mkdir(parents=True)
    dst_dir.mkdir(parents=True)
    bot_id = str(uuid.uuid4())
    transfer_id = str(uuid.uuid4())

    src_agent = _make_agent(src_root)
    dst_agent = _make_agent(dst_root)
    src_agent.dispatch(
        {"type": "workspace-init", "working_dir": str(src_dir), "bot_id": bot_id, "content": "# hi"}
    )
    (src_dir / "ok.txt").write_bytes(b"hello")
    manifest = src_agent.dispatch(
        {"type": "workspace-export", "working_dir": str(src_dir), "bot_id": bot_id}
    )["manifest"]
    packed = src_agent.dispatch(
        {
            "type": "workspace-pack",
            "action": "create",
            "working_dir": str(src_dir),
            "bot_id": bot_id,
            "transfer_id": transfer_id,
            "manifest": manifest,
        }
    )
    src_stage = daemon_ws.Workspace(
        src_agent, {"working_dir": str(src_dir), "bot_id": bot_id, "transfer_id": transfer_id}
    ).stage()
    dst_agent.dispatch(
        {
            "type": "workspace-import",
            "working_dir": str(dst_dir),
            "bot_id": bot_id,
            "transfer_id": transfer_id,
            "manifest": manifest,
        }
    )
    dst_stage = daemon_ws.Workspace(
        dst_agent, {"working_dir": str(dst_dir), "bot_id": bot_id, "transfer_id": transfer_id}
    ).stage()
    (dst_stage / daemon_ws.PACK_NAME).write_bytes((src_stage / daemon_ws.PACK_NAME).read_bytes())
    dst_agent.dispatch(
        {
            "type": "workspace-unpack",
            "action": "extract",
            "working_dir": str(dst_dir),
            "bot_id": bot_id,
            "transfer_id": transfer_id,
            "size": packed["size"],
            "hash": packed["hash"],
        }
    )

    def timeout_repair(self, _manifest):
        raise self.error(daemon_ws.TIMED_OUT)

    monkeypatch.setattr(daemon_ws.Workspace, "repair_worktrees", timeout_repair)
    finished = dst_agent.dispatch(
        {
            "type": "workspace-finish",
            "working_dir": str(dst_dir),
            "bot_id": bot_id,
            "transfer_id": transfer_id,
            "manifest": manifest,
            "content": "# hi",
            "replace": True,
        }
    )
    assert finished["success"] is True
    assert (dst_dir / "ok.txt").read_bytes() == b"hello"


async def test_transfer_pack_raw_falls_back_to_relay_cleanly(monkeypatch: pytest.MonkeyPatch):
    src = RelayServer(id=uuid.uuid4(), runtime_node_id=uuid.uuid4(), model_provider="claude")
    dst = RelayServer(id=uuid.uuid4(), runtime_node_id=uuid.uuid4(), model_provider="claude")
    payload = b"raw-tar-bytes"
    calls: list[tuple[str, dict]] = []

    async def fake_call_agent(_relay, _cipher, op, data=None):
        data = dict(data or {})
        calls.append((op, data))
        if op == "workspace-pack" and data.get("action") == "create":
            return {"size": len(payload), "hash": None}
        if op == "workspace-pack" and data.get("action") == "read":
            return {"data": base64.b64encode(payload).decode()}
        return {"success": True}

    async def fail_direct(*_args, **_kwargs):
        return False

    monkeypatch.setattr(workspace_transfer, "call_agent", fake_call_agent)
    monkeypatch.setattr(workspace_transfer, "direct_fetch", fail_direct)

    await workspace_transfer.transfer_pack(
        src,
        dst,
        None,
        {"working_dir": "/src", "bot_id": "b1"},
        {"working_dir": "/dst", "bot_id": "b1", "transfer_id": "t1"},
        [{"path": "a.txt", "size": 5, "hash": "0" * 64}],
        1024,
        route={"zone": "z1", "address": "100.64.0.1:47801", "fingerprint": "a" * 64},
        raw_pack=True,
    )
    extract_calls = [
        data for op, data in calls if op == "workspace-unpack" and data.get("action") == "extract"
    ]
    assert len(extract_calls) == 1
    assert extract_calls[0]["compress"] is False
    assert extract_calls[0]["skip_pack_hash"] is True
    assert extract_calls[0]["hash"] is None


async def test_copy_files_once_does_not_negotiate_raw_pack_with_legacy_target(
    monkeypatch: pytest.MonkeyPatch,
):
    bot = Bot(id=uuid.uuid4(), bot_key="demo", name="demo", working_dir="/ws/demo")
    src = RelayServer(id=uuid.uuid4(), runtime_node_id=uuid.uuid4(), model_provider="claude")
    dst = RelayServer(id=uuid.uuid4(), runtime_node_id=uuid.uuid4(), model_provider="claude")
    route = {"zone": "z1", "address": "100.64.0.1:47801", "fingerprint": "a" * 64}
    src_cap = {
        "workspace_pack": 1,
        "workspace_pack_raw": 1,
        "workspace_direct": route,
    }
    # 老目标节点未上报 workspace_pack_raw，不应协商无压缩 tar。
    dst_cap = {
        "workspace_pack": 1,
        "workspace_replace": True,
        "workspace_direct": {**route, "address": "100.64.0.2:47801"},
    }
    seen_raw: list[bool] = []

    async def fake_require_workspace(_relay, _cipher):
        return src_cap

    async def fake_call_agent(_relay, _cipher, op, _data=None):
        if op == "workspace-export":
            return {"manifest": [{"path": "a.txt", "size": 1, "hash": "0" * 64}], "repos": []}
        return {"success": True}

    async def fake_transfer_pack(*_args, **kwargs):
        seen_raw.append(bool(kwargs.get("raw_pack")))
        return _args[5]

    monkeypatch.setattr(workspace_transfer, "require_workspace", fake_require_workspace)
    monkeypatch.setattr(workspace_transfer, "call_agent", fake_call_agent)
    monkeypatch.setattr(workspace_transfer, "transfer_pack", fake_transfer_pack)

    await workspace_transfer.copy_files_once(
        bot,
        src,
        dst,
        "/ws/demo",
        None,
        uuid.uuid4(),
        occupied=False,
        capability=dst_cap,
    )
    assert seen_raw == [False]


def test_presync_in_flight_accepts_substage_progress_prefix():
    from datetime import timedelta

    from coreman.core.timeutils import utcnow

    bot = Bot(
        id=uuid.uuid4(),
        bot_key="demo",
        name="demo",
        working_dir="/ws/demo",
        workspace_state="ready",
        workspace_phase=f"{workspace_delta.PRESYNC_PHASE}：打包文件（10 项）",
        workspace_deadline=utcnow() + timedelta(minutes=5),
    )
    assert workspace_delta.presync_in_flight(bot) is True
