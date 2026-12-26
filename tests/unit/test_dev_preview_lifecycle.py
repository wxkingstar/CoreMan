"""开发环境预览从起到停：coreman-dev 的各个命令，和守护进程里常驻的隧道。

仓库、状态文件和 coreman-dev 的入口都是真的；docker 与 frpc 换成记账的小脚本，网页访问与时间
换成替身。
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import tomllib
from pathlib import Path
from types import SimpleNamespace as NS

import httpx
import pytest

from runtime_daemon import daemon as daemon_module
from runtime_daemon import devpreview
from runtime_daemon.devpreview import DevPreview, PreviewError
from tests.unit.runtime_daemon_support import make_daemon

ENV_KEYS = ("DEV_PORT", "DEV_ENV_FILE", "DEV_URL", "DEV_PREVIEW_ID", "DOCKER_HOST")
DOCKER = """#!/bin/sh
echo "$*|$DEV_PORT|$DEV_ENV_FILE|$DEV_URL|$DEV_PREVIEW_ID|$DOCKER_HOST" >> {log}
case "$*" in
  *" config "*) echo '{{"services": {{"web": {{"restart": "no"}}}}}}' ;;
  *" up "*) [ ! -f {broken} ] || {{ echo "step 3: npm build failed" >&2; exit 17; }} ;;
  *" logs "*) [ ! -s {broken} ] || exit 1; echo "web-1 | listening on 3000" ;;
  *" ps "*) echo "web-1 Up 2 minutes" ;;
esac
"""
# 重载时顺便记下那一刻有哪些代理配置：frpc 只认重载那一刻磁盘上的。
FRPC = """#!/bin/sh
echo "$* : $(ls {proxies} 2>/dev/null | tr '\\n' ' ')" >> {log}
"""


class Clock:
    """模块里看到的 time：睡眠立即返回并把时钟拨过去，其余照旧。"""

    def __init__(self, now: float = 100_000.0) -> None:
        self.start = self.now = now
        self.slept = 0

    def __getattr__(self, name: str):
        return getattr(time, name)

    @property
    def elapsed(self) -> float:
        return self.now - self.start

    def monotonic(self) -> float:
        return self.now

    def time(self) -> float:
        return 1_700_000_000 + self.now

    def sleep(self, seconds: float) -> None:
        self.slept += 1
        assert self.slept < 1000, "一直在等，没有停下来的时候"
        self.now += seconds


def script(path: Path, text: str) -> Path:
    path.write_text(text)
    path.chmod(0o755)
    return path


class Node:
    """开着预览的一台节点，加上当前会话的 worktree（仓库名 shop）。"""

    def __init__(self, tmp_path: Path, monkeypatch, **extra) -> None:
        self.base = tmp_path.resolve()
        self.data = self.base / "dev-preview"
        self.proxies = self.data / "proxies"
        self.proxies.mkdir(parents=True)
        self.broken = self.base / "broken"
        self.docker_log, self.frpc_log = self.base / "docker.log", self.base / "frpc.log"
        docker = DOCKER.format(log=self.docker_log, broken=self.broken)
        self.frpc = script(self.base / "frpc", FRPC.format(log=self.frpc_log, proxies=self.proxies))
        self.env_file = self.base / "env"
        self.env_file.write_text("DEV_DB=db.example.com\n")
        (self.base / "token").write_text("t\n")
        (self.data / "frpc.toml").write_text("")
        self.raw = {
            "domain": "dev.example.com",
            "tunnel_server": "tunnel.dev.example.com",
            "token_file": str(self.base / "token"),
            "env_file": str(self.env_file),
            "docker": str(script(self.base / "docker", docker)),
            "frpc_path": str(self.frpc),
            **extra,
        }
        self.config = self.base / "config.json"
        self.config.write_text(json.dumps({"node_id": "node-1", "dev_preview": self.raw}))
        self.tree = self.base / "tree"
        (self.tree / "dev").mkdir(parents=True)
        (self.tree / "dev/compose.yaml").write_text("services: {}\n")
        git = ["git", "-C", str(self.tree)]
        subprocess.run([*git, "init", "-q"], check=True)
        origin = "https://git.example.com/demo/shop.git"
        subprocess.run([*git, "remote", "add", "origin", origin], check=True)
        monkeypatch.chdir(self.tree)
        for key in ENV_KEYS:
            monkeypatch.delenv(key, raising=False)
        self.clock = Clock()
        monkeypatch.setattr(devpreview, "time", self.clock)
        # 网页访问：键是地址开头，值是要抛的异常或状态码；没列的都回 200。
        self.pages: dict[str, object] = {}
        self.visited: list[str] = []
        monkeypatch.setattr(httpx, "get", self._get)

    def _get(self, url: str, **_kw) -> httpx.Response:
        self.visited.append(url)
        answer = next((v for k, v in self.pages.items() if url.startswith(k)), 200)
        if isinstance(answer, Exception):
            raise answer
        return httpx.Response(answer, text="page")

    def dev(self, *args: str) -> int:
        return devpreview.main(["--config", str(self.config), *args])

    def docker_calls(self) -> list[str]:
        """docker 收到的参数，去掉前面固定的 compose。"""
        if not self.docker_log.exists():
            return []
        lines = self.docker_log.read_text().splitlines()
        return [line.split("|")[0].removeprefix("compose -p ") for line in lines]

    def up_call(self) -> tuple[list[str], list[str]]:
        """起容器那一次的参数，和它看到的 ENV_KEYS 各变量。"""
        (line,) = (x for x in self.docker_log.read_text().splitlines() if " up -d " in x)
        args, *env = line.split("|")
        return args.split(), env

    def reloads(self) -> list[str]:
        """每次重载隧道时在场的代理配置。"""
        if not self.frpc_log.exists():
            return []
        command = f"reload -c {self.data / 'frpc.toml'} : "
        lines = self.frpc_log.read_text().splitlines()
        assert all(line.startswith(command) for line in lines)
        return [line.removeprefix(command).strip() for line in lines]

    def previews(self) -> dict[str, dict]:
        return json.loads((self.data / "state.json").read_text())["previews"]

    def mine(self) -> dict:
        return self.previews()[str(self.tree)]

    def register(self, name: str, last_up: float, running: bool = True) -> str:
        """同一节点上别的会话起的预览；返回它的登记键。"""
        path = self.data / "state.json"
        state = json.loads(path.read_text()) if path.exists() else {"previews": {}}
        key = str(self.base / name)
        state["previews"][key] = {
            "id": name,
            "port": 45000 + len(state["previews"]),
            "tree": key,
            "running": running,
            "last_up": last_up,
        }
        path.write_text(json.dumps(state))
        (self.proxies / f"{name}.toml").write_text("")
        return key


@pytest.fixture
def node(tmp_path, monkeypatch):
    return Node(tmp_path, monkeypatch)


# ---- up --------------------------------------------------------------------


def test_up_starts_the_containers_and_publishes_the_address(node, monkeypatch, capsys):
    # 节点自己的 docker 设置也要原样带过去。
    monkeypatch.setenv("DOCKER_HOST", "unix:///run/demo.sock")
    assert node.dev("up") == 0
    entry = node.mine()
    pid, port = entry["id"], entry["port"]
    url = f"https://{pid}.dev.example.com"
    assert pid.startswith("shop-")
    args, env = node.up_call()
    assert env == [str(port), str(node.env_file), url, pid, "unix:///run/demo.sock"]
    # 重新构建、配置改了也重建容器，等到健康了才算起来。
    assert {"--build", "--force-recreate", "--wait"} <= set(args)
    # 域名指到这个端口；重载时配置已经写好，之后才经域名访问。
    (proxy,) = tomllib.loads((node.proxies / f"{pid}.toml").read_text())["proxies"]
    assert (proxy["subdomain"], proxy["localPort"]) == (pid, port)
    assert node.reloads() == [f"{pid}.toml"]
    assert node.visited == [f"http://127.0.0.1:{port}/", f"{url}/"]
    # 记成运行中：节点上限与闲置回收都看它。
    assert entry["running"] is True
    assert capsys.readouterr().out.splitlines()[-1] == f"开发环境：{url}"

    assert node.dev("status") == 0
    first, *rest = capsys.readouterr().out.splitlines()
    assert first.startswith(f"{url}  端口 {port}  运行中  最近启动 ")
    assert "web-1 Up 2 minutes" in rest


def test_up_checks_and_prints_the_requested_page(node, capsys):
    assert node.dev("up", "--path", "login") == 0
    assert [url.split("/", 3)[3] for url in node.visited] == ["login", "login"]
    url = f"https://{node.mine()['id']}.dev.example.com/login"
    assert capsys.readouterr().out.splitlines()[-1] == f"开发环境：{url}"


@pytest.mark.parametrize("missing", ["binary", "config"])
def test_up_says_when_the_tunnel_client_is_not_ready(node, capsys, missing):
    (node.frpc if missing == "binary" else node.data / "frpc.toml").unlink()
    assert node.dev("up") == 1
    out, err = capsys.readouterr()
    assert "隧道客户端还没准备好" in err and "开发环境：" not in out
    assert node.reloads() == []


def test_failed_build_is_reported_with_the_container_logs(node, capsys):
    node.broken.touch()
    assert node.dev("up") == 1
    out, err = capsys.readouterr()
    assert "退出码 17" in err and "step 3: npm build failed" in err
    assert "最近的容器日志：\nweb-1 | listening on 3000" in err
    assert "开发环境：" not in out
    # 没起来就不对外开放，也不去访问。
    assert list(node.proxies.iterdir()) == [] and node.reloads() == [] and node.visited == []


def test_build_error_is_kept_when_the_logs_are_unavailable(node, capsys):
    node.broken.write_text("logs too")
    assert node.dev("up") == 1
    assert "step 3: npm build failed" in capsys.readouterr().err


def test_entry_that_never_answers_is_a_failure(node, capsys):
    node.pages["http://127.0.0.1"] = httpx.ConnectError("refused")
    assert node.dev("up") == 1
    out, err = capsys.readouterr()
    port = node.mine()["port"]
    assert f"本机入口 127.0.0.1:{port}/ 没有响应（ConnectError）" in err
    assert "开发环境：" not in out
    assert list(node.proxies.iterdir()) == [] and node.reloads() == []


def test_address_that_does_not_open_is_not_handed_out(node, capsys):
    node.pages["https://"] = 502
    assert node.dev("up") == 1
    out, err = capsys.readouterr()
    url = f"https://{node.mine()['id']}.dev.example.com/"
    assert f"经开发域名访问失败（HTTP 502）：{url}" in err
    assert "开发环境：" not in out
    # 容器在跑、域名也指过去了：照样算运行中，闲置回收和节点上限才管得到它。
    assert node.mine()["running"] is True


def test_probe_waits_for_a_service_that_is_still_starting(node, monkeypatch):
    answers = [httpx.ConnectError("refused"), httpx.ReadTimeout("slow"), 503, 200]

    def get(url, **_kw):
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return httpx.Response(answer, text="page")

    monkeypatch.setattr(httpx, "get", get)
    assert devpreview.probe("http://127.0.0.1:42000/", 60) == (True, "200")
    assert answers == [] and node.clock.elapsed < 60


def test_probe_gives_up_at_the_deadline(node):
    node.pages["http://"] = httpx.ConnectError("refused")
    assert devpreview.probe("http://127.0.0.1:42000/", 30) == (False, "ConnectError")
    assert 30 <= node.clock.elapsed <= 40


def test_full_node_stops_only_the_preview_unused_for_longest(tmp_path, monkeypatch, capsys):
    node = Node(tmp_path, monkeypatch, max_previews=2)
    # 新起的先登记、名字也排在前，已停的最旧：都不该被选中。
    recent = node.register("newest", last_up=300)
    oldest = node.register("oldest", last_up=200)
    stopped = node.register("stopped", last_up=100, running=False)
    assert node.dev("up") == 0
    assert [c for c in node.docker_calls() if " down" in c] == ["oldest down --remove-orphans"]
    running = {key: entry["running"] for key, entry in node.previews().items()}
    assert running == {recent: True, oldest: False, stopped: False, str(node.tree): True}
    assert not (node.proxies / "oldest.toml").exists() and (node.proxies / "newest.toml").exists()
    assert "已满，先停掉最久没用的 oldest" in capsys.readouterr().out


def test_lowered_limit_is_restored_by_the_next_up(tmp_path, monkeypatch):
    """节点上限调低之后：一次停够，不是每次只停一个。"""
    node = Node(tmp_path, monkeypatch, max_previews=2)
    keys = [node.register(name, last_up=at) for name, at in (("a", 3), ("b", 1), ("c", 2))]
    assert node.dev("up") == 0
    assert [node.previews()[key]["running"] for key in keys] == [True, False, False]


def test_starting_again_on_a_full_node_stops_nobody(tmp_path, monkeypatch):
    node = Node(tmp_path, monkeypatch, max_previews=2)
    assert node.dev("up") == 0
    other = node.register("other", last_up=1)
    node.clock.now += 600
    assert node.dev("up") == 0
    # 重新起过就算刚用过，不会还按第一次的时间排在最前面被停。
    assert node.mine()["last_up"] == node.clock.time()
    assert [c for c in node.docker_calls() if " down" in c] == []
    assert node.previews()[other]["running"] is True


# ---- down / logs / list ------------------------------------------------------


def test_down_stops_the_containers_and_keeps_the_data(node, capsys):
    other = node.register("other", last_up=1)
    (node.proxies / "other.toml").unlink()
    assert node.dev("up") == 0
    pid = node.mine()["id"]
    capsys.readouterr()
    assert node.dev("down") == 0
    # 不带 -v、--rmi：数据卷与镜像留着，下次 up 接着用。
    assert node.docker_calls()[-1] == f"{pid} down --remove-orphans"
    assert node.mine()["running"] is False
    assert node.previews()[other]["running"] is True
    # 域名也撤下来：配置删掉之后再重载。
    assert node.reloads() == [f"{pid}.toml", ""]
    assert "已停止" in capsys.readouterr().out
    # 隧道这时不在也不妨碍停。
    (node.data / "frpc.toml").unlink()
    assert node.dev("down") == 0


def test_down_without_a_preview_touches_nothing(node, capsys):
    other = node.register("other", last_up=1)
    assert node.dev("down") == 0
    assert "这个 worktree 没有开发环境" in capsys.readouterr().out
    assert node.docker_calls() == [] and node.previews()[other]["running"] is True


def test_logs_pass_the_service_and_line_count(node, capsys):
    assert node.dev("logs") == 1
    assert "这个 worktree 没有开发环境" in capsys.readouterr().err
    assert node.dev("up") == 0
    pid = node.mine()["id"]
    capsys.readouterr()
    assert node.dev("logs", "web", "--tail", "30") == 0
    assert node.docker_calls()[-1] == f"{pid} logs --tail 30 web"
    assert "web-1 | listening on 3000" in capsys.readouterr().out
    assert node.dev("logs") == 0
    assert node.docker_calls()[-1] == f"{pid} logs --tail 200"


def test_list_shows_every_preview_on_the_node(node, capsys):
    assert node.dev("list") == 0
    assert capsys.readouterr().out == "本节点没有开发环境\n"
    shop = node.register("shop-2", last_up=2, running=False)
    blog = node.register("blog-1", last_up=1)
    assert node.dev("list") == 0
    assert capsys.readouterr().out.splitlines() == [
        f"https://blog-1.dev.example.com  运行中  {blog}",
        f"https://shop-2.dev.example.com  已停止  {shop}",
    ]


# ---- 守护进程：把命令放到节点上 -------------------------------------------------


@pytest.fixture
def release(tmp_path):
    """发布目录，带解释器与代码：命令只认它们，不靠当前目录或环境变量找。"""
    path = tmp_path / "release"
    (path / ".venv/bin").mkdir(parents=True)
    script(path / ".venv/bin/python", f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
    (path / "runtime_daemon").symlink_to(Path(devpreview.__file__).parent)
    return path


def test_written_command_runs_from_the_release(tmp_path, node, release):
    bin_dir = tmp_path / "cli-bin"
    bin_dir.mkdir()
    preview = DevPreview.from_config(json.loads(node.config.read_text()), node.base)
    preview.write_command(bin_dir, node.config, release)
    path = bin_dir / "coreman-dev"
    done = subprocess.run([path, "guide"], capture_output=True, text=True, timeout=30)
    assert (done.returncode, done.stdout) == (0, devpreview.SETUP_GUIDE), done.stderr
    # 每次启动都会写：内容没变就不动文件，变了才换。
    before = path.stat()
    preview.write_command(bin_dir, node.config, release)
    assert (path.stat().st_ino, path.stat().st_mtime_ns) == (before.st_ino, before.st_mtime_ns)
    preview.write_command(bin_dir, tmp_path / "moved.json", release)
    assert "moved.json" in path.read_text() and os.access(path, os.X_OK)


def test_daemon_installs_the_command_only_while_previews_are_on(node, release, monkeypatch):
    sockets = Path(tempfile.mkdtemp(prefix="cm-", dir="/tmp"))
    monkeypatch.setattr(daemon_module, "choose_socket_dir", lambda *_a: sockets / "run")
    home = node.base / "node"
    try:
        for config, installed in (({"dev_preview": node.raw}, True), ({}, False)):
            monkeypatch.setenv("PATH", "/usr/bin:/bin")
            daemon = make_daemon(home, release=str(release), **config)
            try:
                daemon.prepare()
                # AI 员工的 PATH 里找得到、能执行；关掉预览后不再留着。
                found = shutil.which("coreman-dev")
                assert found == (str(home / "cli-bin/coreman-dev") if installed else None)
                if installed:
                    # 用的是这个节点自己的配置与代码，不只是有这么个文件。
                    done = subprocess.run([found, "list"], capture_output=True, text=True)
                    assert (done.returncode, done.stdout) == (0, "本节点没有开发环境\n"), (
                        done.stderr
                    )
            finally:
                daemon.log_rotator.stop()
                daemon.lock_file.close()
    finally:
        shutil.rmtree(sockets, ignore_errors=True)


# ---- 守护进程：下载 frpc ---------------------------------------------------------


def frp_archive(target: str) -> bytes:
    folder = f"frp_{devpreview.FRP_VERSION}_{target}"
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for name, data in (("frps", b"server"), ("frpc", b"client"), ("LICENSE", b"text")):
            info = tarfile.TarInfo(f"{folder}/{name}")
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


class Download:
    """按发布页的地址给出安装包，记下取过哪些。"""

    def __init__(self, node: Node, monkeypatch, system: str, machine: str, content: bytes) -> None:
        self.settings = devpreview.Settings.from_config(
            {"dev_preview": {**node.raw, "frpc_path": ""}}, node.base
        )
        self.urls: list[str] = []
        self.bin_dir = self.settings.data_dir / "bin"
        monkeypatch.setattr(devpreview, "sys", NS(platform=system))
        monkeypatch.setattr(devpreview, "platform", NS(machine=lambda: machine))

        def get(url, **_kw):
            self.urls.append(url)
            return httpx.Response(200, content=content, request=httpx.Request("GET", url))

        monkeypatch.setattr(httpx, "get", get)


@pytest.mark.parametrize(
    ("system", "machine", "target"),
    [
        ("linux", "x86_64", "linux_amd64"),
        ("linux", "aarch64", "linux_arm64"),
        ("darwin", "arm64", "darwin_arm64"),
        ("darwin", "x86_64", "darwin_amd64"),
    ],
)
def test_tunnel_client_is_downloaded_once(node, monkeypatch, system, machine, target):
    content = frp_archive(target)
    monkeypatch.setitem(devpreview.FRP_SHA256, target, hashlib.sha256(content).hexdigest())
    download = Download(node, monkeypatch, system, machine, content)
    binary = devpreview.install_frpc(download.settings)
    version = devpreview.FRP_VERSION
    release = f"https://github.com/fatedier/frp/releases/download/v{version}"
    assert download.urls == [f"{release}/frp_{version}_{target}.tar.gz"]
    assert binary.read_bytes() == b"client" and binary.stat().st_mode & 0o777 == 0o700
    assert [p.name for p in download.bin_dir.iterdir()] == [binary.name]
    # 重启守护进程不再下载。
    assert devpreview.install_frpc(download.settings) == binary and len(download.urls) == 1


def test_tampered_tunnel_client_is_not_installed(node, monkeypatch):
    # 与代码里固定的摘要对不上。
    download = Download(node, monkeypatch, "linux", "x86_64", frp_archive("linux_amd64"))
    with pytest.raises(PreviewError, match="校验不符"):
        devpreview.install_frpc(download.settings)
    assert not download.bin_dir.exists()


def test_unsupported_machine_downloads_nothing(node, monkeypatch):
    download = Download(node, monkeypatch, "linux", "riscv64", b"")
    with pytest.raises(PreviewError, match="没有 linux_riscv64 版本"):
        devpreview.install_frpc(download.settings)
    assert download.urls == []


# ---- 守护进程：常驻隧道 -----------------------------------------------------------


@pytest.fixture
def tunnel(node):
    """隧道客户端换成一个记下参数就一直睡着的真进程；用例结束时不留进程。"""
    script(node.frpc, f'#!/bin/sh\necho "$*" >> {node.frpc_log}\nexec sleep 60\n')
    preview = DevPreview.from_config(json.loads(node.config.read_text()), node.base)
    preview.settings.docker = str(node.base / "no-docker")
    preview.spawned = []
    yield preview
    preview.stop()
    for process in [preview.process, *preview.spawned]:
        if process is not None and process.poll() is None:
            process.kill()
            process.wait()


def ps(monkeypatch, commands: dict[int, str]) -> None:
    """按进程号回答它的命令行；不认识的进程号与真的 ps 一样以失败告终。"""

    def run(cmd, **_kw):
        assert cmd[:3] == ["ps", "-o", "command="]
        if int(cmd[-1]) not in commands:
            raise PreviewError("ps 失败（退出码 1）")
        return commands[int(cmd[-1])] + "\n"

    monkeypatch.setattr(devpreview, "run", run)


def test_tunnel_is_restarted_after_it_dies(tunnel, monkeypatch):
    ps(monkeypatch, {})
    # 隧道在跑才声明能力，平台才会让 AI 给出预览地址。
    assert tunnel.capability() is False
    tunnel.ensure_tunnel()
    first = tunnel.process
    tunnel.spawned.append(first)
    assert tunnel.capability() is True
    tunnel.ensure_tunnel()
    assert tunnel.process is first
    first.kill()
    first.wait()
    assert tunnel.capability() is False
    tunnel.ensure_tunnel()
    assert tunnel.process is not first and tunnel.capability() is True
    assert (tunnel.settings.data_dir / "frpc.pid").read_text() == str(tunnel.process.pid)


@pytest.mark.parametrize(
    ("command", "stopped"), [("/opt/frpc -c frpc.toml", True), ("/usr/bin/editor", False)]
)
def test_tunnel_left_by_a_previous_daemon_is_stopped(tunnel, monkeypatch, command, stopped):
    """上次异常退出留下的 frpc 还占着同一批子域名；进程号已经被别的程序用了就不能动它。"""
    old = subprocess.Popen(["sleep", "60"])
    tunnel.spawned.append(old)
    ps(monkeypatch, {old.pid: command})
    (tunnel.settings.data_dir / "frpc.pid").write_text(str(old.pid))
    tunnel.ensure_tunnel()
    assert tunnel.capability() is True
    if stopped:
        assert old.wait(5) == -15
    else:
        assert old.poll() is None


def wait_for(condition) -> None:
    deadline = time.monotonic() + 5
    while not condition() and time.monotonic() < deadline:
        time.sleep(0.005)
    assert condition()


def test_started_tunnel_runs_in_the_background_until_stopped(tunnel, node, monkeypatch):
    ps(monkeypatch, {})
    monkeypatch.setattr(devpreview, "time", time)
    tunnel.start()
    wait_for(lambda: node.frpc_log.exists() and node.frpc_log.read_text().endswith("\n"))
    assert tunnel.capability() is True
    # 用刚写好的配置起：连哪台服务器、用哪个令牌都在里面。
    assert node.frpc_log.read_text() == f"-c {tunnel.settings.frpc_config}\n"
    config = tomllib.loads(tunnel.settings.frpc_config.read_text())
    assert (config["serverAddr"], config["auth"]["token"]) == ("tunnel.dev.example.com", "t")
    process = tunnel.process
    tunnel.stop()
    # 进程不收掉，守护进程重启后它还占着同一批子域名。
    assert process.poll() == -15 and tunnel.capability() is False
    tunnel.thread.join(5)
    assert not tunnel.thread.is_alive()


async def test_running_daemon_keeps_the_tunnel_until_it_stops(node, monkeypatch):
    """守护进程跑起来隧道就在，退出时一起收掉。"""
    script(node.frpc, "#!/bin/sh\nexec sleep 60\n")
    sockets = Path(tempfile.mkdtemp(prefix="cm-", dir="/tmp"))
    monkeypatch.setattr(daemon_module, "choose_socket_dir", lambda *_a: sockets / "run")
    monkeypatch.setattr(daemon_module, "cli_status", lambda *_a, **_k: {"installed": False})
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    raw = {**node.raw, "docker": str(node.base / "no-docker")}
    daemon = make_daemon(node.base / "node", dev_preview=raw)

    async def api(path, body=None, **_kw):
        await asyncio.sleep(0)
        return {"commands": []}

    monkeypatch.setattr(daemon, "api", api)
    running = asyncio.create_task(daemon.run())
    process = None
    try:
        async with asyncio.timeout(5):
            while not daemon.dev_preview.capability():  # noqa: ASYNC110 隧道在线程里起
                await asyncio.sleep(0.005)
        process = daemon.dev_preview.process
    finally:
        daemon.stopping.set()
        await asyncio.wait_for(running, 10)
        daemon.lock_file.close()
        shutil.rmtree(sockets, ignore_errors=True)
    assert process.poll() == -15


class Rounds:
    """代替停止信号：每次等待都把时钟拨过去，等够 `count` 次就当作要停。"""

    def __init__(self, clock: Clock, count: int) -> None:
        self.clock, self.count = clock, count
        self.waits: list[float] = []

    def is_set(self) -> bool:
        return len(self.waits) >= self.count

    def set(self) -> None:
        self.count = 0

    def wait(self, seconds: float) -> None:
        self.waits.append(seconds)
        self.clock.now += seconds


def test_failing_tunnel_is_retried_with_growing_waits(tunnel, node, monkeypatch):
    ps(monkeypatch, {})
    outcomes = [False] * 8 + [True, False, False]
    attempts = iter(outcomes)

    def install(_settings):
        if not next(attempts):
            raise PreviewError("frpc 下载内容校验不符")
        return node.frpc

    monkeypatch.setattr(devpreview, "install_frpc", install)
    # 起来就退出：每一轮都要重新起。
    monkeypatch.setattr(devpreview.subprocess, "Popen", lambda *_a, **_k: NS(pid=1, poll=lambda: 1))
    tunnel.stopping = Rounds(node.clock, len(outcomes))
    tunnel.loop()
    # 翻倍到 10 分钟封顶；成功一次之后从头算。
    assert tunnel.stopping.waits == [10, 20, 40, 80, 160, 320, 600, 600, 10, 10, 20]


def test_reclaim_runs_every_half_hour_and_survives_a_failure(tunnel, node, monkeypatch):
    """worktree 已删的预览由守护进程回收；第一次没删成，半小时后再来，隧道不受影响。"""
    node.register("gone", last_up=1)
    downs: list[tuple[float, str]] = []

    def run(cmd, **_kw):
        downs.append((node.clock.elapsed, " ".join(cmd[1:])))
        if len(downs) == 1:
            raise OSError("disk")
        return ""

    monkeypatch.setattr(devpreview, "run", run)
    monkeypatch.setattr(
        devpreview.subprocess, "Popen", lambda *_a, **_k: NS(pid=1, poll=lambda: None)
    )
    tunnel.stopping = Rounds(node.clock, 200)
    tunnel.loop()
    down = "compose -p gone down --remove-orphans -v --rmi local"
    assert [item for item in downs if "compose" in item[1]] == [(0, down), (1800, down)]
    assert node.previews() == {}
    assert len(tunnel.stopping.waits) == 200 and tunnel.capability() is True
    tunnel.process = None
