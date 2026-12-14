"""环境跟着走（节点一侧）：找出工作目录里的依赖目录、核对目标节点、报告平台标签。"""

import os
import sys

import pytest

from runtime_daemon import envsync
from runtime_daemon.agent import OperationError
from tests.unit.runtime_delta_helpers import call, make_agent


@pytest.fixture
def agent(tmp_path):
    return make_agent(tmp_path)


@pytest.fixture(autouse=True)
def test_interpreter_is_known(monkeypatch):
    """测试用的解释器（sys.executable）所在的目录当作认得的解释器目录；别的位置照旧不认。"""
    folders = {os.path.dirname(sys.executable), os.path.dirname(os.path.realpath(sys.executable))}
    monkeypatch.setattr(
        "runtime_daemon.envsync.INTERPRETER_ROOTS",
        envsync.INTERPRETER_ROOTS + tuple(sorted(folders)),
    )


def _venv(folder, interpreter=sys.executable):
    (folder / "bin").mkdir(parents=True)
    (folder / "pyvenv.cfg").write_text("home = /usr/bin\n")
    (folder / "bin/python3").symlink_to(interpreter)
    (folder / "bin/python").symlink_to("python3")
    (folder / "lib").mkdir()
    (folder / "lib/site.py").write_text("x = 1\n")


@pytest.fixture
def project(agent):
    """一个工作目录 one，里面有几种依赖目录。"""
    call(agent, "init", "one")
    one = agent.root / "one"
    (one / "web/node_modules/left-pad/node_modules/inner").mkdir(parents=True)
    (one / "web/node_modules/left-pad/index.js").write_text("module.exports = 1\n")
    (one / "web/node_modules/left-pad/node_modules/inner/index.js").write_text("x\n")
    (one / "web/package-lock.json").write_text("{}")
    _venv(one / "api/.venv")
    (one / "api/uv.lock").write_text("version = 1\n")
    (one / "tools/venv").mkdir(parents=True)  # 没有 pyvenv.cfg：只是个叫 venv 的目录
    (one / "tools/venv/readme.txt").write_text("not a virtualenv\n")
    return one


def _scan(agent, working_dir="one"):
    return call(agent, "env", working_dir, action="scan")


def test_scan_lists_dependency_directories_with_their_lockfiles_and_sizes(agent, project):
    found = _scan(agent)
    assert found["root"] == str(project) and found["truncated"] is False
    entries = {entry["path"]: entry for entry in found["entries"]}
    assert set(entries) == {"web/node_modules", "api/.venv"}
    node = entries["web/node_modules"]
    assert (node["kind"], node["manager"], node["lock"]) == ("node", "npm", "package-lock.json")
    # left-pad、index.js、嵌套的 node_modules、inner、index.js：嵌套的算在里面，不另列。
    assert node["files"] == 5 and node["bytes"] == len("module.exports = 1\n") + len("x\n")
    venv = entries["api/.venv"]
    assert (venv["kind"], venv["manager"], venv["lock"]) == ("python", "uv", "uv.lock")
    assert venv["interpreter"] == sys.executable
    assert venv["real"] == os.path.realpath(sys.executable)


@pytest.mark.parametrize(
    "name,files,expected",
    [
        ("node_modules", ["pnpm-lock.yaml", "package-lock.json"], ("pnpm", "pnpm-lock.yaml")),
        ("node_modules", ["yarn.lock"], (None, None)),
        ("node_modules", [], (None, None)),
        (".venv", ["uv.lock", "requirements.txt"], ("uv", "uv.lock")),
        ("venv", ["uv.lock", "requirements.txt"], ("pip", "requirements.txt")),
        (".venv", ["requirements-dev.txt"], ("pip", "requirements-dev.txt")),
        # 有好几个又没有 requirements.txt：不猜。
        (".venv", ["requirements-dev.txt", "requirements-test.txt"], (None, None)),
        (".venv", ["poetry.lock"], (None, None)),
    ],
)
def test_lockfile_next_to_a_dependency_directory(agent, name, files, expected):
    call(agent, "init", "one")
    one = agent.root / "one"
    if name == "node_modules":
        (one / name).mkdir()
    else:
        _venv(one / name)
    for file in files:
        (one / file).write_text("x\n")
    (entry,) = _scan(agent)["entries"]
    assert (entry["manager"], entry["lock"]) == expected


def test_a_lockfile_that_is_a_link_does_not_count(agent, tmp_path):
    call(agent, "init", "one")
    one = agent.root / "one"
    (one / "node_modules").mkdir()
    outside = tmp_path / "outside-lock.json"
    outside.write_text("{}")
    (one / "package-lock.json").symlink_to(outside)
    (entry,) = _scan(agent)["entries"]
    assert entry["manager"] is None and entry["lock"] is None


def test_scan_does_not_look_inside_excluded_or_reserved_directories(agent, project):
    for hidden in (".git/hooks", ".ssh", ".coreman-memory", "web/node_modules/pkg", ".cache"):
        (project / hidden / "node_modules").mkdir(parents=True)
    paths = [entry["path"] for entry in _scan(agent)["entries"]]
    assert sorted(paths) == ["api/.venv", "web/node_modules"]


def test_scan_covers_dev_mode_worktrees(agent, project):
    """开发模式的 worktree 随增量同步走，里面的依赖目录同样列出来。"""
    (project / ".coreman-worktrees/feat-x/node_modules/dep").mkdir(parents=True)
    paths = [entry["path"] for entry in _scan(agent)["entries"]]
    assert ".coreman-worktrees/feat-x/node_modules" in paths


def test_scan_never_follows_links(agent, project, tmp_path):
    outside = tmp_path / "outside"
    (outside / "node_modules/secret").mkdir(parents=True)
    (outside / "node_modules/secret/key.txt").write_text("k" * 100)
    (project / "linked").symlink_to(outside)  # 指向外面的目录
    (project / "pkg").mkdir()
    (project / "pkg/node_modules").symlink_to(outside / "node_modules")  # 依赖目录本身是链接
    (project / "web/node_modules/escape").symlink_to(outside)  # 依赖目录里的链接不往里数
    entries = {entry["path"]: entry for entry in _scan(agent)["entries"]}
    assert set(entries) == {"web/node_modules", "api/.venv"}
    assert entries["web/node_modules"]["files"] == 6  # 多的那一项是链接本身
    assert entries["web/node_modules"]["bytes"] == len("module.exports = 1\n") + len("x\n")


def test_scan_skips_names_that_cannot_be_reported(agent, project):
    (project / "bad\nname/node_modules").mkdir(parents=True)
    paths = [entry["path"] for entry in _scan(agent)["entries"]]
    assert sorted(paths) == ["api/.venv", "web/node_modules"]


@pytest.mark.parametrize(
    "link,found",
    [
        ("/usr/bin/python3.12", True),
        ("../../elsewhere/python3", False),
        ("/usr/bin/../bin/python3", False),
        ("/bin/sh", False),
        ("sh", False),
    ],
)
def test_interpreter_is_reported_only_for_a_plain_absolute_python_path(agent, link, found):
    call(agent, "init", "one")
    venv = agent.root / "one/.venv"
    (venv / "bin").mkdir(parents=True)
    (venv / "pyvenv.cfg").write_text("home = /usr/bin\n")
    (venv / "bin/python").symlink_to(link)
    (entry,) = _scan(agent)["entries"]
    assert ("interpreter" in entry) is found
    if found:
        assert entry["interpreter"] == link


def test_interpreter_link_is_followed_only_inside_bin(agent):
    """bin/python 指到 bin 之外的另一个链接，哪怕那个链接最后指向一个解释器：不跟出去。"""
    call(agent, "init", "one")
    venv = agent.root / "one/.venv"
    (venv / "bin").mkdir(parents=True)
    (venv / "other").mkdir()
    (venv / "pyvenv.cfg").write_text("home = /usr/bin\n")
    (venv / "other/python3").symlink_to("/usr/bin/python3.12")
    (venv / "bin/python").symlink_to("../other/python3")
    (entry,) = _scan(agent)["entries"]
    assert "interpreter" not in entry and "real" not in entry


def test_scan_stops_at_the_depth_limit(agent, monkeypatch):
    call(agent, "init", "one")
    one = agent.root / "one"
    (one / "a/b/node_modules").mkdir(parents=True)
    (one / "a/b/c/node_modules").mkdir(parents=True)
    monkeypatch.setattr("runtime_daemon.envsync.SCAN_DEPTH", 3)
    found = _scan(agent)
    assert [entry["path"] for entry in found["entries"]] == ["a/b/node_modules"]
    # 层数是写明的范围（离根最多这么多层），超出的不算没看全。
    assert found["truncated"] is False


def test_scan_reports_when_it_did_not_see_everything(agent, project, monkeypatch):
    monkeypatch.setattr("runtime_daemon.envsync.MAX_ENTRIES", 1)
    found = _scan(agent)
    assert len(found["entries"]) == 1 and found["truncated"] is True
    monkeypatch.setattr("runtime_daemon.envsync.MAX_ENTRIES", 50)
    monkeypatch.setattr("runtime_daemon.envsync.MAX_VISITED", 1)
    found = _scan(agent)
    assert found["entries"] == [] and found["truncated"] is True


def test_scan_gives_up_at_its_deadline_without_failing(agent, project, monkeypatch):
    ticks = iter(range(0, 10_000, 10))
    monkeypatch.setattr("runtime_daemon.envsync.clock", lambda: next(ticks))
    found = _scan(agent)
    # 第一次看钟定下时限，之后每看一次过去 10 秒：一个目录都没走完。
    assert found["truncated"] is True and found["entries"] == []


def test_a_dependency_directory_too_big_to_count_is_marked(agent, project, monkeypatch):
    monkeypatch.setattr("runtime_daemon.envsync.COUNT_LIMIT", 3)
    entries = {entry["path"]: entry for entry in _scan(agent)["entries"]}
    node = entries["web/node_modules"]
    assert node["capped"] is True and "files" not in node and "bytes" not in node


def test_scan_of_a_directory_that_is_not_this_employees_reports_nothing(agent, project):
    (project / ".coreman-workspace.json").unlink()
    assert _scan(agent)["entries"] == []


def test_probe_reports_the_directory_what_is_already_there_and_the_interpreters(agent, project):
    (project / "pkg").mkdir()
    (project / "pkg/node_modules").symlink_to(project / "web/node_modules")
    result = call(
        agent,
        "env",
        "one",
        action="probe",
        paths=["web/node_modules", "pkg/node_modules", "gone/.venv", "api/.venv"],
        interpreters=[sys.executable, "/usr/local/lib/nonexistent/bin/python3"],
    )
    assert result["root"] == str(project)
    # 链接不算在；不存在的也不算。
    assert result["present"] == ["web/node_modules", "api/.venv"]
    assert result["interpreters"] == {
        sys.executable: os.path.realpath(sys.executable),
        "/usr/local/lib/nonexistent/bin/python3": None,
    }


def test_probe_answers_for_a_directory_that_does_not_exist_yet(agent):
    result = call(agent, "env", "fresh", action="probe", paths=["web/node_modules"])
    assert result["root"] == str(agent.root / "fresh")
    assert result["present"] == [] and result["interpreters"] == {}


@pytest.mark.parametrize(
    "bad",
    [
        {"paths": "web/node_modules"},
        {"paths": ["web/src"]},
        {"paths": ["../one/node_modules"]},
        {"paths": ["/abs/node_modules"]},
        {"paths": ["web//node_modules"]},
        {"paths": [".ssh/node_modules"]},
        {"paths": [".git/node_modules"]},
        {"paths": ["a/node_modules/b/node_modules"]},
        {"paths": [7]},
        {"paths": ["node_modules"] * 51},
        {"interpreters": ["python3"]},
        {"interpreters": ["/usr/bin/../bin/python3"]},
        {"interpreters": ["/bin/sh"]},
        {"interpreters": ["/usr/bin/python3\x00"]},
        {"interpreters": [None]},
    ],
)
def test_probe_validates_what_it_is_asked(agent, project, bad):
    with pytest.raises(OperationError, match="迁移参数无效"):
        call(agent, "env", "one", action="probe", **bad)


def test_unknown_action_is_refused(agent, project):
    with pytest.raises(OperationError, match="迁移参数无效"):
        call(agent, "env", "one", action="rebuild")


@pytest.mark.parametrize("flag", ["assistant_only", "env_sync", "delta_sync"])
@pytest.mark.parametrize("action", ["scan", "probe"])
def test_instances_that_stay_out_refuse_both_actions(agent, project, flag, action):
    setattr(agent, flag, flag == "assistant_only")
    with pytest.raises(OperationError, match="不支持的工作区操作"):
        call(agent, "env", "one", action=action)


def test_ping_reports_the_capability_and_the_platform_tag(agent):
    ping = agent.dispatch({"type": "ping"})
    assert ping["workspace_env"] == 1
    tag = ping["platform"]
    assert set(tag) == {"os", "arch", "libc"}
    assert tag["os"] and tag["arch"]
    assert all(isinstance(value, str) and len(value) <= 40 for value in tag.values())
    agent.env_sync = False
    assert agent.dispatch({"type": "ping"})["workspace_env"] == 0


def test_the_module_never_runs_a_program():
    """守护进程不替员工执行包管理器：这个模块里没有任何启动进程的手段。"""
    import ast
    from pathlib import Path

    from runtime_daemon import envsync

    source = Path(envsync.__file__).read_text()
    names = {node.id for node in ast.walk(ast.parse(source)) if isinstance(node, ast.Name)}
    imported = {
        alias.name.split(".")[0]
        for node in ast.walk(ast.parse(source))
        if isinstance(node, (ast.Import, ast.ImportFrom))
        for alias in node.names
    }
    assert not {"subprocess", "shutil", "pty", "multiprocessing"} & (names | imported)
    assert not any(word in source for word in ("os.system", "os.exec", "os.spawn", "os.popen"))


@pytest.mark.parametrize(
    "link",
    [
        "/net/203.0.113.1/python3",
        "/proc/self/cwd/python3",
        "/Volumes/x/python3",
        "/tmp/python3",
        "../../python3",
        "/usr/bin/../../tmp/python3",
        "/usr/binx/python3",
        "/Library/Developer/CommandLineToolsX/usr/bin/python3",
        "/Applications/Xcode-beta.app/Contents/Developer/usr/bin/python3",
        "/Library/Frameworks/Other.framework/bin/python3",
        "/usr/local/optx/python3",
        "/home/linuxbrew/other/bin/python3",
    ],
)
def test_interpreter_outside_the_known_directories_is_neither_reported_nor_touched(
    agent, monkeypatch, link
):
    touched = []
    real_realpath, real_stat = os.path.realpath, os.stat
    monkeypatch.setattr(
        os.path, "realpath", lambda path, *a, **k: touched.append(path) or real_realpath(path)
    )

    def spy_stat(path, *args, **kwargs):
        touched.append(path)
        return real_stat(path, *args, **kwargs)

    call(agent, "init", "one")
    venv = agent.root / "one/.venv"
    (venv / "bin").mkdir(parents=True)
    (venv / "pyvenv.cfg").write_text("home = /usr/bin\n")
    (venv / "bin/python").symlink_to(link)
    monkeypatch.setattr(os, "stat", spy_stat)
    (entry,) = _scan(agent)["entries"]
    assert "interpreter" not in entry and "real" not in entry
    assert link not in touched
    assert not envsync.interpreter_path(link)
    with pytest.raises(OperationError, match="迁移参数无效"):
        call(agent, "env", "one", action="probe", interpreters=[link])
    assert link not in touched


def test_interpreter_that_resolves_outside_the_known_directories_is_not_reported(
    agent, monkeypatch
):
    call(agent, "init", "one")
    venv = agent.root / "one/.venv"
    (venv / "bin").mkdir(parents=True)
    (venv / "pyvenv.cfg").write_text("home = /usr/bin\n")
    (venv / "bin/python").symlink_to("/usr/bin/python3.12")
    real_realpath = os.path.realpath
    monkeypatch.setattr(
        "os.path.realpath",
        lambda path, *a, **k: (
            "/srv/elsewhere/python3.12"
            if path == "/usr/bin/python3.12"
            else real_realpath(path, *a, **k)
        ),
    )
    (entry,) = _scan(agent)["entries"]
    assert "interpreter" not in entry


@pytest.mark.parametrize(
    ("link", "real"),
    [
        # macOS 的 /usr/bin/python3 是个垫片，真身在命令行工具或 Xcode 里。
        ("/usr/bin/python3", "/Library/Developer/CommandLineTools/usr/bin/python3"),
        ("/usr/bin/python3", "/Applications/Xcode.app/Contents/Developer/usr/bin/python3"),
        # Python.org 的框架版，经 /usr/local/bin 链过去。
        (
            "/usr/local/bin/python3",
            "/Library/Frameworks/Python.framework/Versions/3.12/bin/python3.12",
        ),
        # Intel 机器上的 Homebrew。
        (
            "/usr/local/opt/python@3.12/bin/python3.12",
            "/usr/local/Cellar/python@3.12/3.12.1/bin/python3.12",
        ),
        ("/usr/local/bin/python3", "/usr/local/Cellar/python@3.12/3.12.1/bin/python3.12"),
        # Linuxbrew。
        (
            "/home/linuxbrew/.linuxbrew/bin/python3",
            "/home/linuxbrew/.linuxbrew/Cellar/python@3.12/3.12.1/bin/python3.12",
        ),
    ],
)
def test_interpreters_of_common_installers_are_known(agent, monkeypatch, link, real):
    """开发者工具、框架版 Python、Intel Homebrew、Linuxbrew 的位置：链接本身和真实路径都在认得的
    目录里，报得出解释器。"""
    assert envsync.interpreter_path(link) and envsync.interpreter_path(real)
    call(agent, "init", "one")
    venv = agent.root / "one/.venv"
    (venv / "bin").mkdir(parents=True)
    (venv / "pyvenv.cfg").write_text("home = /usr/bin\n")
    (venv / "bin/python").symlink_to(link)
    real_realpath = os.path.realpath
    monkeypatch.setattr(
        "os.path.realpath",
        lambda path, *a, **k: real if path == link else real_realpath(path, *a, **k),
    )
    (entry,) = _scan(agent)["entries"]
    assert (entry["interpreter"], entry["real"]) == (link, real)


def test_interpreters_under_the_node_users_home_are_known(agent, monkeypatch):
    monkeypatch.setenv("HOME", "/home/node-1")
    for text in (
        "/home/node-1/.pyenv/versions/3.12.1/bin/python3",
        "/home/node-1/.local/share/uv/python/cpython-3.12/bin/python3.12",
        "/home/node-1/.local/bin/python3",
        "/usr/bin/python3",
        "/opt/homebrew/bin/python3.12",
    ):
        assert envsync.interpreter_path(text), text
    for text in ("/home/node-1/project/python3", "/home/other/.pyenv/bin/python3"):
        assert not envsync.interpreter_path(text), text


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads everything")
def test_an_unreadable_directory_inside_a_dependency_directory_makes_the_size_unknown(
    agent, project
):
    locked = project / "web/node_modules/big"
    locked.mkdir()
    locked.chmod(0)
    try:
        entries = {entry["path"]: entry for entry in _scan(agent)["entries"]}
    finally:
        locked.chmod(0o755)
    node = entries["web/node_modules"]
    assert node["capped"] is True and "files" not in node


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads everything")
def test_an_unreadable_directory_makes_the_scan_incomplete_but_not_failed(agent, project):
    locked = project / "locked"
    locked.mkdir()
    locked.chmod(0)
    try:
        found = _scan(agent)
    finally:
        locked.chmod(0o755)
    assert found["truncated"] is True
    assert {entry["path"] for entry in found["entries"]} == {"web/node_modules", "api/.venv"}


def test_scan_stops_when_the_platform_deadline_is_past_or_the_command_is_cancelled(
    agent, project, monkeypatch
):
    from runtime_daemon import workspace

    calls = []

    def check(self):
        calls.append(1)
        raise self.error(workspace.TIMED_OUT)

    monkeypatch.setattr(workspace.Deadline, "check", check)
    found = _scan(agent)
    assert calls and found["truncated"] is True and found["entries"] == []


@pytest.mark.parametrize("spelling", [".GIT", ".SSH", ".Coreman-state", ".CACHE"])
def test_scan_and_probe_do_not_go_into_other_spellings_of_reserved_names(agent, project, spelling):
    (project / spelling / "node_modules").mkdir(parents=True)
    assert sorted(e["path"] for e in _scan(agent)["entries"]) == ["api/.venv", "web/node_modules"]
    assert envsync.dependency_path(spelling + "/node_modules") is None
    with pytest.raises(OperationError, match="迁移参数无效"):
        call(agent, "env", "one", action="probe", paths=[spelling + "/node_modules"])


@pytest.mark.parametrize(
    "name", ["bad\x85name", "bad\u2028name", "bad\u202ename", "bad\u2066name", "bad\u2069name"]
)
def test_names_with_display_tricks_are_skipped(agent, project, name):
    (project / name / "node_modules").mkdir(parents=True)
    assert sorted(e["path"] for e in _scan(agent)["entries"]) == ["api/.venv", "web/node_modules"]
    assert envsync.dependency_path(name + "/node_modules") is None


def test_a_pipe_in_place_of_a_file_blocks_nothing(agent, project):
    os.mkfifo(project / "web/package-lock.json.fifo")
    (project / "web/package-lock.json").unlink()
    os.mkfifo(project / "web/package-lock.json")
    os.mkfifo(project / "web/node_modules/pipe")
    os.mkfifo(project / "api/.venv/pyvenv.cfg.tmp")
    entries = {entry["path"]: entry for entry in _scan(agent)["entries"]}
    node = entries["web/node_modules"]
    assert node["manager"] is None and node["lock"] is None and node["files"] == 6
    (project / "api/.venv/pyvenv.cfg").unlink()
    os.mkfifo(project / "api/.venv/pyvenv.cfg")
    assert "api/.venv" not in {entry["path"] for entry in _scan(agent)["entries"]}


def test_a_dependency_directory_nested_deeper_than_the_walk_allows_is_marked(
    agent, project, monkeypatch
):
    (project / "web/node_modules/a/b/c").mkdir(parents=True)
    monkeypatch.setattr("runtime_daemon.delta.MAX_DEPTH", 2)
    entries = {entry["path"]: entry for entry in _scan(agent)["entries"]}
    assert entries["web/node_modules"]["capped"] is True


@pytest.mark.skipif(sys.platform == "darwin", reason="macOS file names must be UTF-8")
def test_a_name_that_is_not_valid_text_is_skipped(agent, project):
    os.makedirs(os.fsencode(str(project)) + b"/bad\xffname/node_modules")
    assert sorted(e["path"] for e in _scan(agent)["entries"]) == ["api/.venv", "web/node_modules"]


def test_scan_reports_virtualenvs_under_other_names_without_measuring_them(agent, project):
    _venv(project / "tools/.venv-report")
    (project / "tools/.venv-report/.gitignore").write_text("*\n")
    (project / "tools/requirements.txt").write_text("requests\n")
    # 把项目目录本身建成了虚拟环境：里面还有别的东西，不算，照常往里找。
    _venv(project / "svc")
    (project / "svc/src/node_modules").mkdir(parents=True)
    (project / "svc/src/node_modules/x.js").write_text("x\n")
    found = _scan(agent)
    entries = {entry["path"]: entry for entry in found["entries"]}
    assert set(entries) == {
        "web/node_modules",
        "api/.venv",
        "tools/.venv-report",
        "svc/src/node_modules",
    }
    assert entries["tools/.venv-report"] == {
        "path": "tools/.venv-report",
        "kind": "python",
        "manager": "pip",
        "lock": "requirements.txt",
    }
