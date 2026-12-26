"""开发环境预览在节点上的登记：认仓库名、分端口、几个会话同时改登记、每天清旧镜像。"""

from __future__ import annotations

import contextlib
import json
import os
import socket
import subprocess
import threading
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from runtime_daemon import devpreview
from runtime_daemon.devpreview import PreviewError
from tests.unit.test_runtime_dev_preview import make_settings


@pytest.fixture
def git(monkeypatch):
    """不受本机 Git 配置影响（用户可能配了 url 改写、提交签名）。"""
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")

    def call(tree: Path, *args: str) -> None:
        identity = ["-c", "user.name=demo", "-c", "user.email=demo@example.com"]
        subprocess.run(["git", *identity, "-C", str(tree), *args], check=True, capture_output=True)

    return call


@pytest.fixture
def worktree(tmp_path, git) -> Path:
    """会话的工作目录：主检出叫 storefront，worktree 的目录名是会话 id。"""
    main = tmp_path / "storefront"
    main.mkdir()
    git(main, "init", "-q")
    git(main, "commit", "-q", "--allow-empty", "-m", "init")
    tree = tmp_path / "sessions" / "3f2a9c"
    git(main, "worktree", "add", "-q", str(tree))
    return tree


@pytest.mark.parametrize(
    "url",
    [
        "https://git.example.com/org/shop.git",
        "https://git.example.com/org/shop",
        "https://git.example.com/org/shop/",
        "https://git.example.com/org/shop.git/",
        "git@git.example.com:org/shop.git",
        "git@git.example.com:shop.git",
    ],
)
def test_repo_name_comes_from_the_remote_in_any_spelling(worktree, git, url):
    git(worktree, "remote", "add", "origin", url)
    assert devpreview.repo_name(worktree) == "shop"


def test_repo_without_a_remote_is_named_after_the_main_checkout(worktree):
    assert devpreview.repo_name(worktree) == "storefront"


def executable(path: Path, body: str) -> Path:
    path.write_text("#!/bin/sh\n" + body)
    path.chmod(0o755)
    return path


def test_up_hands_the_repos_own_variables_to_the_containers(
    worktree, git, tmp_path, monkeypatch, capsys
):
    """仓库专属变量按仓库名找；认错名字时容器少了自己的密钥，地址也跟着变。"""
    git(worktree, "remote", "add", "origin", "https://git.example.com/org/shop.git")
    (worktree / "dev").mkdir()
    (worktree / devpreview.COMPOSE_FILE).write_text("services: {}\n")
    seen = tmp_path / "container-env"
    docker = executable(
        tmp_path / "docker",
        'case " $* " in\n'
        "*' config '*) echo '{\"services\": {}}' ;;\n"
        f"*' up '*) cat \"$DEV_ENV_FILE\" > '{seen}' ;;\n"
        "esac\n",
    )
    settings = make_settings(
        tmp_path, docker=str(docker), frpc_path=str(executable(tmp_path / "frpc", "exit 0\n"))
    )
    settings.data_dir.mkdir(parents=True)
    settings.frpc_config.write_text("")
    secrets = settings.project_env_file("shop")
    secrets.parent.mkdir()
    secrets.write_text("SHOP_KEY=k1\n")
    monkeypatch.chdir(worktree)
    monkeypatch.setattr(devpreview, "probe", lambda url, timeout: (True, "200"))
    assert devpreview.cmd_up(settings, "/") == 0
    assert seen.read_text() == "DEV_MYSQL_HOST=db\nSHOP_KEY=k1\n"
    assert "开发环境：https://shop-" in capsys.readouterr().out


# ---- 端口 ----------------------------------------------------------------------


@contextlib.contextmanager
def foreign_program() -> Iterator[tuple[int, socket.socket]]:
    """节点上别的程序占着的一个端口。从系统临时端口段以外找，放开后不会马上被别人拿走。"""
    for port in range(20000 + os.getpid() % 8000, 32000):
        sock = socket.socket()
        try:
            sock.bind(("127.0.0.1", port))
            sock.listen(1)
        except OSError:
            sock.close()
            continue
        try:
            yield port, sock
        finally:
            sock.close()
        return
    raise AssertionError("没有空闲端口")


def test_a_port_held_by_another_program_is_not_handed_out(tmp_path):
    with foreign_program() as (port, sock):
        wide = make_settings(tmp_path, port_range=[port, port + 20])
        assert port < devpreview.allocate_port(wide, {"previews": {}}, "/new") <= port + 20
        only = make_settings(tmp_path, port_range=[port, port])
        with pytest.raises(PreviewError, match="端口已用完"):
            devpreview.allocate_port(only, {"previews": {}}, "/new")
        sock.close()
        assert devpreview.allocate_port(only, {"previews": {}}, "/new") == port


# ---- 几个会话同时改登记 -----------------------------------------------------------


def test_sessions_starting_together_get_their_own_port_and_record(tmp_path):
    with foreign_program() as (port, _):
        settings = make_settings(tmp_path, port_range=[port + 1, port + 60])
    sessions = ["/a", "/b", "/c"]
    ready = threading.Barrier(len(sessions))
    inside: list[str] = []
    overlapped = threading.Event()

    def start(key: str) -> int:
        with devpreview.locked_state(settings) as state:
            inside.append(key)
            if len(inside) > 1:
                overlapped.set()
            port = devpreview.allocate_port(settings, state, key)
            # 给别的会话留出闯进来的机会；互斥有效时谁也进不来，等满就走。
            overlapped.wait(0.05)
            state["previews"][key] = {"id": key, "port": port}
            inside.remove(key)
        return port

    def start_two(session: str) -> dict[str, int]:
        """登记完一次马上再来一次：排在后面的会话还等着时，新来的也得排队。"""
        ready.wait(5)
        return {key: start(key) for key in (f"{session}/1", f"{session}/2")}

    with ThreadPoolExecutor(len(sessions)) as pool:
        ports = {k: p for started in pool.map(start_two, sessions) for k, p in started.items()}
    with devpreview.locked_state(settings) as state:
        saved = {key: entry["port"] for key, entry in state["previews"].items()}
    assert saved == ports
    assert len(set(ports.values())) == 2 * len(sessions)
    assert not overlapped.is_set()


def test_a_preview_registered_during_reclaim_is_not_forgotten(tmp_path, monkeypatch):
    """回收停容器要好一会儿，这期间新起的预览不能被回收写回的旧登记盖掉：盖掉就再没人停它。"""
    settings = make_settings(tmp_path)
    with devpreview.locked_state(settings) as state:
        state["previews"] = {str(tmp_path / "gone"): {"id": "gone", "port": 42000}}
    stopping, registered = threading.Event(), threading.Event()

    def compose(_settings, pid, *args, **kw):
        stopping.set()
        registered.wait(0.3)
        return ""

    monkeypatch.setattr(devpreview, "compose", compose)
    monkeypatch.setattr(devpreview, "reload_tunnel", lambda s: None)
    monkeypatch.setattr(devpreview.shutil, "which", lambda name: None)

    def register() -> None:
        assert stopping.wait(5)
        with devpreview.locked_state(settings) as state:
            state["previews"]["/new"] = {"id": "new", "port": 42001}
        registered.set()

    with ThreadPoolExecutor(2) as pool:
        for job in [pool.submit(devpreview.reclaim, settings), pool.submit(register)]:
            job.result(10)
    previews = json.loads((settings.data_dir / "state.json").read_text())["previews"]
    assert list(previews) == ["/new"]


# ---- 每天清旧镜像 ----------------------------------------------------------------


def test_old_images_and_build_cache_are_pruned_once_a_day(tmp_path):
    log = tmp_path / "docker.log"
    docker = executable(tmp_path / "docker", f"echo \"$*\" >> '{log}'\n")
    settings = make_settings(tmp_path, docker=str(docker))
    # 只清 72 小时前的：当天的构建缓存留着，不然每次起预览都从头构建。
    daily = ["image prune -f --filter until=72h", "builder prune -f --filter until=72h"]
    first = 1_800_000_000.0
    devpreview.reclaim(settings, now=first)
    assert log.read_text().splitlines() == daily
    for later in (1800, 24 * 3600 - 1):
        devpreview.reclaim(settings, now=first + later)
    assert log.read_text().splitlines() == daily
    devpreview.reclaim(settings, now=first + 24 * 3600)
    assert log.read_text().splitlines() == daily * 2


def test_build_cache_is_pruned_even_when_images_cannot_be(tmp_path):
    log = tmp_path / "docker.log"
    docker = executable(
        tmp_path / "docker", f'[ "$1" = image ] && exit 1\necho "$1 $2" >> \'{log}\'\n'
    )
    devpreview.reclaim(make_settings(tmp_path, docker=str(docker)))
    assert log.read_text() == "builder prune\n"
