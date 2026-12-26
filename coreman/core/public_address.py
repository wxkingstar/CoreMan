"""平台的访问地址（`PUBLIC_BASE_URL`）是不是会让令牌明文经过公网。"""

from __future__ import annotations

import ipaddress
from urllib.parse import urlsplit

# 只在本机或内网解析的名字；不带点的主机名（Compose 服务名、内网主机名）同样算内网。
_PRIVATE_SUFFIXES = (".localhost", ".local", ".internal", ".lan", ".home.arpa")


def public_http(url: str) -> bool:
    """http 且主机不在本机或内网：按名字判断，不解析 DNS，带点的普通域名一律当公网。"""
    parts = urlsplit(url)
    if parts.scheme != "http":
        return False
    host = (parts.hostname or "").rstrip(".")
    try:
        return ipaddress.ip_address(host).is_global
    except ValueError:
        return "." in host and not host.endswith(_PRIVATE_SUFFIXES)
