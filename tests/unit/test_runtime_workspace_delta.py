"""增量同步（目标节点一侧）：留着上次的副本，只收有变化的文件，删掉源上已经没有的。"""

import json
import os
import uuid

import pytest

from runtime_daemon import state_mirror
from runtime_daemon.agent import OperationError
from runtime_daemon.workspace import MARKER, Workspace
from tests.unit.runtime_delta_helpers import call, make_agent, snapshot, sync

SID = "11111111-1111-4111-8111-111111111111"
OLD = "22222222-2222-4222-8222-222222222222"


@pytest.fixture
def agent(tmp_path):
    return make_agent(tmp_path)


@pytest.fixture
def pair(agent):
    """源目录 one 和目标目录 two，两边一开始内容相同（two 就是上次留下的基准）。"""
    for name in ("one", "two"):
        call(agent, "init", name)
        folder = agent.root / name
        (folder / "keep.txt").write_text("same\n")
        (folder / "change.txt").write_text("v1\n")
        (folder / "gone.txt").write_text("delete me\n")
        (folder / "docs").mkdir()
        (folder / "docs/a.md").write_text("a\n")
        (folder / "latest").symlink_to("keep.txt")
    assert snapshot(agent.root / "one") == snapshot(agent.root / "two")
    return agent.root / "one", agent.root / "two"


def plan(agent, target="two", source="one", **kw):
    transfer = str(uuid.uuid4())
    export = call(agent, "export", source, delta=True)
    planned = call(
        agent,
        "delta",
        target,
        action="plan",
        transfer_id=transfer,
        manifest=export["manifest"],
        delta=True,
        **kw,
    )
    return transfer, export, planned


def mirror_session(agent, folder, sid, turns):
    """在 folder 这个工作目录里留一份 Claude 会话 sid 的镜像（turns 行对话）。"""
    project = agent.claude_project_dir(str(folder))
    project.mkdir(parents=True, exist_ok=True)
    (project / f"{sid}.jsonl").write_text('{"type":"user"}\n' * turns)
    assert state_mirror.mirror(agent, str(folder), sid) == "mirrored"
    return folder / ".coreman-state" / "claude" / sid


def test_plan_lists_only_changed_and_new_files_and_what_to_remove(agent, pair):
    one, two = pair
    (one / "change.txt").write_text("v2 longer\n")
    (one / "new.txt").write_text("new\n")
    (one / "gone.txt").unlink()
    _, export, planned = plan(agent, final=True)
    assert sorted(planned["need"]) == ["change.txt", "new.txt"]
    assert planned["bytes"] == len("v2 longer\n") + len("new\n")
    assert planned["remove"] == 1
    # 没变的不传：keep.txt、docs/a.md、链接 latest，以及初始化时建的指令文件与 .gitignore 等。
    assert planned["unchanged"] == len(export["manifest"]) - 2
    # 只是算，目标目录一个字节都没动。
    assert (two / "change.txt").read_text() == "v1\n" and (two / "gone.txt").exists()
    assert "syncing" not in json.loads((two / MARKER).read_text())


def test_sync_makes_the_target_equal_to_the_source(agent, pair):
    one, two = pair
    (one / "change.txt").write_text("v2\n")
    (one / "new.txt").write_text("new\n")
    (one / "deep/er").mkdir(parents=True)
    (one / "deep/er/file.txt").write_text("deep\n")
    (one / "gone.txt").unlink()
    (one / "docs/a.md").unlink()
    (one / "docs").rmdir()
    (one / "run.sh").write_text("#!/bin/sh\n")
    (one / "run.sh").chmod(0o755)
    (one / "latest").unlink()
    (one / "latest").symlink_to("change.txt")
    planned, applied = sync(agent, "one", "two")
    assert snapshot(one) == snapshot(two)
    assert (two / "run.sh").stat().st_mode & 0o777 == 0o755
    assert not (two / "docs").exists()  # 删空了的目录一并收掉
    assert applied == {"success": True, "applied": 4, "removed": 2, "skipped": 0}
    assert not list(agent.root.glob(".coreman-transfer-*"))
    # 再来一遍什么都不用传。
    planned, applied = sync(agent, "one", "two")
    assert planned["need"] == [] and planned["remove"] == 0
    assert applied == {"success": True, "applied": 0, "removed": 0, "skipped": 0}


def test_permission_only_change_is_carried(agent, pair):
    one, two = pair
    (one / "keep.txt").chmod(0o755)
    planned, _ = sync(agent, "one", "two")
    assert planned["need"] == ["keep.txt"]
    assert (two / "keep.txt").stat().st_mode & 0o777 == 0o755


def test_type_changes_between_file_directory_and_link(agent, pair):
    one, two = pair
    # 文件 → 目录
    (one / "keep.txt").unlink()
    (one / "keep.txt").mkdir()
    (one / "keep.txt/inner.txt").write_text("inner\n")
    # 目录 → 文件
    (one / "docs/a.md").unlink()
    (one / "docs").rmdir()
    (one / "docs").write_text("now a file\n")
    # 文件 → 链接
    (one / "change.txt").unlink()
    (one / "change.txt").symlink_to("gone.txt")
    # 链接 → 文件
    (one / "latest").unlink()
    (one / "latest").write_text("plain\n")
    sync(agent, "one", "two")
    assert snapshot(one) == snapshot(two)
    assert (two / "keep.txt").is_dir() and (two / "docs").is_file()
    assert (two / "change.txt").is_symlink() and not (two / "latest").is_symlink()


def test_excluded_and_local_secret_files_on_the_target_survive(agent, pair):
    one, two = pair
    (two / "node_modules/pkg").mkdir(parents=True)
    (two / "node_modules/pkg/index.js").write_text("module.exports = 1\n")
    (two / ".env").write_text("TOKEN=target-only\n")
    (two / ".coreman-memory").mkdir(exist_ok=True)
    (two / ".coreman-probe-leftover").write_text("x")
    (two / "stray.txt").write_text("not on the source\n")
    (one / "node_modules").mkdir()
    (one / "node_modules/other.js").write_text("source deps stay on the source\n")
    (one / ".env").write_text("TOKEN=source-only\n")
    planned, _ = sync(agent, "one", "two")
    assert planned["need"] == [] and planned["remove"] == 1
    assert not (two / "stray.txt").exists()
    assert (two / "node_modules/pkg/index.js").exists()
    assert not (two / "node_modules/other.js").exists()
    assert (two / ".env").read_text() == "TOKEN=target-only\n"
    assert (two / ".coreman-probe-leftover").exists()
    assert json.loads((two / MARKER).read_text())["bot_id"] == "b1"


def test_things_that_are_not_files_and_stale_git_locks_on_the_target_are_cleared(agent, pair):
    one, two = pair
    (one / "app/.git").mkdir(parents=True)
    (one / "app/.git/HEAD").write_text("ref: refs/heads/main\n")
    (one / "pipe").write_text("a plain file on the source\n")
    sync(agent, "one", "two")
    # 目标上：同名位置成了管道；.git 里留着崩掉的 Git 进程的锁（源清单从不带锁文件）。
    (two / "pipe").unlink()
    os.mkfifo(two / "pipe")
    os.mkfifo(two / "stray-pipe")
    (two / "app/.git/index.lock").write_text("")
    planned, _ = sync(agent, "one", "two")
    assert planned["need"] == ["pipe"] and planned["remove"] == 3
    assert (two / "pipe").read_text() == "a plain file on the source\n"
    assert not (two / "stray-pipe").exists() and not (two / "app/.git/index.lock").exists()


def test_final_pass_writes_the_marker_clears_old_memory_and_is_idempotent(agent, pair):
    one, two = pair
    (two / ".coreman-memory").mkdir(exist_ok=True)
    (two / ".coreman-memory/stale.md").write_text("old\n")
    (two / ".coreman-memory/notes.txt").write_text("not a memory file\n")
    (one / "new.txt").write_text("new\n")
    transfer, export, _ = plan(agent, final=True)
    need = [e for e in export["manifest"] if e["path"] == "new.txt"]
    packed = call(
        agent, "pack", "one", action="create", transfer_id=transfer, manifest=need, delta=True
    )
    chunk = call(agent, "pack", "one", action="read", transfer_id=transfer, delta=True)
    call(
        agent,
        "unpack",
        "two",
        action="write",
        transfer_id=transfer,
        data=chunk["data"],
        delta=True,
    )
    call(
        agent,
        "unpack",
        "two",
        action="extract",
        transfer_id=transfer,
        size=packed["size"],
        hash=packed["hash"],
        delta=True,
    )
    first = call(
        agent, "delta", "two", action="apply", transfer_id=transfer, final=True, delta=True
    )
    assert first["applied"] == 1
    marker = json.loads((two / MARKER).read_text())
    assert marker["transfer_id"] == transfer and "syncing" not in marker
    assert not (two / ".coreman-memory/stale.md").exists()
    assert (two / ".coreman-memory/notes.txt").exists()
    # 平台没收到回执又发了一次：暂存目录已经没了，照样答成功，不再动任何东西。
    again = call(
        agent, "delta", "two", action="apply", transfer_id=transfer, final=True, delta=True
    )
    assert again == {"success": True, "applied": 0, "removed": 0, "skipped": 0}


def test_apply_must_match_the_pass_that_was_planned(agent, pair):
    one, two = pair
    (one / "new.txt").write_text("new\n")
    transfer, _, _ = plan(agent)
    kw = {"action": "apply", "transfer_id": transfer, "delta": True}
    # 按预同步比对的，不能当最后一遍落位（两种比对删的范围不一样）。
    with pytest.raises(OperationError, match="迁移清单或归属发生变化"):
        call(agent, "delta", "two", final=True, **kw)
    # 最后一遍没有宽容模式。
    transfer, _, _ = plan(agent, final=True)
    with pytest.raises(OperationError, match="迁移参数无效"):
        call(agent, "delta", "two", final=True, tolerant=True, **{**kw, "transfer_id": transfer})
    # 预同步只增不删：暂存目录里记的「要删的」被人加了东西，整遍不做。
    (one / "gone.txt").unlink()
    transfer, _, planned = plan(agent)
    assert planned["remove"] == 0
    stage = Workspace(
        agent, {"working_dir": "two", "bot_id": "b1", "transfer_id": transfer}
    ).stage()
    record = json.loads((stage / "transfer.json").read_text())
    record["delta"]["remove"] = ["gone.txt"]
    (stage / "transfer.json").write_text(json.dumps(record))
    with pytest.raises(OperationError, match="迁移清单或归属发生变化"):
        call(agent, "delta", "two", **{**kw, "transfer_id": transfer})
    assert (two / "gone.txt").exists()


def test_presync_pass_tolerates_files_changing_under_it(agent, pair):
    one, two = pair
    (one / "steady.txt").write_text("steady\n")
    (one / "grows.txt").write_text("v1\n")
    (one / "shrinks.txt").write_text("a long first version\n")
    (one / "vanishes.txt").write_text("soon gone\n")

    def keep_working(export):
        (one / "grows.txt").write_text("v2 is longer than v1\n")
        (one / "shrinks.txt").write_text("x\n")
        (one / "vanishes.txt").unlink()

    _, applied = sync(agent, "one", "two", final=False, tolerant=True, between=keep_working)
    # 没变的那个到了；途中变了的三个不要（目标上还没有它们），不算失败。
    assert applied == {"success": True, "applied": 1, "removed": 0, "skipped": 3}
    assert (two / "steady.txt").read_text() == "steady\n"
    assert not any((two / name).exists() for name in ("grows.txt", "shrinks.txt", "vanishes.txt"))
    # 预同步不写标记的迁移标识（还是上一次的），只记下这个目录正同步到一半。
    assert call(agent, "info", "two")["partial"] is True
    # 第二遍补齐，目录不再是半截的。
    planned, applied = sync(agent, "one", "two")
    assert sorted(planned["need"]) == ["grows.txt", "shrinks.txt"]
    assert snapshot(one) == snapshot(two)
    assert call(agent, "info", "two")["partial"] is False


def test_presync_only_adds_and_updates_and_leaves_deleting_to_the_final_pass(agent, pair):
    """员工还在源节点上干活的那一遍只增不删：要删的、要先删才落得下的，都等最后一遍。"""
    one, two = pair
    (one / "change.txt").write_text("v2\n")
    (one / "new.txt").write_text("new\n")
    (one / "gone.txt").unlink()
    (one / "latest").unlink()
    (one / "latest").symlink_to("change.txt")
    # 类型变了：目录 → 文件，文件 → 目录（它下面的东西被原来的文件挡着）。
    (one / "docs/a.md").unlink()
    (one / "docs").rmdir()
    (one / "docs").write_text("now a file\n")
    (one / "keep.txt").unlink()
    (one / "keep.txt").mkdir()
    (one / "keep.txt/inner.txt").write_text("inner\n")
    planned, applied = sync(agent, "one", "two", final=False, tolerant=True)
    assert sorted(planned["need"]) == ["change.txt", "latest", "new.txt"]
    assert planned["remove"] == 0 and applied["removed"] == 0
    assert (two / "change.txt").read_text() == "v2\n" and (two / "new.txt").exists()
    assert os.readlink(two / "latest") == "change.txt"
    # 没删任何东西，类型变了的两处原样留着。
    assert (two / "gone.txt").exists()
    assert (two / "docs/a.md").read_text() == "a\n" and (two / "keep.txt").read_text() == "same\n"
    # 最后一遍补齐：删、换类型。
    planned, _ = sync(agent, "one", "two")
    assert sorted(planned["need"]) == ["docs", "keep.txt/inner.txt"]
    assert snapshot(one) == snapshot(two)


def test_directory_that_was_never_synced_is_not_partial(agent, pair):
    assert call(agent, "info", "one")["partial"] is False
    assert call(agent, "info", "nowhere")["partial"] is False
    # 一遍预同步什么都不用改（两边本来就一样）：目录没被动过，不算半截。
    _, applied = sync(agent, "one", "two", final=False, tolerant=True)
    assert applied == {"success": True, "applied": 0, "removed": 0, "skipped": 0}
    assert call(agent, "info", "two")["partial"] is False


def test_strict_pass_fails_when_a_source_file_changes_while_packing(agent, pair):
    one, two = pair
    (one / "grows.txt").write_text("v1\n")

    def keep_working(export):
        (one / "grows.txt").write_text("v2 is longer than v1\n")

    with pytest.raises(OperationError, match="源文件在复制时发生变化"):
        sync(agent, "one", "two", between=keep_working)
    assert not (two / "grows.txt").exists()


def test_strict_pass_takes_the_latest_copy_of_files_that_change_while_packing(agent, pair):
    """平台带 refresh：途中变长、变短、换权限的重取一份，删掉的在目标上也删掉，不用整遍重来。"""
    one, two = pair
    for name in ("grows.txt", "shrinks.txt", "vanishes.txt", "still.txt"):
        (one / name).write_text("version one\n")
    (two / "vanishes.txt").write_text("old copy\n")

    def keep_working(export):
        (one / "grows.txt").write_text("version two is longer\n")
        (one / "shrinks.txt").write_text("v2")
        (one / "shrinks.txt").chmod(0o700)
        (one / "vanishes.txt").unlink()

    sync(agent, "one", "two", between=keep_working, refresh=True)
    assert snapshot(one) == snapshot(two)
    assert (two / "shrinks.txt").stat().st_mode & 0o777 == 0o700
    assert not (two / "vanishes.txt").exists()


def test_a_file_that_never_settles_is_named(agent, pair, monkeypatch):
    from runtime_daemon import workspace

    one, two = pair
    (one / "busy.log").write_text("v1\n")
    monkeypatch.setattr(workspace, "REFRESH_WAIT", 0)
    # 每次读完又变：抄的前后对不上。
    stamps = iter(range(1, 1000))
    real_fstat = os.fstat

    class Stat:
        def __init__(self, info):
            self.info, self.st_mtime_ns = info, next(stamps)

        def __getattr__(self, name):
            return getattr(self.info, name)

    def keep_writing(_):
        (one / "busy.log").write_text("v2\n")
        monkeypatch.setattr(workspace.os, "fstat", lambda fd: Stat(real_fstat(fd)))

    _, packed = sync(agent, "one", "two", between=keep_writing, refresh=True)
    assert packed["unsettled"] == "busy.log" and packed["success"] is True
    assert not (two / "busy.log").exists()


def test_git_metadata_is_never_refreshed_alone(agent, pair):
    """.git 里的文件互相对应：变了就整遍重来，不只换其中一个。"""
    one, _ = pair
    (one / ".git").mkdir()
    (one / ".git/HEAD").write_text("ref: refs/heads/main\n")
    (one / ".git/index").write_text("v1")
    _, packed = sync(
        agent,
        "one",
        "two",
        between=lambda _: (one / ".git/index").write_text("v2"),
        refresh=True,
    )
    assert packed["unsettled"] == ".git/index"


@pytest.mark.parametrize(
    "extra",
    [
        {"gone": ["../outside"]},
        {"gone": ["not-listed.txt"]},
        {"refreshed": [{"path": "added.txt", "size": -1, "hash": "0" * 64}]},
        {"refreshed": [{"path": "added.txt", "size": 1, "hash": "0" * 64}], "gone": ["added.txt"]},
    ],
)
def test_target_checks_what_the_source_says_changed(agent, pair, extra):
    one, two = pair
    (one / "added.txt").write_text("x")
    transfer, export, planned = plan(agent, final=True)
    need = [e for e in export["manifest"] if e["path"] in planned["need"]]
    flags = {"transfer_id": transfer, "delta": True}
    packed = call(agent, "pack", "one", action="create", manifest=need, **flags)
    data = call(agent, "pack", "one", action="read", offset=0, **flags)["data"]
    call(agent, "unpack", "two", action="write", offset=0, data=data, **flags)
    with pytest.raises(OperationError):
        call(
            agent,
            "unpack",
            "two",
            action="extract",
            size=packed["size"],
            hash=packed["hash"],
            **extra,
            **flags,
        )


def test_tolerant_packing_is_only_for_delta_requests(agent):
    """`tolerant` 单独出现（不带 delta）不起作用：整包复制的打包还是严格的。"""
    call(agent, "init", "one")
    one = agent.root / "one"
    (one / "grows.txt").write_text("v1\n")
    export = call(agent, "export", "one")
    (one / "grows.txt").write_text("v2 is longer than v1\n")
    with pytest.raises(OperationError, match="源文件在复制时发生变化"):
        call(
            agent,
            "pack",
            "one",
            action="create",
            transfer_id=str(uuid.uuid4()),
            manifest=export["manifest"],
            tolerant=True,
        )


def test_target_must_already_hold_this_employees_copy(agent):
    call(agent, "init", "one")
    export = call(agent, "export", "one", delta=True)
    kw = {"action": "plan", "transfer_id": str(uuid.uuid4()), "manifest": export["manifest"]}
    # 目录不存在
    with pytest.raises(OperationError, match="没有本员工的副本"):
        call(agent, "delta", "nowhere", delta=True, **kw)
    # 有内容但没有标记（别的系统的目录）
    (agent.root / "foreign").mkdir()
    (agent.root / "foreign/data.txt").write_text("theirs\n")
    with pytest.raises(OperationError, match="没有本员工的副本"):
        call(agent, "delta", "foreign", delta=True, **kw)
    assert (agent.root / "foreign/data.txt").read_text() == "theirs\n"
    # 别的员工的目录：构造 Workspace 时就拒绝
    agent.dispatch({"type": "workspace-init", "working_dir": "other", "bot_id": "b2"})
    with pytest.raises(OperationError, match="属于其他员工"):
        call(agent, "delta", "other", delta=True, **kw)
    # 目录是个链接（哪怕指向本员工的另一个目录）
    (agent.root / "alias").symlink_to(agent.root / "one")
    with pytest.raises(OperationError, match="符号链接|没有本员工的副本"):
        call(agent, "delta", "alias", delta=True, **kw)


def test_apply_refuses_names_outside_what_travels(agent, pair, tmp_path):
    """暂存目录里记的「要删的」被改掉也删不出去：名字逐个过检查，不合格整遍不做。"""
    one, two = pair
    outside = tmp_path / "outside.txt"
    outside.write_text("must survive\n")
    (agent.root / "sibling").mkdir()
    (agent.root / "sibling/file.txt").write_text("another directory\n")
    (two / "node_modules").mkdir()
    (two / "node_modules/x.js").write_text("deps\n")
    (one / "gone.txt").unlink()
    for hostile in (
        "../sibling/file.txt",
        str(outside),
        "node_modules/x.js",
        MARKER,
        ".coreman-memory",
        "docs/.coreman-tmp-x/file",
        "docs/../../sibling/file.txt",
        "docs//a.md",
        "",
        7,
    ):
        transfer, _, _ = plan(agent, final=True)
        stage = Workspace(
            agent, {"working_dir": "two", "bot_id": "b1", "transfer_id": transfer}
        ).stage()
        record = json.loads((stage / "transfer.json").read_text())
        record["delta"]["remove"] = ["gone.txt", hostile]
        (stage / "transfer.json").write_text(json.dumps(record))
        with pytest.raises(OperationError, match="文件路径无效|该文件路径不允许访问"):
            call(
                agent, "delta", "two", action="apply", transfer_id=transfer, final=True, delta=True
            )
        # 名字先全部查完才动手：合格的那一项也没被删。
        assert (two / "gone.txt").exists()
    assert outside.read_text() == "must survive\n"
    assert (agent.root / "sibling/file.txt").exists()
    assert (two / "node_modules/x.js").exists() and (two / MARKER).exists()


def test_directory_swapped_for_a_link_after_the_plan_is_never_followed(agent, pair, tmp_path):
    """比对完之后目录被换成指向外面的链接（员工留下的进程干得出来）：不跟过去删，也不往里写。"""
    one, two = pair
    (one / "docs/a.md").unlink()
    (one / "docs/new.md").write_text("new\n")
    transfer, export, planned = plan(agent, final=True)
    assert planned["need"] == ["docs/new.md"] and planned["remove"] == 1
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "a.md").write_text("must survive\n")
    (two / "docs/a.md").unlink()
    (two / "docs").rmdir()
    (two / "docs").symlink_to(outside)
    need = [e for e in export["manifest"] if e["path"] == "docs/new.md"]
    packed = call(
        agent, "pack", "one", action="create", transfer_id=transfer, manifest=need, delta=True
    )
    chunk = call(agent, "pack", "one", action="read", transfer_id=transfer, delta=True)
    kw = {"transfer_id": transfer, "delta": True}
    call(agent, "unpack", "two", action="write", data=chunk["data"], **kw)
    call(agent, "unpack", "two", action="extract", size=packed["size"], hash=packed["hash"], **kw)
    with pytest.raises(OperationError):
        call(agent, "delta", "two", action="apply", final=True, **kw)
    assert (outside / "a.md").read_text() == "must survive\n"
    assert sorted(p.name for p in outside.iterdir()) == ["a.md"]


def test_links_on_the_target_are_listed_but_never_walked(agent, pair, tmp_path):
    one, two = pair
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "theirs.txt").write_text("must survive\n")
    (two / "escape").symlink_to(outside)
    planned, applied = sync(agent, "one", "two")
    # 源上没有这个链接：删掉链接本身，不碰它指向的目录。
    assert planned["remove"] == 1 and applied["removed"] == 1
    assert not (two / "escape").is_symlink()
    assert (outside / "theirs.txt").read_text() == "must survive\n"


def test_plan_rejects_a_manifest_that_reaches_outside(agent, pair):
    kw = {"action": "plan", "transfer_id": str(uuid.uuid4()), "delta": True}
    digest = "0" * 64
    for path in ("../x", "/etc/passwd", "node_modules/a.js", ".coreman-memory/MEMORY.md"):
        with pytest.raises(OperationError, match="该文件路径不允许访问"):
            call(agent, "delta", "two", manifest=[{"path": path, "size": 1, "hash": digest}], **kw)
    with pytest.raises(OperationError, match="迁移链接越界"):
        call(agent, "delta", "two", manifest=[{"path": "a", "link": "/etc/passwd"}], **kw)


def test_plan_gives_up_on_a_directory_that_is_too_deep_or_too_large(agent, pair, monkeypatch):
    from runtime_daemon import delta

    one, two = pair
    monkeypatch.setattr(delta, "MAX_DEPTH", 0)
    with pytest.raises(OperationError, match="层级过深"):
        plan(agent)
    monkeypatch.setattr(delta, "MAX_DEPTH", 100)
    monkeypatch.setattr(delta, "DIRECT_MAX_FILES", 1)
    with pytest.raises(OperationError, match="文件过多"):
        plan(agent)
    assert snapshot(one) == snapshot(two)


def test_strict_pass_rejects_a_received_file_that_does_not_match(agent, pair):
    """最后一遍：收到的文件对不上清单（传坏了、被动过）就整遍不做，目录一个字节都没动。"""
    one, two = pair
    (one / "change.txt").write_text("v2\n")
    (one / "gone.txt").unlink()
    transfer, export, _ = plan(agent, final=True)
    need = [e for e in export["manifest"] if e["path"] == "change.txt"]
    kw = {"transfer_id": transfer, "delta": True}
    packed = call(agent, "pack", "one", action="create", manifest=need, **kw)
    chunk = call(agent, "pack", "one", action="read", **kw)
    call(agent, "unpack", "two", action="write", data=chunk["data"], **kw)
    call(agent, "unpack", "two", action="extract", size=packed["size"], hash=packed["hash"], **kw)
    stage = Workspace(
        agent, {"working_dir": "two", "bot_id": "b1", "transfer_id": transfer}
    ).stage()
    (stage / "files/change.txt").write_text("XX\n")
    with pytest.raises(OperationError, match="迁移文件不完整或校验失败"):
        call(agent, "delta", "two", action="apply", final=True, **kw)
    assert (two / "change.txt").read_text() == "v1\n" and (two / "gone.txt").exists()
    assert call(agent, "info", "two")["partial"] is False


def test_partial_packs_are_only_accepted_into_a_delta_stage(agent):
    """整包复制的暂存目录不认 `tolerant`：包里少一项照旧拒绝。"""
    call(agent, "init", "one")
    one = agent.root / "one"
    (one / "a.txt").write_text("a\n")
    (one / "b.txt").write_text("b\n")
    export = call(agent, "export", "one")
    transfer = str(uuid.uuid4())
    call(agent, "import", "two", transfer_id=transfer, manifest=export["manifest"])
    subset = [e for e in export["manifest"] if e["path"] != "b.txt"]
    packed = call(agent, "pack", "one", action="create", transfer_id=transfer, manifest=subset)
    chunk = call(agent, "pack", "one", action="read", transfer_id=transfer)
    call(agent, "unpack", "two", action="write", transfer_id=transfer, data=chunk["data"])
    with pytest.raises(OperationError, match="迁移压缩包内容与清单不符"):
        call(
            agent,
            "unpack",
            "two",
            action="extract",
            transfer_id=transfer,
            size=packed["size"],
            hash=packed["hash"],
            delta=True,
            tolerant=True,
        )


def test_instance_that_stays_out_refuses_delta(agent, pair, monkeypatch):
    from runtime_daemon import delta

    kw = {"action": "plan", "transfer_id": str(uuid.uuid4()), "manifest": [], "delta": True}
    monkeypatch.setattr(agent, "delta_sync", False, raising=False)
    with pytest.raises(OperationError, match="不支持的工作区操作"):
        call(agent, "delta", "two", **kw)
    monkeypatch.setattr(agent, "delta_sync", True, raising=False)
    monkeypatch.setattr(delta, "SUPPORTED", False)
    with pytest.raises(OperationError, match="不支持的工作区操作"):
        call(agent, "delta", "two", **kw)
    monkeypatch.setattr(delta, "SUPPORTED", True)
    agent.assistant_only = True
    with pytest.raises(OperationError, match="不支持的工作区操作"):
        call(agent, "delta", "two", **kw)


def test_final_pass_leaves_only_the_mirror_that_travelled(agent, pair):
    one, two = pair
    # 目标上次留下的：同一个会话的旧镜像（还带着没落好的标记）、一个源上已经没有镜像的会话。
    stale = mirror_session(agent, two, SID, turns=2)
    (stale / "turn.open").write_text("another-instance")
    gone = mirror_session(agent, two, OLD, turns=5)
    fresh = mirror_session(agent, one, SID, turns=9)
    planned, _ = sync(agent, "one", "two", state_mirror=True)
    assert f".coreman-state/claude/{SID}/manifest.json" in planned["need"]
    assert not gone.exists() and not (stale / "turn.open").exists()
    copied = two / ".coreman-state/claude" / SID
    assert (copied / "manifest.json").read_bytes() == (fresh / "manifest.json").read_bytes()
    log = f"files/project/{SID}.jsonl"
    assert (copied / log).read_text() == '{"type":"user"}\n' * 9
    # 镜像目录只给本用户。
    for folder in (two / ".coreman-state", copied, copied / "files/project"):
        assert folder.stat().st_mode & 0o777 == 0o700
    # 目标节点认这份镜像：下一轮开始前能从它恢复。
    assert SID in state_mirror.status(agent, str(two), [SID])["available"]


def test_presync_never_touches_the_mirror_and_the_final_pass_never_keeps_a_stale_one(agent, pair):
    one, two = pair
    stale = mirror_session(agent, two, OLD, turns=5)
    mirror_session(agent, one, SID, turns=9)
    (one / "new.txt").write_text("new\n")
    # 预同步：镜像不在这一遍里，目标那份原样留着。
    sync(agent, "one", "two", final=False, tolerant=True)
    assert (stale / "manifest.json").exists()
    assert not (two / ".coreman-state/claude" / SID).exists()
    # 预同步的清单里夹带镜像：拒绝。
    export = call(agent, "export", "one", delta=True, state_mirror=True)
    with pytest.raises(OperationError, match="迁移参数无效"):
        call(
            agent,
            "delta",
            "two",
            action="plan",
            transfer_id=str(uuid.uuid4()),
            manifest=export["manifest"],
            delta=True,
            state_mirror=True,
        )
    # 最后一遍没带镜像（开关关着、源带不下）：目标上过期的也不留，和整目录替换一样。
    sync(agent, "one", "two")
    assert not (two / ".coreman-state").exists()


def test_absolute_link_into_the_workspace_lands_as_a_working_relative_link(agent, pair):
    source, target = pair
    (source / "docs/abs").symlink_to(source / "keep.txt")
    sync(agent, "one", "two")
    assert os.readlink(target / "docs/abs") == "../keep.txt"
    assert (target / "docs/abs").read_text() == "same\n"
    # 源上还是绝对的、目标已是相对的：再同步一遍没有要传的。
    planned, _ = sync(agent, "one", "two")
    assert planned["need"] == []


def test_a_virtualenv_under_another_name_is_neither_sent_nor_removed(agent, pair):
    """源上的不带；目标上员工自己建的那份留着（和 .venv 一样）。"""
    source, target = pair
    for folder, text in ((source, "source\n"), (target, "target\n")):
        (folder / ".venv-report/lib").mkdir(parents=True)
        (folder / ".venv-report/pyvenv.cfg").write_text("home = /usr/bin\n")
        (folder / ".venv-report/lib/site.py").write_text(text)
    (target / ".venv-report/lib/only-here.py").write_text("kept\n")
    (source / "gone.txt").unlink()
    sync(agent, "one", "two")
    assert (target / ".venv-report/lib/site.py").read_text() == "target\n"
    assert (target / ".venv-report/lib/only-here.py").read_text() == "kept\n"
    assert not (target / "gone.txt").exists()
