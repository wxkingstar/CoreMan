"""换机复制带上会话状态镜像（.coreman-state/）：只在平台要求时带，带不下就不带。"""

import os
import subprocess
import uuid

import pytest

from runtime_daemon import state_mirror, workspace
from runtime_daemon.agent import Agent, OperationError
from runtime_daemon.workspace import STATE_DIR


@pytest.fixture
def agent(tmp_path):
    root, home = tmp_path / "workspaces", tmp_path / "home"
    root.mkdir()
    home.mkdir()
    return Agent(
        root=root,
        home=home,
        api_url="https://example.com",
        token="synthetic-test-token-123456789",
        relay_id="relay-a",
        sessions_dir=tmp_path / "relay-sessions",
    )


def call(agent, kind, working_dir, **kw):
    return agent.dispatch(
        {"type": "workspace-" + kind, "working_dir": working_dir, "bot_id": "b1", **kw}
    )


def mirrored_session(agent, working_dir="one"):
    """在 working_dir 里建一个聊过的 Claude 会话并镜像好，返回 (会话 id, 原生对话记录)。"""
    sid = str(uuid.uuid4())
    project = agent.claude_project_dir(working_dir)
    project.mkdir(parents=True, exist_ok=True)
    native = project / f"{sid}.jsonl"
    native.write_text('{"type":"user"}\n' * 50)
    assert state_mirror.mirror(agent, working_dir, sid) == "mirrored"
    return sid, native


def pack_to(agent, source, target, **extra):
    """整包换机的全过程；extra 是平台在每一步都带上的参数（如 state_mirror=True）。"""
    export = call(agent, "export", source, **extra)
    transfer = str(uuid.uuid4())
    manifest = export["manifest"]
    step = {"transfer_id": transfer, **extra}
    call(agent, "import", target, manifest=manifest, **step)
    packed = call(agent, "pack", source, action="create", manifest=manifest, **step)
    part = call(agent, "pack", source, action="read", offset=0, length=workspace.CHUNK, **step)
    assert part["eof"] is True
    call(agent, "unpack", target, action="write", offset=0, data=part["data"], **step)
    call(
        agent, "unpack", target, action="extract", size=packed["size"], hash=packed["hash"], **step
    )
    call(agent, "pack", source, action="remove", **step)
    call(agent, "finish", target, manifest=manifest, replace=True, repos=[], **step)
    return export


def state_paths(manifest):
    return [entry["path"] for entry in manifest if entry["path"].startswith(STATE_DIR + "/")]


def test_ping_reports_that_transfers_can_carry_the_mirror(agent):
    assert agent.dispatch({"type": "ping"})["workspace_state"] == 1


def test_default_gitignore_excludes_the_state_directory(agent):
    call(agent, "init", "one")
    folder = agent.root / "one"
    subprocess.run(["git", "init", "-q"], cwd=folder, check=True)
    ignored = subprocess.run(
        [
            "git",
            "-c",
            "core.excludesFile=/dev/null",
            "check-ignore",
            "--no-index",
            f"{STATE_DIR}/claude/x/manifest.json",
            "AGENTS.md",
        ],
        cwd=folder,
        capture_output=True,
        text=True,
    ).stdout.split()
    assert ignored == [f"{STATE_DIR}/claude/x/manifest.json"]


def test_export_leaves_the_mirror_behind_unless_the_platform_asks(agent):
    call(agent, "init", "one")
    sid, _ = mirrored_session(agent)

    plain = call(agent, "export", "one")
    asked = call(agent, "export", "one", state_mirror=True)

    # 平台没要求：和以前一样不带，结果里也没有多出来的字段。
    assert state_paths(plain["manifest"]) == [] and "state_included" not in plain
    assert asked["state_included"] is True
    assert set(state_paths(asked["manifest"])) == {
        f"{STATE_DIR}/.gitignore",
        f"{STATE_DIR}/claude/{sid}/manifest.json",
        f"{STATE_DIR}/claude/{sid}/files/project/{sid}.jsonl",
    }
    assert asked["total_size"] > plain["total_size"]


def test_requests_without_the_flag_behave_as_before_even_with_a_mirror_present(agent):
    call(agent, "init", "one")
    (agent.root / "one/notes.md").write_text("work files\n")
    before = call(agent, "export", "one")
    mirrored_session(agent)

    after = call(agent, "export", "one")
    call(agent, "init", "two")
    export = pack_to(agent, "one", "two")

    # 导出结果和以前一样（镜像目录照旧只出现在「已排除」里）；打包、解包后目标上没有镜像目录。
    for result in (after, export):
        assert {**result, "excluded": sorted(set(result["excluded"]) - {STATE_DIR})} == {
            **before,
            "excluded": sorted(before["excluded"]),
        }
        assert STATE_DIR in result["excluded"] and "state_included" not in result
    assert not (agent.root / "two" / STATE_DIR).exists()


def test_mirror_travels_with_the_pack_and_restores_on_the_target(agent):
    call(agent, "init", "one")
    (agent.root / "one/notes.md").write_text("work files\n")
    sid, native = mirrored_session(agent)

    export = pack_to(agent, "one", "two", state_mirror=True)

    assert export["state_included"] is True
    target = agent.root / "two"
    assert (target / "notes.md").read_text() == "work files\n"
    assert (target / STATE_DIR / "claude" / sid / "manifest.json").exists()
    # 目标上的下一轮开始前：会话从随文件带来的镜像恢复到这个目录对应的原生位置。
    assert state_mirror.restore(agent, "two", sid) == "restored"
    restored = agent.claude_project_dir("two") / f"{sid}.jsonl"
    assert restored.read_bytes() == native.read_bytes()


def test_links_and_special_files_in_the_mirror_are_not_carried(agent):
    call(agent, "init", "one")
    sid, _ = mirrored_session(agent)
    base = agent.root / "one" / STATE_DIR
    secret = agent.root / "outside.txt"
    secret.write_text("outside\n")
    (base / "link-file").symlink_to(secret)
    (base / "link-dir").symlink_to(agent.root)
    os.mkfifo(base / "pipe")
    (base / "claude" / sid / "hard").hardlink_to(secret)

    asked = call(agent, "export", "one", state_mirror=True)

    assert asked["state_included"] is True
    carried = state_paths(asked["manifest"])
    assert not [p for p in carried if p.rsplit("/", 1)[-1] in ("link-file", "pipe", "hard")]
    assert not [p for p in carried if "link-dir" in p]
    assert all("link" not in entry for entry in asked["manifest"] if entry["path"] in carried)


def test_a_file_swapped_for_a_link_after_the_export_is_not_followed(agent):
    call(agent, "init", "one")
    sid, _ = mirrored_session(agent)
    asked = call(agent, "export", "one", state_mirror=True)
    target = agent.root / "one" / STATE_DIR / "claude" / sid / "manifest.json"
    entry = next(e for e in asked["manifest"] if e["path"].endswith(f"{sid}/manifest.json"))
    other = agent.root / "outside.txt"
    other.write_bytes(target.read_bytes())
    target.unlink()
    target.symlink_to(other)

    with pytest.raises(OperationError):
        call(
            agent,
            "pack",
            "one",
            action="create",
            manifest=[entry],
            transfer_id=str(uuid.uuid4()),
            state_mirror=True,
        )


def test_mirror_is_left_out_when_it_would_push_the_transfer_over_the_limit(agent, monkeypatch):
    call(agent, "init", "one")
    (agent.root / "one/notes.md").write_text("work files\n")
    mirrored_session(agent)
    plain = call(agent, "export", "one")
    monkeypatch.setattr(workspace, "MAX_TOTAL", plain["total_size"] + 10)

    asked = call(agent, "export", "one", state_mirror=True)

    # 不因为镜像让本来能成的换机失败：清单与不带镜像时一样，平台改回逐个搬会话文件。
    assert asked["state_included"] is False
    assert asked["manifest"] == plain["manifest"] and asked["total_size"] == plain["total_size"]


def test_mirror_is_left_out_while_a_turn_is_still_being_mirrored(agent):
    call(agent, "init", "one")
    mirrored_session(agent)
    waited: list[tuple[str, float]] = []

    def busy(working_dir, timeout):
        waited.append((working_dir, timeout))
        return False

    agent.state_mirror_idle = busy

    asked = call(agent, "export", "one", state_mirror=True)

    assert asked["state_included"] is False and state_paths(asked["manifest"]) == []
    assert waited == [(str(agent.root / "one"), state_mirror.IDLE_WAIT)]


def test_mirror_is_left_out_where_it_is_unsupported_or_the_node_opted_out(agent, monkeypatch):
    call(agent, "init", "one")
    mirrored_session(agent)

    monkeypatch.setattr(state_mirror, "SUPPORTED", False)
    unsupported = call(agent, "export", "one", state_mirror=True)
    monkeypatch.undo()
    monkeypatch.setattr(agent, "state_mirror_enabled", lambda: False, raising=False)
    opted_out = call(agent, "export", "one", state_mirror=True)

    for result in (unsupported, opted_out):
        assert result["state_included"] is False and state_paths(result["manifest"]) == []


def test_target_accepts_state_paths_only_with_the_flag(agent):
    entry = {
        "path": f"{STATE_DIR}/claude/{uuid.uuid4()}/manifest.json",
        "size": 2,
        "hash": "a" * 64,
        "mode": 0o600,
    }
    with pytest.raises(OperationError, match="不允许访问"):
        call(agent, "import", "two", transfer_id=str(uuid.uuid4()), manifest=[entry])
    accepted = call(
        agent,
        "import",
        "two",
        transfer_id=str(uuid.uuid4()),
        manifest=[entry],
        state_mirror=True,
    )
    assert accepted["received"] == 0
    # 放行的只是顶层这一个目录名：别的保留目录带着这个参数也进不来。
    for path in (".coreman-memory/MEMORY.md", f"{STATE_DIR}/.coreman-memory/MEMORY.md"):
        with pytest.raises(OperationError, match="不允许访问"):
            call(
                agent,
                "import",
                "three",
                transfer_id=str(uuid.uuid4()),
                manifest=[{**entry, "path": path}],
                state_mirror=True,
            )
