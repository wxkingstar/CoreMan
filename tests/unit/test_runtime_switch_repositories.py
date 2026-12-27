"""换机时的仓库与大小上限：目标重新克隆后盖上改动、停在哪个提交、哪些要整仓复制；缓存坏了照常。"""

import hashlib
import shutil
import sqlite3
import uuid

import pytest

from runtime_daemon import workspace
from runtime_daemon.agent import Agent, OperationError
from tests.unit import test_runtime_switch_transfer as whole
from tests.unit.runtime_delta_helpers import call, git, make_agent
from tests.unit.test_runtime_switch_transfer import REMOTE_URL, migrate

remote = whole.remote


@pytest.fixture
def agent(tmp_path):
    return make_agent(tmp_path)


@pytest.fixture
def app(agent, remote, tmp_path):
    """工作目录 one 里从远端克隆来的仓库 app：两次提交都推送过，源码分几层目录。"""
    seed = tmp_path / "seed"
    (seed / "src/sub").mkdir(parents=True)
    for name in ("src/a.py", "src/b.py", "src/sub/c.py"):
        (seed / name).write_text(f"# {name}\n")
    git(seed, "add", ".")
    git(seed, "commit", "-q", "-m", "sources")
    git(seed, "push", "-q", str(remote), "main")
    call(agent, "init", "one")
    repo = agent.root / "one" / "app"
    git(agent.root / "one", "clone", "-q", str(remote), str(repo))
    git(repo, "remote", "set-url", "origin", REMOTE_URL)
    return repo


# ---- 目标重新克隆，再盖上带过去的改动 ----


def test_changes_in_nested_folders_keep_the_committed_files_around_them(agent, app):
    (app / "src/a.py").write_text("changed\n")
    (app / "src/new.py").write_text("new\n")
    (app / "src/sub/new.py").write_text("deeper\n")
    export = migrate(agent, "one", "two")
    assert len(export["repos"]) == 1
    target = agent.root / "two" / "app"
    assert (target / "src/a.py").read_text() == "changed\n"
    assert (target / "src/new.py").read_text() == "new\n"
    assert (target / "src/sub/new.py").read_text() == "deeper\n"
    # 同一目录里没改过的已提交文件都在，不能变成一片「已删除」。
    assert (target / "src/b.py").read_text() == "# src/b.py\n"
    assert (target / "src/sub/c.py").read_text() == "# src/sub/c.py\n"
    assert git(target, "status", "--porcelain", "-uall").splitlines() == [
        "M src/a.py",
        "?? src/new.py",
        "?? src/sub/new.py",
    ]


def test_folder_and_link_swapped_since_the_commit_arrive_swapped(agent, app, remote, tmp_path):
    """提交里是链接、现在是目录，或反过来：以现在的为准，不能顺着链接改到它指向的目录里。"""
    seed = tmp_path / "seed"
    (seed / "docs").mkdir()
    (seed / "docs/a.py").write_text("# docs/a.py\n")
    (seed / "shared").symlink_to("src")
    git(seed, "add", ".")
    git(seed, "commit", "-q", "-m", "docs")
    git(seed, "push", "-q", str(remote), "main")
    git(app, "fetch", "-q", str(remote), "main:refs/remotes/origin/main")
    git(app, "merge", "-q", "--ff-only", "origin/main")

    (app / "shared").unlink()
    (app / "shared").mkdir()
    (app / "shared/a.py").write_text("own copy\n")
    shutil.rmtree(app / "docs")
    (app / "docs").symlink_to("src")
    # 链接指向的目录里也有改动，一起带过去。
    (app / "src/b.py").write_text("changed\n")
    assert len(migrate(agent, "one", "two")["repos"]) == 1
    target = agent.root / "two" / "app"
    assert not (target / "shared").is_symlink() and (target / "docs").is_symlink()
    assert [p.name for p in (target / "shared").iterdir()] == ["a.py"]
    assert (target / "shared/a.py").read_text() == "own copy\n"
    assert (target / "src/a.py").read_text() == "# src/a.py\n"
    assert (target / "src/b.py").read_text() == "changed\n"
    assert git(target, "status", "--porcelain") == git(app, "status", "--porcelain")


@pytest.mark.parametrize("pushed", [True, False])
def test_repository_parked_on_a_commit_stays_parked_there(agent, app, pushed):
    """源仓库没在分支上：目标停在同一个提交，也不在分支上；提交没推送过的随描述带过去。"""
    main = git(app, "rev-parse", "main")
    git(app, "checkout", "-q", "--detach", "main~1")
    if not pushed:
        (app / "tracked.txt").write_text("local\n")
        git(app, "commit", "-q", "-am", "local only")
    head = git(app, "rev-parse", "HEAD")
    export = migrate(agent, "one", "two")
    (described,) = export["repos"]
    assert described["branch"] == "" and bool(described["bundle"]) is not pushed
    target = agent.root / "two" / "app"
    assert git(target, "rev-parse", "HEAD") == head
    assert git(target, "branch", "--show-current") == ""
    # 本地分支还在原来的提交上，没有被带着走。
    assert git(target, "rev-parse", "main") == main != head
    assert git(target, "status", "--porcelain") == ""


def test_clone_that_ends_on_another_commit_is_refused_and_copied_whole(agent, app):
    """描述里的 HEAD 与分支的提交对不上（出描述的途中又提交了一次）：不能换到别的版本上接着做。"""
    (described,) = call(agent, "export", "one", git=True)["repos"]
    described["head"] = git(app, "rev-parse", "main~1")
    with pytest.raises(OperationError, match="HEAD 与源仓库不一致"):
        call(agent, "clone", "two", transfer_id=str(uuid.uuid4()), repo=described)
    assert not (agent.root / "two").exists()
    migrate(agent, "one", "two", expand=["app"])
    target = agent.root / "two" / "app"
    assert git(target, "rev-parse", "HEAD") == git(app, "rev-parse", "HEAD")


@pytest.mark.parametrize("kind", ["gitmodules", "shallow", "worktrees", "modules", "lfs"])
def test_repository_a_clone_cannot_restore_is_copied_whole(agent, app, remote, tmp_path, kind):
    assert len(call(agent, "export", "one", git=True)["repos"]) == 1
    if kind == "gitmodules":
        (app / ".gitmodules").write_text(
            '[submodule "lib"]\n\tpath = lib\n\turl = https://example.com/team/lib.git\n'
        )
        git(app, "add", ".gitmodules")
        git(app, "commit", "-q", "-m", "submodule")
    elif kind == "shallow":
        git(app, "fetch", "-q", "--depth", "1", f"file://{remote}", "main")
    elif kind == "worktrees":
        # 建在工作目录之外：只有主仓库里的登记看得出还有一个。
        git(app, "worktree", "add", "-q", "-b", "side", str(tmp_path / "side"))
    elif kind == "modules":
        git(tmp_path, "clone", "-q", "--bare", str(remote), str(app / ".git/modules/lib"))
    else:
        (app / ".git/lfs/objects").mkdir(parents=True)
        (app / ".git/lfs/objects/blob").write_bytes(b"\0" * 64)
    assert (app / ".gitmodules" if kind == "gitmodules" else app / ".git" / kind).exists()

    export = call(agent, "export", "one", git=True)
    assert export["repos"] == []
    listed = {entry["path"] for entry in export["manifest"]}
    kept = [p for p in app.rglob("*") if p.is_file()]
    assert {p.relative_to(agent.root / "one").as_posix() for p in kept} <= listed


# ---- 总大小上限 ----


def test_total_size_is_limited_with_a_wider_limit_for_direct_transfers(agent, monkeypatch):
    call(agent, "init", "one")
    for name in ("a.bin", "b.bin"):
        (agent.root / "one" / name).write_bytes(b"x" * 3000)
    total = call(agent, "export", "one")["total_size"]
    assert total >= 6000

    monkeypatch.setattr(workspace, "MAX_TOTAL", total)
    manifest = call(agent, "export", "one")["manifest"]
    monkeypatch.setattr(workspace, "MAX_TOTAL", total - 1)
    monkeypatch.setattr(workspace, "DIRECT_MAX_TOTAL", total)
    with pytest.raises(OperationError, match="或 4G"):
        call(agent, "export", "one")
    assert call(agent, "export", "one", limits="direct")["total_size"] == total

    # 目标节点按同样的上限核对清单，不收下再说。
    transfer = {"transfer_id": str(uuid.uuid4()), "manifest": manifest}
    with pytest.raises(OperationError, match="超过大小限制"):
        call(agent, "import", "two", **transfer)
    assert not list(agent.root.glob(".coreman-transfer-*"))
    call(agent, "import", "two", **transfer, limits="direct")

    monkeypatch.setattr(workspace, "DIRECT_MAX_TOTAL", total - 1)
    with pytest.raises(OperationError, match="或 32G"):
        call(agent, "export", "one", limits="direct")
    transfer["transfer_id"] = str(uuid.uuid4())
    with pytest.raises(OperationError, match="超过大小限制"):
        call(agent, "import", "two", **transfer, limits="direct")


@pytest.mark.parametrize(("limits", "gigabytes"), [({}, 4), ({"limits": "direct"}, 32)])
def test_receiving_node_accepts_exactly_the_advertised_size(agent, limits, gigabytes):
    """只报清单、不传内容：4G（直连 32G）正好收下，多一个字节就拒绝，不等传满才失败。"""

    def announce(target, size):
        # 分成两个文件：看的是合计，不是单个文件。
        sizes = {"a.bin": 1024**3, "b.bin": size - 1024**3}
        manifest = [
            {"path": n, "size": s, "hash": "0" * 64, "mode": 0o644} for n, s in sizes.items()
        ]
        transfer = str(uuid.uuid4())
        return call(agent, "import", target, transfer_id=transfer, manifest=manifest, **limits)

    assert announce("fits", gigabytes * 1024**3)["success"]
    with pytest.raises(OperationError, match="超过大小限制"):
        announce("over", gigabytes * 1024**3 + 1)


# ---- 增量同步的哈希缓存：只为省时间，坏了不能影响换机 ----


@pytest.fixture
def cached(agent, tmp_path, monkeypatch):
    """节点数据目录里已有缓存库；拨快时钟，刚写的文件也算稳定、会进缓存。"""
    data = tmp_path / "data"
    data.mkdir()
    call(agent, "init", "one")
    (agent.root / "one" / "notes.md").write_text("notes\n")
    now = workspace.wall_ns()
    monkeypatch.setattr(workspace, "wall_ns", lambda: now + 3600 * 10**9)
    agent.data_dir = data
    call(agent, "export", "one", delta=True)
    database = data / workspace.DELTA_DIGEST_DB
    assert database.is_file()
    return database


def restarted(agent, tmp_path):
    """守护进程重启：内存里的缓存没了，下一次增量导出重新读库。"""
    return Agent(
        root=agent.root,
        home=agent.home,
        api_url="https://example.com",
        token="synthetic-test-token-123456789",
        relay_id="test",
        data_dir=tmp_path / "data",
    )


def exported_hashes(agent):
    manifest = call(agent, "export", "one", delta=True)["manifest"]
    return {entry["path"]: entry["hash"] for entry in manifest if "hash" in entry}


@pytest.mark.parametrize("damage", ["garbled", "folder", "read-only", "no-data-dir"])
def test_damaged_hash_cache_does_not_stop_a_switch(agent, cached, tmp_path, damage):
    data = cached.parent
    if damage == "garbled":
        cached.write_bytes(b"power was cut here" * 500)
    elif damage == "folder":
        cached.unlink()
        cached.mkdir()
    elif damage == "read-only":
        cached.unlink()
        data.chmod(0o500)
    else:
        # 数据目录的位置被一个文件占着，建不出来。
        shutil.rmtree(data)
        data.write_text("in the way")
    notes = agent.root / "one" / "notes.md"
    try:
        for text in ("first\n", "second\n"):
            notes.write_text(text)
            found = exported_hashes(restarted(agent, tmp_path))
            assert found["notes.md"] == hashlib.sha256(text.encode()).hexdigest()
    finally:
        data.chmod(0o700)


def test_hash_cache_replaced_by_a_link_is_neither_read_nor_written(agent, cached, tmp_path):
    """缓存库换成了指向别处的链接：不信里面的内容，也不往那个文件里写。"""
    outside = tmp_path / "outside.sqlite"
    shutil.move(cached, outside)
    with sqlite3.connect(outside) as conn:
        assert conn.execute("UPDATE delta_digests SET sha = ?", ("0" * 64,)).rowcount
    conn.close()
    before = outside.read_bytes()
    cached.symlink_to(outside)
    found = exported_hashes(restarted(agent, tmp_path))
    assert found["notes.md"] == hashlib.sha256(b"notes\n").hexdigest()
    assert "0" * 64 not in found.values()
    assert outside.read_bytes() == before


def test_unsaved_work_in_a_tracked_nested_repository_is_carried(agent, app):
    """外层把里面的仓库当成一个提交来跟踪、又没有 .gitmodules：克隆只还原出空目录。"""
    inner = app / "inner"
    inner.mkdir()
    git(inner, "init", "-q")
    (inner / "note.md").write_text("first\n")
    git(inner, "add", ".")
    git(inner, "commit", "-q", "-m", "first")
    git(app, "add", "inner")
    git(app, "commit", "-q", "-m", "inner")
    (inner / "note.md").write_text("not committed yet\n")
    migrate(agent, "one", "two")
    assert (agent.root / "two/app/inner/note.md").read_text() == "not committed yet\n"
