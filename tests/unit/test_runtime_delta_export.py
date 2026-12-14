"""增量同步（源节点一侧）：workspace-export 带 delta 时的清单。"""

import os
import time

import pytest

import runtime_daemon.workspace as workspace_module
from runtime_daemon import state_mirror, worktree
from runtime_daemon.agent import OperationError
from tests.unit.runtime_delta_helpers import call, git, make_agent

# 任务开始时这个名字还没有：按属性取，每条测试各自失败，而不是整个文件收集不了。
WORKTREES = ".coreman-worktrees"


@pytest.fixture
def agent(tmp_path):
    return make_agent(tmp_path)


@pytest.fixture
def source(agent):
    """一个有几样东西的源目录 one。"""
    call(agent, "init", "one")
    one = agent.root / "one"
    (one / "keep.txt").write_text("same\n")
    (one / "docs").mkdir()
    (one / "docs/a.md").write_text("a\n")
    (one / "latest").symlink_to("keep.txt")
    return one


def test_worktree_directory_name_matches_the_dev_mode_module():
    assert workspace_module.WORKTREES_DIR == worktree.DIRECTORY == WORKTREES


def test_export_without_the_flag_is_unchanged(agent, source):
    """开关关着时平台不带 delta：清单没有 mtime，开发模式的 worktree 照旧不带。"""
    (source / WORKTREES / "s1").mkdir(parents=True)
    (source / WORKTREES / "s1/file.txt").write_text("x\n")
    export = call(agent, "export", "one")
    assert not any("mtime" in entry for entry in export["manifest"])
    assert not any(entry["path"].startswith(WORKTREES) for entry in export["manifest"])
    assert sorted(entry["path"] for entry in export["manifest"]) == [
        ".claude/skills",
        ".gitignore",
        "AGENTS.md",
        "CLAUDE.md",
        "docs/a.md",
        "keep.txt",
        "latest",
    ]


def test_delta_export_lists_everything_that_travels(agent, source):
    (source / WORKTREES / "s1").mkdir(parents=True)
    (source / WORKTREES / "s1/file.txt").write_text("x\n")
    (source / "node_modules").mkdir()
    (source / "node_modules/dep.js").write_text("deps stay\n")
    (source / ".env").write_text("TOKEN=1\n")
    (source / ".coreman-memory").mkdir(exist_ok=True)
    (source / ".coreman-memory/MEMORY.md").write_text("memory goes through the platform\n")
    (source / "docs/.coreman-tmp-x").write_text("daemon-private names never travel\n")
    (source / "docs/.coreman-x").write_text("a name the employee made up travels\n")
    export = call(agent, "export", "one", delta=True, git=True)
    paths = {entry["path"] for entry in export["manifest"]}
    assert {"keep.txt", "docs/a.md", "latest", f"{WORKTREES}/s1/file.txt"} <= paths
    assert not any(
        p.startswith(("node_modules", ".env", ".coreman-memory", ".coreman-state")) for p in paths
    )
    assert "docs/.coreman-tmp-x" not in paths
    assert "docs/.coreman-x" in paths
    files = [entry for entry in export["manifest"] if "link" not in entry]
    assert all(isinstance(entry["mtime"], int) and len(entry["hash"]) == 64 for entry in files)
    # 增量同步按文件比对，不走「目标重新克隆」那条路。
    assert export["repos"] == []
    assert "state_included" not in export


def test_worktrees_directories_deeper_than_nested_repositories_stay_out(agent, source):
    deep = source / "docs" / "a" / "b" / WORKTREES
    deep.mkdir(parents=True)
    (deep / "inner.txt").write_text("not the dev-mode directory\n")
    export = call(agent, "export", "one", delta=True)
    assert not any(WORKTREES in entry["path"] for entry in export["manifest"])


def test_delta_export_takes_a_git_repository_file_by_file(agent, source):
    repo = source / "app"
    git(source, "init", "-q", "-b", "main", str(repo))
    (repo / "app.py").write_text("print(1)\n")
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", "init")
    git(repo, "remote", "add", "origin", "https://example.com/team/app.git")
    export = call(agent, "export", "one", delta=True, git=True)
    paths = {entry["path"] for entry in export["manifest"]}
    assert "app/app.py" in paths and "app/.git/HEAD" in paths
    assert export["repos"] == []


def test_delta_export_carries_the_session_mirror_exactly_as_the_full_copy_does(
    agent, source, monkeypatch
):
    """带 state_mirror 时镜像由原来那段代码挑（只带完整的会话镜像）：两种清单里它的部分一样。"""
    sid = "11111111-1111-4111-8111-111111111111"
    project = agent.claude_project_dir(str(source))
    project.mkdir(parents=True, exist_ok=True)
    (project / f"{sid}.jsonl").write_text('{"type":"user"}\n' * 3)
    assert state_mirror.mirror(agent, str(source), sid) == "mirrored"
    full = call(agent, "export", "one", state_mirror=True)
    delta = call(agent, "export", "one", delta=True, state_mirror=True)
    assert full["state_included"] is True and delta["state_included"] is True

    def mirrored(export):
        return sorted(
            (entry["path"], entry["size"], entry["hash"])
            for entry in export["manifest"]
            if entry["path"].startswith(".coreman-state/")
        )

    assert mirrored(delta) == mirrored(full)
    assert f".coreman-state/claude/{sid}/manifest.json" in {p for p, _, _ in mirrored(delta)}


def test_presync_export_skips_a_file_that_vanishes_while_listing(agent, source, monkeypatch):
    """预同步时员工还在干活：列出来之后才删掉的文件不让整个清单失败。别的时候照旧报错。"""
    real = workspace_module.digest
    real_open = workspace_module.open_regular_at

    def vanish(path):
        if path.name == "a.md":
            path.unlink()
        return real(path)

    def vanish_at(parent, name):
        # 增量同步按描述符读：在打开之前删掉。
        if name == "a.md":
            os.unlink(name, dir_fd=parent)
        return real_open(parent, name)

    monkeypatch.setattr(workspace_module, "digest", vanish)
    monkeypatch.setattr(workspace_module, "open_regular_at", vanish_at)
    agent.digests.clear()
    export = call(agent, "export", "one", delta=True, tolerant=True)
    paths = {entry["path"] for entry in export["manifest"]}
    assert "docs/a.md" not in paths and "keep.txt" in paths
    (source / "docs/a.md").write_text("a\n")
    agent.digests.clear()
    for flags in ({"delta": True}, {"tolerant": True}, {}):
        with pytest.raises(OperationError, match="工作区操作失败"):
            call(agent, "export", "one", **flags)
        (source / "docs/a.md").write_text("a\n")
        agent.digests.clear()


def test_digest_cache_limit_is_wider_for_delta(agent, source, monkeypatch):
    """两遍之间靠哈希缓存免重算：增量同步有自己的一份缓存，不按老路径那个小上限清。"""
    monkeypatch.setattr(workspace_module, "DIGEST_LIMIT", 2, raising=False)
    # 文件的时间戳都在很久以前（过了 racy 的那段），哈希才进缓存。
    monkeypatch.setattr(workspace_module, "wall_ns", lambda: time.time_ns() + 10**12)
    hashed = []
    real = workspace_module.digest
    monkeypatch.setattr(workspace_module, "digest", lambda path: hashed.append(path) or real(path))
    real_fd = workspace_module.hash_fd
    monkeypatch.setattr(
        workspace_module,
        "hash_fd",
        lambda fd, size, deadline=None: hashed.append(fd) or real_fd(fd, size, deadline),
    )
    # 老路径还是原来的上限：超过就整个清掉重来。
    agent.digests.clear()
    call(agent, "export", "one")
    assert len(hashed) > 3 and len(agent.digests) <= 3
    agent.digests.clear()
    hashed.clear()
    call(agent, "export", "one", delta=True)
    first = len(hashed)
    assert first > 3 and len(agent.delta_digests) == first
    call(agent, "export", "one", delta=True)
    assert len(hashed) == first  # 第二遍一个都不用重算


def test_files_changed_just_now_are_hashed_but_not_cached(agent, source, monkeypatch):
    """racy 规则：时间戳离开始算哈希不到 RACY_MARGIN_NS 的文件只算不存，过了才存。"""
    stamp = (source / "keep.txt").stat()
    newest = max(stamp.st_mtime_ns, stamp.st_ctime_ns)
    margin = workspace_module.RACY_MARGIN_NS
    monkeypatch.setattr(workspace_module, "wall_ns", lambda: newest + margin)
    call(agent, "export", "one", delta=True)
    assert not any(key[0].endswith("/keep.txt") for key in agent.delta_digests)
    monkeypatch.setattr(workspace_module, "wall_ns", lambda: newest + margin + 10**10)
    call(agent, "export", "one", delta=True)
    assert any(key[0].endswith("/keep.txt") for key in agent.delta_digests)


@pytest.mark.parametrize("delta", [False, True])
def test_absolute_links_into_the_workspace_travel_as_relative_ones(agent, source, tmp_path, delta):
    """绝对路径的链接换了节点就指不到了：指向目录里的改写成相对的带走，指向外面的照旧不带。"""
    (source / "docs/deep").mkdir()
    (source / "docs/deep/abs").symlink_to(source / "keep.txt")
    (source / "docs/dir").symlink_to(source / "docs/deep")
    (source / "self").symlink_to(source)
    outside = tmp_path / "outside.txt"
    outside.write_text("x\n")
    (source / "out").symlink_to(outside)
    (source / ".env").write_text("TOKEN=1\n")
    (source / "secret").symlink_to(source / ".env")
    export = call(agent, "export", "one", **({"delta": True} if delta else {}))
    links = {entry["path"]: entry["link"] for entry in export["manifest"] if "link" in entry}
    assert links["docs/deep/abs"] == "../../keep.txt"
    assert links["docs/dir"] == "deep"
    assert links["self"] == "."
    assert "out" not in links and "secret" not in links
    assert {"out", "secret"} <= set(export["excluded"])


def _venv(folder):
    (folder / "bin").mkdir(parents=True)
    (folder / "pyvenv.cfg").write_text("home = /usr/bin\n")
    (folder / "bin/activate").write_text("# activate\n")
    (folder / "lib/site-packages").mkdir(parents=True)
    (folder / "lib/site-packages/pkg.py").write_text("x = 1\n")
    (folder / ".gitignore").write_text("*\n")


@pytest.mark.parametrize("delta", [False, True])
def test_virtualenvs_under_other_names_stay_behind(agent, source, delta):
    """里面写死了本机路径，带过去也用不了：和 .venv 一样不带。"""
    _venv(source / "tools/.venv-report")
    # 把项目目录本身建成了虚拟环境：里面的文件是员工的，照常带走。
    _venv(source / "svc")
    (source / "svc/main.py").write_text("print(1)\n")
    export = call(agent, "export", "one", **({"delta": True} if delta else {}))
    paths = {entry["path"] for entry in export["manifest"]}
    assert not any(path.startswith("tools/.venv-report") for path in paths)
    assert "tools/.venv-report" in export["excluded"]
    assert {"svc/main.py", "svc/pyvenv.cfg", "svc/lib/site-packages/pkg.py"} <= paths


@pytest.mark.parametrize("delta", [False, True])
def test_ignored_build_caches_of_a_checkout_stay_behind(agent, source, delta):
    """被 Git 忽略的构建缓存能重新生成，不带；没被忽略的、不在检出里的同名目录是员工的东西。"""
    repo = source / "web"
    (repo / "src").mkdir(parents=True)
    (repo / "src/app.js").write_text("x\n")
    (repo / ".gitignore").write_text("/dist/\n/.next/\n/out/\n/notes/\n/.claude/dist/\n")
    (repo / "out").mkdir()
    (repo / "out/tracked.txt").write_text("kept in git\n")
    (repo / "build").mkdir()
    (repo / "build/release.md").write_text("not ignored\n")
    (repo / ".claude").mkdir()
    (repo / ".claude/settings.json").write_text("{}\n")
    git(repo, "init", "-q", "-b", "main")
    git(repo, "add", "-f", ".gitignore", "src", "out/tracked.txt", "build", ".claude")
    git(repo, "commit", "-qm", "init")
    # 员工自己建的 worktree 也按它那个检出的忽略规则看。
    git(repo, "worktree", "add", "-q", "-b", "feature", str(source / "wt"))
    (source / "wt/dist").mkdir()
    (source / "wt/dist/made.txt").write_text("x\n")
    for name in ("dist", ".next", "notes", "out", ".claude/dist"):
        (repo / name).mkdir(parents=True, exist_ok=True)
        (repo / name / "made.txt").write_text("x\n")
    # 缓存自己带着 .gitignore（内容是 *）也算被忽略。
    (repo / ".pytest_cache").mkdir()
    (repo / ".pytest_cache/.gitignore").write_text("*\n")
    (repo / ".pytest_cache/lastfailed").write_text("{}\n")
    (source / "dist").mkdir()
    (source / "dist/report.pdf").write_text("deliverable\n")
    export = call(agent, "export", "one", **({"delta": True} if delta else {}))
    paths = {entry["path"] for entry in export["manifest"]}
    assert not any(
        path.startswith(("web/dist/", "web/.next/", "web/.pytest_cache/", "wt/dist/"))
        for path in paths
    )
    assert {"web/dist", "web/.next", "web/.pytest_cache", "wt/dist"} <= set(export["excluded"])
    assert {
        "web/src/app.js",
        "web/notes/made.txt",
        "web/out/tracked.txt",
        "web/out/made.txt",
        "web/build/release.md",
        "web/.claude/dist/made.txt",
        "wt/src/app.js",
        "dist/report.pdf",
    } <= paths
