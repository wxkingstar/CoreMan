"""中途插话在守护进程这一侧：/steer 的放行与校验、按正在跑的那一轮转发、不占槽位。"""

import asyncio

import pytest

from tests.unit.test_runtime_daemon_live import FakeDrivers, body_of, command, daemon, run

__all__ = ["daemon"]
BODY = {"session_id": "s-1", "steer_id": "42", "text": "只看本月的"}


def steer(body, **kw):
    return command(body, "/steer", provider=kw.pop("provider", "codex"), **kw)


def turn(gen, session_id="s-1", provider="codex"):
    return {"provider": provider, "session_id": session_id, "driver_gen": gen}


def test_known_fields_are_forwarded(daemon):
    assert daemon.validate_command(steer({**BODY, "env_vars": {"A": "b"}})) == BODY


def test_attachments_are_forwarded(daemon):
    body = {k: v for k, v in BODY.items() if k != "text"}
    body["content"] = [
        {"type": "text", "text": "照图上的改"},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,eA=="}},
    ]
    assert daemon.validate_command(steer(body)) == body


@pytest.mark.parametrize(
    "change",
    [
        {"content": []},
        {"content": "x"},
        {"content": [{"type": "tool_result"}]},
        {"session_id": "../x"},
        {"session_id": None},
        {"steer_id": ""},
        {"steer_id": "a b"},
        {"text": ""},
        {"text": 1},
        {"text": "x" * 100_001},
    ],
)
def test_malformed_bodies_are_refused(daemon, change):
    with pytest.raises(ValueError):
        daemon.validate_command(steer({**BODY, **change}))


async def test_an_assistant_turn_gets_it_in_its_own_sandbox(daemon, monkeypatch):
    drivers = FakeDrivers(monkeypatch)
    daemon.assistant_only = True
    daemon.assistant.sockets["codex", "s-1"] = "/run/a1/d.sock"
    sent = await run(daemon, steer(BODY))
    assert sent[0]["status_code"] == 200
    assert drivers.requests == [("d.sock", "POST", "/steer", BODY)]
    assert (await run(daemon, steer(BODY, provider="claude")))[0]["status_code"] == 404


async def test_it_goes_to_the_driver_running_the_turn(daemon, monkeypatch):
    """换代之后，那一轮还在旧驱动上。"""
    drivers = FakeDrivers(monkeypatch)
    daemon.driver_gen["codex"] = 2
    daemon.task_info["other"] = turn(2, session_id="s-2")
    daemon.task_info["turn"] = turn(1)
    sent = await run(daemon, steer(BODY))
    assert sent[0]["status_code"] == 200 and body_of(sent) == b'{"ok":true}'
    assert drivers.requests == [(daemon.socket_path("codex", 1).name, "POST", "/steer", BODY)]


async def test_without_a_running_turn_it_is_a_404(daemon, monkeypatch):
    drivers = FakeDrivers(monkeypatch)
    daemon.task_info["claude-turn"] = turn(0, provider="claude")
    sent = await run(daemon, steer(BODY))
    assert sent[0]["status_code"] == 404 and drivers.requests == []


async def test_it_takes_no_slot(daemon):
    async def api(path, body, **_):
        return {"commands": [steer(BODY, identity="steer-1")], "cancelled": [], "lease_seconds": 40}

    release = asyncio.Event()

    async def execute(cmd):
        await release.wait()

    daemon.api, daemon.execute = api, execute
    await daemon.poll_once()
    assert daemon.live_calls == {"steer-1"} and daemon.occupied_slots() == 0
    release.set()
    await asyncio.gather(*daemon.tasks.values())
