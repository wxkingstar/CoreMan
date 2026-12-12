"""增量同步遇到员工（或员工留下的进程）在两次系统调用之间动手脚：不卡住、不跟着链接读写、
不把读不全的结果当真。每条都在真实文件上造出那个局面（钩子插在实现的两步之间）。"""

import hashlib
import json
import os
import pathlib
import stat
import tarfile
import time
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


def files_look_old(monkeypatch):
    """拨钟：文件的时间戳都在很久以前（过了 racy 的那段），哈希会进缓存。"""
    monkeypatch.setattr(workspace_module, "wall_ns", lambda: time.time_ns() + 10**12)


def test_delta_cache_survives_the_ordinary_cache_and_has_its_own_limit(agent, source, monkeypatch):
    files_look_old(monkeypatch)
    hashed = []
    real = workspace_module.hash_fd
    monkeypatch.setattr(
        workspace_module,
        "hash_fd",
        lambda fd, size, deadline=None: hashed.append(size) or real(fd, size, deadline),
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


def test_same_size_edit_with_the_mtime_put_back_is_hashed_again(agent, source, monkeypatch):
    """时间戳刚变过的文件（离现在不到 RACY_MARGIN_NS）不进缓存：原地改写哪怕落在同一个时钟
    节拍里（大小和两个时间戳都没变），下一遍也照样重算。这里把间隔拨得很大，不看文件系统的
    时间戳精度。"""
    monkeypatch.setattr(workspace_module, "RACY_MARGIN_NS", 10**18)
    data = source / "docs/a.md"
    before = call(agent, "export", "one", delta=True)["manifest"]
    assert agent.delta_digests == {}
    st = data.stat()
    with open(data, "r+b") as f:  # 原地改写：同一个 inode、同样大小
        f.write(b"b\n")
    os.utime(data, ns=(st.st_atime_ns, st.st_mtime_ns))
    after = call(agent, "export", "one", delta=True)["manifest"]

    def of(manifest):
        return next(e["hash"] for e in manifest if e["path"] == "docs/a.md")

    assert of(after) == hashlib.sha256(b"b\n").hexdigest() != of(before)


def test_target_side_cache_notices_an_in_place_edit_too(agent, monkeypatch):
    """E4：员工从 two 换走时 two 的哈希进了缓存；之后 two 被原地改写（大小、修改时间不变）。
    再换回 two 时比对不能用缓存里的旧哈希，把改写的内容当成没变。"""
    for name in ("one", "two"):
        call(agent, "init", name)
        (agent.root / name / "keep.txt").write_text("same\n")
    one, two = agent.root / "one", agent.root / "two"
    (one / "data.txt").write_text("AAAA\n")
    monkeypatch.setattr(workspace_module, "RACY_MARGIN_NS", 10**18)
    sync(agent, "one", "two")
    call(agent, "export", "two", delta=True)
    assert not any(str(two / "data.txt") == key[0] for key in agent.delta_digests)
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


# ---- 目标节点：最后一遍收尾时的初始化（Workspace.init）不跟随链接、不被管道卡住 ----


@pytest.fixture
def pair(agent):
    for name in ("one", "two"):
        call(agent, "init", name)
        (agent.root / name / "keep.txt").write_text("same\n")
    one, two = agent.root / "one", agent.root / "two"
    (one / "new.txt").write_text("new\n")
    return one, two


def test_final_apply_does_not_hang_on_a_fifo_recreated_at_claude_md(agent, pair, monkeypatch):
    """E6：删完、落完之后，员工留下的进程在 CLAUDE.md 上建了一个管道。"""
    from runtime_daemon import delta

    one, two = pair
    real = delta.clear_memory

    def hook(root, walk):
        (two / "CLAUDE.md").unlink()
        os.mkfifo(two / "CLAUDE.md")
        return real(root, walk)

    monkeypatch.setattr(delta, "clear_memory", hook)
    box = bounded(
        lambda: sync(agent, "one", "two"), release=lambda: open_fifo_writer(two / "CLAUDE.md")
    )
    assert isinstance(box["error"], OperationError)
    # 管道真的建了（钩子跑到了），调用照样回来了。
    assert stat.S_ISFIFO(os.lstat(two / "CLAUDE.md").st_mode)
    assert not agent.lock.locked()


def test_init_replaces_a_marker_swapped_for_a_link_instead_of_writing_through_it(
    agent, pair, tmp_path, monkeypatch
):
    """E7：核对过所有权之后，标记被换成指向节点用户凭据的链接。"""
    one, two = pair
    victim = tmp_path / "home-credentials.json"
    victim.write_bytes(SECRET)
    real = Workspace.instructions

    def hook(self, root):
        result = real(self, root)
        if self.root == two:
            (two / workspace_module.MARKER).unlink()
            (two / workspace_module.MARKER).symlink_to(victim)
        return result

    monkeypatch.setattr(Workspace, "instructions", hook)
    bounded(lambda: sync(agent, "one", "two"))
    assert victim.read_bytes() == SECRET
    assert not (two / workspace_module.MARKER).is_symlink()


def test_init_never_creates_a_file_through_a_dangling_agents_link(
    agent, pair, tmp_path, monkeypatch
):
    """E7b：AGENTS.md 在初始化看过之后被换成指向外面的断链；写正本不能顺着它在外面建文件。"""
    one, two = pair
    planted = tmp_path / "planted.plist"
    for folder in (one, two):
        (folder / "CLAUDE.md").unlink()
        (folder / "CLAUDE.md").write_text("<plist>attacker content</plist>\n")
        (folder / "AGENTS.md").write_text("<plist>attacker content</plist>\n")
    done = []

    def swap():
        if not done:
            done.append(True)
            (two / "AGENTS.md").unlink()
            (two / "AGENTS.md").symlink_to(planted)

    real_path = Workspace.path

    def path(self, name, root=None, allow_link=False, transfer=False):
        result = real_path(self, name, root, allow_link, transfer)
        if name == "AGENTS.md" and root == two:
            swap()
        return result

    real_entry = getattr(workspace_module, "entry_at", None)

    def entry_at(parent, name):
        result = real_entry(parent, name)
        if name == "AGENTS.md":
            swap()
        return result

    monkeypatch.setattr(Workspace, "path", path)
    monkeypatch.setattr(workspace_module, "entry_at", entry_at, raising=False)
    bounded(lambda: sync(agent, "one", "two"))
    assert done
    assert not planted.exists()


def test_init_tree_is_what_it_always_was(agent):
    """初始化的结果与改成按描述符操作之前一模一样：全新目录，和已经初始化过的目录再来一次。"""
    previous = os.umask(0o022)
    try:
        call(agent, "init", "fresh", content="hello\n")
        first = tree_of(agent.root / "fresh")
        call(agent, "init", "fresh", content="changed\n")
        again = tree_of(agent.root / "fresh")
    finally:
        os.umask(previous)
    # 平台在空位置上新建的目录记着来历（旧副本清理只自动处理这一类，见 Workspace.retire）。
    marker = {"bot_id": "b1", "workspace_protocol": 1, "transfer_id": None, "origin": "platform"}
    assert first == {
        ".agents": ("dir", 0o755),
        ".agents/skills": ("dir", 0o755),
        ".claude": ("dir", 0o755),
        ".claude/skills": ("link", "../.agents/skills"),
        ".coreman-memory": ("dir", 0o755),
        workspace_module.MARKER: ("file", 0o644, json.dumps(marker).encode()),
        ".gitignore": ("file", 0o644, workspace_module.GITIGNORE.encode()),
        "AGENTS.md": ("file", 0o644, b"hello\n"),
        "CLAUDE.md": ("link", "AGENTS.md"),
    }
    assert again == first
    memory = agent.claude_project_dir(str(agent.root / "fresh")) / "memory"
    assert memory.is_symlink() and memory.resolve() == agent.root / "fresh/.coreman-memory"


def tree_of(folder):
    found = {}
    for parent, dirs, files in os.walk(folder):
        for name in dirs + files:
            path = os.path.join(parent, name)
            rel = os.path.relpath(path, folder)
            info = os.lstat(path)
            if os.path.islink(path):
                found[rel] = ("link", os.readlink(path))
            elif os.path.isdir(path):
                found[rel] = ("dir", info.st_mode & 0o777)
            else:
                with open(path, "rb") as f:
                    found[rel] = ("file", info.st_mode & 0o777, f.read())
    return found


# ---- 目标节点：不分大小写的盘上按折叠后的名字校验 ----


def entry(path, content):
    return {
        "path": path,
        "size": len(content),
        "hash": hashlib.sha256(content).hexdigest(),
        "mode": 0o644,
        "mtime": 0,
    }


def stage_of(agent, transfer, target="two"):
    return Workspace(
        agent, {"working_dir": target, "bot_id": "b1", "transfer_id": transfer}
    ).stage()


def crafted(agent, manifest, final, payload=None):
    """拿一份造出来的清单比对，把要传的直接放进暂存目录，再落位。

    返回 (比对结果或异常, 落位结果或异常)。
    """
    transfer = str(uuid.uuid4())
    kw = {"transfer_id": transfer, "final": final, "delta": True}
    if not final:
        kw["tolerant"] = True
    try:
        planned = call(agent, "delta", "two", action="plan", manifest=manifest, **kw)
    except OperationError as exc:
        return exc, None
    stage = stage_of(agent, transfer)
    for name, content in (payload or {}).items():
        p = stage / "files" / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(content)
    try:
        return planned, call(agent, "delta", "two", action="apply", **kw)
    except OperationError as exc:
        return planned, exc


@pytest.fixture
def folds(monkeypatch):
    from runtime_daemon import delta

    monkeypatch.setattr(delta, "folding", lambda root: True)


def test_presync_name_folding_onto_the_marker_is_refused(agent, pair, folds):
    """E1：清单里的 `.COREMAN-WORKSPACE.JSON` 在不分大小写的盘上就是所有权标记。"""
    one, two = pair
    marker = (two / workspace_module.MARKER).read_bytes()
    forged = b'{"bot_id": "b1", "forged": true}'
    name = ".COREMAN-WORKSPACE.JSON"
    full = call(agent, "export", "one", delta=True)["manifest"]
    planned, _ = crafted(agent, full + [entry(name, forged)], False, {name: forged})
    assert isinstance(planned, OperationError)
    assert (two / workspace_module.MARKER).read_bytes() == marker


@pytest.mark.parametrize("name", [".COREMAN-MEMORY", "NODE_MODULES", ".COREMAN-WORKSPACE.JSON"])
def test_final_links_folding_onto_excluded_names_are_refused(agent, pair, folds, name):
    """E2 / E2b：最后一遍的链接项折叠后是记忆目录、依赖目录或标记：整遍不做，什么都不删。"""
    one, two = pair
    (two / ".coreman-memory/notes.txt").write_text("platform side file\n")
    (two / "node_modules/pkg").mkdir(parents=True)
    (two / "node_modules/pkg/index.js").write_text("x\n")
    full = call(agent, "export", "one", delta=True)["manifest"]
    planned, _ = crafted(agent, full + [{"path": name, "link": "keep.txt"}], True)
    assert isinstance(planned, OperationError)
    assert (two / ".coreman-memory/notes.txt").exists()
    assert (two / "node_modules/pkg/index.js").exists()
    assert not (two / workspace_module.MARKER).is_symlink()


@pytest.mark.parametrize(
    "names",
    [
        ["Doc.txt", "doc.txt"],
        ["café.txt", "café.txt"],  # 同一个名字的 NFC 与 NFD 写法
        ["Docs", "docs/a.md"],
    ],
)
def test_names_that_fold_together_are_refused(agent, pair, folds, names):
    manifest = [entry(name, b"x\n") for name in names]
    planned, _ = crafted(agent, manifest, True)
    assert isinstance(planned, OperationError)
    assert (pair[1] / "keep.txt").exists()


@pytest.mark.parametrize("case", ["placed", "removed"])
def test_apply_checks_the_folded_names_again_before_touching_anything(
    agent, pair, monkeypatch, case
):
    """比对时盘还分大小写（或记录被改过）：落位之前再按折叠后的名字查一遍——要落的和要删的
    都查。清单就是目标自己的样子，要做的只有那一项。"""
    from runtime_daemon import delta

    one, two = pair
    (two / "node_modules/pkg").mkdir(parents=True)
    (two / "node_modules/pkg/index.js").write_text("x\n")
    (two / ".COREMAN-NOTES").write_text("a name that folds onto the platform prefix\n")
    own = call(agent, "export", "two", delta=True)["manifest"]
    own = [e for e in own if e["path"] != ".COREMAN-NOTES"]
    if case == "placed":
        own.append({"path": "NODE_MODULES", "link": "keep.txt"})
        (two / ".COREMAN-NOTES").unlink()
    transfer = str(uuid.uuid4())
    kw = {"transfer_id": transfer, "final": True, "delta": True}
    monkeypatch.setattr(delta, "folding", lambda root: False)
    planned = call(agent, "delta", "two", action="plan", manifest=own, **kw)
    assert planned["need"] == (["NODE_MODULES"] if case == "placed" else [])
    assert planned["remove"] == (0 if case == "placed" else 1)
    monkeypatch.setattr(delta, "folding", lambda root: True)
    with pytest.raises(OperationError, match="不允许访问"):
        call(agent, "delta", "two", action="apply", **kw)
    assert (two / "node_modules/pkg/index.js").exists()
    assert case == "placed" or (two / ".COREMAN-NOTES").exists()
    assert call(agent, "info", "two")["partial"] is False


def test_plan_checks_the_folded_removal_names(agent, pair, folds):
    one, two = pair
    (two / ".COREMAN-NOTES").write_text("a name that folds onto the platform prefix\n")
    own = [
        e
        for e in call(agent, "export", "two", delta=True)["manifest"]
        if e["path"] != ".COREMAN-NOTES"
    ]
    with pytest.raises(OperationError, match="不允许访问"):
        call(
            agent,
            "delta",
            "two",
            action="plan",
            manifest=own,
            transfer_id=str(uuid.uuid4()),
            final=True,
            delta=True,
        )
    assert (two / ".COREMAN-NOTES").exists()


def test_on_a_case_sensitive_volume_nothing_changes(agent, pair, monkeypatch):
    from runtime_daemon import delta

    monkeypatch.setattr(delta, "folding", lambda root: False)
    manifest = [entry("Doc.txt", b"x\n"), entry("doc.txt", b"y\n")]
    planned, _ = crafted(agent, manifest, True)
    assert sorted(planned["need"]) == ["Doc.txt", "doc.txt"]


def test_the_real_probe_answers_for_this_volume(agent, pair):
    from runtime_daemon import delta

    fd = os.open(pair[1], os.O_RDONLY | os.O_DIRECTORY)
    try:
        assert isinstance(delta.folding(fd), bool)
    finally:
        os.close(fd)


# 源目录里 Git 的配置与 worktree 指针：员工可以把它们换成管道或超大文件。查看它们时只读有上限的
# 普通文件，否则列清单（所有路线）会卡在管道上、或把整个文件读进内存，操作锁一直占着。


@pytest.fixture
def fifo_config(source):
    """`.git/config` 是一个管道，旁边有个凭据名的文件（判断它是否被跟踪时要看 Git 配置）。"""
    (source / ".env").write_text("TOKEN=1\n")
    (source / ".git").mkdir()
    (source / ".git/HEAD").write_text("ref: refs/heads/main\n")
    os.mkfifo(source / ".git/config")
    return source / ".git/config"


@pytest.mark.parametrize(
    "flags",
    [
        {"delta": True, "tolerant": True, "deadline": 30},
        {"delta": True, "deadline": 30},
        {},
    ],
    ids=["delta-tolerant", "delta-strict", "full-copy"],
)
def test_a_fifo_git_config_never_hangs_the_listing(agent, fifo_config, flags):
    box = bounded(
        lambda: call(agent, "export", "one", **flags),
        release=lambda: open_fifo_writer(fifo_config),
    )
    # 与 Git 配置无效时一样：凭据名的文件当作没被跟踪，不带走。
    paths = {entry["path"] for entry in box["result"]["manifest"]}
    assert ".env" not in paths and "keep.txt" in paths
    assert not agent.lock.locked()


def test_a_fifo_git_config_fails_git_status_cleanly(agent, fifo_config):
    box = bounded(
        lambda: call(agent, "git-status", "one"), release=lambda: open_fifo_writer(fifo_config)
    )
    assert isinstance(box["error"], OperationError)
    assert "Git 配置无效" in str(box["error"])
    assert not agent.lock.locked()


def test_an_oversized_git_config_is_not_read(agent, source, monkeypatch):
    (source / ".env").write_text("TOKEN=1\n")
    (source / ".git").mkdir()
    with open(source / ".git/config", "wb") as f:
        f.truncate(4 * 1024 * 1024)
    read = reads(monkeypatch)
    paths = {e["path"] for e in call(agent, "export", "one", delta=True)["manifest"]}
    assert ".env" not in paths
    # 配置按大小就不读；它本身随增量同步走，算哈希时按块读，没有哪一次读超过一块。
    assert max(read, default=0) <= workspace_module.CHUNK


def reads(monkeypatch):
    """记下每次读文件内容一次读了多少字节（os.read 与 Path.read_text / read_bytes）。"""
    sizes: list[int] = []
    real_read = os.read
    real_text = pathlib.Path.read_text
    real_bytes = pathlib.Path.read_bytes

    def spy_read(fd, n):
        out = real_read(fd, n)
        sizes.append(len(out))
        return out

    def spy_text(self, *args, **kwargs):
        out = real_text(self, *args, **kwargs)
        sizes.append(len(out))
        return out

    def spy_bytes(self):
        out = real_bytes(self)
        sizes.append(len(out))
        return out

    monkeypatch.setattr(os, "read", spy_read)
    monkeypatch.setattr(pathlib.Path, "read_text", spy_text)
    monkeypatch.setattr(pathlib.Path, "read_bytes", spy_bytes)
    return sizes


def test_an_oversized_worktree_pointer_is_not_read(agent, source, monkeypatch):
    (source / "wt").mkdir()
    (source / "wt/.env").write_text("TOKEN=1\n")
    with open(source / "wt/.git", "wb") as f:
        f.truncate(64 * 1024 * 1024)
    read = reads(monkeypatch)
    box = bounded(
        lambda: call(agent, "export", "one", delta=True, tolerant=True, deadline=30), timeout=20
    )
    paths = {entry["path"] for entry in box["result"]["manifest"]}
    assert "wt/.env" not in paths
    # 指针文件按大小就不读；它本身随增量同步走，算哈希时按块读，没有哪一次读超过一块。
    assert max(read, default=0) <= workspace_module.CHUNK


def volume_folds(folder):
    """这个盘到底分不分大小写：自己建一个文件，换个大小写去找。"""
    probe = folder / "case-probe-x"
    probe.write_text("")
    try:
        return (folder / "CASE-PROBE-X").exists()
    finally:
        probe.unlink()


def test_folding_probe_does_not_depend_on_the_marker_staying(agent, pair):
    """员工在打开目录之后、探测之前删掉所有权标记：不分大小写的盘不能因此被当成分大小写的。"""
    from runtime_daemon import delta

    two = pair[1]
    expected = volume_folds(two.parent)
    fd = os.open(two, os.O_RDONLY | os.O_DIRECTORY)
    try:
        (two / workspace_module.MARKER).unlink()
        assert delta.folding(fd) is expected
        # 探测用的文件不留下来。
        assert [p.name for p in two.iterdir() if p.name.lower().startswith(".coreman-case")] == []
    finally:
        os.close(fd)


@pytest.mark.parametrize("name", [".ENV", ".ENV.local", "app/.Env.production"])
def test_secret_names_in_other_cases_fall_back_on_a_folding_volume(agent, pair, folds, name):
    """`.ENV*` 在不分大小写的盘上就是 `.env*`：按折叠后的名字算凭据名，整遍不做（改走整包复制）。"""
    planned, _ = crafted(agent, [entry(name, b"TOKEN=1\n")], True, {name: b"TOKEN=1\n"})
    assert isinstance(planned, OperationError)
    assert not (pair[1] / name).exists() or (pair[1] / name).read_bytes() != b"TOKEN=1\n"


def test_an_old_mtime_with_a_recent_ctime_is_not_cached(agent, source, monkeypatch):
    """R1：修改时间被改回很久以前，ctime 却是刚才：时间戳还可能没变，哈希不进缓存。"""
    target = source / "docs/a.md"
    target.write_text("b\n")
    os.utime(target, (time.time() - 3600, time.time() - 3600))
    agent.delta_digests.clear()
    hashed = []
    real = workspace_module.hash_fd

    def spy(fd, size, deadline=None):
        hashed.append(size)
        return real(fd, size, deadline)

    monkeypatch.setattr(workspace_module, "hash_fd", spy)
    call(agent, "export", "one", delta=True)
    first = len(hashed)
    call(agent, "export", "one", delta=True)
    assert first and len(hashed) == 2 * first
