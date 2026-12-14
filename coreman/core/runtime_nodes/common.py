"""运行时节点管理端与节点协议端共用的校验与令牌摘要。"""

from __future__ import annotations

import hashlib
import ipaddress
import re
from pathlib import PurePosixPath
from typing import Literal

from cryptography import x509

Backend = Literal["claude", "codex", "opencode", "antigravity"]
# 节点上的 AI 后端（CLI）。provider 与 CLI 命令同名（Antigravity 的命令是 agy），驱动在
# drivers/cmd/relay-<provider>。
# 放在这个不依赖其它模块的文件里：transport 也要用，从 relay 导入会循环导入。
BACKENDS: tuple[Backend, ...] = ("claude", "codex", "opencode", "antigravity")

MAX_CA_PEM_BYTES = 64 * 1024
_PEM_BLOCK = re.compile(r"-----BEGIN ([A-Z0-9 ]+)-----(.*?)-----END \1-----", re.S)

# 节点协议版本。2：领取命令支持长轮询、响应帧可批量回传、心跳上报节点并发。
# 节点在注册与心跳里上报自己的版本，管理端在响应里返回自己的版本，双方都按低者行事。
PROTOCOL_VERSION = 2


def ipv4_only(value: object) -> str | None:
    """节点地址只记、只显示 IPv4：节点经 IPv6 连上来时地址没有参考意义，返回 None。
    IPv4 映射的 IPv6（::ffff:a.b.c.d）还原成 IPv4。"""
    if not value:
        return None
    try:
        ip = ipaddress.ip_address(str(value).split("/", 1)[0])
    except ValueError:
        return None
    if isinstance(ip, ipaddress.IPv6Address):
        return str(ip.ipv4_mapped) if ip.ipv4_mapped else None
    return str(ip)


def token_digest(token: str) -> str:
    """安装链接与节点凭证只以 SHA-256 摘要落库。"""
    return hashlib.sha256(token.encode()).hexdigest()


def absolute_root(value: str) -> str:
    """项目主目录：无上级跳转、无控制字符的绝对路径，且不能是系统根目录。"""
    if (
        not value.startswith("/")
        or value.startswith("//")
        or ".." in value.split("/")
        or any(ord(c) < 32 for c in value)
        or "\x7f" in value
    ):
        raise ValueError("项目主目录必须是无上级跳转的绝对路径")
    result = str(PurePosixPath(value))
    if result == "/":
        raise ValueError("不能以系统根目录作为项目主目录")
    return result


def install_root(value: str) -> str:
    """安装链接上的项目主目录：绝对路径，或在目标机器上按运行用户展开的 ``~/相对路径``。"""
    if value.startswith("~/"):
        parts = [p for p in value[2:].split("/") if p]
        if not parts or ".." in parts or any(ord(c) < 32 for c in value) or "\x7f" in value:
            raise ValueError("项目主目录必须是无上级跳转的绝对路径，或以 ~/ 开头的相对路径")
        return "~/" + "/".join(parts)
    return absolute_root(value)


def root_matches(link_root: str, node_root: str) -> bool:
    """注册时核对：节点上报的绝对路径是否就是安装链接上的主目录（``~/`` 已展开）。"""
    if not link_root.startswith("~/"):
        return node_root == link_root
    if not node_root.startswith("/"):
        return False
    tail = PurePosixPath(link_root[2:]).parts
    parts = PurePosixPath(node_root).parts
    # 前面至少还得有一级主目录：`~/CoreMan` 不能对上 `/CoreMan`。
    return len(parts) > len(tail) + 1 and parts[-len(tail) :] == tail


def validate_ca_pem(value: str) -> str:
    """安装链接里的私有 CA：只接受一个或多个 PEM 证书，≤64 KB，不能夹带私钥或其它内容。"""
    text = value.replace("\r\n", "\n").strip()
    if not text:
        return ""
    if len(text.encode()) > MAX_CA_PEM_BYTES:
        raise ValueError("私有 CA 证书不能超过 64 KB")
    blocks = _PEM_BLOCK.findall(text)
    if (
        not blocks
        or any(label != "CERTIFICATE" for label, _ in blocks)
        or _PEM_BLOCK.sub("", text).strip()
    ):
        raise ValueError("私有 CA 需要 PEM 格式的 CERTIFICATE，不能包含私钥或其它内容")
    try:
        certificates = x509.load_pem_x509_certificates(text.encode())
    except ValueError as exc:
        raise ValueError("私有 CA 证书无法解析") from exc
    if len(certificates) != len(blocks):
        raise ValueError("私有 CA 证书无法解析")
    return text + "\n"
