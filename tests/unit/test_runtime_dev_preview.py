"""开发环境预览：节点配置、预览标识、端口、frpc 配置、回收与 coreman-dev 的出错提示。"""

import json
import os
import socket
import subprocess
import time
from types import SimpleNamespace as NS

import pytest

from runtime_daemon import devpreview
from runtime_daemon.devpreview import PreviewError, Settings


def make_settings(tmp_path, **extra) -> Settings:
    (tmp_path / "token").write_text("tok-123\n")
    (tmp_path / "env").write_text("DEV_MYSQL_HOST=db\n")
    raw = {
        "domain": "dev.example.com",
        "tunnel_server": "tunnel.dev.example.com",
        "token_file": str(tmp_path / "token"),
        "env_file": str(tmp_path / "env"),
        "port_range": [42000, 42003],
        **extra,
    }
    settings = Settings.from_config({"node_id": "node-1", "dev_preview": raw}, tmp_path)
    assert settings is not None
    return settings


def test_no_section_means_not_supported(tmp_path):
    assert Settings.from_config({}, tmp_path) is None


@pytest.mark.parametrize(
    "raw",
    [
        {"domain": "d", "tunnel_server": "t", "token_file": "x"},
        {
            "domain": "d",
            "tunnel_server": "t",
            "token_file": "x",
            "env_file": "e",
            "visitors": [{"server_name": "db"}],
        },
        {
            "domain": "d",
            "tunnel_server": "t",
            "token_file": "x",
            "env_file": "e",
            "visitors": [{"server_name": "db", "bind_port": 13306}],
        },
    ],
)
def test_invalid_config_is_rejected(tmp_path, raw):
    with pytest.raises(ValueError):
        Settings.from_config({"dev_preview": raw}, tmp_path)


def test_preview_id_is_stable_per_worktree_and_dns_safe(tmp_path):
    settings = make_settings(tmp_path)
    a = devpreview.preview_id(settings, tmp_path / "w1", "My_Repo.Name")
    assert a == devpreview.preview_id(settings, tmp_path / "w1", "My_Repo.Name")
    assert a.startswith("my-repo-name-") and len(a.rsplit("-", 1)[1]) == 6
    assert a != devpreview.preview_id(settings, tmp_path / "w2", "My_Repo.Name")
    long = devpreview.preview_id(settings, tmp_path / "w1", "x" * 80)
    assert len(long) <= 63


def test_ports_are_reused_and_skip_taken_ones(tmp_path):
    settings = make_settings(tmp_path)
    state = {"previews": {"/a": {"id": "a", "port": 42000}}}
    assert devpreview.allocate_port(settings, state, "/a") == 42000
    assert devpreview.allocate_port(settings, state, "/b") == 42001
    state["previews"].update(
        {f"/{i}": {"id": str(i), "port": p} for i, p in enumerate([42001, 42002, 42003])}
    )
    with pytest.raises(PreviewError, match="端口已用完"):
        devpreview.allocate_port(settings, state, "/new")


def test_frpc_config_carries_tunnel_admin_includes_and_visitors(tmp_path):
    (tmp_path / "key").write_text("stcp-key\n")
    settings = make_settings(
        tmp_path,
        visitor_key_file=str(tmp_path / "key"),
        visitors=[{"server_name": "test-mysql", "bind_port": 13306}],
    )
    text = devpreview.frpc_config_text(settings, "admin-pw")
    assert 'serverAddr = "tunnel.dev.example.com"' in text
    assert 'auth.token = "tok-123"' in text
    assert 'transport.protocol = "wss"' in text and "transport.tcpMux = true" in text
    assert "transport.tcpMuxKeepaliveInterval = 20" in text
    assert "transport.poolCount = 0" in text
    assert 'webServer.addr = "127.0.0.1"' in text and 'webServer.password = "admin-pw"' in text
    assert f'includes = ["{settings.proxies_dir}/*.toml"]' in text
    assert 'serverName = "test-mysql"' in text and "bindPort = 13306" in text
    assert 'secretKey = "stcp-key"' in text


def test_proxy_file_is_private_and_routes_subdomain(tmp_path):
    settings = make_settings(tmp_path)
    devpreview.write_proxy(settings, "app-abc123", 42001)
    path = settings.proxies_dir / "app-abc123.toml"
    assert 'subdomain = "app-abc123"' in path.read_text()
    assert "localPort = 42001" in path.read_text()
    assert path.stat().st_mode & 0o777 == 0o600


def test_reclaim_removes_gone_worktrees_and_stops_idle_ones(tmp_path, monkeypatch):
    settings = make_settings(tmp_path, idle_hours=1)
    gone, idle, busy = tmp_path / "gone", tmp_path / "idle", tmp_path / "busy"
    for tree in (idle, busy):
        (tree / ".git").mkdir(parents=True)
    old = time.time() - 7200
    os.utime(idle, (old, old))
    calls = []
    monkeypatch.setattr(
        devpreview, "compose", lambda s, pid, *args, **kw: calls.append((pid, args))
    )
    monkeypatch.setattr(devpreview, "reload_tunnel", lambda s: calls.append(("reload",)))
    monkeypatch.setattr(devpreview.shutil, "which", lambda name: None)
    with devpreview.locked_state(settings) as state:
        state["previews"] = {
            str(gone): {"id": "g", "port": 42000, "running": True, "last_up": old},
            str(idle): {"id": "i", "port": 42001, "running": True, "last_up": old},
            str(busy): {"id": "b", "port": 42002, "running": True, "last_up": time.time()},
        }
    devpreview.reclaim(settings)
    with devpreview.locked_state(settings) as state:
        previews = state["previews"]
    assert str(gone) not in previews
    assert previews[str(idle)]["running"] is False
    assert previews[str(busy)]["running"] is True
    assert ("g", ("down", "--remove-orphans", "-v", "--rmi", "local")) in calls
    assert ("i", ("down", "--remove-orphans")) in calls
    assert ("reload",) in calls


def test_up_explains_missing_compose_file(tmp_path, monkeypatch, capsys):
    tree = tmp_path / "repo"
    tree.mkdir()
    subprocess.run(["git", "init", "-q", str(tree)], check=True)
    config = tmp_path / "config.json"
    (tmp_path / "token").write_text("t")
    (tmp_path / "env").write_text("")
    config.write_text(
        json.dumps(
            {
                "node_id": "n",
                "dev_preview": {
                    "domain": "dev.example.com",
                    "tunnel_server": "t.example.com",
                    "token_file": str(tmp_path / "token"),
                    "env_file": str(tmp_path / "env"),
                },
            }
        )
    )
    monkeypatch.chdir(tree)
    # 没有 dev/ 时连同搭建约定一起给，不用再跑一次 guide。
    assert devpreview.main(["--config", str(config), "up"]) == 1
    err = capsys.readouterr().err
    assert "仓库里没有 dev/compose.yaml" in err and devpreview.SETUP_GUIDE.strip() in err
    assert devpreview.main(["--config", str(config), "guide"]) == 0
    assert capsys.readouterr().out == devpreview.SETUP_GUIDE


def test_setup_guide_matches_the_copy_sent_to_older_nodes():
    """节点不能 import coreman，搭建约定各存一份；改了一边就要改另一边。"""
    from coreman.core.prompting.defaults import DEV_SETUP_GUIDE

    assert devpreview.SETUP_GUIDE == DEV_SETUP_GUIDE


def test_main_says_when_node_has_no_preview(tmp_path, capsys):
    config = tmp_path / "config.json"
    config.write_text("{}")
    assert devpreview.main(["--config", str(config), "list"]) == 2
    assert "没有开启开发环境预览" in capsys.readouterr().err


def test_probe_treats_frps_404_as_not_connected(monkeypatch):
    import httpx

    pages = iter(
        [
            NS(status_code=404, text="<p>powered by <a href='https://github.com/fatedier/frp'>"),
            NS(status_code=302, text=""),
        ]
    )
    monkeypatch.setattr(httpx, "get", lambda *a, **k: next(pages))
    monkeypatch.setattr(devpreview.time, "sleep", lambda s: None)
    assert devpreview.probe("https://x.dev.example.com/", 30) == (True, "302")


def test_probe_reports_403_at_once(monkeypatch):
    import httpx

    monkeypatch.setattr(httpx, "get", lambda *a, **k: NS(status_code=403, text="Blocked request"))
    ok, detail = devpreview.probe("http://127.0.0.1:42000/", 30)
    assert not ok and "403" in detail


def test_command_script_runs_release_python(tmp_path):
    script = devpreview.command_script(tmp_path / "config.json", tmp_path / "release")
    assert script.startswith("#!/bin/sh")
    assert "runtime_daemon.devpreview import main" in script
    assert str(tmp_path / "release/.venv/bin/python") in script


def test_platform_keeps_the_capability_from_heartbeats():
    from coreman.api.routers.runtime_protocol import Capability

    for name in ("dev_preview_v1", "dev_preview_guide_v1"):
        assert Capability.model_validate({name: True}).model_dump()[name] is True
        assert getattr(Capability.model_validate({}), name) is False


async def test_rule_follows_what_the_node_declares():
    from coreman.core.runtime_nodes import dev_preview

    def session(capabilities):
        async def get(model, key):
            return NS(capabilities=capabilities)

        return NS(get=get)

    relay = NS(runtime_node_id="n1")
    on = {"dev_preview_v1": True}
    guide = {**on, "dev_preview_guide_v1": True}
    assert await dev_preview.rule(session({"claude": guide}), None, "claude") == ""
    assert await dev_preview.rule(session({}), relay, "claude") == ""
    assert await dev_preview.rule(session({"claude": guide}), relay, "codex") == ""
    assert await dev_preview.rule(
        session({"claude": guide}), relay, "claude"
    ) == dev_preview.rule_text(True)
    # 旧节点的 coreman-dev 没有 guide：约定照旧写全。
    assert await dev_preview.rule(
        session({"claude": on}), relay, "claude"
    ) == dev_preview.rule_text(False)


def test_docker_path_expands_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    settings = make_settings(tmp_path, docker="~/.local/bin/docker")
    assert settings.docker == str(tmp_path / ".local/bin/docker")
    assert make_settings(tmp_path).docker == "docker"


def test_project_env_file_is_merged_after_the_shared_one(tmp_path):
    settings = make_settings(tmp_path)
    assert devpreview.preview_env_file(settings, "shop", "shop-abc123") == settings.env_file

    extra = settings.project_env_file("shop")
    extra.parent.mkdir()
    extra.write_text("SHOP_KEY=k1\n")
    merged = devpreview.preview_env_file(settings, "shop", "shop-abc123")
    assert merged.read_text() == "DEV_MYSQL_HOST=db\nSHOP_KEY=k1\n"
    assert merged.stat().st_mode & 0o777 == 0o600
    assert devpreview.preview_env_file(settings, "other", "other-abc123") == settings.env_file

    extra.unlink()
    assert devpreview.preview_env_file(settings, "shop", "shop-abc123") == settings.env_file
    assert not merged.exists()


def test_tunnel_starts_when_pid_file_points_at_a_gone_process(tmp_path, monkeypatch):
    # systemd 重启时连 frpc 一起杀掉，留下的 pid 已不存在：ps 退出码 1，不能因此起不来。
    settings = make_settings(tmp_path)
    settings.data_dir.mkdir(parents=True)
    (settings.data_dir / "frpc.pid").write_text("999999")
    monkeypatch.setattr(devpreview, "install_frpc", lambda s: tmp_path / "frpc")

    def fake_run(cmd, **kw):
        raise PreviewError("ps 失败（退出码 1）")

    started = []
    monkeypatch.setattr(devpreview, "run", fake_run)
    monkeypatch.setattr(
        devpreview.subprocess, "Popen", lambda cmd, **kw: started.append(cmd) or NS(pid=4242)
    )
    devpreview.DevPreview(settings).ensure_tunnel()
    assert started and (settings.data_dir / "frpc.pid").read_text() == "4242"


def test_restart_override_covers_only_services_without_their_own_policy(tmp_path, monkeypatch):
    """开发服务器崩了要自己起来：没写 restart 的服务补上，仓库自己写了的不动。"""
    settings = make_settings(tmp_path)
    config = {"services": {"web": {"image": "node"}, "api": {}, "job": {"restart": "no"}}}
    monkeypatch.setattr(devpreview, "run", lambda cmd, **kw: json.dumps(config))
    path = devpreview.restart_override(settings, "repo-abc123", tmp_path, {})
    assert path is not None
    assert json.loads(path.read_text()) == {
        "services": {"web": {"restart": "on-failure:5"}, "api": {"restart": "on-failure:5"}}
    }
    config["services"] = {"job": {"restart": "no"}}
    assert devpreview.restart_override(settings, "repo-abc123", tmp_path, {}) is None
    assert not path.exists()


def test_up_layers_the_restart_override_and_status_lists_exited_services(
    tmp_path, monkeypatch, capsys
):
    settings = make_settings(tmp_path)
    tree = tmp_path / "tree"
    (tree / "dev").mkdir(parents=True)
    (tree / devpreview.COMPOSE_FILE).write_text("services: {}\n")
    calls: list[list[str]] = []

    def fake_run(cmd, **kw):
        calls.append(cmd)
        return json.dumps({"services": {"web": {}}}) if "config" in cmd else ""

    monkeypatch.setattr(devpreview, "run", fake_run)
    monkeypatch.setattr(devpreview, "current_tree", lambda: tree)
    monkeypatch.setattr(devpreview, "repo_name", lambda t: "repo")
    monkeypatch.setattr(devpreview, "probe", lambda url, timeout: (True, "200"))
    monkeypatch.setattr(devpreview, "reload_tunnel", lambda s: None)
    assert devpreview.cmd_up(settings, "/") == 0
    [up] = [c for c in calls if "up" in c]
    override = str(
        settings.data_dir / "compose" / f"{devpreview.preview_id(settings, tree, 'repo')}.yaml"
    )
    assert up[up.index(str(tree / devpreview.COMPOSE_FILE)) + 1 :][:2] == ["-f", override]
    assert devpreview.cmd_status(settings) == 0
    assert calls[-1][-2:] == ["ps", "-a"]


@pytest.fixture
def node(tmp_path, monkeypatch):
    """一个会话的预览。docker 是替身：containers 说有没有容器在跑，broken 里的子命令会失败。"""
    settings = make_settings(tmp_path, idle_hours=1, max_previews=1)
    tree = tmp_path / "tree"
    (tree / "dev").mkdir(parents=True)
    (tree / ".git").mkdir()
    (tree / devpreview.COMPOSE_FILE).write_text("services: {}\n")
    state = NS(settings=settings, tree=tree, calls=[], broken=set(), containers=True, answers=True)

    def compose(_settings, pid, *args, **_kw):
        state.calls.append((pid, args[0]))
        if args[0] in state.broken:
            raise PreviewError("Cannot connect to the Docker daemon")
        return "c1\n" if args[0] == "ps" and state.containers else ""

    def entry(key=str(tree)):
        with devpreview.locked_state(settings) as saved:
            return saved["previews"].get(key)

    state.entry = entry
    state.downs = lambda: [pid for pid, command in state.calls if command == "down"]
    monkeypatch.setattr(devpreview, "compose", compose)
    monkeypatch.setattr(devpreview, "current_tree", lambda: tree)
    monkeypatch.setattr(devpreview, "repo_name", lambda t: "repo")
    monkeypatch.setattr(devpreview, "probe", lambda url, timeout: (state.answers, "x"))
    monkeypatch.setattr(devpreview, "reload_tunnel", lambda s: None)
    monkeypatch.setattr(devpreview.shutil, "which", lambda name: None)
    return state


@pytest.mark.parametrize("failure", ["entry never answers", "unhealthy"])
def test_containers_left_by_a_failed_up_are_reclaimed_when_idle(node, failure):
    node.answers = failure == "unhealthy"
    node.broken = {"up"} if failure == "unhealthy" else set()
    with pytest.raises(PreviewError):
        devpreview.cmd_up(node.settings, "/")
    entry = node.entry()
    assert entry["running"] is True
    devpreview.reclaim(node.settings, now=time.time() + 7200)
    assert node.downs() == [entry["id"]] and node.entry()["running"] is False


def test_an_up_that_started_nothing_is_not_counted_as_running(node):
    node.broken, node.containers = {"up"}, False
    with pytest.raises(PreviewError, match="Cannot connect"):
        devpreview.cmd_up(node.settings, "/")
    assert node.entry()["running"] is False


def test_down_reports_a_docker_failure_and_keeps_the_preview_running(node, capsys):
    devpreview.cmd_up(node.settings, "/")
    proxy = node.settings.proxies_dir / f"{node.entry()['id']}.toml"
    node.broken = {"down"}
    with pytest.raises(PreviewError, match="Cannot connect"):
        devpreview.cmd_down(node.settings)
    assert "已停止" not in capsys.readouterr().out
    assert node.entry()["running"] is True and proxy.exists()


def test_reclaim_retries_what_docker_could_not_remove(node):
    gone = str(node.tree.parent / "gone")
    with devpreview.locked_state(node.settings) as state:
        state["previews"][gone] = {"id": "g", "port": 42001, "running": True, "last_up": 1}
    node.broken = {"down"}
    devpreview.reclaim(node.settings)
    assert node.entry(gone) is not None
    node.broken = set()
    devpreview.reclaim(node.settings)
    assert node.downs() == ["g", "g"] and node.entry(gone) is None


def test_up_goes_on_when_an_older_preview_cannot_be_stopped(node):
    other = str(node.tree.parent / "other")
    with devpreview.locked_state(node.settings) as state:
        state["previews"][other] = {"id": "o", "port": 42001, "running": True, "last_up": 1}
    node.broken = {"down"}
    assert devpreview.cmd_up(node.settings, "/") == 0
    assert node.entry(other)["running"] is True and node.entry()["running"] is True


def test_a_stopped_preview_moves_off_a_port_taken_meanwhile(tmp_path):
    with socket.socket() as other:
        other.bind(("127.0.0.1", 0))
        port = other.getsockname()[1]
        settings = make_settings(tmp_path, port_range=[max(port - 20, 1024), min(port + 20, 65535)])
        state = {"previews": {"/a": {"id": "a", "port": port, "running": False}}}
        assert devpreview.allocate_port(settings, state, "/a") != port
        # 自己正在跑时端口就是自己占着的，照旧用。
        state["previews"]["/a"]["running"] = True
        assert devpreview.allocate_port(settings, state, "/a") == port
