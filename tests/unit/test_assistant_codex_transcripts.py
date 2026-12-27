"""受管 Codex 助理的转录：正常的线程号与对话记录要能接上，不合规的线程号整包不要。"""

import uuid

import pytest

from runtime_daemon import transcripts
from tests.unit.test_assistant_node_transcripts import bundle, names, touch


@pytest.fixture
def managed(tmp_path):
    """受管轮次的目录：宿主启动前就建好了 skills。"""
    root = tmp_path / "turn"
    (root / "skills").mkdir(parents=True)
    return root


def test_managed_codex_session_continues_from_its_transcript(tmp_path, managed):
    thread = str(uuid.uuid4())
    rollout = f"config/sessions/2026/11/12/rollout-2026-11-12T08-00-00-{thread}.jsonl"
    binding = "driver/s1/codex_thread.txt"
    source = tmp_path / "previous"
    (source / "skills").mkdir(parents=True)
    # 驱动写的线程号带换行；对话记录跨过一次读写的大小。
    touch(source / binding, f"{thread}\n".encode())
    history = b'{"type":"session_meta"}\n' * 50_000
    touch(source / rollout, history)
    touch(source / "config/sessions/notes.md")
    data = transcripts.pack(source, "codex", "s1")
    assert data is not None and names(data) == [rollout, binding]

    assert transcripts.unpack(managed, "codex", "s1", data) == 2

    assert (managed / binding).read_bytes() == f"{thread}\n".encode()
    assert (managed / rollout).read_bytes() == history
    # 接着聊完再打包，下一轮还能接上。
    again = transcripts.pack(managed, "codex", "s1")
    assert again is not None and names(again) == [rollout, binding]


@pytest.mark.parametrize(
    "thread",
    [b"", b"-c", b"a b", b"a\nb", b"a/../b", b"a" * 201],
    ids=["empty", "option", "space", "newline", "path", "too-long"],
)
def test_managed_codex_thread_that_is_not_a_plain_id_drops_the_bundle(managed, thread):
    data = bundle(
        ("config/sessions/r.jsonl", None, b"rollout"),
        ("driver/s1/codex_thread.txt", None, thread),
    )
    with pytest.raises(transcripts.BadBundle):
        transcripts.unpack(managed, "codex", "s1", data)
    # 已写出的对话记录也收回：没有线程号的记录接不上。
    assert [p.name for p in managed.iterdir()] == ["skills"]
