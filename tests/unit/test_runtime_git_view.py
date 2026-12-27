"""后台「Git 改动」：改名、没有提交的仓库、链接目录二进制怎么显示；会读到外面的仓库拒绝。"""

import os

import pytest

from runtime_daemon.agent import OperationError
from tests.unit.runtime_delta_helpers import call, git, make_agent


@pytest.fixture(autouse=True)
def isolated_git(monkeypatch, tmp_path):
    """准备仓库时不受本机 Git 配置影响（全局忽略、默认分支、改名识别）。"""
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")


@pytest.fixture
def agent(tmp_path):
    return make_agent(tmp_path)


@pytest.fixture
def one(agent):
    """工作目录本身是仓库，平台自己放的文件都已经提交，后面看到的只有用例里的改动。"""
    call(agent, "init", "one")
    root = agent.root / "one"
    git(root, "init", "-q", "-b", "main")
    git(root, "add", ".")
    git(root, "commit", "-q", "-m", "init")
    return root


def commit(root, **files):
    for name, text in files.items():
        (root / f"{name}.md").write_text(text)
    git(root, "add", ".")
    git(root, "commit", "-q", "-m", "files")


def listed(agent):
    entries = call(agent, "git-status", "one")["files"]
    assert len({entry["path"] for entry in entries}) == len(entries)
    return {entry["path"]: entry["status"] for entry in entries}


def diff(agent, path):
    return call(agent, "git-diff", "one", path=path)["diff"]


# ---- 显示 ----


def test_renamed_file_is_listed_once_under_its_new_name(agent, one):
    commit(one, a_old="line\n" * 20, b_kept="kept\n", c_old="other\n" * 20)
    git(one, "mv", "a_old.md", "新名字.md")
    git(one, "mv", "c_old.md", "d new.md")
    (one / "b_kept.md").write_text("changed\n")
    # 改名记录后面跟着原路径：只跳过那一条，前后的改动一个不少。
    assert listed(agent) == {"新名字.md": "R ", "d new.md": "R ", "b_kept.md": " M"}
    assert "+line" in diff(agent, "新名字.md")


def test_file_renamed_to_a_hidden_name_leaves_no_stray_entry(agent, one):
    """改成页面上不列的名字：这一条不出现，它后面跟着的原路径也不能冒出来。"""
    commit(one, a_old="line\n" * 20, b_kept="kept\n")
    (one / "node_modules").mkdir()
    git(one, "mv", "a_old.md", "node_modules/a.md")
    (one / "b_kept.md").write_text("changed\n")
    assert listed(agent) == {"b_kept.md": " M"}


def test_copied_file_is_listed_without_its_original_as_an_extra_entry(agent, one):
    """仓库开了复制识别：复制出来的那条后面同样跟着原路径。"""
    commit(one, source="line\n" * 20)
    git(one, "config", "status.renames", "copies")
    (one / "copy.md").write_text("line\n" * 20)
    (one / "source.md").write_text("line\n" * 20 + "more\n")
    git(one, "add", ".")
    assert listed(agent) == {"copy.md": "C ", "source.md": "M "}


def test_untracked_link_folder_and_binary_are_described_not_dumped(agent, one):
    (one / "drafts").mkdir()
    (one / "drafts" / "a.md").write_text("in the folder\n")
    (one / "shot.png").write_bytes(b"\x89PNG\r\n\0\0raw-bytes")
    (one / "latest").symlink_to("drafts/a.md")
    (one / "shelf").symlink_to("drafts")
    assert set(listed(agent)) == {"drafts/", "shot.png", "latest", "shelf"}

    folder = diff(agent, "drafts/")
    assert "未跟踪的目录" in folder and "in the folder" not in folder
    binary = diff(agent, "shot.png")
    assert "二进制文件" in binary and "raw-bytes" not in binary
    # 链接只写指向哪里，不把指向的内容当成它的。
    link = diff(agent, "latest")
    assert "+drafts/a.md" in link and "符号链接" in link and "in the folder" not in link
    shelf = diff(agent, "shelf")
    assert "+drafts" in shelf and "符号链接" in shelf


@pytest.mark.skipif(os.geteuid() == 0, reason="root 什么都读得了")
def test_untracked_file_that_cannot_be_read_is_reported_not_shown_empty(agent, one):
    (one / "locked.txt").write_text("secret\n")
    (one / "locked.txt").chmod(0)
    assert listed(agent) == {"locked.txt": "??"}
    with pytest.raises(OperationError, match="文件类型或大小不支持"):
        diff(agent, "locked.txt")


def test_repository_without_commits_shows_staged_and_later_edits(agent):
    call(agent, "init", "one")
    root = agent.root / "one"
    git(root, "init", "-q", "-b", "main")
    (root / "plan.md").write_text("first\n")
    git(root, "add", "plan.md")
    status = call(agent, "git-status", "one")
    assert status["initialized"] and status["branch"] == "main"
    assert status["head"] is None and status["ahead"] is None
    assert listed(agent)["plan.md"] == "A "
    assert "+first" in diff(agent, "plan.md")
    # 暂存之后又改了：两段都看得到。
    (root / "plan.md").write_text("second\n")
    changed = diff(agent, "plan.md").splitlines()
    assert changed.count("+first") == 1
    # 先暂存的、后来改的，照发生的顺序。
    assert changed.index("+first") < changed.index("-first") < changed.index("+second")


# ---- 拒绝 ----


@pytest.fixture
def outside(tmp_path):
    """工作目录之外的一个仓库，里面的内容不该被看到。"""
    repo = tmp_path / "outside"
    git(tmp_path, "init", "-q", "-b", "main", str(repo))
    (repo / "notes.md").write_text("theirs\n")
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", "theirs")
    git(repo, "remote", "add", "origin", "https://example.com/team/theirs.git")
    return repo


REFUSED = {
    "worktree": "[Core]\n\tworkTree = {outside}\n",
    "sshCommand": "[core]\n\tsshCommand = touch {marker}\n",
    "gitProxy": "[core]\n\tgitProxy = touch {marker}\n",
    "askPass": "[core]\n\taskPass = touch {marker}\n",
    "pager": "[core]\n\tpager = touch {marker}\n",
    "editor": "[core]\n\teditor = touch {marker}\n",
    "uploadpack": '[remote "origin"]\n\tuploadpack = touch {marker}\n',
    "receivepack": '[remote "origin"]\n\treceivepack = touch {marker}\n',
    "proxy": "[http]\n\tproxy = http://192.0.2.1:3128\n",
    "include": "[include]\n\tpath = {outside}/extra\n",
    "includeIf": '[includeIf "gitdir:/"]\n\tpath = {outside}/extra\n',
    "filter": '[filter "x"]\n\tclean = touch {marker}\n',
    "credential": "[credential]\n\thelper = !touch {marker}\n",
    "alias": "[alias]\n\tst = !touch {marker}\n",
    "url": '[url "https://example.com/"]\n\tinsteadOf = short:\n',
}


@pytest.mark.parametrize("name", REFUSED)
def test_repository_configured_to_reach_outside_or_run_commands_is_refused(
    agent, one, outside, tmp_path, name
):
    commit(one, notes="mine\n")
    assert listed(agent) == {}
    marker = tmp_path / "ran"
    with (one / ".git" / "config").open("a") as config:
        config.write(REFUSED[name].format(outside=outside, marker=marker))
    for kind, extra in (("git-status", {}), ("git-diff", {"path": "notes.md"})):
        with pytest.raises(OperationError, match="Git 配置含不受支持"):
            call(agent, kind, "one", **extra)
    assert not marker.exists()


def test_shared_git_directory_outside_the_workspace_is_refused(agent, one, outside):
    """`.git/commondir` 指向别处：提交、分支和远端都会从那边读。"""
    commit(one, notes="mine\n")
    (one / ".git" / "commondir").write_text(f"{outside / '.git'}\n")
    for kind, extra in (("git-status", {}), ("git-diff", {"path": "notes.md"})):
        with pytest.raises(OperationError, match="不支持外部 Git 元数据目录"):
            call(agent, kind, "one", **extra)


@pytest.mark.parametrize("way", ["link", "commondir", "worktree"])
def test_export_never_describes_a_repository_that_lives_elsewhere(agent, outside, way):
    """换机导出时逐个仓库看远端、分支和提交：元数据在工作目录之外的不看，也不带外面的内容。"""
    call(agent, "init", "one")
    app = agent.root / "one" / "app"
    if way == "link":
        app.mkdir()
        (app / ".git").symlink_to(outside / ".git")
    else:
        git(agent.root / "one", "init", "-q", "-b", "main", str(app))
        (app / "mine.md").write_text("mine\n")
        git(app, "add", ".")
        git(app, "commit", "-q", "-m", "mine")
        git(app, "remote", "add", "origin", "https://example.com/team/app.git")
        assert len(call(agent, "export", "one", git=True)["repos"]) == 1
        if way == "commondir":
            (app / ".git" / "commondir").write_text(f"{outside / '.git'}\n")
        else:
            git(app, "config", "core.worktree", str(outside))
    (app / "draft.md").write_text("draft\n")
    export = call(agent, "export", "one", git=True)
    assert export["repos"] == []
    paths = {entry["path"] for entry in export["manifest"]}
    assert "app/draft.md" in paths and "app/notes.md" not in paths
    if way == "link":
        assert not [path for path in paths if path.startswith("app/.git")]
    else:
        assert "app/mine.md" in paths
