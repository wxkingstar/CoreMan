"""拉技能仓库用真的 git 走一遍：参数、令牌、浅克隆和几项安全限制，看服务端收到的和磁盘上留下的。"""

from __future__ import annotations

import base64
import gzip
import io
import json
import os
import shlex
import shutil
import ssl
import subprocess
import tarfile
import threading
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from coreman.core.knowledge import catalog_sync
from coreman.core.knowledge.catalog_sync import CatalogAccessError, clone_repository, fetch_catalog
from coreman.core.knowledge.local_install import fetch_skill

HOST = "git.example.com"
URL = f"https://{HOST}/group/skills.git"
TOKEN, USERNAME = "synthetic-source-token", "demo-user"
UNREADABLE = "无法读取技能仓库"


def git(*args: str, cwd: Path) -> str:
    """用例自己用的 git：不受开发机的全局配置、代理和外层仓库影响。"""
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("GIT_") and "proxy" not in key.lower()
    }
    done = subprocess.run(
        ["git", "-c", "user.name=demo", "-c", "user.email=demo@example.com", *args],
        cwd=cwd,
        env={**env, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"},
        check=True,
        capture_output=True,
        text=True,
    )
    return done.stdout.strip()


def certificate(directory: Path) -> tuple[Path, Path]:
    """给 git.example.com 签一张只在这个用例里受信任的证书。返回（证书，证书加私钥）。"""
    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, HOST)])
    now = datetime.now(UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=30))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(HOST)]), critical=False)
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    public = cert.public_bytes(serialization.Encoding.PEM)
    private = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    trusted, chain = directory / "ca.pem", directory / "server.pem"
    trusted.write_bytes(public)
    chain.write_bytes(public + private)
    return trusted, chain


class GitHost(ThreadingHTTPServer):
    """git.example.com 的替身：git 经 CONNECT 连进来，在里面做 TLS，再按 git 的 HTTP 协议应答。"""

    daemon_threads = True

    def __init__(self, repository: Path, chain: Path) -> None:
        super().__init__(("127.0.0.1", 0), GitHandler)
        self.repository = repository
        self.git = str(shutil.which("git"))
        self.tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.tls.load_cert_chain(chain)
        # 要求的 Basic 凭证；空表示公开仓库。
        self.credential = ""
        # 收到的请求路径与认证头。
        self.seen: list[tuple[str, str | None]] = []
        self.silent = threading.Event()
        self.closing = threading.Event()

    def handle_error(self, request: Any, client_address: Any) -> None:
        """git 主动断开（被杀、拒绝重定向）是正常情况，不往测试输出里打栈。"""


class GitHandler(BaseHTTPRequestHandler):
    server: GitHost
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return None

    def do_CONNECT(self) -> None:  # noqa: N802
        assert self.path == f"{HOST}:443"
        self.wfile.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
        self.connection = self.server.tls.wrap_socket(self.connection, server_side=True)
        self.rfile = self.connection.makefile("rb")
        self.wfile = self.connection.makefile("wb", 0)  # type: ignore[assignment]
        self.close_connection = False

    def reply(self, status: int, body: bytes = b"", **headers: str) -> None:
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name.replace("_", "-"), value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def upload_pack(self, *args: str, stdin: bytes = b"") -> bytes:
        return subprocess.run(
            [self.server.git, "upload-pack", "--stateless-rpc", *args, str(self.server.repository)],
            input=stdin,
            capture_output=True,
            check=True,
        ).stdout

    def refused(self) -> bool:
        self.server.seen.append((self.path, self.headers.get("Authorization")))
        if self.server.silent.is_set():
            self.server.closing.wait(30)
            self.close_connection = True
            return True
        expected = self.server.credential
        if expected and self.headers.get("Authorization") != f"Basic {expected}":
            self.reply(401, b"HTTP Basic: Access denied", WWW_Authenticate='Basic realm="git"')
            return True
        return False

    def do_GET(self) -> None:  # noqa: N802
        if self.refused():
            return
        if self.path.startswith("/group/moved.git/"):
            target = self.path.replace("/group/moved.git/", "/group/skills.git/")
            self.reply(302, Location=f"https://{HOST}{target}")
            return
        assert self.path == "/group/skills.git/info/refs?service=git-upload-pack"
        self.reply(
            200,
            b"001e# service=git-upload-pack\n0000" + self.upload_pack("--advertise-refs"),
            Content_Type="application/x-git-upload-pack-advertisement",
        )

    def do_POST(self) -> None:  # noqa: N802
        body = self.rfile.read(int(self.headers["Content-Length"]))
        if self.refused():
            return
        if self.headers.get("Content-Encoding") == "gzip":
            body = gzip.decompress(body)
        self.reply(
            200, self.upload_pack(stdin=body), Content_Type="application/x-git-upload-pack-result"
        )


class Machine:
    """服务端这台机器：PATH 上的 git 是真 git 加几条本机配置（到替身的路由、受信任的证书）。"""

    def __init__(self, directory: Path, host: GitHost, trusted: Path) -> None:
        self.directory, self.host = directory, host
        self.config = {
            "http.proxy": f"http://127.0.0.1:{host.server_port}",
            "http.sslCAInfo": str(trusted),
        }
        self.bin = directory / "bin"
        self.bin.mkdir()
        self.install()

    def install(self) -> None:
        options = [part for item in self.config.items() for part in ("-c", "=".join(item))]
        script = self.bin / "git"
        script.write_text(f'#!/bin/sh\nexec {shlex.join([self.host.git, *options])} "$@"\n')
        script.chmod(0o755)

    def configure(self, **values: str) -> None:
        self.config.update(values)
        self.install()


@pytest.fixture
def repository(tmp_path: Path) -> Path:
    """两次提交的技能仓库：一份插件清单、两个技能、根目录一个说明文件。"""
    work = tmp_path / "work"
    for name in ("query", "report"):
        skill = work / "plugins" / name
        (skill / ".claude-plugin").mkdir(parents=True)
        (skill / ".claude-plugin/plugin.json").write_text(
            json.dumps({"name": name, "description": f"{name} skill", "version": "1.0"})
        )
        (skill / "skills" / name / "scripts").mkdir(parents=True)
        (skill / "skills" / name / "SKILL.md").write_text(f"---\nname: {name}\n---\n")
        (skill / "skills" / name / "scripts/run.sh").write_text(f"echo {name}\n")
    (work / ".claude-plugin").mkdir()
    (work / ".claude-plugin/marketplace.json").write_text(
        json.dumps(
            {
                "plugins": [
                    {"name": name, "source": f"./plugins/{name}"} for name in ("query", "report")
                ]
            }
        )
    )
    git("init", "-q", "-b", "main", cwd=work)
    for message in ("first", "second"):
        (work / "README.md").write_text(f"{message}\n")
        git("add", "-A", cwd=work)
        git("commit", "-q", "-m", message, cwd=work)
    bare = tmp_path / "skills.git"
    git("clone", "-q", "--bare", str(work), str(bare), cwd=tmp_path)
    return bare


@pytest.fixture
def machine(tmp_path: Path, repository: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Machine]:
    trusted, chain = certificate(tmp_path)
    host = GitHost(repository, chain)
    thread = threading.Thread(target=host.serve_forever, kwargs={"poll_interval": 0.01})
    thread.start()
    local = Machine(tmp_path, host, trusted)
    monkeypatch.setenv("PATH", f"{local.bin}{os.pathsep}{os.environ['PATH']}")
    try:
        yield local
    finally:
        host.closing.set()
        host.shutdown()
        thread.join()
        host.server_close()


def test_clone_lands_in_the_target_directory_without_history(
    machine: Machine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 运行服务的用户自己配过 git：地址改写、仓库模板都不该影响这里。
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / ".gitconfig").write_text(
        f'[url "https://other.example.com/"]\n\tinsteadOf = https://{HOST}/\n'
    )
    (tmp_path / "template/hooks").mkdir(parents=True)
    machine.configure(**{"init.templateDir": str(tmp_path / "template")})
    target = tmp_path / "repo"
    clone_repository(URL, target)
    assert (target / "README.md").read_text() == "second\n"
    assert (target / "plugins/query/skills/query/SKILL.md").is_file()
    assert git("rev-list", "--count", "HEAD", cwd=target) == "1"
    assert not (target / ".git/hooks").exists()


@pytest.mark.parametrize(("username", "sent"), [(None, "oauth2"), (USERNAME, USERNAME)])
def test_private_repository_is_read_with_the_source_token(
    machine: Machine, username: str | None, sent: str
) -> None:
    machine.host.credential = base64.b64encode(f"{sent}:{TOKEN}".encode()).decode()
    # 来源登记成 ssh 写法的，有令牌时改走 HTTPS。
    entries = fetch_catalog(f"git@{HOST}:group/skills.git", TOKEN, username)
    assert [(entry["name"], entry["version"]) for entry in entries] == [
        ("query", "1.0"),
        ("report", "1.0"),
    ]
    assert {header for _, header in machine.host.seen} == {f"Basic {machine.host.credential}"}


def test_rejected_token_is_explained(machine: Machine) -> None:
    machine.host.credential = base64.b64encode(b"oauth2:another-token").decode()
    with pytest.raises(CatalogAccessError) as caught:
        fetch_catalog(URL, TOKEN)
    assert "认证失败" in str(caught.value) and TOKEN not in str(caught.value)


def test_fetch_skill_packs_only_that_skill(machine: Machine) -> None:
    machine.host.credential = base64.b64encode(f"{USERNAME}:{TOKEN}".encode()).decode()
    archive = fetch_skill(URL, "Report", TOKEN, USERNAME)
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        files = {member.name for member in tar.getmembers() if member.isfile()}
        manifest = tar.extractfile("SKILL.md")
        assert manifest is not None and manifest.read() == b"---\nname: report\n---\n"
    assert files == {"SKILL.md", "scripts/run.sh"}
    with pytest.raises(LookupError):
        fetch_skill(URL, "missing", TOKEN, USERNAME)


def test_hooks_configured_on_the_machine_do_not_run(machine: Machine, tmp_path: Path) -> None:
    hooks, marker = tmp_path / "hooks", tmp_path / "hook-ran"
    hooks.mkdir()
    (hooks / "post-checkout").write_text(f"#!/bin/sh\ntouch {shlex.quote(str(marker))}\n")
    (hooks / "post-checkout").chmod(0o755)
    machine.configure(**{"core.hooksPath": str(hooks)})
    clone_repository(URL, tmp_path / "repo")
    assert (tmp_path / "repo/README.md").is_file() and not marker.exists()
    # 对照：同一台机器上不加限制地克隆，这个 hook 会跑。
    git("clone", "-q", URL, "plain", cwd=tmp_path)
    assert marker.exists()


def test_redirects_and_local_paths_are_refused(
    machine: Machine, repository: Path, tmp_path: Path
) -> None:
    with pytest.raises(ValueError, match=UNREADABLE):
        clone_repository(f"https://{HOST}/group/moved.git", tmp_path / "moved")
    assert [path.split("?")[0] for path, _ in machine.host.seen] == ["/group/moved.git/info/refs"]
    # 本机配置把地址改写到磁盘上的仓库：file 协议不开放，读不到。
    machine.configure(**{f"url.{repository.as_uri()}.insteadOf": URL})
    with pytest.raises(ValueError, match=UNREADABLE):
        clone_repository(URL, tmp_path / "local")
    # 改写成「运行一条命令来取仓库」的地址：本机放开了这种协议，这里也不用。
    marker = tmp_path / "command-ran"
    command = f"ext::touch {marker}"
    machine.config.pop(f"url.{repository.as_uri()}.insteadOf")
    machine.configure(**{"protocol.ext.allow": "always", f"url.{command}.insteadOf": URL})
    with pytest.raises(ValueError, match=UNREADABLE):
        clone_repository(URL, tmp_path / "command")
    assert not marker.exists()
    assert not (tmp_path / "moved").exists() and not (tmp_path / "local").exists()


def test_server_that_never_answers_is_given_up(
    machine: Machine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    machine.host.silent.set()
    run = subprocess.run

    def impatient(cmd: list[str], **kwargs: Any) -> Any:
        # 产品的时限是分钟级的，这里只把它缩短，照样由它自己的 timeout 停下。
        assert 0 < kwargs["timeout"] <= 600
        return run(cmd, **{**kwargs, "timeout": 0.3})

    monkeypatch.setattr(catalog_sync.subprocess, "run", impatient)
    with pytest.raises(ValueError, match=UNREADABLE):
        clone_repository(URL, tmp_path / "repo")
