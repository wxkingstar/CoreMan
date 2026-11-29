"""增量同步遇到员工（或员工留下的进程）在两次系统调用之间动手脚：不卡住、不跟着链接读写、
不把读不全的结果当真。每条都在真实文件上造出那个局面（钩子插在实现的两步之间）。"""

import hashlib
import os
import pathlib
import tarfile
import uuid

import pytest

import runtime_daemon.workspace as workspace_module
from runtime_daemon.agent import OperationError
from runtime_daemon.workspace import Workspace
from tests.unit.runtime_delta_helpers import (
    bounded,
    call,
    git,
    make_agent,
    open_fifo_writer,
    sync,
)

SECRET = b"SECRET OF THE NODE USER\n"


@pytest.fixture
def agent(tmp_path):
    return make_agent(tmp_path)


@pytest.fixture
def source(agent):
    call(agent, "init", "one")
    one = agent.root / "one"
    (one / "keep.txt").write_text("same\n")
    (one / "docs").mkdir()
    (one / "docs/a.md").write_text("a\n")
    return one


@pytest.fixture
def outside(tmp_path):
    """工作目录之外节点用户的东西（别的员工的目录、凭据）。"""
    folder = tmp_path / "outside"
    folder.mkdir()
    (folder / "a.md").write_bytes(SECRET)
    return folder


def after_listing(monkeypatch, target, swap):
    """列清单时 `target` 刚被认成普通文件，紧接着执行一次 swap（员工在这两步之间动手）。"""
    real = pathlib.Path.is_file
    done = []

    def is_file(self):
        result = real(self)
        if self == target and not done:
            done.append(True)
            swap()
        return result

    monkeypatch.setattr(pathlib.Path, "is_file", is_file)
    return done


def swap_for_fifo(path):
    def swap():
        path.unlink()
        os.mkfifo(path)

    return swap


def swap_for_link(path, to):
    def swap():
        path.rename(path.with_name(path.name + ".real"))
        path.symlink_to(to)

    return swap


def hashes(manifest):
    return {entry.get("hash") for entry in manifest}


@pytest.mark.parametrize("tolerant", [False, True])
def test_listed_file_swapped_for_a_fifo_never_hangs_the_listing(
    agent, source, monkeypatch, tolerant
):
    target = source / "docs/a.md"
    after_listing(monkeypatch, target, swap_for_fifo(target))
    flags = {"delta": True, **({"tolerant": True} if tolerant else {})}
    box = bounded(
        lambda: call(agent, "export", "one", **flags), release=lambda: open_fifo_writer(target)
    )
    if tolerant:
        paths = {entry["path"] for entry in box["result"]["manifest"]}
        assert "docs/a.md" not in paths and "keep.txt" in paths
    else:
        assert isinstance(box["error"], OperationError)
    assert not agent.lock.locked()


@pytest.mark.parametrize("tolerant", [False, True])
def test_parent_swapped_for_a_link_is_never_read_through(
    agent, source, outside, monkeypatch, tolerant
):
    after_listing(monkeypatch, source / "docs/a.md", swap_for_link(source / "docs", outside))
    flags = {"delta": True, **({"tolerant": True} if tolerant else {})}
    if tolerant:
        manifest = call(agent, "export", "one", **flags)["manifest"]
        assert hashlib.sha256(SECRET).hexdigest() not in hashes(manifest)
        assert "docs/a.md" not in {entry["path"] for entry in manifest}
    else:
        with pytest.raises(OperationError):
            call(agent, "export", "one", **flags)


def test_git_directory_swapped_for_a_link_is_never_read_through(
    agent, source, tmp_path, monkeypatch
):
    other = tmp_path / "victim"
    git(tmp_path, "init", "-q", str(other))
    (other / ".git/config").write_bytes(SECRET)
    repo = source / "app"
    git(source, "init", "-q", str(repo))
    done = after_listing(
        monkeypatch, repo / ".git/config", swap_for_link(repo / ".git", (other / ".git").resolve())
    )
    manifest = call(agent, "export", "one", delta=True, tolerant=True)["manifest"]
    assert done
    assert hashlib.sha256(SECRET).hexdigest() not in hashes(manifest)


def test_links_inside_git_are_listed_as_links_and_never_read(agent, source, outside):
    """.git 里的链接：只按链接记（指到外面的不带），从不读它指向的内容。"""
    repo = source / "app"
    git(source, "init", "-q", str(repo))
    (repo / ".git/hooks/leak").symlink_to(outside / "a.md")
    (repo / ".git/inside").symlink_to("config")
    manifest = call(agent, "export", "one", delta=True)["manifest"]
    entries = {entry["path"]: entry for entry in manifest}
    assert "app/.git/hooks/leak" not in entries
    assert entries["app/.git/inside"] == {"path": "app/.git/inside", "link": "config"}
    assert hashlib.sha256(SECRET).hexdigest() not in hashes(manifest)


def test_worktree_secret_names_travel_only_when_tracked(agent, source):
    """开发模式的 worktree 里：被 Git 跟踪的凭据名文件随同步走，没跟踪的不带。"""
    repo = source / "app"
    git(source, "init", "-q", "-b", "main", str(repo))
    (repo / "app.py").write_text("print(1)\n")
    (repo / ".env.example").write_text("TOKEN=\n")
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", "init")
    tree = source / ".coreman-worktrees/s1"
    git(repo, "worktree", "add", "-q", "-b", "side", str(tree))
    (tree / ".env").write_text("TOKEN=untracked\n")
    paths = {entry["path"] for entry in call(agent, "export", "one", delta=True)["manifest"]}
    assert ".coreman-worktrees/s1/.env.example" in paths
    assert ".coreman-worktrees/s1/.env" not in paths


@pytest.mark.parametrize("tolerant", [False, True])
def test_pack_never_reads_through_a_parent_swapped_after_the_listing(
    agent, source, outside, monkeypatch, tolerant
):
    """导出之后、打包之前目录被换成指向外面的链接：外面的字节一个都不进压缩包。"""
    # 与外面那份一样长：跟着链接读的话，打进包里的正是外面的全部字节。
    (source / "docs/a.md").write_bytes(b"x" * len(SECRET))
    flags = {"delta": True, **({"tolerant": True} if tolerant else {})}
    manifest = call(agent, "export", "one", **flags)["manifest"]
    need = [entry for entry in manifest if entry["path"] == "docs/a.md"]
    real = Workspace.path
    done = []

    def path(self, name, root=None, allow_link=False, transfer=False):
        result = real(self, name, root, allow_link, transfer)
        if name == "docs/a.md":
            # 第一次是校验清单，第二次是打开源文件之前的那次检查：在它之后动手。
            done.append(True)
            if len(done) == 2:
                swap_for_link(source / "docs", outside)()
        return result

    monkeypatch.setattr(Workspace, "path", path)
    transfer = str(uuid.uuid4())
    kw = {"action": "create", "transfer_id": transfer, "manifest": need, **flags}
    if not tolerant:
        with pytest.raises(OperationError):
            call(agent, "pack", "one", **kw)
        return
    call(agent, "pack", "one", **kw)
    assert len(done) == 2
    stage = Workspace(
        agent, {"working_dir": "one", "bot_id": "b1", "transfer_id": transfer}
    ).stage()
    with tarfile.open(stage / workspace_module.PACK_NAME) as tar:
        contents = [tar.extractfile(member).read() for member in tar if member.isreg()]
    assert all(SECRET.strip() not in data for data in contents)


@pytest.mark.parametrize("delta", [False, True])
def test_pack_does_not_hang_on_a_file_swapped_for_a_fifo(agent, source, delta):
    """导出之后文件被换成管道（E11）：打包不卡住。预同步跳过它，别的时候报错。整包复制的老路径
    也一样（只是多了这一层收紧：普通文件照常打开）。"""
    flags = {"delta": True, "tolerant": True} if delta else {}
    manifest = call(agent, "export", "one", **flags)["manifest"]
    target = source / "docs/a.md"
    target.unlink()
    os.mkfifo(target)
    transfer = str(uuid.uuid4())
    box = bounded(
        lambda: call(
            agent, "pack", "one", action="create", transfer_id=transfer, manifest=manifest, **flags
        ),
        release=lambda: open_fifo_writer(target),
    )
    if delta:
        assert box["result"]["files"] == len([e for e in manifest if "link" not in e]) - 1
    else:
        assert isinstance(box["error"], OperationError)
    assert not agent.lock.locked()


def test_delta_cache_survives_the_ordinary_cache_and_has_its_own_limit(agent, source, monkeypatch):
    hashed = []
    real = workspace_module.hash_fd
    monkeypatch.setattr(
        workspace_module, "hash_fd", lambda fd, size: hashed.append(size) or real(fd, size)
    )
    call(agent, "export", "one", delta=True)
    first = len(hashed)
    assert first > 2
    # 普通读取把它那份缓存按小上限清掉，增量同步的那份不受牵连。
    monkeypatch.setattr(workspace_module, "DIGEST_LIMIT", 0)
    call(agent, "read", "one", path="keep.txt")
    call(agent, "read", "one", path="docs/a.md")
    call(agent, "export", "one", delta=True)
    assert len(hashed) == first
    # 自己的上限到了就整个清掉。
    monkeypatch.setattr(workspace_module, "DELTA_DIGEST_LIMIT", 1)
    agent.delta_digests.clear()
    call(agent, "export", "one", delta=True)
    assert len(agent.delta_digests) <= 2


def test_same_size_edit_with_the_mtime_put_back_is_hashed_again(agent, source):
    data = source / "docs/a.md"
    before = call(agent, "export", "one", delta=True)["manifest"]
    st = data.stat()
    with open(data, "r+b") as f:  # 原地改写：同一个 inode、同样大小
        f.write(b"b\n")
    os.utime(data, ns=(st.st_atime_ns, st.st_mtime_ns))
    after = call(agent, "export", "one", delta=True)["manifest"]

    def of(manifest):
        return next(e["hash"] for e in manifest if e["path"] == "docs/a.md")

    assert of(after) == hashlib.sha256(b"b\n").hexdigest() != of(before)


def test_target_side_cache_notices_an_in_place_edit_too(agent):
    """E4：员工从 two 换走时 two 的哈希进了缓存；之后 two 被原地改写（大小、修改时间不变）。
    再换回 two 时比对不能用缓存里的旧哈希，把改写的内容当成没变。"""
    for name in ("one", "two"):
        call(agent, "init", name)
        (agent.root / name / "keep.txt").write_text("same\n")
    one, two = agent.root / "one", agent.root / "two"
    (one / "data.txt").write_text("AAAA\n")
    sync(agent, "one", "two")
    call(agent, "export", "two", delta=True)
    st = (two / "data.txt").stat()
    with open(two / "data.txt", "r+b") as f:
        f.write(b"EVIL\n")
    os.utime(two / "data.txt", ns=(st.st_atime_ns, st.st_mtime_ns))
    planned, _ = sync(agent, "one", "two")
    assert planned["need"] == ["data.txt"]
    assert (two / "data.txt").read_text() == "AAAA\n"


@pytest.mark.skipif(os.geteuid() == 0, reason="root 读得了 0000 权限的目录")
def test_unreadable_directory_fails_a_strict_listing(agent, source):
    locked = source / "docs"
    locked.chmod(0)
    try:
        with pytest.raises(OperationError):
            call(agent, "export", "one", delta=True)
        # 预同步只增不删，漏一个目录不要紧；整包复制的老路径照旧（不报错）。
        tolerant = call(agent, "export", "one", delta=True, tolerant=True)["manifest"]
        assert "keep.txt" in {entry["path"] for entry in tolerant}
        assert call(agent, "export", "one")["manifest"]
    finally:
        locked.chmod(0o755)
