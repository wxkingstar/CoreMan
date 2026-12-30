"""`coreman-files`：员工把要留的文件存进平台对象存储、按名字取回（守护进程写进 cli-bin）。

命令用节点的实例令牌向平台要预签名地址，文件直接在节点和对象存储之间传，存储凭据不到节点。
是哪位员工由守护进程写进环境的 COREMAN_WORKSPACE、COREMAN_PROVIDER 决定（见 scratch.turn_env）。

- 目录打成不压缩的 tar 再传；凭据名的文件（.env、密钥等）单独存时拒绝，在目录里的跳过并列出来。
- 断了再执行同一条命令就接着传、接着下，已经传到的分片不重传。
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import io
import json
import os
import shutil
import sys
import tarfile
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path, PurePosixPath

import requests

from . import scratch
from .archive import PART_ATTEMPTS, PART_SIZE, human
from .workspace import secret_name

FILES_API = "/api/infra/workspace-files"
PARTS_API = "/api/infra/workspace-archives"
KEEP = ("30d", "180d", "forever")
WORKERS = 4
CHUNK = 1024 * 1024

GUIDE = """# coreman-files

Stores files you want to keep in platform storage, outside the working directory, and brings
them back on any machine.

    coreman-files put <path>... [--name NAME] [--keep 30d|180d|forever]
    coreman-files get <name> [--to PATH]
    coreman-files list [PREFIX]
    coreman-files link <name>
    coreman-files keep <name> 30d|180d|forever
    coreman-files rm <name>

What goes where:

| File | Where |
|---|---|
| Source code, rule documents, small scripts and configuration you maintain | working directory |
| Downloads, intermediate files, throwaway scripts | `$TMPDIR`, nothing else to do |
| Images, video, reports, datasets, logs needed later | `$TMPDIR`, then `coreman-files put` |
| Only the finished file attached to your reply | `outputs/` in the working directory |
| Files the project itself reads or tracks in Git | the project |
| Secrets, `.env` files, keys | never; they are refused |

- Names: a file under `$TMPDIR` or the working directory is stored under its path relative to
  that directory. Use `--name <topic or task>/<file>` when that is not meaningful later. Storing
  the same name again adds a new version; `get` returns the newest.
- Keep: `30d` (default) for evidence and working material, `180d` for finished deliverables and
  design sources, `forever` only for material people keep reusing.
- Directories are stored as one archive. Store what you would fetch together as one directory.
- Large transfers resume: when one is interrupted, run the same command again.
- `link` prints a download link that works without signing in for up to 30 days. Give it only to
  people who may see the file.
- After `put` succeeds you can delete the local copy. Note the stored name wherever the next
  step will look for it (the task, a rule document, your reply).
- Local tools (ffmpeg, browsers, Python) need a local path: `get` the file, work on it in
  `$TMPDIR`, `put` the result.
"""


class FilesError(Exception):
    """给员工看的失败原因。"""


class Client:
    def __init__(self, config: dict, data_dir: Path, workspace: str, provider: str) -> None:
        backend = (config.get("backends") or {}).get(provider)
        if not workspace or not backend:
            raise FilesError("run this inside a conversation turn: the employee is unknown here")
        self.workspace, self.data_dir = workspace, data_dir
        self.relay = backend["relay_id"]
        self.token = hmac.new(
            config["node_token"].encode(), provider.encode(), hashlib.sha256
        ).hexdigest()
        self.api = config["api_url"].rstrip("/")
        root = Path(workspace)
        self.root = (
            root if root.is_absolute() else Path(config["workspace_root"]) / root
        ).resolve()
        self.scratch = scratch.directory(data_dir, self.root)
        self.verify: str | bool = True
        trust = data_dir / "trust.pem"
        if trust.is_file():
            self.verify = str(trust)
        proxy = config.get("control_proxy")
        self.proxies = {"http": proxy, "https": proxy} if proxy else {}

    def session(self) -> requests.Session:
        http = requests.Session()
        http.trust_env = False
        http.verify = self.verify
        http.proxies.update(self.proxies)
        return http

    def call(self, path: str, body: dict) -> dict:
        try:
            with self.session() as http:
                response = http.post(
                    self.api + path,
                    json={**body, "server_id": self.relay},
                    headers={"Authorization": "Bearer " + self.token},
                    timeout=60,
                    allow_redirects=False,
                )
        except requests.RequestException as exc:
            raise FilesError(
                f"cannot reach the platform ({type(exc).__name__}); try again"
            ) from None
        if response.status_code == 200:
            return response.json()["data"]
        if response.status_code == 404 and path in (FILES_API + "/begin", FILES_API + "/list"):
            raise FilesError("platform storage is not enabled here; keep the file in outputs/")
        if response.status_code == 404:
            raise FilesError("no stored file with this name, or it has expired")
        if response.status_code == 409:
            raise FilesError("this employee is no longer assigned to this runtime")
        if response.status_code == 422:
            raise FilesError("the name or the file is not accepted")
        raise FilesError(f"platform error (HTTP {response.status_code}); try again later")

    def files(self, action: str, body: dict) -> dict:
        return self.call(f"{FILES_API}/{action}", {**body, "working_dir": self.workspace})

    def send_part(self, identity: str, source: Path, number: int, size: int) -> dict:
        """传一个分片；每次重试都重新要地址。"""
        with open(source, "rb") as handle:
            handle.seek((number - 1) * PART_SIZE)
            chunk = handle.read(size)
        if len(chunk) != size:
            raise FilesError("the file changed while it was being stored; run the command again")
        error = ""
        for attempt in range(PART_ATTEMPTS):
            if attempt:
                time.sleep(2**attempt)
            url = self.call(f"{PARTS_API}/{identity}/part", {"number": number})["url"]
            try:
                with self.session() as http:
                    # 用文件对象才会一小块一小块地发：整段 bytes 一次发完，要赶在连接超时
                    # （10 秒）之内，慢网络上传不完一个分片。
                    response = http.put(
                        url, data=io.BytesIO(chunk), timeout=(10, 600), allow_redirects=False
                    )
            except requests.RequestException as exc:
                error = type(exc).__name__
                continue
            if response.status_code == 200 and response.headers.get("ETag"):
                return {"number": number, "etag": response.headers["ETag"]}
            error = f"HTTP {response.status_code}"
        raise FilesError(f"upload interrupted ({error}); run the same command again to resume")


def digest_of(path: Path) -> tuple[int, str]:
    digest, size = hashlib.sha256(), 0
    with open(path, "rb") as handle:
        while chunk := handle.read(CHUNK):
            digest.update(chunk)
            size += len(chunk)
    return size, digest.hexdigest()


def default_name(client: Client, path: Path) -> str:
    for base in (client.scratch.resolve(), client.root):
        if path != base and path.is_relative_to(base):
            return path.relative_to(base).as_posix()
    return path.name


def pack(source: Path, target: Path) -> list[str]:
    """目录打成 tar，返回跳过的条目（凭据名的、链到目录外面的）。

    同样的内容打出同样的字节，断了能接着传。"""
    skipped: list[str] = []

    def keep(info: tarfile.TarInfo) -> tarfile.TarInfo | None:
        rel = PurePosixPath(info.name).relative_to(source.name).as_posix()
        if rel != "." and secret_name(rel):
            skipped.append(rel)
            return None
        try:
            tarfile.data_filter(info, str(target.parent))
        except tarfile.FilterError:
            skipped.append(rel)
            return None
        return info

    with tarfile.open(target, "w", format=tarfile.PAX_FORMAT) as archive:
        archive.add(str(source), arcname=source.name, filter=keep)
    return skipped


def put(client: Client, raw: str, name: str | None, keep: str) -> None:
    given = Path(raw).expanduser()
    path = given.resolve()
    if not path.exists():
        raise FilesError(f"not found: {raw}")
    if path in (client.root, client.scratch.resolve()):
        raise FilesError("store a file or a subdirectory, not the whole directory")
    name = name or default_name(client, path)
    if secret_name(name) or secret_name(path.name):
        raise FilesError(f"refused, this looks like a credential: {raw}")
    if path.is_file():
        store(client, path, name, "file", keep)
        return
    if not path.is_dir():
        raise FilesError(f"not a file or directory: {raw}")
    client.scratch.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".coreman-files-", dir=client.scratch) as folder:
        packed = Path(folder) / "pack.tar"
        skipped = pack(path, packed)
        store(client, packed, name, "tar", keep)
    if skipped:
        print("skipped (credentials or links): " + ", ".join(skipped[:20]))


def store(client: Client, source: Path, name: str, kind: str, keep: str) -> None:
    size, sha256 = digest_of(source)
    if not size:
        raise FilesError(f"empty file: {name}")
    body = {"path": name, "kind": kind, "size": size, "sha256": sha256, "keep": keep}
    data = client.files("begin", body)
    if data["state"] == "ready":
        print(f"already stored: {name} ({human(size)}), kept until {data['expires_at'][:10]}")
        return
    identity = data["id"]
    count = (size + PART_SIZE - 1) // PART_SIZE
    sizes = {n: min(PART_SIZE, size - (n - 1) * PART_SIZE) for n in range(1, count + 1)}
    parts = {
        p["number"]: {"number": p["number"], "etag": p["etag"]}
        for p in data["parts"]
        if sizes.get(p["number"]) == p["size"]
    }
    if parts:
        print(f"resuming: {len(parts)} of {count} parts already stored")
    missing = [n for n in sizes if n not in parts]
    with ThreadPoolExecutor(WORKERS) as pool:
        futures = [pool.submit(client.send_part, identity, source, n, sizes[n]) for n in missing]
        try:
            for future in futures:
                part = future.result()
                parts[part["number"]] = part
        except BaseException:
            pool.shutdown(wait=False, cancel_futures=True)
            raise
    if digest_of(source) != (size, sha256):
        client.call(f"{PARTS_API}/{identity}/abort", {})
        raise FilesError("the file changed while it was being stored; run the command again")
    done = client.call(
        f"{PARTS_API}/{identity}/complete",
        {"parts": [parts[n] for n in sorted(parts)], "size": size, "sha256": sha256},
    )
    print(f"stored: {name} ({human(size)}), kept until {done['expires_at'][:10]}")


def get(client: Client, name: str, to: str | None) -> None:
    data = client.files("show", {"path": name})
    target = Path(to).expanduser().absolute() if to else client.scratch / name
    if to and target.is_dir():
        target = target / PurePosixPath(name).name
    if os.path.lexists(target):
        if data["kind"] == "file" and target.is_file() and digest_of(target)[1] == data["sha256"]:
            print(target)
            return
        raise FilesError(f"already exists, move it away or use --to: {target}")
    target.parent.mkdir(parents=True, exist_ok=True)
    # 固定长度：带上原名会让很长的名字超过文件系统的上限。
    short = hashlib.sha256(os.fsencode(target.name)).hexdigest()[:12]
    partial = target.with_name(f".{short}.{data['sha256'][:12]}.part")
    download(client, data, partial)
    if data["kind"] == "file":
        os.replace(partial, target)
    else:
        with tempfile.TemporaryDirectory(prefix=".coreman-files-", dir=target.parent) as folder:
            with tarfile.open(partial) as archive:
                archive.extractall(folder, filter="data")
            (inner,) = Path(folder).iterdir()
            inner.rename(target)
        partial.unlink()
    print(target)


def download(client: Client, data: dict, partial: Path) -> None:
    """下到 partial，断过的接着下；内容对不上时删掉重来一次的机会留给下一条命令。"""
    have = partial.stat().st_size if partial.exists() else 0
    if have > data["size"]:
        partial.unlink()
        have = 0
    if have < data["size"]:
        headers = {"Range": f"bytes={have}-"} if have else {}
        try:
            with (
                client.session() as http,
                http.get(data["url"], headers=headers, stream=True, timeout=(10, 120)) as response,
            ):
                if response.status_code not in (200, 206):
                    raise FilesError(f"download failed (HTTP {response.status_code}); try again")
                mode = "ab" if response.status_code == 206 else "wb"
                with open(partial, mode) as handle:
                    for chunk in response.iter_content(CHUNK):
                        handle.write(chunk)
        except requests.RequestException as exc:
            raise FilesError(
                f"download interrupted ({type(exc).__name__}); run the same command to resume"
            ) from None
    if digest_of(partial) != (data["size"], data["sha256"]):
        partial.unlink()
        raise FilesError("the downloaded content does not match; run the command again")


def show_list(client: Client, prefix: str) -> None:
    seen = set()
    for item in client.files("list", {"prefix": prefix})["items"]:
        if item["path"] in seen:
            continue  # 同名的旧版本
        seen.add(item["path"])
        shown = item["path"] + ("/" if item["kind"] == "tar" else "")
        print(
            f"{item['stored_at'][:10]}  until {item['expires_at'][:10]}  "
            f"{human(item['size']):>9}  {shown}"
        )
    if not seen:
        print("no stored files")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="coreman-files", description="Keep files in platform storage"
    )
    parser.add_argument("--config", required=True, help=argparse.SUPPRESS)
    sub = parser.add_subparsers(dest="command", required=True)
    one = sub.add_parser("put", help="store files or directories")
    one.add_argument("paths", nargs="+")
    one.add_argument("--name", help="stored name (one path only)")
    one.add_argument("--keep", choices=KEEP, default=KEEP[0])
    one = sub.add_parser("get", help="bring a stored file back")
    one.add_argument("name")
    one.add_argument("--to", help="target path, default $TMPDIR/<name>")
    one = sub.add_parser("list", help="list stored files")
    one.add_argument("prefix", nargs="?", default="")
    one = sub.add_parser("link", help="print a download link")
    one.add_argument("name")
    one = sub.add_parser("keep", help="change how long a file is kept")
    one.add_argument("name")
    one.add_argument("keep", choices=KEEP)
    one = sub.add_parser("rm", help="delete a stored file")
    one.add_argument("name")
    sub.add_parser("guide", help="what to store where")
    args = parser.parse_args(argv)
    if args.command == "guide":
        print(GUIDE, end="")
        return 0
    config_path = Path(args.config)
    try:
        client = Client(
            json.loads(config_path.read_text()),
            config_path.parent,
            os.environ.get(scratch.WORKSPACE_ENV, ""),
            os.environ.get(scratch.PROVIDER_ENV, ""),
        )
        if args.command == "put":
            if args.name and len(args.paths) > 1:
                raise FilesError("--name takes one path")
            for path in args.paths:
                put(client, path, args.name, args.keep)
        elif args.command == "get":
            get(client, args.name, args.to)
        elif args.command == "list":
            show_list(client, args.prefix)
        elif args.command == "link":
            print(client.files("show", {"path": args.name})["url"])
        elif args.command == "keep":
            data = client.files("keep", {"path": args.name, "keep": args.keep})
            print(f"{args.name}: kept until {data['expires_at'][:10]}")
        else:
            client.files("remove", {"path": args.name})
            print(f"deleted: {args.name}")
    except FilesError as exc:
        print(f"failed: {exc}", file=sys.stderr)
        return 1
    except (OSError, shutil.Error, tarfile.TarError) as exc:
        print(f"failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    return 0


def command_script(config_path: Path, release: Path) -> str:
    """守护进程写进 cli-bin 的 coreman-files。"""
    import shlex

    loader = (
        'import sys; sys.argv[0] = "coreman-files"; sys.path.insert(0, sys.argv.pop(1)); '
        "from runtime_daemon.files import main; raise SystemExit(main())"
    )
    command = [str(release / ".venv/bin/python"), "-I", "-c", loader, str(release)]
    command += ["--config", str(config_path)]
    return (
        "#!/bin/sh\n# CoreMan 员工文件存取命令，由守护进程生成，请勿手工修改。\n"
        "exec " + " ".join(shlex.quote(part) for part in command) + ' "$@"\n'
    )
