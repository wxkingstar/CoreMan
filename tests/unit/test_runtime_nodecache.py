"""节点级清理：Go 构建缓存的容量上限、过期的原生会话记录、换机留下的暂存目录。"""

import json
import os
import time

import pytest

from runtime_daemon import nodecache

NOW = time.time()
HOUR = 3600
DAY = 24 * HOUR


def entry(cache, name, size, hours):
    shard = cache / name[:2]
    shard.mkdir(parents=True, exist_ok=True)
    path = shard / (name * 32 + "-d")
    path.write_bytes(b"x" * size)
    os.utime(path, (NOW - hours * HOUR, NOW - hours * HOUR))
    return path


def test_go_cache_over_budget_loses_least_recently_used_entries_first(tmp_path):
    cache = tmp_path / "go-build"
    recent = entry(cache, "aa", 64 * 1024, 2)
    day = entry(cache, "bb", 64 * 1024, 30)
    old = entry(cache, "cc", 64 * 1024, 80)
    oldest = entry(cache, "dd", 64 * 1024, 110)
    (cache / "trim.txt").write_text("1")
    (cache / "README").write_text("go cache")
    used = sum(p.stat().st_blocks * 512 for p in (recent, day, old, oldest))
    # 没超预算：不动。
    assert nodecache.trim_go_cache(cache, used, NOW) == 0
    assert oldest.exists()
    # 预算只够两个：留最近用过的两个，Go 自己的文件不碰。
    assert nodecache.trim_go_cache(cache, used // 2, NOW) > 0
    assert recent.exists() and day.exists()
    assert not old.exists() and not oldest.exists()
    assert (cache / "trim.txt").exists() and (cache / "README").exists()


def test_go_cache_entries_used_within_a_day_survive_any_budget(tmp_path):
    cache = tmp_path / "go-build"
    building = entry(cache, "aa", 64 * 1024, 1)
    earlier = entry(cache, "bb", 64 * 1024, 23)
    assert nodecache.trim_go_cache(cache, 1, NOW) == 0
    assert building.exists() and earlier.exists()


def record(path, cwd, days):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"type": "user", "cwd": str(cwd)}) + "\n")
    os.utime(path, (NOW - days * DAY, NOW - days * DAY))
    return path


def test_expired_claude_records_of_workspace_directories_are_removed(tmp_path):
    root = tmp_path / "workspace"
    bot = root / "demo-bot"
    bot.mkdir(parents=True)
    projects = tmp_path / "claude" / "projects"
    encoded = str(bot).replace("/", "-").replace(".", "-").replace("_", "-")
    folder = projects / encoded
    old = record(folder / "11111111.jsonl", bot, 9)
    side = folder / "11111111" / "subagents"
    record(side / "agent.jsonl", bot, 9)
    os.utime(side, (NOW - 9 * DAY,) * 2)
    os.utime(side.parent, (NOW - 9 * DAY,) * 2)
    live = record(folder / "22222222.jsonl", bot, 2)
    (bot / "memory").mkdir()
    (folder / "memory").symlink_to(bot / "memory")
    # 同一个账号在工作区之外用 Claude 留下的记录：名字像也不碰。
    other = record(projects / (encoded + "-x") / "33333333.jsonl", tmp_path / "elsewhere", 30)
    gone = projects / (encoded + "-worktree")
    record(gone / "44444444.jsonl", bot / ".coreman-worktrees" / "s1", 30)
    deadline = time.monotonic() + 30
    assert nodecache.prune_claude_records(projects, root, NOW, deadline) == 2
    assert not old.exists() and not (folder / "11111111").exists()
    assert live.exists() and (folder / "memory").is_symlink() and other.exists()
    # 删空了的目录一并拿掉。
    assert not gone.exists()


def test_expired_codex_rollouts_started_in_the_workspace_are_removed(tmp_path):
    root = tmp_path / "workspace"
    sessions = tmp_path / "codex" / "sessions"
    old = record(sessions / "2026" / "11" / "01" / "rollout-a.jsonl", root / "demo-bot", 10)
    live = record(sessions / "2026" / "12" / "10" / "rollout-b.jsonl", root / "demo-bot", 1)
    other = record(sessions / "2026" / "11" / "02" / "rollout-c.jsonl", tmp_path / "home", 10)
    deadline = time.monotonic() + 30
    assert nodecache.prune_codex_records(sessions, root, NOW, deadline) == 1
    assert not old.exists() and not old.parent.exists()
    assert live.exists() and other.exists()


def test_only_one_instance_per_node_runs_a_round(tmp_path, monkeypatch):
    monkeypatch.setattr(nodecache.tempfile, "gettempdir", lambda: str(tmp_path))
    monkeypatch.setenv("GOCACHE", str(tmp_path / "go-build"))
    args = (tmp_path, tmp_path / "workspace", tmp_path / "projects", tmp_path / "sessions")
    assert nodecache.run(*args, now=NOW) == {
        "go_cache_bytes": 0,
        "claude_records": 0,
        "codex_records": 0,
        "transfer_stages": 0,
    }
    assert nodecache.run(*args, now=NOW + 60) is None
    assert nodecache.run(*args, now=NOW + nodecache.INTERVAL + 1) is not None


def test_stages_of_interrupted_transfers_are_removed_without_another_transfer(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(nodecache.tempfile, "gettempdir", lambda: str(tmp_path))
    monkeypatch.setenv("GOCACHE", str(tmp_path / "go-build"))
    root = tmp_path / "workspace"
    stale, running, employee = (
        root / name for name in (".coreman-transfer-old", ".coreman-transfer-new", "demo-bot")
    )
    for path, hours in ((stale, 7), (running, 1), (employee, 48)):
        path.mkdir(parents=True)
        (path / "pack").write_text("x")
        os.utime(path, (NOW - hours * HOUR, NOW - hours * HOUR))
    counts = nodecache.run(tmp_path, root, tmp_path / "projects", tmp_path / "sessions", now=NOW)
    assert counts["transfer_stages"] == 1
    assert not stale.exists() and running.exists() and employee.exists()


@pytest.mark.parametrize("raw,expected", [("0", 0), ("1.5", int(1.5 * 1024**3)), ("x", None)])
def test_go_cache_budget_reads_the_environment(monkeypatch, raw, expected):
    monkeypatch.setenv(nodecache.GO_CACHE_ENV, raw)
    assert nodecache.go_budget() == (nodecache.GO_CACHE_BYTES if expected is None else expected)
