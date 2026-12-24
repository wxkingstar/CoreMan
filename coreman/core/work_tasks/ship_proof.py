"""平台替人合并、发布时带给发布服务的证明：他本人已经在卡片上点过同意，不用再到那边确认一遍。

只在平台自己的后台进程里签（`WORK_TASK_SHIP_KEY`，和发布服务共用），AI 员工和运行时节点拿不到
密钥。签名把这次用的令牌也算进去，换一枚令牌就验不过。发布服务要逐项核对和这次要做的一样，见
`docs/features/system-mcp.md`。
"""

from __future__ import annotations

import base64
import hmac
import json
from typing import Any

HEADER = "X-CoreMan-Approval"


def sign(key: str, token: str, agreed: dict[str, Any]) -> str:
    """`v1.<内容 JSON 的 base64url>.<HMAC-SHA256>`；`token` 是同一个请求里的令牌。"""
    raw = json.dumps(agreed, separators=(",", ":")).encode()
    body = base64.urlsafe_b64encode(raw).rstrip(b"=").decode()
    mac = hmac.digest(key.encode(), f"cm-approval-v1:{body}:{token}".encode(), "sha256").hex()
    return f"v1.{body}.{mac}"
