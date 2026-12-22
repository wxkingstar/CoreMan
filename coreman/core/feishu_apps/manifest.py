"""CoreMan 飞书应用权限清单：扫码创建时一次申请，之后由 CoreMan 在内部收窄。

平台底座模板（智能体应用配置清单）已含收发消息、卡片、表情回复、群信息、文档评论与
应用自管理等权限；这里只列 CoreMan 在底座之上还需要的部分。清单只能增量叠加，平台
不校验名称，不存在的权限点会被确认页忽略。

用户身份权限按「连接飞书」全部档位的上限申请：应用侧一次开通，个人授权时由
`feishu_personal.permissions.select_scopes` 按本人选择的档位收窄，发送等高风险操作
还要经过服务端独立校验。新增个人工具需要的权限时加在这里，已创建的应用在后台
「补齐权限」重新扫码即可生效。
"""

from __future__ import annotations

import base64
import gzip
import json
from typing import Any

from coreman.core.feishu_personal import endpoints as personal_endpoints
from coreman.core.feishu_personal import permissions
from coreman.core.feishu_personal import service as personal_service

# 应用身份：员工身份识别（user_id 是卡片归属与身份校验的依据）、通讯录姓名，
# 后台管理应用基础信息、能力、可用范围与发布版本，以及群里只读文档。
TENANT_SCOPES: tuple[str, ...] = (
    "contact:user.employee_id:readonly",
    "contact:user.base:readonly",
    "im:message:send_as_bot",
    "im:message:readonly",
    "im:message.p2p_msg:readonly",
    "im:message.group_at_msg:readonly",
    "im:message.group_at_msg.include_bot:readonly",
    "im:message.reactions:write_only",
    # 私聊里「新会话」分割线并清屏（系统消息）；没有这个权限时重置回执退回文字。
    "im:message:send_sys_msg",
    # 私聊里按提问人是手机还是电脑调整排版（消息事件里的 user_agent）。
    "im:user_agent:read",
    # 长任务与待确认事项的消息流卡片、私聊长任务做完临时置顶（gateway_feishu/feed.py）。
    "im:app_feed_card:write",
    "im:datasync.feed_card.time_sensitive:write",
    "im:resource",
    "im:chat:read",
    # 机器人协作确认成员是否在群里。
    "im:chat.members:read",
    "cardkit:card:write",
    "application:bot.basic_info:read",
    "application:application:self_manage",
    "application:application:patch",
    "application:bot.menu:write",
    "application:app_slash_command:read",
    "application:app_slash_command:write",
    # 群里读文档（见 feishu_docs）：先查本群是不是协作者、链接分享是否对本群开放，再只读正文。
    "docs:permission.member:retrieve",
    "docs:permission.setting:read",
    "docx:document:readonly",
    "wiki:wiki:readonly",
    "sheets:spreadsheet:readonly",
    "bitable:app:readonly",
    # 多维表格仪表盘的图表块与算好的数据。
    "base:dashboard:read",
)

# 群聊旁听：接收群里所有用户和其他机器人的消息（高级权限，需企业管理员审核）。新建应用时
# 都申请；已有的应用只有开启旁听的才算缺失，其余机器人不打扰管理员。
OBSERVE_SCOPES: tuple[str, ...] = ("im:message.group_msg.include_bot:read",)

# 读群里的历史消息（含进群之前的）和别人没 @ 它的消息：被 @ 时补上文、引用、重读卡片都靠它，
# 上面那项不顶用。和旁听权限一起申请，但缺了不影响旁听，不并进 OBSERVE_SCOPES（开启旁听的前提）。
GROUP_HISTORY_SCOPES: tuple[str, ...] = ("im:message.group_msg",)

# 在 CoreMan 里管理可用范围：读线上实际名单、增量增删（企业管理员权限，需审核）。这组权限还能
# 读改企业内其他应用的可用范围，所以只在管理员要在 CoreMan 管可用范围时按需申请，不进默认清单。
VISIBILITY_SCOPES: tuple[str, ...] = ("admin:app.info:readonly", "admin:app.visibility")

# 个人助理应用：只接私聊，被拉进群时把自己移出去。只有带 assistant 能力的应用需要，
# 不进默认清单，普通机器人不申请。bot_access 是收到进群事件的前提：飞书要求
# im:chat:readonly、im:chat、im:chat.members:bot_access 之一，默认清单里的 im:chat:read 不算。
ASSISTANT_SCOPES: tuple[str, ...] = (
    "im:chat.members:bot_access",
    "im:chat.members:write_only",
)

# 机器人之间求助：收到其他机器人 @ 自己的消息、确认双方都在当前群（已含在 TENANT_SCOPES）。
COLLABORATION_SCOPES: tuple[str, ...] = (
    "im:message.group_at_msg.include_bot:readonly",
    "im:chat.members:read",
)

# OAuth 协议层面的授权项：用户授权时随令牌下发，但不会出现在应用的权限列表里。
PROTOCOL_SCOPES = frozenset({"offline_access", "auth:user.id:read"})

# 用户身份：连接飞书全部档位（含第一档的以用户身份发送）。个人工具用到的每个接口各申请一个
# 权限（见 feishu_personal.endpoints），覆盖消息与群、会议妙记、日程、邮件、任务、云文档、
# 通讯录、审批、OKR 和考勤；外加第三档固定申请的消息读取范围。
# 获取会议详情接受 vc:meeting:readonly 或 vc:meeting.meetingevent:read 任一；扫码创建时
# 前者实测未被开通，两者都申请。
USER_SCOPES: tuple[str, ...] = tuple(
    sorted(
        set(personal_service.SCOPES.split())
        | personal_endpoints.manifest_scopes()
        | {"vc:meeting.meetingevent:read"}
    )
)

# 扫码创建智能体时默认配置的斜杠指令，对应 CoreMan 内置命令（飞书以「/指令名」文本发来）。
# connect 等同于私聊发送「连接飞书」。
DEFAULT_SLASH_COMMANDS: tuple[tuple[str, str, str], ...] = (
    ("new", "开始新会话（清空上下文）", "add-chat-ai_outlined"),
    ("stop", "停止当前回复", "clear_outlined"),
    ("sessions", "查看并切换最近会话", "chat_outlined"),
    ("connect", "连接飞书，授权使用本人消息、日程、邮件、任务和文档", "global-link_outlined"),
    ("help", "查看使用帮助", "explanation-ai_outlined"),
)

TENANT_EVENTS: tuple[str, ...] = (
    "im.message.receive_v1",
    "im.chat.member.bot.added_v1",
    "im.chat.access_event.bot_p2p_chat_entered_v1",
)

CALLBACKS: tuple[str, ...] = ("card.action.trigger",)


def tenant_scopes(*, observe: bool = False) -> tuple[str, ...]:
    return TENANT_SCOPES + OBSERVE_SCOPES + GROUP_HISTORY_SCOPES if observe else TENANT_SCOPES


def addons(*, observe: bool = False, visibility: bool = False) -> dict[str, Any]:
    tenant = tenant_scopes(observe=observe) + (VISIBILITY_SCOPES if visibility else ())
    return {
        "preset": True,
        "scopes": {"tenant": list(tenant), "user": list(USER_SCOPES)},
        "events": {"items": {"tenant": list(TENANT_EVENTS)}},
        "callbacks": {"items": list(CALLBACKS)},
    }


def encode_addons(value: dict[str, Any]) -> str:
    """与官方 SDK 相同的编码：紧凑 JSON → gzip(mtime=0) → 无填充 base64url。"""
    payload = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    compressed = gzip.compress(payload.encode("utf-8"), mtime=0)
    return base64.urlsafe_b64encode(compressed).decode("ascii").rstrip("=")


def missing_scopes(granted: list[str], *, kind: str, observe: bool = False) -> list[str]:
    """清单里有、应用当前没开通的权限；用于提示「补齐权限」。"""
    wanted = tenant_scopes(observe=observe) if kind == "tenant" else USER_SCOPES
    have = set(granted)
    missing = set(wanted) - have - PROTOCOL_SCOPES
    if kind == "user":
        missing = {scope for scope in missing if not _covered(scope, have)}
    return sorted(missing)


# 第三档按固定名称申请，发送还要求 also 里的权限，这些必须原样开通，不能用别的权限代替。
_EXACT = permissions.MESSAGE_SCOPES | frozenset().union(
    *(endpoint.also for endpoint in personal_endpoints.ENDPOINTS.values())
)


def _covered(scope: str, have: set[str]) -> bool:
    """用到这个权限的接口都已能用应用持有的其他权限调用，比如旧版的 calendar:calendar。"""
    if scope in _EXACT:
        return False
    users = [e for e in personal_endpoints.ENDPOINTS.values() if scope in e.scopes]
    return bool(users) and all(have.intersection(e.scopes) for e in users)
