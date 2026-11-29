"""增量同步（目标节点）的总量、时限与几处收紧：遍历见到的每一项都算数，按平台给的 deadline
停下；只认增量同步的清单；重发看守护进程自己的记录；worktree 路径不经 git 修。"""

import hashlib
import json
import logging
import os
import uuid

import pytest

import runtime_daemon.workspace as workspace_module
from runtime_daemon import delta
from runtime_daemon.agent import OperationError
from runtime_daemon.workspace import MARKER, Workspace
from tests.unit.runtime_delta_helpers import bounded, call, git, make_agent, snapshot, sync

SID = "11111111-1111-4111-8111-111111111111"


@pytest.fixture
def agent(tmp_path):
    return make_agent(tmp_path)


@pytest.fixture
def pair(agent):
    for name in ("one", "two"):
        call(agent, "init", name)
        (agent.root / name / "keep.txt").write_text("same\n")
    one, two = agent.root / "one", agent.root / "two"
    (one / "new.txt").write_text("new\n")
    (one / "more.txt").write_text("more\n")
    return one, two


def stage_of(agent, transfer, target="two"):
    return Workspace(
        agent, {"working_dir": target, "bot_id": "b1", "transfer_id": transfer}
    ).stage()


def plan(agent, final=True, source="one", **kw):
    transfer = str(uuid.uuid4())
    export = call(agent, "export", source, delta=True, **({} if final else {"tolerant": True}))
    planned = call(
        agent,
        "delta",
        "two",
        action="plan",
        transfer_id=transfer,
        manifest=export["manifest"],
        final=final,
        delta=True,
        **kw,
    )
    return transfer, export, planned


def ship(agent, transfer, export, planned, **kw):
    """把比对要的文件打包送进目标的暂存目录（不落位）。"""
    need = [e for e in export["manifest"] if e["path"] in set(planned["need"])]
    flags = {"transfer_id": transfer, "delta": True, **kw}
    packed = call(agent, "pack", "one", action="create", manifest=need, **flags)
    chunk = call(agent, "pack", "one", action="read", **flags)
    call(agent, "unpack", "two", action="write", data=chunk["data"], **flags)
    call(
        agent, "unpack", "two", action="extract", size=packed["size"], hash=packed["hash"], **flags
    )


def no_stage(agent):
    return not list(agent.root.glob(".coreman-transfer-*"))


class Clock:
    """拨钟：每问一次往前走一秒。"""

    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        self.t += 1
        return self.t


# ---- B3：遍历的总量 ----


def test_empty_directories_count_against_the_limit(agent, pair, monkeypatch):
    """E8：3000 个空目录也是 3000 项。"""
    one, two = pair
    for i in range(3000):
        (two / f"d{i}").mkdir()
    monkeypatch.setattr(delta, "DIRECT_MAX_FILES", 5)
    box = bounded(lambda: plan(agent))
    assert "文件过多" in str(box["error"])
    assert no_stage(agent)


def test_skipped_names_count_against_the_limit(agent, pair, monkeypatch):
    one, two = pair
    for i in range(30):
        (two / f".coreman-leftover-{i}").write_text("x")
    monkeypatch.setattr(delta, "DIRECT_MAX_FILES", 5)
    with pytest.raises(OperationError, match="文件过多"):
        plan(agent)


def test_removing_a_directory_is_bounded_too(agent, pair, monkeypatch):
    one, two = pair
    (two / "big").mkdir()
    for i in range(40):
        (two / "big" / f"f{i}").write_text("x")
    ws = Workspace(agent, {"working_dir": "two", "bot_id": "b1"})
    monkeypatch.setattr(delta, "DIRECT_MAX_FILES", 5)
    fd = os.open(two, os.O_RDONLY | os.O_DIRECTORY)
    try:
        with pytest.raises(OperationError, match="文件过多"):
            delta.remove_entry(fd, "big", delta.Walk(ws))
    finally:
        os.close(fd)


# ---- C4：节点按 deadline 停下 ----


def test_deadline_of_zero_stops_every_step_cleanly(agent, pair):
    one, two = pair
    before = snapshot(two)
    with pytest.raises(OperationError, match="超过时限"):
        call(agent, "export", "one", delta=True, deadline=0)
    transfer, export, planned = plan(agent)
    with pytest.raises(OperationError, match="超过时限"):
        call(
            agent,
            "delta",
            "two",
            action="plan",
            transfer_id=str(uuid.uuid4()),
            manifest=export["manifest"],
            final=True,
            delta=True,
            deadline=0,
        )
    need = [e for e in export["manifest"] if e["path"] in set(planned["need"])]
    with pytest.raises(OperationError, match="超过时限"):
        call(
            agent,
            "pack",
            "one",
            action="create",
            transfer_id=transfer,
            manifest=need,
            delta=True,
            deadline=0,
        )
    ship(agent, transfer, export, planned)
    with pytest.raises(OperationError, match="超过时限"):
        call(
            agent,
            "delta",
            "two",
            action="apply",
            transfer_id=transfer,
            final=True,
            delta=True,
            deadline=0,
        )
    assert snapshot(two) == before
    assert call(agent, "info", "two")["partial"] is False
    assert not agent.lock.locked()


def test_without_a_deadline_nothing_changes(agent, pair):
    planned, applied = sync(agent, "one", "two")
    assert applied["applied"] == 2
    with pytest.raises(OperationError, match="迁移参数无效"):
        call(agent, "export", "one", delta=True, deadline="soon")


@pytest.mark.parametrize("step", ["export", "plan"])
def test_listing_and_plan_stop_part_way_on_a_patched_clock(agent, pair, monkeypatch, step):
    one, two = pair
    for i in range(50):
        (one / f"f{i}.txt").write_text(str(i))
        (two / f"f{i}.txt").write_text(str(i))
    transfer, export, _ = plan(agent)
    monkeypatch.setattr(workspace_module, "now", Clock())
    if step == "export":
        work = lambda: call(agent, "export", "one", delta=True, deadline=10)  # noqa: E731
    else:
        work = lambda: call(  # noqa: E731
            agent,
            "delta",
            "two",
            action="plan",
            transfer_id=str(uuid.uuid4()),
            manifest=export["manifest"],
            final=True,
            delta=True,
            deadline=10,
        )
    box = bounded(work)
    assert "超过时限" in str(box["error"])


def test_final_apply_stopped_after_its_first_change_stays_partial(agent, pair, monkeypatch):
    """C4 + B6：落了第一项之后到点，标记里留着 syncing（整包复制随后把目录整个换掉）。"""
    one, two = pair
    transfer, export, planned = plan(agent)
    ship(agent, transfer, export, planned)
    clock = Clock()
    monkeypatch.setattr(workspace_module, "now", clock)
    real = delta.open_parent
    placed = []

    def open_parent(root, parts, *, create=False, private=False):
        if create:
            placed.append(parts)
            if len(placed) == 2:
                clock.t += 10_000  # 第一项落好之后时间到了
        return real(root, parts, create=create, private=private)

    monkeypatch.setattr(delta, "open_parent", open_parent)
    with pytest.raises(OperationError, match="超过时限"):
        call(
            agent,
            "delta",
            "two",
            action="apply",
            transfer_id=transfer,
            final=True,
            delta=True,
            deadline=100,
        )
    assert call(agent, "info", "two")["partial"] is True
    assert json.loads((two / MARKER).read_text())["syncing"] is True


# ---- B4：几处收紧 ----


def test_plan_refuses_a_manifest_that_was_not_listed_for_delta(agent, pair):
    """E9：整包复制的清单（不带 worktree、不带 mtime）拿来比对，最后一遍会删掉目标上的 worktree。"""
    one, two = pair
    (two / ".coreman-worktrees/s1").mkdir(parents=True)
    (two / ".coreman-worktrees/s1/file.txt").write_text("wt\n")
    full = call(agent, "export", "one")["manifest"]
    kw = {"action": "plan", "transfer_id": str(uuid.uuid4()), "manifest": full, "final": True}
    for flags in ({}, {"delta": True}):
        with pytest.raises(OperationError, match="迁移清单无效"):
            call(agent, "delta", "two", **kw, **flags)
    assert (two / ".coreman-worktrees/s1/file.txt").exists()
    assert no_stage(agent)


def test_assistant_instance_refuses_apply_replays_and_abort(agent, pair):
    sync(agent, "one", "two")
    transfer, export, planned = plan(agent)
    ship(agent, transfer, export, planned)
    kw = {"transfer_id": transfer, "final": True, "delta": True}
    call(agent, "delta", "two", action="apply", **kw)
    agent.assistant_only = True
    with pytest.raises(OperationError, match="不支持的工作区操作"):
        call(agent, "delta", "two", action="apply", **kw)
    with pytest.raises(OperationError, match="不支持的工作区操作"):
        call(agent, "delta", "two", action="abort", transfer_id=transfer, delta=True)


def test_forged_transfer_id_in_the_marker_does_not_make_a_replay(agent, pair):
    """E10：员工把标记里的迁移标识改成这一遍的；落位不能答「早就做完了」而什么都不做。"""
    one, two = pair
    (two / "stale.txt").write_text("stale\n")
    transfer, _, _ = plan(agent)
    marker = json.loads((two / MARKER).read_text())
    (two / MARKER).write_text(json.dumps({**marker, "transfer_id": transfer, "syncing": transfer}))
    with pytest.raises(OperationError):
        call(agent, "delta", "two", action="apply", transfer_id=transfer, final=True, delta=True)
    assert (two / "stale.txt").exists() and not (two / "new.txt").exists()


def test_syncing_is_true_and_a_plain_init_keeps_it(agent, pair):
    """E3：预同步动过的目录单独初始化一次，仍是半截的；只有最后一遍收尾才去掉。"""
    sync(agent, "one", "two", final=False, tolerant=True)
    two = agent.root / "two"
    assert json.loads((two / MARKER).read_text())["syncing"] is True
    call(agent, "init", "two")
    assert call(agent, "info", "two")["partial"] is True
    sync(agent, "one", "two")
    assert call(agent, "info", "two")["partial"] is False


@pytest.mark.parametrize("marker", ["other", "unreadable"])
def test_mark_syncing_refuses_a_marker_changed_under_it(agent, pair, monkeypatch, marker):
    one, two = pair
    transfer, export, planned = plan(agent)
    ship(agent, transfer, export, planned)
    real = delta.folding

    def swap(root):
        path = two / MARKER
        path.unlink()
        if marker == "other":
            path.write_text(json.dumps({"bot_id": "b2", "workspace_protocol": 1}))
        else:
            os.mkfifo(path)
        return real(root)

    monkeypatch.setattr(delta, "folding", swap)
    box = bounded(
        lambda: call(
            agent, "delta", "two", action="apply", transfer_id=transfer, final=True, delta=True
        )
    )
    assert isinstance(box["error"], OperationError)
    assert not (two / "new.txt").exists()


# ---- B5：worktree 路径不经 git 修 ----


def hostile_worktree(agent, tmp_path):
    """工作目录 one 里：主仓库 app 记着工作树 side，side/.git 却指向工作目录外别人仓库的记录。"""
    victim = tmp_path / "victim"
    git(tmp_path, "init", "-q", "-b", "main", str(victim))
    (victim / "f").write_text("x\n")
    git(victim, "add", ".")
    git(victim, "commit", "-q", "-m", "init")
    git(victim, "worktree", "add", "-q", "-b", "wt", str(tmp_path / "victim-wt"))
    record = victim / ".git/worktrees/victim-wt/gitdir"
    call(agent, "init", "one")
    one = agent.root / "one"
    git(one, "init", "-q", "-b", "main", str(one / "app"))
    (one / "app/.git/worktrees/x").mkdir(parents=True)
    (one / "app/.git/worktrees/x/gitdir").write_text("/somewhere/else/side/.git\n")
    (one / "side").mkdir()
    (one / "side/.git").write_text(f"gitdir: {victim}/.git/worktrees/victim-wt\n")
    manifest = [{"path": "side/.git"}, {"path": "app/.git/worktrees/x/gitdir"}]
    return one, record, manifest


@pytest.mark.parametrize("route", ["full-copy", "delta"])
def test_worktree_pointing_into_another_repository_is_left_alone(agent, tmp_path, caplog, route):
    one, record, manifest = hostile_worktree(agent, tmp_path)
    before = record.read_bytes()
    pointer = (one / "side/.git").read_bytes()
    ws = Workspace(agent, {"working_dir": "one", "bot_id": "b1", "delta": route == "delta"})
    with caplog.at_level(logging.INFO, logger="coreman-runtime"):
        ws.repair_worktrees(manifest)
    assert record.read_bytes() == before
    assert (one / "side/.git").read_bytes() == pointer
    assert "worktree repair skipped" in caplog.text


def test_matching_worktree_records_are_rewritten_to_this_directory(agent, tmp_path):
    call(agent, "init", "one")
    one = agent.root / "one"
    git(one, "init", "-q", "-b", "main", str(one / "app"))
    (one / "app/.git/worktrees/side").mkdir(parents=True)
    (one / "app/.git/worktrees/side/gitdir").write_text("/old/place/side/.git\n")
    (one / "side").mkdir()
    (one / "side/.git").write_text("gitdir: /old/place/app/.git/worktrees/side\n")
    ws = Workspace(agent, {"working_dir": "one", "bot_id": "b1"})
    ws.repair_worktrees([{"path": "side/.git"}, {"path": "app/.git/worktrees/side/gitdir"}])
    assert (one / "side/.git").read_text() == f"gitdir: {one}/app/.git/worktrees/side\n"
    assert (one / "app/.git/worktrees/side/gitdir").read_text() == f"{one}/side/.git\n"


def test_git_entries_inside_the_session_mirror_are_not_worktrees(agent, pair):
    """镜像里碰巧有个叫 .git 的文件：最后一遍照常做完（以前整遍失败）。"""
    one, two = pair
    assert delta.worktree_records([{"path": f".coreman-state/claude/{SID}/files/x/.git"}]) == []
    entry = {
        "path": f".coreman-state/claude/{SID}/files/x/.git",
        "size": 2,
        "hash": hashlib.sha256(b"x\n").hexdigest(),
        "mode": 0o600,
    }
    transfer = str(uuid.uuid4())
    export = call(agent, "export", "one", delta=True)["manifest"]
    kw = {"transfer_id": transfer, "final": True, "delta": True, "state_mirror": True}
    call(agent, "delta", "two", action="plan", manifest=[*export, entry], **kw)
    stage = stage_of(agent, transfer)
    for item in [*export, entry]:
        target = stage / "files" / item["path"]
        if "link" in item:
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        source = one / item["path"]
        target.write_bytes(source.read_bytes() if source.exists() else b"x\n")
    applied = call(agent, "delta", "two", action="apply", **kw)
    assert applied["success"] is True


# ---- B6：partial 的语义、abort 与失败的 plan 不留暂存 ----


def test_syncing_is_stamped_before_the_first_change(agent, pair, monkeypatch):
    one, two = pair
    transfer, export, planned = plan(agent)
    ship(agent, transfer, export, planned)
    real = delta.open_parent
    placed = []

    def open_parent(root, parts, *, create=False, private=False):
        if create:
            placed.append(parts)
            if len(placed) == 2:
                raise OSError("synthetic failure after the first placement")
        return real(root, parts, create=create, private=private)

    monkeypatch.setattr(delta, "open_parent", open_parent)
    with pytest.raises(OperationError):
        call(agent, "delta", "two", action="apply", transfer_id=transfer, final=True, delta=True)
    assert call(agent, "info", "two")["partial"] is True
    assert sum((two / name).exists() for name in ("new.txt", "more.txt")) == 1


def test_abort_and_a_failed_plan_leave_no_stage(agent, pair):
    transfer, _, _ = plan(agent)
    assert not no_stage(agent)
    assert call(agent, "delta", "two", action="abort", transfer_id=transfer, delta=True) == {
        "success": True,
        "removed": True,
    }
    assert no_stage(agent)
    with pytest.raises(OperationError):
        call(
            agent,
            "delta",
            "two",
            action="plan",
            transfer_id=str(uuid.uuid4()),
            manifest=[{"path": "../x", "size": 1, "hash": "0" * 64, "mtime": 0}],
            final=True,
            delta=True,
        )
    assert no_stage(agent)


# ---- B7：技能 ----


def test_skills_edge_cases(agent, tmp_path, monkeypatch):
    call(agent, "init", "two")
    two = agent.root / "two"
    (two / ".agents/skills/query").mkdir(parents=True)
    (two / ".agents/skills/query/SKILL.md").write_text("# query\n")
    asked = [
        {"id": "1", "name": "query", "kind": "git"},
        {"id": "2", "name": "docs", "kind": "mcp", "server": "docs-ab12cd34"},
    ]
    many = [{"id": str(i), "name": "query", "kind": "git"} for i in range(501)]
    with pytest.raises(OperationError, match="技能列表无效"):
        call(agent, "skills", "two", skills=many)
    # .mcp.json 是链接：不跟过去读，MCP 型的不报，也不算错。
    real = tmp_path / "real.json"
    real.write_text(json.dumps({"mcpServers": {"docs-ab12cd34": {"url": "x"}}}))
    (two / ".mcp.json").symlink_to(real)
    assert call(agent, "skills", "two", skills=asked)["present"] == ["1"]
    # 超过上限：同样。
    (two / ".mcp.json").unlink()
    (two / ".mcp.json").write_text(real.read_text())
    monkeypatch.setattr(delta, "MCP_CONFIG_LIMIT", 8)
    assert call(agent, "skills", "two", skills=asked)["present"] == ["1"]
    # server 字段在、却是 null：不像样，整份拒绝（平台照旧全部重装）。
    with pytest.raises(OperationError, match="技能列表无效"):
        call(
            agent,
            "skills",
            "two",
            skills=[{"id": "3", "name": "docs", "kind": "mcp", "server": None}],
        )


# ---- 复审后补的：worktree 修复按条目线性、受时限；折叠盘上的几处；暂存目录的标记 ----


def many_worktrees(agent, count):
    """工作目录 one 里 count 条主仓库记录和 count 个工作树，各自一一对应（源节点的旧路径）。"""
    call(agent, "init", "one")
    one = agent.root / "one"
    manifest = []
    for i in range(count):
        record = one / f"app/.git/worktrees/w{i}"
        record.mkdir(parents=True)
        (record / "gitdir").write_text(f"/old/place/t{i}/.git\n")
        (one / f"t{i}").mkdir()
        (one / f"t{i}/.git").write_text(f"gitdir: /old/place/app/.git/worktrees/w{i}\n")
        manifest += [{"path": f"app/.git/worktrees/w{i}/gitdir"}, {"path": f"t{i}/.git"}]
    return one, manifest


def test_worktree_repair_is_linear_in_the_number_of_records(agent, monkeypatch):
    count = 2000
    one, manifest = many_worktrees(agent, count)
    real = workspace_module.open_dirs_at
    opened = []

    def counting(root, parts):
        opened.append(parts)
        if len(opened) > 10 * count:
            raise AssertionError("按条目两两配对：打开次数随条目数平方增长")
        return real(root, parts)

    monkeypatch.setattr(workspace_module, "open_dirs_at", counting)
    Workspace(agent, {"working_dir": "one", "bot_id": "b1"}).repair_worktrees(manifest)
    assert len(opened) <= 2 * count
    assert (one / "t7/.git").read_text() == f"gitdir: {one}/app/.git/worktrees/w7\n"
    assert (one / "app/.git/worktrees/w7/gitdir").read_text() == f"{one}/t7/.git\n"


def test_worktree_repair_honours_the_deadline_and_the_record_cap(agent, monkeypatch, caplog):
    one, manifest = many_worktrees(agent, 20)
    ws = Workspace(agent, {"working_dir": "one", "bot_id": "b1", "deadline": 0})
    box = bounded(lambda: ws.repair_worktrees(manifest))
    assert "超过时限" in str(box["error"])
    assert (one / "t0/.git").read_text().startswith("gitdir: /old/place/")
    # 整包复制没有时限：打开的目录总数按清单的文件数上限封顶（每条五级，25 够五条），超过就
    # 停下，只记一行。
    monkeypatch.setattr(workspace_module, "MAX_FILES", 25)
    with caplog.at_level(logging.INFO, logger="coreman-runtime"):
        Workspace(agent, {"working_dir": "one", "bot_id": "b1"}).repair_worktrees(manifest)
    assert caplog.text.count("too many directory opens") == 1
    assert (one / "t4/.git").read_text() == f"gitdir: {one}/app/.git/worktrees/w4\n"
    assert (one / "t5/.git").read_text().startswith("gitdir: /old/place/")


def test_relative_worktree_records_are_repaired_too(agent):
    call(agent, "init", "one")
    one = agent.root / "one"
    (one / "app/.git/worktrees/side").mkdir(parents=True)
    (one / "app/.git/worktrees/side/gitdir").write_text("side/.git\n")
    (one / "side").mkdir()
    (one / "side/.git").write_text("gitdir: ../app/.git/worktrees/side\n")
    ws = Workspace(agent, {"working_dir": "one", "bot_id": "b1"})
    ws.repair_worktrees([{"path": "side/.git"}, {"path": "app/.git/worktrees/side/gitdir"}])
    assert (one / "side/.git").read_text() == f"gitdir: {one}/app/.git/worktrees/side\n"


@pytest.fixture
def folds(monkeypatch):
    monkeypatch.setattr(delta, "folding", lambda root: True)


def test_case_only_directory_rename_converges(agent, folds):
    """M1：源上把 Docs 改成了 docs（只改大小写）：删空的旧目录先收掉，再按新写法落。"""
    for name in ("one", "two"):
        call(agent, "init", name)
    one, two = agent.root / "one", agent.root / "two"
    (two / "Docs").mkdir()
    (two / "Docs/a.md").write_text("a\n")
    (two / "Notes").mkdir()
    (two / "Notes/x.md").write_text("x\n")
    (one / "docs").mkdir()
    (one / "docs/a.md").write_text("a\n")
    (one / "notes").write_text("now a file\n")
    sync(agent, "one", "two")
    names = set(os.listdir(two))
    assert "docs" in names and "Docs" not in names
    assert (two / "notes").is_file() and (two / "notes").read_text() == "now a file\n"


@pytest.mark.parametrize("name", [".COREMAN-STATE/claude/x.json", ".COREMAN-WORKTREES/s1/f.txt"])
def test_other_spellings_of_reserved_names_are_refused(agent, pair, folds, name):
    """M2：折叠后是平台保留的名字、写法却不一样：不认。"""
    entry = {
        "path": name,
        "size": 2,
        "hash": hashlib.sha256(b"x\n").hexdigest(),
        "mode": 0o644,
        "mtime": 0,
    }
    with pytest.raises(OperationError, match="不允许访问"):
        call(
            agent,
            "delta",
            "two",
            action="plan",
            transfer_id=str(uuid.uuid4()),
            manifest=[entry],
            final=True,
            delta=True,
            state_mirror=True,
        )


def test_init_on_a_stage_never_inherits_syncing(agent, tmp_path):
    """M3：整包复制在暂存目录上初始化；那里带来的标记说「同步到一半」也不算。"""
    stage = tmp_path / "stage-files"
    stage.mkdir()
    (stage / MARKER).write_text(json.dumps({"bot_id": "b1", "syncing": True}))
    call(agent, "init", "one")
    Workspace(agent, {"working_dir": "one", "bot_id": "b1"}).init(stage)
    assert "syncing" not in json.loads((stage / MARKER).read_text())


def test_deadline_is_honoured_while_checking_a_manifest(agent, pair):
    export = call(agent, "export", "one", delta=True)["manifest"]
    with pytest.raises(OperationError, match="超过时限"):
        call(
            agent,
            "import",
            "two",
            transfer_id=str(uuid.uuid4()),
            manifest=export,
            delta=True,
            deadline=0,
        )


def test_planning_again_forgets_that_the_final_pass_was_done(agent, pair):
    """M8：同一个迁移标识重新比对之后，落位不能再答「早就做完了」。"""
    one, two = pair
    transfer, export, planned = plan(agent)
    ship(agent, transfer, export, planned)
    kw = {"transfer_id": transfer, "final": True, "delta": True}
    call(agent, "delta", "two", action="apply", **kw)
    (one / "later.txt").write_text("later\n")
    export = call(agent, "export", "one", delta=True)
    planned = call(agent, "delta", "two", action="plan", manifest=export["manifest"], **kw)
    ship(agent, transfer, export, planned)
    assert call(agent, "delta", "two", action="apply", **kw)["applied"] == 1
    assert (two / "later.txt").exists()


# ---- 几处守卫的用例（钉住现在的行为） ----


@pytest.mark.parametrize("tolerant", [False, True])
def test_listed_file_swapped_for_a_link_is_never_read(agent, tmp_path, monkeypatch, tolerant):
    """清单列到一个普通文件，紧接着它本身被换成指向外面的链接：最后一级也不跟随。"""
    import pathlib

    call(agent, "init", "one")
    one = agent.root / "one"
    (one / "a.txt").write_text("a\n")
    outside = tmp_path / "outside.txt"
    outside.write_bytes(b"SECRET\n")
    real = pathlib.Path.is_file
    done = []

    def is_file(self):
        result = real(self)
        if self == one / "a.txt" and not done:
            done.append(True)
            self.unlink()
            self.symlink_to(outside)
        return result

    monkeypatch.setattr(pathlib.Path, "is_file", is_file)
    flags = {"delta": True, **({"tolerant": True} if tolerant else {})}
    if not tolerant:
        with pytest.raises(OperationError):
            call(agent, "export", "one", **flags)
        return
    manifest = call(agent, "export", "one", **flags)["manifest"]
    assert done and hashlib.sha256(b"SECRET\n").hexdigest() not in {e.get("hash") for e in manifest}


@pytest.mark.parametrize("change", ["grew", "shrank"])
def test_hashing_a_file_that_changes_size_fails(tmp_path, change):
    path = tmp_path / "f"
    path.write_bytes(b"0123456789")
    fd = os.open(path, os.O_RDONLY)
    try:
        with pytest.raises(OSError):
            workspace_module.hash_fd(fd, 5 if change == "grew" else 20)
    finally:
        os.close(fd)


def test_the_record_of_finished_final_passes_is_bounded(agent, pair, monkeypatch):
    monkeypatch.setattr(delta, "APPLIED_LIMIT", 1)
    sync(agent, "one", "two")
    (agent.root / "one" / "x.txt").write_text("x\n")
    sync(agent, "one", "two")
    assert len(agent.delta_applied) == 1


def test_init_reads_the_marker_without_waiting_on_a_fifo(agent):
    call(agent, "init", "one")
    marker = agent.root / "one" / MARKER
    marker.unlink()
    os.mkfifo(marker)
    box = bounded(lambda: call(agent, "init", "one"))
    assert isinstance(box["error"], OperationError)
    assert not agent.lock.locked()


def test_gitignore_is_never_written_through_a_link_planted_after_the_check(
    agent, tmp_path, monkeypatch
):
    outside = tmp_path / "planted"
    (agent.root / "one").mkdir()
    real = workspace_module.entry_at
    done = []

    def entry_at(parent, name):
        result = real(parent, name)
        if name == ".gitignore" and not done:
            done.append(True)
            os.symlink(str(outside), ".gitignore", dir_fd=parent)
        return result

    monkeypatch.setattr(workspace_module, "entry_at", entry_at)
    call(agent, "init", "one")
    assert done and not outside.exists()
    assert (agent.root / "one/.gitignore").is_file()
    assert not (agent.root / "one/.gitignore").is_symlink()


# ---- 平台放弃等待之前停下：时限从收到请求算起，取消的命令也停 ----


def test_deadline_counts_from_receipt_not_from_getting_the_lock(agent, pair, monkeypatch):
    """排在操作锁后面等掉的时间也算：节点不会在平台已经不等了之后才开始干、再占满整段时限。"""
    import threading

    box = {"t": 0.0}
    asked = threading.Event()

    def now():
        asked.set()
        return box["t"]

    monkeypatch.setattr(workspace_module, "now", now)
    agent.lock.acquire()
    try:
        result: dict = {}
        worker = threading.Thread(
            target=lambda: result.update(
                bounded(lambda: call(agent, "export", "one", delta=True, deadline=5), timeout=10)
            ),
            daemon=True,
        )
        worker.start()
        # 等它报到（排上锁之前看过一次钟），再让钟走过时限，最后放开锁。
        asked.wait(5)
        box["t"] = 100.0
    finally:
        agent.lock.release()
    worker.join(10)
    assert not worker.is_alive()
    assert "超过时限" in str(result.get("error"))


def test_a_cancelled_call_stops_at_the_next_check(agent, pair, monkeypatch):
    """平台不等了、守护进程把这条命令标成取消：下一次查时限时就停下，放开操作锁。"""
    import threading

    from runtime_daemon import agent as agent_module

    for i in range(20):
        (pair[0] / f"f{i}.txt").write_text(str(i))
    cancelled = threading.Event()
    real = workspace_module.hash_fd
    hashed = []

    def hash_fd(fd, size, deadline=None):
        hashed.append(size)
        cancelled.set()
        return real(fd, size, deadline)

    monkeypatch.setattr(workspace_module, "hash_fd", hash_fd)
    token = agent_module.COMMAND_CANCEL.set(cancelled)
    try:
        with pytest.raises(OperationError, match="超过时限"):
            call(agent, "export", "one", delta=True)
    finally:
        agent_module.COMMAND_CANCEL.reset(token)
    assert len(hashed) == 1
    assert not agent.lock.locked()


# ---- 终审后补的：worktree 修复的日志与总量、落位之后修不完不算失败 ----


def test_worktree_repair_logs_one_summary_line(agent, tmp_path, caplog):
    one, manifest = many_worktrees(agent, 6)
    for i in range(3):
        (one / f"t{i}/.git").write_text("gitdir: /elsewhere/.git/worktrees/nope\n")
    with caplog.at_level(logging.INFO, logger="coreman-runtime"):
        Workspace(agent, {"working_dir": "one", "bot_id": "b1"}).repair_worktrees(manifest)
    lines = [r.getMessage() for r in caplog.records if "worktree repair" in r.getMessage()]
    assert len(lines) == 1, lines
    assert "3 skipped" in lines[0] and "3 repaired" in lines[0]


def test_worktree_repair_caps_the_directory_opens_of_the_whole_call(agent, monkeypatch, caplog):
    """很深的目录结构每条记录要打开很多级目录：整次调用打开的目录总数封顶，到顶就停，只记一行。"""
    one, manifest = many_worktrees(agent, 20)
    real = workspace_module.open_dirs_at
    opened = []

    def counting(root, parts):
        opened.append(len(parts))
        return real(root, parts)

    monkeypatch.setattr(workspace_module, "open_dirs_at", counting)
    # 每条记录打开 app/.git/worktrees/wN 四级加 tN 一级：上限 12 只够两条。
    monkeypatch.setattr(workspace_module, "MAX_FILES", 12)
    with caplog.at_level(logging.INFO, logger="coreman-runtime"):
        Workspace(agent, {"working_dir": "one", "bot_id": "b1"}).repair_worktrees(manifest)
    assert sum(opened) <= 12
    assert caplog.text.count("worktree repair") == 1
    assert "too many directory opens" in caplog.text
    assert (one / "t1/.git").read_text() == f"gitdir: {one}/app/.git/worktrees/w1\n"
    assert (one / "t2/.git").read_text().startswith("gitdir: /old/place/")


def test_final_apply_is_not_failed_by_a_worktree_repair_that_runs_out_of_time(
    agent, pair, monkeypatch, caplog
):
    """落好、初始化好之后修 worktree 到点：尽力而为，这一遍仍算做成（不改走整包复制）。"""
    one, two = pair
    transfer, export, planned = plan(agent)
    ship(agent, transfer, export, planned)

    def repair(self, manifest):
        raise self.error(workspace_module.TIMED_OUT)

    monkeypatch.setattr(Workspace, "repair_worktrees", repair)
    with caplog.at_level(logging.INFO, logger="coreman-runtime"):
        applied = call(
            agent, "delta", "two", action="apply", transfer_id=transfer, final=True, delta=True
        )
    assert applied["success"] is True
    assert call(agent, "info", "two")["partial"] is False
    assert (two / "new.txt").read_text() == "new\n"
    assert caplog.text.count("worktree repair") == 1


def test_oversized_equal_instruction_files_are_a_conflict(agent, monkeypatch):
    """两份一样的指令文件超过上限：当作内容冲突（让人自己统一），不报笼统的失败。"""
    call(agent, "init", "one")
    one = agent.root / "one"
    (one / "CLAUDE.md").unlink()
    (one / "CLAUDE.md").write_text("same long text\n")
    (one / "AGENTS.md").write_text("same long text\n")
    monkeypatch.setattr(workspace_module, "TEXT_LIMIT", 4)
    result = call(agent, "init", "one")
    assert result["success"] is False and result["code"] == "instructions_conflict"
