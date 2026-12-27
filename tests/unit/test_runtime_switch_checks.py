"""员工换到别的节点时的几道核对：各取各的压缩包、不删别人的文件、依赖没落下、会话没缺一段。"""

import http.client
import logging
import shutil
import ssl
import uuid

import pytest

from runtime_daemon import direct_transfer, session_state, state_mirror, worktree
from runtime_daemon.direct_transfer import DirectError
from runtime_daemon.workspace import STATE_DIR, WORKTREES_DIR
from tests.unit import runtime_delta_helpers as delta
from tests.unit import test_runtime_direct_transfer as direct
from tests.unit import test_runtime_session_state as stored
from tests.unit import test_runtime_state_mirror as mirrored
from tests.unit import test_runtime_switch_transfer as whole
from tests.unit.test_runtime_session_state import talk
from tests.unit.test_runtime_state_mirror import claude_session, codex_session, lines

source, remote = direct.source, whole.remote
platform, pair = stored.platform, stored.pair
codex_pair = mirrored.codex_pair


@pytest.fixture
def agent(tmp_path):
    return delta.make_agent(tmp_path)


# ---- 局域网直连：一台节点上几个员工一起换走 ----


@pytest.mark.skipif(shutil.which("openssl") is None, reason="需要 openssl 生成证书")
def test_packs_of_several_employees_are_served_side_by_side(source, tmp_path, monkeypatch):
    monkeypatch.setattr(direct_transfer, "FETCH_TIMEOUT", 5)
    monkeypatch.setattr(direct_transfer, "FETCH_ATTEMPTS", 1)
    cap = source.capability()
    packs = {"a" * 64: tmp_path / "one.tar", "b" * 64: tmp_path / "two.tar"}
    for number, (token, path) in enumerate(packs.items(), 1):
        path.write_bytes(bytes([number]) * 100_000)
        assert source.serve(token, path)
    first, second = packs

    def fetch(token, name):
        dest = tmp_path / name
        direct_transfer.fetch(cap["address"], token, cap["fingerprint"], 100_000, dest)
        return dest.read_bytes()

    # 第一个员工的下载已经连上、还没传完，第二个照样能传。
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname, context.verify_mode = False, ssl.CERT_NONE
    slow = http.client.HTTPSConnection("127.0.0.1", source.port, context=context, timeout=5)
    try:
        slow.connect()
        assert fetch(second, "two") == packs[second].read_bytes()
        slow.request("GET", "/pack", headers={"Authorization": f"Bearer {first}"})
        assert slow.getresponse().read() == packs[first].read_bytes()
    finally:
        slow.close()

    # 第一个传完撤掉，第二个的还在。
    source.withdraw(packs[first])
    assert source.serving(second, packs[second]) and source.busy()
    assert fetch(second, "two-again") == packs[second].read_bytes()
    with pytest.raises(DirectError, match="拒绝"):
        fetch(first, "one-again")
    source.withdraw(packs[second])
    assert not source.busy()


# ---- 收尾：源上删掉的文件目标上也删 ----


def test_deleted_list_cannot_reach_other_employees_files(agent, remote, monkeypatch):
    repo = whole.make_source(agent, remote)
    other = agent.root / "other"
    other.mkdir()
    for name in ("absolute.txt", "linked.txt"):
        (other / name).write_text("theirs\n")
    # 仓库里提交过一个指到外面去的目录链接：名字上看不出越界。
    (repo / "shared").symlink_to(other)
    whole.git(repo, "add", "shared")
    whole.git(repo, "commit", "-q", "-m", "link")
    climbs = {f"up-{depth}.txt": "../" * depth for depth in range(1, 6)}
    for name in climbs:
        (other / name).write_text("theirs\n")
    names = [str(other / "absolute.txt"), "shared/linked.txt"]
    names += [f"{climb}other/{name}" for name, climb in climbs.items()]
    dispatch = agent.dispatch

    def finish(data):
        if data["type"] == "workspace-finish":
            for repo in data["repos"]:
                # 正常的那项排在最后：前面跳过的不能把它也跳过去。
                repo["deleted"] = [*names, *repo["deleted"]]
        return dispatch(data)

    monkeypatch.setattr(agent, "dispatch", finish)

    whole.migrate(agent, "one", "two")

    assert {p.name for p in other.iterdir()} == {"absolute.txt", "linked.txt", *climbs}
    target = agent.root / "two" / "src" / "app"
    assert (target / "shared").is_symlink()
    assert not (target / "gone.txt").exists()
    assert (target / "tracked.txt").read_text() == "v3 not committed\n"


# ---- 会话 worktree 里点名带走的依赖 ----


@pytest.fixture
def session_tree(agent):
    """开发模式的工作目录和一个有改动的会话 worktree；依赖目录不进 Git。"""
    one = agent.root / "one"
    delta.git(agent.root, "init", "-q", "-b", "main", str(one))
    (one / ".gitignore").write_text("node_modules/\nvendor/\nreports/\n")
    (one / "app.js").write_text("one\n")
    delta.git(one, "add", ".")
    delta.git(one, "commit", "-q", "-m", "init")
    delta.call(agent, "init", "one")
    tree = worktree.ensure(one, "s1")
    (tree / "app.js").write_text("two\n")
    return tree


@pytest.mark.parametrize("where", ["node_modules", "vendor/web/node_modules", "partly-tracked"])
def test_named_dependencies_of_a_session_worktree_travel(agent, session_tree, where):
    folder = "node_modules" if where == "partly-tracked" else where
    installed = session_tree / folder / "dep" / "index.js"
    installed.parent.mkdir(parents=True)
    installed.write_text("module.exports = 1\n")
    if where == "partly-tracked":
        # 仓库里提交了其中一个文件：Git 不再把整个目录当成被忽略的，逐项列出来。
        (session_tree / folder / "patched.js").write_text("patched\n")
        delta.git(session_tree, "add", "-f", f"{folder}/patched.js")
        delta.git(session_tree, "commit", "-q", "-m", "patch")
    built = session_tree / "reports" / "app.js"
    built.parent.mkdir()
    built.write_text("built\n")
    delta.call(agent, "init", "two")
    moved = agent.root / "two" / WORKTREES_DIR / "s1"

    # 平台没点名：当成能重新装的，不带。
    delta.sync(agent, "one", "two", final=False, tolerant=True)
    assert (moved / "app.js").read_text() == "two\n"
    assert not (moved / folder / "dep").exists()

    delta.sync(agent, "one", "two", carry=[f"{WORKTREES_DIR}/s1/{folder}"])
    assert (moved / folder / "dep" / "index.js").read_text() == "module.exports = 1\n"
    # 只带点了名的，别的被忽略的目录照旧不带。
    assert not (moved / "reports").exists()


def test_named_dependencies_of_an_unchanged_session_worktree_travel(agent, session_tree):
    """没有改动的 worktree 本来只带一个标记、到了那边再检出：点了名的依赖不能跟着省掉。"""
    (session_tree / "app.js").write_text("one\n")
    installed = session_tree / "node_modules" / "dep" / "index.js"
    installed.parent.mkdir(parents=True)
    installed.write_text("module.exports = 1\n")
    delta.call(agent, "init", "two")

    delta.sync(agent, "one", "two", carry=[f"{WORKTREES_DIR}/s1/node_modules"])

    moved = agent.root / "two" / WORKTREES_DIR / "s1"
    assert (moved / "node_modules" / "dep" / "index.js").read_text() == "module.exports = 1\n"


# ---- 从平台取回会话 ----


@pytest.mark.parametrize("missing", [0, 1, 2], ids=["first", "middle", "last"])
def test_fetched_session_with_a_missing_part_is_not_installed(pair, platform, missing, caplog):
    a, b = pair
    sid = str(uuid.uuid4())
    turns = [f'{{"n":{number}}}\n' for number in range(3)]
    for text in turns:
        talk(a, sid, text)
    blobs = platform.rows[sid]["blobs"]
    assert len(blobs) == 3
    lost = blobs.pop(missing)

    with caplog.at_level(logging.INFO, logger="coreman-runtime"):
        b.start(sid, has_fallback=True)

    # 用文本续接，不接着一份中间是空字节的记录聊；也没有记成「本机这份已是最新」。
    assert not b.native(sid).exists()
    root = session_state.directory(b.agent.data_dir, b.agent.workspace("one"))
    folder = root / STATE_DIR / "claude" / sid
    assert not (folder / state_mirror.MANIFEST).exists()
    assert not (folder / session_state.RECORD).exists()
    messages = [record.getMessage() for record in caplog.records]
    assert any("session state not fetched" in text for text in messages)
    assert not any("session state fetched" in text for text in messages)

    # 平台那边补齐之后，照常取回完整的。
    blobs.insert(missing, lost)
    b.start(sid)
    assert b.native(sid).read_text() == "".join(turns)


# ---- 工作目录里的会话镜像 ----


def test_own_mirror_that_does_not_match_leaves_the_local_session_alone(tmp_path):
    """镜像是本机自己写的，却和本机的记录对不上：是镜像被动过，不是在别处续过。"""
    node = mirrored.make_agent(tmp_path)
    (node.root / "one").mkdir()
    sid = str(uuid.uuid4())
    claude_session(node, sid, lines(20, "a"))
    assert state_mirror.mirror(node, "one", sid) == "mirrored"
    local = claude_session(node, sid, lines(2, "b"))
    queue = state_mirror.MirrorQueue({"claude": node})
    turn = queue.admit("claude", "one", sid, {})

    queue.prepare(turn, has_fallback=True)

    assert local.read_text() == lines(2, "b")
    # 没有改名留底的那份：这一轮就是接着本机的会话。
    assert sorted(p.name for p in local.parent.iterdir()) == [sid, f"{sid}.jsonl"]
    queue.finish(turn)


@pytest.mark.parametrize("case", ["damaged-binding", "missing-binding", "linked-rollout"])
def test_mirror_that_would_be_refused_here_is_not_offered(codex_pair, tmp_path, case):
    a, b = codex_pair
    sid = str(uuid.uuid4())
    rollout = codex_session(a, sid)
    assert state_mirror.mirror(a, "one", sid) == "mirrored"
    assert state_mirror.status(b, "one", [sid]) == {"current": [sid], "available": [sid]}
    outside = tmp_path / "elsewhere.jsonl"
    outside.write_text("someone else\n")
    binding = f"{sid}/codex_thread.txt"
    if case == "damaged-binding":
        mirrored.rewrite_mirror_file(a, sid, "relay", binding, b"x" * 36)
    elif case == "missing-binding":
        (mirrored.folder_of(a, sid) / "files" / "relay" / binding).unlink()
    else:
        local = b.codex_sessions_dir() / rollout.relative_to(a.codex_sessions_dir())
        local.parent.mkdir(parents=True)
        local.symlink_to(outside)

    # 报成能用的话平台就不逐个搬了，恢复又被拒绝，这个会话的上下文就没了。
    assert state_mirror.status(b, "one", [sid]) == {"current": [], "available": []}
    assert state_mirror.restore(b, "one", sid) == "none"
    assert not (b.sessions_dir / sid / "codex_thread.txt").exists()
    assert outside.read_text() == "someone else\n"
