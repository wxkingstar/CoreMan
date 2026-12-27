"""节点上几件事同时到：后到的等前一件做完再接着做，不会把它做到一半的东西盖掉、删掉。"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import os
import socket
import threading
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from runtime_daemon import browser_files, direct_transfer, nodecache
from runtime_daemon import seats as seats_module
from runtime_daemon.agent import Agent, OperationError
from runtime_daemon.daemon import FrameBatcher
from runtime_daemon.direct_transfer import DirectTransfer
from runtime_daemon.seats import DEFAULT, SeatLogins, Seats

# 只在卡住时才等满的上限。
LIMIT = 15


class Gate:
    """先到的那件事停在半路，后到的走到头或停下来等锁，再放先到的走完。"""

    def __init__(self) -> None:
        self.halfway, self.go, self.settled = (threading.Event() for _ in range(3))
        self.first: threading.Thread | None = None

    def lock(self) -> Any:
        """换掉被测对象的锁：行为一样，有人排队时说一声。"""
        gate, real = self, threading.Lock()

        class Lock:
            def __enter__(self) -> None:
                if not real.acquire(blocking=False):
                    gate.settled.set()
                    assert real.acquire(timeout=LIMIT), "一直没等到锁"

            def __exit__(self, *_: object) -> None:
                real.release()

        return Lock()

    def stop(self) -> None:
        """只有先到的那件停一次；后到的照走。"""
        if threading.current_thread() is self.first and not self.halfway.is_set():
            self.halfway.set()
            assert self.go.wait(LIMIT), "没有人放行"

    def before(self, call: Callable[..., Any]) -> Callable[..., Any]:
        def wrapped(*args: Any, **kwargs: Any) -> Any:
            self.stop()
            return call(*args, **kwargs)

        return wrapped

    def after(self, call: Callable[..., Any]) -> Callable[..., Any]:
        def wrapped(*args: Any, **kwargs: Any) -> Any:
            result = call(*args, **kwargs)
            self.stop()
            return result

        return wrapped

    def meet(self, first: Callable[[], Any], second: Callable[[], Any]) -> list[Any]:
        """返回两件事各自的结果；抛了异常的放异常本身。"""
        results: list[Any] = [None, None]

        def run(index: int, call: Callable[[], Any]) -> None:
            try:
                results[index] = call()
            except Exception as exc:
                results[index] = exc
            finally:
                (self.settled if index else self.halfway).set()

        self.first = threading.Thread(target=run, args=(0, first), daemon=True)
        second_thread = threading.Thread(target=run, args=(1, second), daemon=True)
        self.first.start()
        try:
            assert self.halfway.wait(LIMIT) and self.first.is_alive(), f"没停在半路：{results[0]}"
            second_thread.start()
            assert self.settled.wait(LIMIT), "后到的既没做完也没在等"
        finally:
            self.go.set()
        for thread in (self.first, second_thread):
            thread.join(LIMIT)
            assert not thread.is_alive(), "没有做完"
        return results


# ---- 记忆目录 ---------------------------------------------------------------------------


def test_two_turns_starting_together_move_the_memory_once(tmp_path):
    """同一员工两轮对话同时开始，都要先把旧记忆挪过来：只挪一次，没挪完不开聊，原来的一份也不丢。"""
    agent = Agent(
        root=tmp_path / "workspaces",
        home=tmp_path / "home",
        api_url="https://example.com",
        token="synthetic-test-token-123456789",
        relay_id="test",
    )
    folder = agent.root / "demo-bot"
    folder.mkdir(parents=True)
    legacy = agent.legacy_memory_dir(folder)
    legacy.mkdir(parents=True)
    (legacy / "MEMORY.md").write_text("记过的事")
    gate = Gate()
    agent.memory_lock = gate.lock()
    agent.merge_legacy_memory = gate.before(agent.merge_legacy_memory)

    def start() -> tuple[Path, str]:
        # 返回就要开始聊天了，这时旧记忆得已经在里面。
        memory = agent.ensure_memory_layout(str(folder))
        return memory, (memory / "MEMORY.md").read_text()

    target = folder / ".coreman-memory"
    assert gate.meet(start, start) == [(target, "记过的事")] * 2
    assert legacy.is_symlink() and legacy.resolve() == target
    (kept,) = legacy.parent.glob("memory.migrated-*")
    assert not kept.is_symlink() and (kept / "MEMORY.md").read_text() == "记过的事"


# ---- 回传数据帧 -------------------------------------------------------------------------


async def test_a_batch_that_fails_while_another_is_on_its_way_is_sent_again():
    """上一批还没送到，下一批又写满了、又恰好没送成：没送成的要补送，回答不能缺一截。"""
    arrived: dict[int, bytes] = {}
    first_on_its_way, let_go = asyncio.Event(), asyncio.Event()
    calls = 0

    async def send(frames: list[dict]) -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            first_on_its_way.set()
            await let_go.wait()
        elif calls == 2:
            raise ConnectionError("网络断了一下")
        for frame in frames:
            arrived[frame["seq"]] = base64.b64decode(frame["data"])

    batcher = FrameBatcher(send)
    pieces = [bytes([letter]) * FrameBatcher.MAX_BYTES for letter in b"ab"]
    async with asyncio.timeout(LIMIT):
        first = asyncio.create_task(batcher.add(pieces[0]))
        await first_on_its_way.wait()
        second = asyncio.create_task(batcher.add(pieces[1]))
        for _ in range(20):  # 让它走到头或停下来等前一批
            await asyncio.sleep(0)
        let_go.set()
        await first
        with pytest.raises(ConnectionError):
            await second
        await batcher.finish()
    assert b"".join(arrived[seq] for seq in sorted(arrived)) == b"".join(pieces)
    assert sorted(arrived) == list(range(len(arrived)))


# ---- 节点清理 ---------------------------------------------------------------------------


def test_instances_waking_up_together_clean_the_node_once(tmp_path, monkeypatch):
    """一台机器上几个实例同时到点：一个在清理，别的直接跳过，不一起扫盘。"""
    monkeypatch.setattr(nodecache.tempfile, "gettempdir", lambda: str(tmp_path))
    gate = Gate()
    monkeypatch.setattr(nodecache, "trim_go_cache", gate.before(nodecache.trim_go_cache))
    monkeypatch.setenv("GOCACHE", str(tmp_path / "go-build"))

    def clean() -> dict[str, int] | None:
        return nodecache.run(
            tmp_path, tmp_path / "workspace", tmp_path / "projects", tmp_path / "sessions"
        )

    first, second = gate.meet(clean, clean)
    assert first is not None and not isinstance(first, Exception)
    assert second is None


# ---- 席位 -------------------------------------------------------------------------------


@pytest.fixture
def seats(tmp_path, monkeypatch):
    # 席位会写进程环境；monkeypatch 记下原值，用例结束还原。
    for key in (*seats_module.ENV_KEY.values(), seats_module.CLAUDE_TOKEN_ENV):
        monkeypatch.setenv(key, "")
        monkeypatch.delenv(key)
    return Seats(tmp_path / "data", {}, lambda: None, home=tmp_path / "home")


def test_seats_added_together_stay_within_the_limit(seats, monkeypatch):
    monkeypatch.setattr(seats_module, "MAX_SEATS", 1)
    gate = Gate()
    seats.lock = gate.lock()
    seats.link_shared = gate.before(seats.link_shared)
    made, refused = gate.meet(
        lambda: seats.create("claude", "甲"), lambda: seats.create("claude", "乙")
    )
    assert seats.ids("claude") == [DEFAULT, made]
    assert isinstance(refused, OperationError) and "上限" in str(refused)


def test_a_seat_being_switched_to_cannot_be_removed_meanwhile(seats, monkeypatch):
    monkeypatch.setenv("PATH", "/nonexistent")  # 没有 CLI 时退出登录失败也照样删
    spare = seats.create("claude", "备用")
    gate = Gate()
    seats.lock = gate.lock()
    seats.link_shared = gate.before(seats.link_shared)
    switched, removed = gate.meet(
        lambda: seats.activate("claude", spare), lambda: seats.remove("claude", spare)
    )
    assert switched is None
    assert isinstance(removed, OperationError) and "当前席位" in str(removed)
    assert seats.active("claude") == spare and seats.directory("claude", spare).is_dir()


def test_saving_a_token_does_not_undo_a_seat_switch(seats):
    """旧席位的令牌刚存好、正要写进环境时换了席位：之后起的 CLI 用新席位，不能又变回旧的。"""
    spare = seats.create("claude", "备用")
    gate = Gate()
    seats.lock = gate.lock()
    seats.env = gate.after(seats.env)
    token = "sk-ant-oat01-" + "A" * 60
    assert gate.meet(
        lambda: seats.save_claude_token(DEFAULT, token),
        lambda: seats.activate("claude", spare),
    ) == [None, None]
    assert os.environ["CLAUDE_CONFIG_DIR"] == str(seats.directory("claude", spare))
    assert seats_module.CLAUDE_TOKEN_ENV not in os.environ


def test_a_new_login_is_used_when_the_seat_is_switched_to_right_away(seats, tmp_path):
    """备用席位刚重新登录、令牌还没放好就切过去：用上的是新令牌，不是上次那份。"""
    spare = seats.create("antigravity", "备用")
    stored = seats.antigravity_token(spare)
    stored.parent.mkdir(parents=True, exist_ok=True)
    stored.write_text("old")
    fresh = tmp_path / "fresh-token"
    fresh.write_text("new")
    gate = Gate()
    seats.lock = gate.lock()
    seats.antigravity_token = gate.after(seats.antigravity_token)
    assert gate.meet(
        lambda: seats.save_antigravity_token(spare, fresh),
        lambda: seats.activate("antigravity", spare),
    ) == [None, None]
    assert (seats.home / seats_module.ANTIGRAVITY_TOKEN).read_text() == "new"


def test_starting_an_api_key_login_twice_keeps_only_the_last(monkeypatch, tmp_path):
    """同一席位连点两次登录：只有后一次的能填 Key，先前那个作废。"""
    logins, gate = SeatLogins(), Gate()
    logins.lock = gate.lock()
    keys = iter(("one", "two"))
    monkeypatch.setattr(
        seats_module, "secrets", SimpleNamespace(token_urlsafe=gate.before(lambda _: next(keys)))
    )
    env = {seats_module.SEAT_HOME_ENV: str(tmp_path / "seat")}

    def start() -> str:
        return logins.start("opencode", DEFAULT, env, tmp_path)["session_id"]

    first, second = gate.meet(start, start)
    monkeypatch.undo()
    with pytest.raises(OperationError, match="过期"):
        logins.complete(first, "opencode", DEFAULT, "example-key-123")
    assert logins.complete(second, "opencode", DEFAULT, "example-key-123")["success"] is True


def test_turns_starting_together_ask_for_the_opencode_version_once(monkeypatch):
    started = []

    def cli(command: list[str], **_: Any) -> SimpleNamespace:
        started.append(command)
        return SimpleNamespace(stdout="opencode 1.2.3\n")

    gate = Gate()
    monkeypatch.setattr(seats_module, "_opencode_generation", {"value": 0, "at": 0.0})
    monkeypatch.setattr(seats_module, "_opencode_generation_lock", gate.lock())
    monkeypatch.setattr(seats_module.subprocess, "run", gate.before(cli))
    generation = seats_module.opencode_generation
    assert gate.meet(generation, generation) == [1, 1]
    assert started == [["opencode", "--version"]]


# ---- 局域网直传 -------------------------------------------------------------------------


@pytest.fixture
def ports() -> list[int]:
    """先后开过的下载口。"""
    return []


@pytest.fixture
def source(tmp_path, monkeypatch, ports):
    """源节点：证书用假的，下载口由系统挑一个空闲端口、不包 TLS。"""

    class Context:
        def __init__(self, *_: object) -> None: ...

        def load_cert_chain(self, *_: object) -> None: ...

        def wrap_socket(self, sock: socket.socket, **_: object) -> socket.socket:
            ports.append(sock.getsockname()[1])
            return sock

    monkeypatch.setattr(direct_transfer.ssl, "SSLContext", Context)
    node = DirectTransfer("office", "127.0.0.1:20000", tmp_path / "node")
    node.port = 0
    node.ensure_cert = lambda: None
    yield node
    node.close()


def test_two_transfers_starting_together_share_one_download_port(source, ports, tmp_path):
    """两位员工同时换机：下载口只开一次，两个压缩包都能直连下载。"""
    gate = Gate()
    source.lock = gate.lock()
    source.ensure_cert = gate.before(source.ensure_cert)
    packs = {token * 64: tmp_path / token for token in "ab"}
    calls = [lambda t=token, p=path: source.serve(t, p) for token, path in packs.items()]
    assert gate.meet(*calls) == [True, True]
    assert len(ports) == 1 and all(source.serving(token, path) for token, path in packs.items())


def test_closing_while_the_download_port_opens_leaves_nothing_listening(source, ports):
    gate = Gate()
    source.lock = gate.lock()
    source.ensure_cert = gate.before(source.ensure_cert)
    opened, closed = gate.meet(source.start, source.close)
    assert opened is None and closed is None
    (port,) = ports
    with socket.socket() as probe:
        probe.settimeout(LIMIT)
        assert probe.connect_ex(("127.0.0.1", port)) != 0


def test_withdrawing_one_pack_keeps_another_registered_meanwhile(source, tmp_path):
    """一个压缩包传完撤下时，另一位员工的刚好登记上：不能跟着一起没了。"""
    gate = Gate()

    class Pack(type(tmp_path)):  # 撤下时逐个比对路径，停在比对上
        def __ne__(self, other: object) -> bool:
            gate.stop()
            return not self == other

        __eq__ = type(tmp_path).__eq__
        __hash__ = type(tmp_path).__hash__

    done, other = Pack(tmp_path / "done"), tmp_path / "other"
    assert source.serve("a" * 64, done)
    source.lock = gate.lock()
    assert gate.meet(
        lambda: source.withdraw(tmp_path / "done"), lambda: source.serve("b" * 64, other)
    ) == [None, True]
    assert source.serving("b" * 64, other) and source.lookup("a" * 64) is None


def test_packs_registered_together_are_all_available(source, tmp_path, monkeypatch):
    """登记时顺手清掉过期的：清到一半又登记上一个，两个都得在。"""
    gate = Gate()

    class Now(float):  # 逐个比对到期时间，停在比对上
        def __lt__(self, expires: float) -> bool:
            gate.stop()
            return float(self) < expires

    assert source.serve("a" * 64, tmp_path / "a")
    source.lock = gate.lock()
    clock = direct_transfer.time.monotonic
    monkeypatch.setattr(direct_transfer, "time", SimpleNamespace(monotonic=lambda: Now(clock())))
    calls = [lambda n=name: source.serve(n * 64, tmp_path / n) for name in "bc"]
    assert gate.meet(*calls) == [True, True]
    assert all(source.serving(name * 64, tmp_path / name) for name in "abc")


def test_a_download_starting_while_another_pack_is_registered_finds_its_own(
    source, tmp_path, monkeypatch
):
    """另一台节点来下载、正逐个核对令牌时又登记上一个：照样找得到自己的压缩包。"""
    gate = Gate()

    class Now(float):  # 登记算好到期时间、正要放进去时停下
        def __add__(self, ttl: float) -> float:
            gate.stop()
            return float(self) + ttl

    def compare(known: str, given: str) -> bool:
        gate.settled.set()
        assert gate.first is not None
        gate.first.join(LIMIT)  # 核对到一半，那边登记完了
        return known == given

    assert source.serve("a" * 64, tmp_path / "a") and source.serve("b" * 64, tmp_path / "b")
    source.lock = gate.lock()
    clock = direct_transfer.time.monotonic
    monkeypatch.setattr(direct_transfer, "time", SimpleNamespace(monotonic=lambda: Now(clock())))
    monkeypatch.setattr(direct_transfer, "hmac", SimpleNamespace(compare_digest=compare))
    assert gate.meet(
        lambda: source.serve("c" * 64, tmp_path / "c"), lambda: source.lookup("b" * 64)
    ) == [True, tmp_path / "b"]


# ---- 浏览器文件 -------------------------------------------------------------------------


def upload(action: str, **data: Any) -> dict:
    return {"action": action, "path": "report.pdf", "transfer_id": "t1", **data}


def test_a_repeated_upload_start_is_refused_and_leaves_no_stray_file(tmp_path, monkeypatch):
    files, gate = browser_files.Files(), Gate()
    files.lock = gate.lock()
    names = iter(("one", "two"))
    monkeypatch.setattr(
        browser_files, "secrets", SimpleNamespace(token_hex=gate.before(lambda _: next(names)))
    )
    first, second = gate.meet(
        *[lambda: files.run(tmp_path, upload("start", size=4)) for _ in range(2)]
    )
    assert first == {}
    assert isinstance(second, ValueError) and str(second) == "transfer_limit"
    # 接着传完：工作目录里只有这份文件，没有写了一半的。
    files.run(tmp_path, upload("write", offset=0, data=base64.b64encode(b"data").decode()))
    files.run(tmp_path, upload("finish", sha256=hashlib.sha256(b"data").hexdigest()))
    assert [p.name for p in tmp_path.iterdir()] == ["report.pdf"]


def test_clearing_expired_uploads_waits_for_the_block_being_written(tmp_path, monkeypatch):
    """到期清理撞上正在写的一块：写完再清，不把它手上的文件关掉。"""
    files, gate = browser_files.Files(), Gate()
    files.run(tmp_path, upload("start", size=4))
    files.lock = gate.lock()
    clock = files.pending[(tmp_path, "report.pdf", "t1")]["expires"]
    monkeypatch.setattr(browser_files, "time", SimpleNamespace(monotonic=lambda: clock))
    monkeypatch.setattr(
        browser_files, "base64", SimpleNamespace(b64decode=gate.before(base64.b64decode))
    )
    block = upload("write", offset=0, data=base64.b64encode(b"data").decode())
    assert gate.meet(lambda: files.run(tmp_path, block), files.sweep) == [{}, None]
    assert list(tmp_path.iterdir()) == [] and files.pending == {}
