"""会话状态镜像在守护进程这一侧：只在请求带 state_mirror 时工作，响应发完才镜像，开轮前恢复。"""

import base64
import json
import logging
import uuid
from pathlib import Path

import httpx
import pytest

from runtime_daemon import state_mirror
from runtime_daemon.agent import Agent
from runtime_daemon.workspace import STATE_DIR
from tests.unit.runtime_daemon_support import make_daemon

STREAM = b'data: {"choices":[{"delta":{"content":"ok"}}]}\n\ndata: [DONE]\n\n'


def make_agent(tmp_path, root, name):
    home = tmp_path / f"home-{name}"
    home.mkdir(exist_ok=True)
    return Agent(
        root=root,
        home=home,
        api_url="http://localhost",
        token="x" * 32,
        relay_id=f"relay-{name}",
        sessions_dir=tmp_path / f"relay-sessions-{name}",
    )


@pytest.fixture
def daemon(tmp_path):
    instance = make_daemon(tmp_path)
    instance.socket_dir = tmp_path / "sock"
    root = Path(instance.config["workspace_root"])
    instance.agents["claude"] = make_agent(tmp_path, root, "a")
    (root / "one").mkdir()
    return instance


class FakeDriver:
    """假驱动：记下收到的请求体；on_request 用来模拟 CLI 在这一轮里写会话文件。"""

    def __init__(self, monkeypatch, on_request=None, reply=None):
        self.bodies: list[dict] = []
        self.on_request, self.reply = on_request, reply
        real = httpx.AsyncHTTPTransport

        def transport(*, uds=None, **kwargs):
            if uds is None:
                return real(**kwargs)
            return httpx.MockTransport(self.handle)

        monkeypatch.setattr(httpx, "AsyncHTTPTransport", transport)

    def handle(self, request):
        body = json.loads(request.content) if request.content else {}
        self.bodies.append(body)
        if self.on_request is not None:
            self.on_request(body)
        if isinstance(self.reply, Exception):
            raise self.reply
        if self.reply is not None:
            return self.reply
        return httpx.Response(200, content=STREAM, headers={"content-type": "text/event-stream"})


def chat(sid, **extra):
    body = {"working_dir": "one", "session_id": sid, "stream": True, "messages": [], **extra}
    return {
        "id": "call-1",
        "provider": "claude",
        "method": "POST",
        "path": "/v1/chat/completions",
        "body": base64.b64encode(json.dumps(body).encode()).decode(),
    }


async def run(daemon, cmd):
    sent: list[dict] = []

    async def send_frames(identity, frames):
        sent.extend(frames)

    daemon.send_frames = send_frames
    await daemon.execute(cmd)
    assert sent and sent[-1]["done"] is True
    return sent


def first_event(frames):
    payload = b"".join(base64.b64decode(frame["data"]) for frame in frames)
    return json.loads(payload.split(b"\n\n", 1)[0].removeprefix(b"data: "))


def native_file(daemon, sid):
    return daemon.agents["claude"].claude_project_dir("one") / f"{sid}.jsonl"


def write_native(daemon, sid, text):
    path = native_file(daemon, sid)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as f:
        f.write(text)


def mirror_dir(daemon, sid):
    return Path(daemon.config["workspace_root"]) / "one" / STATE_DIR / "claude" / sid


def settle(daemon):
    root = Path(daemon.config["workspace_root"])
    assert daemon.state_mirror.wait_idle(str(root / "one"), 5)
    assert drained(daemon.state_mirror)


async def test_request_without_the_field_leaves_no_trace(daemon, monkeypatch):
    sid = str(uuid.uuid4())
    driver = FakeDriver(monkeypatch, lambda body: write_native(daemon, sid, '{"type":"user"}\n'))

    frames = await run(daemon, chat(sid))

    root = Path(daemon.config["workspace_root"])
    assert not (root / "one" / STATE_DIR).exists()
    # 不起线程、不登记任何一轮：平台没开时节点上没有多余的工作。
    assert daemon.state_mirror.thread is None and daemon.state_mirror.active == {}
    assert first_event(frames) == {"x_runtime": {"seat_id": "default"}, "choices": []}
    assert "state_mirror" not in driver.bodies[0]


async def test_turn_is_mirrored_after_the_response_and_acknowledged(daemon, monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="coreman-runtime")
    sid = str(uuid.uuid4())
    during: dict = {}

    def cli(body):
        write_native(daemon, sid, '{"type":"user"}\n')
        folder = mirror_dir(daemon, sid)
        during["open"] = (folder / "turn.open").read_text()
        during["manifest"] = (folder / "manifest.json").exists()

    driver = FakeDriver(monkeypatch, cli)
    order: list[bool] = []
    finish = daemon.state_mirror.finish
    sent_before_finish: list[dict] = []

    async def send_frames(identity, frames):
        sent_before_finish.extend(frames)

    def recording_finish(turn):
        order.append(bool(sent_before_finish) and sent_before_finish[-1].get("done") is True)
        finish(turn)

    daemon.state_mirror.finish = recording_finish
    daemon.send_frames = send_frames
    await daemon.execute(chat(sid, state_mirror={"ttl_hours": 72}))
    settle(daemon)

    # 开轮时已有标记、还没有清单；镜像排在最后一帧发出之后。
    assert during == {"open": "relay-a", "manifest": False}
    assert order == [True]
    folder = mirror_dir(daemon, sid)
    assert (folder / f"files/project/{sid}.jsonl").read_text() == '{"type":"user"}\n'
    assert (folder / "manifest.json").exists() and not (folder / "turn.open").exists()
    # 这项要求只给守护进程看，不转给驱动；平台从第一帧知道这一轮会镜像。
    assert "state_mirror" not in driver.bodies[0]
    assert first_event(sent_before_finish) == {
        "x_runtime": {"seat_id": "default", "state_mirror": True},
        "choices": [],
    }
    # 每次镜像在 runtime.log 里留一行结果与耗时。
    assert f"state mirror mirrored: provider=claude session={sid} seconds=" in caplog.text


@pytest.mark.parametrize("failure", ["connect-error", "http-500"])
async def test_failed_turn_is_still_mirrored(daemon, monkeypatch, failure):
    sid = str(uuid.uuid4())
    reply = (
        httpx.ConnectError("gone")
        if failure == "connect-error"
        else httpx.Response(500, json={"error": {"message": "boom"}})
    )
    FakeDriver(monkeypatch, lambda body: write_native(daemon, sid, '{"type":"user"}\n'), reply)

    frames = await run(daemon, chat(sid, state_mirror={"ttl_hours": 72}))
    settle(daemon)

    if failure == "connect-error":
        assert frames[-1]["error"] == "execution_failed"
    folder = mirror_dir(daemon, sid)
    assert (folder / f"files/project/{sid}.jsonl").read_text() == '{"type":"user"}\n'
    assert not (folder / "turn.open").exists()


async def test_session_is_restored_from_the_mirror_before_the_driver_runs(
    daemon, monkeypatch, tmp_path
):
    sid = str(uuid.uuid4())
    # 另一个实例（看得见同一份工作目录）上聊过，镜像在目录里；本机没有这个会话。
    other = make_agent(tmp_path, Path(daemon.config["workspace_root"]), "b")
    project = other.claude_project_dir("one")
    project.mkdir(parents=True)
    (project / f"{sid}.jsonl").write_text("earlier turns\n")
    state_mirror.mirror(other, "one", sid)
    seen: list[str] = []
    FakeDriver(monkeypatch, lambda body: seen.append(native_file(daemon, sid).read_text()))

    await run(daemon, chat(sid, state_mirror={"ttl_hours": 72}))
    settle(daemon)

    assert seen == ["earlier turns\n"]


async def test_turn_written_into_a_live_process_is_not_restored_first(
    daemon, monkeypatch, tmp_path
):
    sid = str(uuid.uuid4())
    other = make_agent(tmp_path, Path(daemon.config["workspace_root"]), "b")
    project = other.claude_project_dir("one")
    project.mkdir(parents=True)
    (project / f"{sid}.jsonl").write_text("earlier turns\n")
    state_mirror.mirror(other, "one", sid)
    seen: list[bool] = []
    FakeDriver(monkeypatch, lambda body: seen.append(native_file(daemon, sid).exists()))

    await run(daemon, chat(sid, state_mirror={"ttl_hours": 72}, live_join=True))
    settle(daemon)

    # 后台阶段的进程正写着本机的文件：不拿镜像去盖。
    assert seen == [False]


@pytest.mark.parametrize("value", [True, "on", ["x"], 1])
async def test_unrecognised_field_is_treated_as_absent(daemon, monkeypatch, value):
    sid = str(uuid.uuid4())
    driver = FakeDriver(monkeypatch, lambda body: write_native(daemon, sid, "x\n"))

    frames = await run(daemon, chat(sid, state_mirror=value))

    root = Path(daemon.config["workspace_root"])
    assert not (root / "one" / STATE_DIR).exists() and daemon.state_mirror.thread is None
    assert first_event(frames) == {"x_runtime": {"seat_id": "default"}, "choices": []}
    assert "state_mirror" not in driver.bodies[0]


async def test_broken_mirror_directory_never_fails_the_turn(daemon, monkeypatch, tmp_path):
    sid = str(uuid.uuid4())
    outside = tmp_path / "outside"
    outside.mkdir()
    (Path(daemon.config["workspace_root"]) / "one" / STATE_DIR).symlink_to(outside)
    driver = FakeDriver(monkeypatch, lambda body: write_native(daemon, sid, "x\n"))

    frames = await run(daemon, chat(sid, state_mirror={"ttl_hours": 72}))
    settle(daemon)

    # 镜像做不了：这一轮照常跑完，只是不告诉平台有镜像。
    assert len(driver.bodies) == 1 and "error" not in frames[-1]
    assert first_event(frames) == {"x_runtime": {"seat_id": "default"}, "choices": []}
    assert list(outside.iterdir()) == []


async def test_oversized_session_stops_being_mirrored_and_acknowledged(
    tmp_path, monkeypatch, caplog
):
    instance = make_daemon(tmp_path, state_mirror_max_bytes=8)
    instance.socket_dir = tmp_path / "sock"
    root = Path(instance.config["workspace_root"])
    instance.agents["claude"] = make_agent(tmp_path, root, "a")
    (root / "one").mkdir()
    sid = str(uuid.uuid4())
    FakeDriver(monkeypatch, lambda body: write_native(instance, sid, "more than eight bytes\n"))

    first = await run(instance, chat(sid, state_mirror={"ttl_hours": 72}))
    settle(instance)
    second = await run(instance, chat(sid, state_mirror={"ttl_hours": 72}))

    assert first_event(first)["x_runtime"].get("state_mirror") is True
    assert not mirror_dir(instance, sid).exists()
    assert "state mirror oversized: provider=claude" in caplog.text
    assert "state_mirror" not in first_event(second)["x_runtime"]
    assert not mirror_dir(instance, sid).exists()


async def test_idle_mirrors_are_pruned_with_the_ttl_from_the_request(daemon, monkeypatch):
    import os
    import time

    sid, idle = str(uuid.uuid4()), str(uuid.uuid4())
    stale = mirror_dir(daemon, idle)
    stale.mkdir(parents=True)
    old = time.time() - 30 * 3600
    os.utime(stale, (old, old))
    FakeDriver(monkeypatch, lambda body: write_native(daemon, sid, "x\n"))

    await run(daemon, chat(sid, state_mirror={"ttl_hours": 24}))
    settle(daemon)

    assert mirror_dir(daemon, sid).exists() and not stale.exists()


async def test_restore_and_mirror_use_the_nodes_size_limit(tmp_path, monkeypatch):
    instance = make_daemon(tmp_path, state_mirror_max_bytes=4096)
    instance.socket_dir = tmp_path / "sock"
    root = Path(instance.config["workspace_root"])
    instance.agents["claude"] = make_agent(tmp_path, root, "a")
    (root / "one").mkdir()
    sid = str(uuid.uuid4())
    seen: dict[str, int] = {}
    real_restore, real_mirror = state_mirror.restore, state_mirror.mirror

    def restore(*args, **kwargs):
        seen["restore"] = kwargs["max_bytes"]
        return real_restore(*args, **kwargs)

    def mirror(*args, **kwargs):
        seen["mirror"] = kwargs["max_bytes"]
        return real_mirror(*args, **kwargs)

    monkeypatch.setattr(state_mirror, "restore", restore)
    monkeypatch.setattr(state_mirror, "mirror", mirror)
    FakeDriver(monkeypatch, lambda body: write_native(instance, sid, "x\n"))

    await run(instance, chat(sid, state_mirror={"ttl_hours": 72}))
    settle(instance)

    assert seen == {"restore": 4096, "mirror": 4096}


async def test_incomplete_mirror_is_logged_as_a_failure(daemon, monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="coreman-runtime")
    sid = str(uuid.uuid4())
    monkeypatch.setattr(state_mirror, "mirror", lambda *args, **kwargs: "incomplete")
    FakeDriver(monkeypatch, lambda body: write_native(daemon, sid, "x\n"))

    await run(daemon, chat(sid, state_mirror={"ttl_hours": 72}))
    settle(daemon)

    records = [r for r in caplog.records if "state mirror incomplete" in r.getMessage()]
    assert records and records[0].levelno == logging.WARNING
    assert "state mirror mirrored" not in caplog.text


async def test_unexpected_errors_never_break_the_turn(daemon, monkeypatch, caplog):
    sid = str(uuid.uuid4())

    def broken(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(state_mirror, "restore", broken)
    monkeypatch.setattr(state_mirror, "mirror", broken)
    driver = FakeDriver(monkeypatch, lambda body: write_native(daemon, sid, "x\n"))

    frames = await run(daemon, chat(sid, state_mirror={"ttl_hours": 72}))
    settle(daemon)

    assert len(driver.bodies) == 1 and "error" not in frames[-1]
    assert first_event(frames) == {"x_runtime": {"seat_id": "default"}, "choices": []}
    assert "state mirror unavailable" in caplog.text


def test_mirror_jobs_run_one_at_a_time(daemon, monkeypatch):
    import threading
    import time

    running, peak = [0], [0]
    guard = threading.Lock()

    def slow(*args, **kwargs):
        with guard:
            running[0] += 1
            peak[0] = max(peak[0], running[0])
        time.sleep(0.05)
        with guard:
            running[0] -= 1
        return "mirrored"

    monkeypatch.setattr(state_mirror, "mirror", slow)
    sid = str(uuid.uuid4())
    queue = daemon.state_mirror
    turns = []
    for _ in range(4):
        turn = queue.admit("claude", "one", sid, {"ttl_hours": 72})
        turn.marked = True
        turns.append(turn)
    for turn in turns:
        queue.finish(turn)
    assert queue.wait_idle("one", 5)
    assert peak[0] == 1 and drained(queue)


def test_unsupported_platform_declares_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(state_mirror, "SUPPORTED", False)
    agent = make_agent(tmp_path, tmp_path, "a")
    agent.provider = "claude"
    assert agent.dispatch({"type": "ping"})["session_mirror"] == 0


@pytest.mark.parametrize("reason", ["opted-out", "unsupported", "assistant-only"])
async def test_node_that_stays_out_ignores_the_field_per_request(daemon, monkeypatch, reason):
    if reason == "opted-out":
        daemon.config["state_mirror"] = False
    elif reason == "unsupported":
        monkeypatch.setattr(state_mirror, "SUPPORTED", False)
    else:
        daemon.assistant_only = True
        daemon.agents["claude"].assistant_only = True
    sid = str(uuid.uuid4())
    driver = FakeDriver(monkeypatch, lambda body: write_native(daemon, sid, "x\n"))
    if reason == "assistant-only":
        # 助理专用实例本来就拒绝非沙箱的对话；这里只核对队列自己的判断。
        assert daemon.state_mirror.admit("claude", "one", sid, {"ttl_hours": 72}) is None
        return

    frames = await run(daemon, chat(sid, state_mirror={"ttl_hours": 72}))

    root = Path(daemon.config["workspace_root"])
    assert not (root / "one" / STATE_DIR).exists()
    assert daemon.state_mirror.thread is None and daemon.state_mirror.active == {}
    assert first_event(frames) == {"x_runtime": {"seat_id": "default"}, "choices": []}
    assert len(driver.bodies) == 1 and "state_mirror" not in driver.bodies[0]


class Recorder:
    """假镜像：每次运行记下 turn.open 在不在；块住的几次等测试放行；真去做镜像。"""

    def __init__(self, daemon, monkeypatch, block=()):
        import collections
        import threading

        self.runs: list[str] = []
        self.marks: list[bool] = []
        # 等不到放行的几次（工作线程里的断言会被它自己的 except 吞掉，只能记下来由测试断言）。
        self.stuck: list[int] = []
        self.started = collections.defaultdict(threading.Event)
        self.release = collections.defaultdict(threading.Event)
        self.block = set(block)
        self.real = state_mirror.mirror
        monkeypatch.setattr(state_mirror, "mirror", self.mirror)

    def mirror(self, agent, working_dir, sid, **kwargs):
        self.runs.append(sid)
        number = len(self.runs)
        self.marks.append(folder_has(agent, working_dir, sid, "turn.open"))
        self.started[number].set()
        if number in self.block and not self.release[number].wait(5):
            self.stuck.append(number)
        return self.real(agent, working_dir, sid, **kwargs)


def drained(queue):
    """队列的记账都清空了：没有在跑的轮、排着或正在做的镜像、写了标记还没结束的轮。"""
    with queue.lock:
        return (
            queue.active == {}
            and not queue.dirty
            and not queue.queued
            and not queue.running
            and queue.marked_inflight == {}
        )


def folder_has(agent, working_dir, sid, name):
    return (agent.workspace(working_dir) / STATE_DIR / agent.provider / sid / name).exists()


def start_turn(daemon, sid, text):
    agent = daemon.agents["claude"]
    write_native(daemon, sid, text)
    turn = daemon.state_mirror.admit("claude", str(agent.workspace("one")), sid, {"ttl_hours": 72})
    daemon.state_mirror.prepare(turn)
    assert turn.marked
    return turn


def job_done(queue, sid):
    """等这个会话的镜像做完、连同做完之后的补写标记（工作线程在同一把锁下才清掉 running）。"""
    with queue.lock:
        return queue.lock.wait_for(lambda: not any(key[2] == sid for key in queue.running), 5)


def test_next_turn_keeps_the_mark_until_a_mirror_that_covers_it(daemon, monkeypatch):
    sid = str(uuid.uuid4())
    recorder = Recorder(daemon, monkeypatch, block={1})
    queue = daemon.state_mirror
    agent = daemon.agents["claude"]
    wd = str(agent.workspace("one"))

    first = start_turn(daemon, sid, "turn a\n")
    queue.finish(first)
    assert recorder.started[1].wait(5)
    # 第一次镜像还在做的时候，同一会话的下一轮开始了：它写了标记。
    second = start_turn(daemon, sid, "turn b\n")
    assert folder_has(agent, "one", sid, "turn.open")
    recorder.release[1].set()
    # 第一次镜像做完（撤过标记）、工作线程的后续步骤也做完：下一轮还在跑，标记必须还在。
    assert job_done(queue, sid)
    assert folder_has(agent, "one", sid, "turn.open")
    assert len(recorder.runs) == 1
    queue.finish(second)
    assert queue.wait_idle(wd, 5)

    # 第二次镜像开始时标记在；它在 B 结束之后才开始，做完后才撤标记。
    assert recorder.marks == [True, True] and recorder.stuck == []
    folder = mirror_dir(daemon, sid)
    assert (folder / f"files/project/{sid}.jsonl").read_text() == "turn a\nturn b\n"
    assert (folder / "manifest.json").exists() and not (folder / "turn.open").exists()
    assert drained(queue)


def test_turn_that_starts_and_ends_during_a_mirror_still_leaves_the_mark(daemon, monkeypatch):
    sid = str(uuid.uuid4())
    recorder = Recorder(daemon, monkeypatch, block={1, 2})
    queue = daemon.state_mirror
    agent = daemon.agents["claude"]
    wd = str(agent.workspace("one"))

    queue.finish(start_turn(daemon, sid, "turn a\n"))
    assert recorder.started[1].wait(5)
    # B 整个都在第一次镜像进行时开始并结束：它的字节不在第一次的清单里。
    queue.finish(start_turn(daemon, sid, "turn b\n"))
    recorder.release[1].set()
    # 第二次镜像开始时（第一次的后续步骤已做完）标记必须在，另一个实例才知道清单偏旧。
    assert recorder.started[2].wait(5)
    assert recorder.marks == [True, True]
    assert folder_has(agent, "one", sid, "turn.open")
    recorder.release[2].set()
    assert queue.wait_idle(wd, 5)

    assert recorder.stuck == []
    folder = mirror_dir(daemon, sid)
    assert (folder / f"files/project/{sid}.jsonl").read_text() == "turn a\nturn b\n"
    assert (folder / "manifest.json").exists() and not (folder / "turn.open").exists()
    assert drained(queue)


def test_turn_that_never_marked_leaves_no_mark_and_no_job(daemon, monkeypatch):
    sid = str(uuid.uuid4())
    recorder = Recorder(daemon, monkeypatch, block={1})
    queue = daemon.state_mirror
    agent = daemon.agents["claude"]
    wd = str(agent.workspace("one"))

    queue.finish(start_turn(daemon, sid, "turn a\n"))
    assert recorder.started[1].wait(5)
    # 另一轮的准备没成功（镜像目录用不了）：它没有写标记，也没有要镜像的东西。
    write_native(daemon, sid, "turn b\n")
    unmarked = queue.admit("claude", wd, sid, {"ttl_hours": 72})
    with monkeypatch.context() as patched:
        patched.setattr(state_mirror, "mark_open", lambda *args, **kwargs: False)
        queue.prepare(unmarked)
    assert not unmarked.marked
    recorder.release[1].set()
    assert job_done(queue, sid)
    assert not folder_has(agent, "one", sid, "turn.open")
    queue.finish(unmarked)
    assert queue.wait_idle(wd, 5)

    assert len(recorder.runs) == 1 and recorder.stuck == []
    assert not folder_has(agent, "one", sid, "turn.open")
    assert drained(queue)


def test_quick_turns_of_one_session_are_mirrored_once_or_twice(daemon, monkeypatch):
    sid = str(uuid.uuid4())
    recorder = Recorder(daemon, monkeypatch, block={1})
    queue = daemon.state_mirror
    wd = str(daemon.agents["claude"].workspace("one"))

    queue.finish(start_turn(daemon, sid, "t0\n"))
    assert recorder.started[1].wait(5)
    for n in range(1, 10):
        queue.finish(start_turn(daemon, sid, f"t{n}\n"))
    recorder.release[1].set()
    assert queue.wait_idle(wd, 5)

    assert len(recorder.runs) <= 2 and recorder.stuck == []
    text = (mirror_dir(daemon, sid) / f"files/project/{sid}.jsonl").read_text()
    assert text == "".join(f"t{n}\n" for n in range(10))
    assert not (mirror_dir(daemon, sid) / "turn.open").exists()
    assert drained(queue)


def test_different_sessions_still_mirror_in_order(daemon, monkeypatch):
    first, second = str(uuid.uuid4()), str(uuid.uuid4())
    recorder = Recorder(daemon, monkeypatch)
    queue = daemon.state_mirror
    wd = str(daemon.agents["claude"].workspace("one"))
    a, b = start_turn(daemon, first, "a\n"), start_turn(daemon, second, "b\n")
    queue.finish(a)
    queue.finish(b)
    assert queue.wait_idle(wd, 5)
    assert recorder.runs == [first, second]
    assert (mirror_dir(daemon, first) / "manifest.json").exists()
    assert (mirror_dir(daemon, second) / "manifest.json").exists()
    assert drained(queue)


async def test_cancel_during_prepare_leaves_no_orphan_mark(daemon, monkeypatch):
    import asyncio
    import threading

    sid = str(uuid.uuid4())
    inside, let_go = threading.Event(), threading.Event()
    real = state_mirror.restore

    def slow_restore(*args, **kwargs):
        inside.set()
        assert let_go.wait(5)
        return real(*args, **kwargs)

    monkeypatch.setattr(state_mirror, "restore", slow_restore)
    FakeDriver(monkeypatch, lambda body: write_native(daemon, sid, "x\n"))

    async def send_frames(identity, frames):
        pass

    daemon.send_frames = send_frames
    task = asyncio.create_task(daemon.execute(chat(sid, state_mirror={"ttl_hours": 72})))
    assert await asyncio.to_thread(inside.wait, 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    let_go.set()
    wd = str(daemon.agents["claude"].workspace("one"))
    settled = False
    for _ in range(200):
        await asyncio.sleep(0.02)
        if daemon.state_mirror.wait_idle(wd, 0.01) and not daemon.state_mirror.active:
            settled = True
            break
    assert settled
    folder = mirror_dir(daemon, sid)
    assert not (folder / "turn.open").exists()
    assert drained(daemon.state_mirror)


def test_worker_survives_a_failing_mirror(daemon, monkeypatch, caplog):
    bad, good = str(uuid.uuid4()), str(uuid.uuid4())
    real = state_mirror.mirror

    def flaky(agent, working_dir, sid, **kwargs):
        if sid == bad:
            raise RuntimeError("boom")
        return real(agent, working_dir, sid, **kwargs)

    monkeypatch.setattr(state_mirror, "mirror", flaky)
    queue = daemon.state_mirror
    wd = str(daemon.agents["claude"].workspace("one"))
    queue.finish(start_turn(daemon, bad, "x\n"))
    queue.finish(start_turn(daemon, good, "y\n"))
    assert queue.wait_idle(wd, 5)
    assert "state mirror failed" in caplog.text
    assert (mirror_dir(daemon, good) / "manifest.json").exists()
    assert queue.thread is not None and queue.thread.is_alive()
    assert drained(queue)


async def test_chat_turns_get_a_scratch_directory_outside_the_workspace(daemon, monkeypatch):
    driver = FakeDriver(monkeypatch)
    sid = str(uuid.uuid4())
    await run(daemon, chat(sid, env_vars={"DEMO": "1"}))
    await run(daemon, chat(str(uuid.uuid4())))
    env, other = (body["env_vars"] for body in driver.bodies)
    assert env["DEMO"] == "1"
    folder = Path(env["TMPDIR"])
    assert folder.is_dir()  # noqa: ASYNC240
    assert folder.is_relative_to(daemon.data_dir)
    assert other["TMPDIR"] == env["TMPDIR"]
    assert env["COREMAN_WORKSPACE"] == "one" and env["COREMAN_PROVIDER"] == "claude"


async def test_state_kept_in_object_storage_leaves_the_workspace_clean(daemon, monkeypatch):
    from runtime_daemon import session_state

    stored = []
    monkeypatch.setattr(session_state, "push", lambda *args: stored.append(args) or True)
    sid = str(uuid.uuid4())
    FakeDriver(monkeypatch, on_request=lambda _body: write_native(daemon, sid, '{"n":1}\n'))
    store = {"id": str(uuid.uuid4()), "turn": 4, "generation": 0, "latest": True}
    frames = await run(daemon, chat(sid, state_mirror={"ttl_hours": 72, "store": store}))
    settle(daemon)
    assert first_event(frames)["x_runtime"]["state_mirror"] is True
    assert not (Path(daemon.config["workspace_root"]) / "one" / STATE_DIR).exists()
    [(_agent, root, session, spec, turn, ttl)] = stored
    assert (session, spec.turn, turn, ttl) == (sid, 4, 4, 72)
    assert (root / STATE_DIR / "claude" / sid / "manifest.json").is_file()
