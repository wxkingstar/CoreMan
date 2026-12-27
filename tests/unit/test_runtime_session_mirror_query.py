"""换机前平台问「这些会话的镜像是不是最新」：等刚结束的一轮落好再答；存在哪一份就答哪一份。"""

import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from runtime_daemon import state_mirror
from runtime_daemon.daemon import RuntimeAgent
from tests.unit.runtime_daemon_support import make_daemon
from tests.unit.test_runtime_session_state import Platform
from tests.unit.test_runtime_state_mirror import claude_session

MIRRORED = {"ttl_hours": 72}


@pytest.fixture
def agent(tmp_path):
    daemon = make_daemon(tmp_path)
    instance = daemon.agents["claude"] = RuntimeAgent(daemon, "claude", "relay-claude")
    (instance.root / "one").mkdir()
    yield instance
    instance.stop.set()


def begin(agent, sid, spec):
    """开轮并写下这一轮的对话；收尾由用例决定。"""
    queue = agent.daemon.state_mirror
    turn = queue.admit("claude", str(agent.workspace("one")), sid, spec)
    queue.prepare(turn)
    claude_session(agent, sid)
    return turn


def ask(agent, sid, **extra):
    query = {"type": "session-mirror-status", "bot_id": "bot-1", "working_dir": "one"}
    return agent.dispatch({**query, "sessions": [sid], **extra})


@pytest.mark.parametrize("stored", [True, False])
def test_the_answer_waits_for_the_turn_that_just_ended(agent, monkeypatch, stored):
    """不等的话，刚聊完就换机会被答成「没有最新的镜像」，平台只能逐个搬会话文件。"""
    queue, sid, platform = agent.daemon.state_mirror, str(uuid.uuid4()), Platform()
    agent.http = SimpleNamespace(post=platform.post, put=platform.put, get=platform.get)
    spec, extra, expected = MIRRORED, {}, {"success": True, "current": [sid], "available": [sid]}
    if stored:
        spec = {**MIRRORED, "store": platform.open(sid, agent.relay_id)}
        extra, expected = {"stored": True}, {"success": True, "current": [sid]}
    mirroring, release, waiting = threading.Event(), threading.Event(), threading.Event()
    mirror, wait_idle = state_mirror.mirror, queue.wait_idle

    def slow_mirror(*args, **kwargs):
        mirroring.set()
        assert release.wait(20)
        return mirror(*args, **kwargs)

    def watched(*args):
        waiting.set()
        return wait_idle(*args)

    monkeypatch.setattr(state_mirror, "mirror", slow_mirror)
    monkeypatch.setattr(queue, "wait_idle", watched)
    queue.finish(begin(agent, sid, spec))
    try:
        assert mirroring.wait(10)
        with ThreadPoolExecutor(1) as pool:
            answer = pool.submit(ask, agent, sid, **extra)
            deadline = time.monotonic() + 10
            while not (waiting.is_set() or answer.done()) and time.monotonic() < deadline:
                time.sleep(0.01)
            early = answer.done()
            release.set()
            assert answer.result(10) == expected
            assert not early
    finally:
        release.set()


@pytest.mark.parametrize("stored", [True, False])
def test_the_stored_copy_and_the_workspace_copy_are_asked_separately(agent, stored):
    platform, sid = Platform(), str(uuid.uuid4())
    agent.http = SimpleNamespace(post=platform.post, put=platform.put, get=platform.get)
    spec = {**MIRRORED, "store": platform.open(sid, agent.relay_id)} if stored else MIRRORED
    queue = agent.daemon.state_mirror
    queue.finish(begin(agent, sid, spec))
    assert queue.wait_idle(str(agent.workspace("one")), 10)

    in_workspace, in_store = ask(agent, sid), ask(agent, sid, stored=True)
    current = [sid]
    if stored:
        # 工作目录里什么都没放：只有问对象存储那份才算最新。
        assert in_store == {"success": True, "current": current}
        assert in_workspace == {"success": True, "current": [], "available": []}
    else:
        assert in_store == {"success": True, "current": []}
        assert in_workspace == {"success": True, "current": current, "available": current}
