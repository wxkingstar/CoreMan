"""Bounded workspace endpoint for the private file gateway. No URLs or SSO credentials."""

from __future__ import annotations

import base64
import os
import secrets
import threading
import time
from contextlib import ExitStack
from pathlib import Path

from .workspace import NOFOLLOW_DIR, forbidden, hash_fd, open_dirs_at, open_regular_at

LIMIT = 200 << 20
BLOCK = 1 << 20
# 送出工作区时，除 workspace.secret_name 之外再拦下的名字：密钥、证书容器、密码库和没下载完的文件。
# 和 Looply Browser 送出文件的规则一致。取进工作区只看 forbidden。
SEND_DENIED = tuple(
    ".p8 .pk8 .ppk .jks .keystore .kdbx .keychain .keychain-db .ovpn .env"
    " .crdownload .part .partial .download .opdownload .tmp".split()
)
SSH_KEYS = {"id_dsa", "id_ecdsa", "id_ecdsa_sk", "id_ed25519_sk"}


def _sendable(name):
    name = name.lower()
    return not name.endswith(SEND_DENIED) and name not in SSH_KEYS


def _private_key(fd):
    head = os.pread(fd, 256, 0).removeprefix(b"\xef\xbb\xbf").lstrip()
    line = head.split(b"\n", 1)[0]
    return line.startswith(b"-----BEGIN ") and b"PRIVATE KEY" in line


def _version(info):
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]


class Files:
    """Only append to the descriptor we created, never re-open a path for writing."""

    def __init__(self):
        self.lock = threading.Lock()
        self.pending = {}

    def _drop(self, key):
        part = self.pending.pop(key)
        try:
            os.unlink(part["temporary"], dir_fd=part["parent"])
        except FileNotFoundError:
            pass
        finally:
            os.close(part["fd"])
            os.close(part["parent"])

    def sweep(self):
        with self.lock:
            for key, part in list(self.pending.items()):
                if time.monotonic() >= part["expires"]:
                    self._drop(key)

    def run(self, root: Path, data: dict) -> dict:
        name = data["path"]
        parts = name.split("/")
        if (
            not name
            or "\\" in name
            or ":" in name
            or not name.isprintable()
            or forbidden(name)
            or any(not p or p.startswith(".") for p in parts)
        ):
            raise ValueError("invalid_path")
        action = data["action"]
        if action in {"inspect", "read"} and not _sendable(parts[-1]):
            raise ValueError("invalid_path")
        with ExitStack() as stack:
            top = os.open(root, NOFOLLOW_DIR)
            stack.callback(os.close, top)
            parent = open_dirs_at(top, parts[:-1])
            stack.callback(os.close, parent)
            if os.fstat(top).st_dev != os.fstat(parent).st_dev:
                raise ValueError("mount_changed")
            leaf = parts[-1]
            if action in {"inspect", "read"}:
                fd, info = open_regular_at(parent, leaf)
                stack.callback(os.close, fd)
                if (
                    info.st_nlink != 1
                    or info.st_size > LIMIT
                    or info.st_dev != os.fstat(top).st_dev
                    or info.st_mode & 0o111
                    or _private_key(fd)
                ):
                    raise ValueError("file_denied")
                version = _version(info)
                if action == "inspect":
                    sha = hash_fd(fd, info.st_size)
                    if _version(os.fstat(fd)) != version:
                        raise ValueError("source_changed")
                    return {"size": info.st_size, "sha256": sha, "version": version}
                if (
                    version != data["version"]
                    or not 0 < data["length"] <= BLOCK
                    or not 0 <= data["offset"] <= info.st_size - data["length"]
                ):
                    raise ValueError("source_changed")
                raw = os.pread(fd, data["length"], data["offset"])
                if _version(os.fstat(fd)) != version or len(raw) != data["length"]:
                    raise ValueError("source_changed")
                return {"data": base64.b64encode(raw).decode()}
            if action in {"check", "start"}:
                try:
                    os.stat(leaf, dir_fd=parent, follow_symlinks=False)
                except FileNotFoundError:
                    pass
                else:
                    raise FileExistsError()
                if action == "check":
                    return {}
            key = (root, name, data["transfer_id"])
            with self.lock:
                if action == "start":
                    size = data["size"]
                    if not 0 <= size <= LIMIT or key in self.pending or len(self.pending) >= 32:
                        raise ValueError("transfer_limit")
                    temporary = ".coreman-file-" + secrets.token_hex(20)
                    fd = os.open(
                        temporary,
                        os.O_CREAT | os.O_EXCL | os.O_RDWR | os.O_NOFOLLOW,
                        0o600,
                        dir_fd=parent,
                    )
                    self.pending[key] = dict(
                        fd=fd,
                        parent=os.dup(parent),
                        temporary=temporary,
                        size=size,
                        offset=0,
                        expires=time.monotonic() + 3600,
                    )
                    return {}
                if action == "abort":
                    if key in self.pending:
                        self._drop(key)
                    return {}
                part = self.pending[key]
                fd = part["fd"]
                try:
                    if not os.path.samestat(os.fstat(parent), os.fstat(part["parent"])):
                        raise ValueError("directory_changed")
                    if action == "write":
                        block = base64.b64decode(data["data"], validate=True)
                        if (
                            data["offset"] != part["offset"]
                            or not 0 < len(block) <= BLOCK
                            or part["offset"] + len(block) > part["size"]
                            or os.fstat(fd).st_nlink != 1
                        ):
                            raise ValueError("invalid_part")
                        if os.write(fd, block) != len(block):
                            raise OSError("short_write")
                        part["offset"] += len(block)
                        return {}
                    if action != "finish" or part["offset"] != part["size"]:
                        raise ValueError("incomplete")
                    os.fsync(fd)
                    os.lseek(fd, 0, os.SEEK_SET)
                    if hash_fd(fd, part["size"]) != data["sha256"]:
                        raise ValueError("checksum_mismatch")
                    info = os.fstat(fd)
                    saved = os.stat(part["temporary"], dir_fd=parent, follow_symlinks=False)
                    if info.st_nlink != 1 or not os.path.samestat(info, saved):
                        raise ValueError("file_changed")
                    os.link(
                        part["temporary"],
                        leaf,
                        src_dir_fd=parent,
                        dst_dir_fd=parent,
                        follow_symlinks=False,
                    )
                    if not os.path.samestat(
                        info, os.stat(leaf, dir_fd=parent, follow_symlinks=False)
                    ):
                        raise ValueError("file_changed")
                except BaseException:
                    self._drop(key)
                    raise
                self._drop(key)
                return {}
