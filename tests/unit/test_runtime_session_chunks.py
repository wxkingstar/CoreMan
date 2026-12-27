"""换机搬长会话：平台按 2 MB 一块送过来，目标节点收齐、核对过才换上。"""

import base64
import hashlib
import json
import uuid

import pytest

from runtime_daemon.agent import SESSION_CHUNK, Agent, OperationError

SESSION = "11111111-2222-4333-8444-555555555555"


@pytest.fixture
def agent(tmp_path):
    root = tmp_path / "workspaces"
    (root / "alpha").mkdir(parents=True)
    return Agent(
        root=root,
        home=tmp_path / "home",
        api_url="http://localhost",
        token="synthetic-test-token-123456789",
        relay_id="relay-1",
    )


class Transfer:
    """平台一侧：一份会话记录，按偏移取一块送出去。"""

    def __init__(self, agent, content: bytes) -> None:
        self.agent, self.content, self.id = agent, content, str(uuid.uuid4())
        self.target = agent.claude_project_dir("alpha") / f"{SESSION}.jsonl"

    def send(self, offset: int, length: int, **override) -> dict:
        return self.agent.dispatch(
            {
                "type": "session-import",
                "working_dir": "alpha",
                "bot_id": "b1",
                "transfer_id": self.id,
                "area": "project",
                "path": self.target.name,
                "offset": offset,
                "size": len(self.content),
                "hash": hashlib.sha256(self.content).hexdigest(),
                "data": base64.b64encode(self.content[offset : offset + length]).decode(),
                **override,
            }
        )


def test_long_conversation_is_installed_only_after_its_last_chunk(agent):
    line = json.dumps({"type": "user", "text": "y" * 1000}).encode() + b"\n"
    transfer = Transfer(agent, line * (2 * SESSION_CHUNK // len(line) + 50))
    transfer.target.parent.mkdir(parents=True)
    transfer.target.write_text("older copy")
    size, target = len(transfer.content), transfer.target
    assert transfer.send(0, SESSION_CHUNK) == {"success": True, "received": SESSION_CHUNK}
    assert transfer.send(SESSION_CHUNK, SESSION_CHUNK) == {
        "success": True,
        "received": 2 * SESSION_CHUNK,
    }
    # 没收齐之前，会话还是原来那份。
    assert target.read_text() == "older copy"
    last = transfer.send(2 * SESSION_CHUNK, SESSION_CHUNK)
    assert last == {"success": True, "received": size, "installed": True}
    assert target.read_bytes() == transfer.content
    assert target.stat().st_mode & 0o777 == 0o600
    assert list(target.parent.iterdir()) == [target]


def test_chunks_out_of_order_are_refused_and_do_not_spoil_the_transfer(agent):
    transfer = Transfer(agent, bytes(range(30)))
    transfer.send(0, 10)
    # 跳过一块、重发一块、一次给到超出总长，都不收。
    for offset, length in ((20, 10), (0, 10)):
        with pytest.raises(OperationError, match="顺序不正确"):
            transfer.send(offset, length)
    with pytest.raises(OperationError, match="顺序不正确"):
        transfer.send(10, 20, data=base64.b64encode(bytes(21)).decode())
    assert not transfer.target.exists()
    # 拒绝的那几块没写进去：接着按顺序送，内容完整。
    transfer.send(10, 10)
    assert transfer.send(20, 10)["installed"] is True
    assert transfer.target.read_bytes() == transfer.content


def test_two_transfers_of_the_same_conversation_do_not_mix(agent):
    stale, fresh = Transfer(agent, b"a" * 20), Transfer(agent, b"b" * 20)
    stale.send(0, 10)
    fresh.send(0, 10)
    assert fresh.send(10, 10)["installed"] is True
    assert fresh.target.read_bytes() == b"b" * 20


def test_a_chunk_over_the_size_limit_is_refused(agent):
    transfer = Transfer(agent, bytes(SESSION_CHUNK + 1))
    with pytest.raises(OperationError, match="分块大小"):
        transfer.send(0, SESSION_CHUNK + 1)
    assert not transfer.target.exists()


def test_a_conversation_damaged_on_the_way_can_be_sent_again(agent):
    transfer = Transfer(agent, bytes(range(20)))
    transfer.send(0, 10)
    with pytest.raises(OperationError, match="校验失败"):
        transfer.send(10, 10, data=base64.b64encode(bytes(10)).decode())
    assert not transfer.target.exists()
    transfer.send(0, 10)
    assert transfer.send(10, 10)["installed"] is True
    assert transfer.target.read_bytes() == transfer.content


@pytest.mark.parametrize(
    "broken",
    [
        {"transfer_id": "short"},
        {"transfer_id": "../../" + "a" * 20},
        {"size": "20"},
        {"size": -1},
        {"size": 512 * 1024 * 1024 + 1},
        {"hash": "A" * 64},
        {"hash": None},
    ],
    ids=str,
)
def test_unusable_transfer_parameters_are_refused_before_writing(agent, broken):
    transfer = Transfer(agent, bytes(20))
    with pytest.raises(OperationError, match="会话迁移参数无效"):
        transfer.send(0, 10, **broken)
    assert not transfer.target.parent.exists()
