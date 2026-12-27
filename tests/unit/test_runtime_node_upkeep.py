"""节点自己的清理与统计：Go 构建缓存在哪、哪些会话记录能删、换走后留下的旧副本有多大。"""

import json
import os
import re
import time

import pytest

from runtime_daemon import nodecache, usage
from tests.unit.test_runtime_nodecache import DAY, NOW, entry
from tests.unit.test_runtime_usage import mark, write

# ---- Go 构建缓存 ----


@pytest.fixture
def default_go_cache(monkeypatch):
    """节点一般不设 GOCACHE，缓存在系统默认位置。"""

    def use(platform, **env):
        for key in ("GOCACHE", "XDG_CACHE_HOME"):
            monkeypatch.delenv(key, raising=False)
        for key, value in env.items():
            monkeypatch.setenv(key, value)
        monkeypatch.setattr(nodecache.sys, "platform", platform)

    return use


@pytest.mark.parametrize(
    "platform,xdg,expected",
    [
        ("linux", None, "home/.cache/go-build"),
        ("linux", "{tmp}/caches", "caches/go-build"),
        # Go 不认相对路径的 XDG_CACHE_HOME。
        ("linux", "caches", "home/.cache/go-build"),
        ("darwin", None, "home/Library/Caches/go-build"),
        ("darwin", "{tmp}/caches", "home/Library/Caches/go-build"),
    ],
)
def test_go_cache_is_trimmed_where_go_keeps_it_by_default(
    tmp_path, monkeypatch, default_go_cache, platform, xdg, expected
):
    env = {} if xdg is None else {"XDG_CACHE_HOME": xdg.format(tmp=tmp_path)}
    default_go_cache(platform, **env)
    monkeypatch.setattr(nodecache.tempfile, "gettempdir", lambda: str(tmp_path))
    # 预算约 100 KB：只放得下一个条目。
    monkeypatch.setenv(nodecache.GO_CACHE_ENV, "0.0001")
    recent = entry(tmp_path / expected, "aa", 64 * 1024, 2.5)
    old = entry(tmp_path / expected, "bb", 64 * 1024, 80.5)

    counts = nodecache.run(
        tmp_path / "home",
        tmp_path / "workspace",
        tmp_path / "projects",
        tmp_path / "sessions",
        now=NOW,
    )

    assert counts["go_cache_bytes"] >= 64 * 1024
    assert recent.exists() and not old.exists()


# ---- 会话记录 ----

# 看不出是在哪个目录里启动的记录：可能是这台机器的主人自己的。
UNPLACED = {
    "no-directory": b'{"type":"session_meta"}\n',
    "relative": b'{"type":"session_meta","cwd":"demo-bot"}\n',
    "bad-escape": b'{"type":"session_meta","cwd":"\\x"}\n',
    "not-text": b'{"type":"session_meta","cwd":"/\xff\xfe"}\n',
    "empty": b"",
}


def aged(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    os.utime(path, (NOW - 9 * DAY,) * 2)
    return path


def placed(path, cwd):
    return aged(path, json.dumps({"type": "user", "cwd": str(cwd)}).encode() + b"\n")


def test_codex_records_with_no_known_start_directory_are_kept(tmp_path):
    root, day = tmp_path / "workspace", tmp_path / "sessions" / "2026" / "11" / "01"
    kept = [aged(day / f"rollout-{name}.jsonl", raw) for name, raw in UNPLACED.items()]
    ours = placed(day / "rollout-ours.jsonl", root / "demo-bot")

    removed = nodecache.prune_codex_records(tmp_path / "sessions", root, NOW, time.monotonic() + 30)

    assert removed == 1 and not ours.exists()
    assert all(path.exists() for path in kept)


def test_claude_records_with_no_known_start_directory_are_kept(tmp_path):
    root, projects = tmp_path / "workspace", tmp_path / "projects"
    folder = projects / re.sub(r"[^A-Za-z0-9]", "-", str(root / "demo-bot"))
    kept = []
    for name, raw in UNPLACED.items():
        kept.append(aged(folder / f"{name}.jsonl", raw))
        kept.append(aged(folder / name / "tool.txt", b"x"))
        os.utime(folder / name, (NOW - 9 * DAY,) * 2)
    ours = placed(folder / "ours.jsonl", root / "demo-bot")

    removed = nodecache.prune_claude_records(projects, root, NOW, time.monotonic() + 30)

    assert removed == 1 and not ours.exists()
    assert all(path.exists() for path in kept)


@pytest.mark.skipif(os.geteuid() == 0, reason="root 读得了 0000 权限的文件")
def test_records_that_cannot_be_read_are_kept(tmp_path):
    root = tmp_path / "workspace"
    path = placed(tmp_path / "sessions" / "rollout-a.jsonl", root / "demo-bot")
    path.chmod(0)

    removed = nodecache.prune_codex_records(tmp_path / "sessions", root, NOW, time.monotonic() + 30)

    assert removed == 0 and path.exists()


# ---- 换走之后留下的旧副本 ----


def test_old_copy_size_covers_everything_below_it(tmp_path):
    base = tmp_path / "workspaces"
    mark(base / "left", "b2")
    write(base / "left" / "repo" / ".git" / "objects" / "pack" / "pack-1.pack", 1_000_000)
    write(base / "left" / "data" / "2026" / "rows.csv", 1_000_000)
    # 链接指着的大文件、大目录不在这份副本里，删了它也腾不出那些空间。
    write(tmp_path / "shared" / "big.bin", 8_000_000)
    (base / "left" / "big.bin").symlink_to(tmp_path / "shared" / "big.bin")
    (base / "left" / "shared").symlink_to(tmp_path / "shared")

    [found] = usage.strays(base, set())

    assert 2_000_000 <= found["bytes"] < 4_000_000
