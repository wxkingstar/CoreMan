"""The only Feishu open APIs personal tools may call, with the tier and permissions each needs.

Every request is matched back to this list before the owner's token leaves the server, so a
tool can never reach a path that is not registered here. `kind` decides which authorization
tier may call it: `read` for every tier, `write` for the two "all" tiers and the no-messages
tier, `send` (anything that delivers a message or mail to someone else) only for the tier that
includes sending. The no-messages tier never reaches chats or messages (`/im/` APIs).

`scopes` lists every user permission Feishu accepts for the API; holding any one of them in
the owner's selected and actually granted scopes is enough. The first is the one the app
manifest requests. `also` must all be held in addition (sending as the user needs both).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from functools import cached_property
from typing import Literal

from coreman.core.feishu_personal.permissions import MESSAGE_SCOPES

Kind = Literal["read", "write", "send"]
LEVELS_BY_KIND: dict[str, frozenset[str]] = {
    "read": frozenset(
        {"legacy_readonly", "messages_readonly", "all_except_send", "all", "no_messages"}
    ),
    "write": frozenset({"all_except_send", "all", "no_messages"}),
    "send": frozenset({"all"}),
}
# Grants made before tiers existed were issued for this fixed read-only set.
LEGACY_SCOPES = frozenset(
    {
        "search:message",
        "im:message:readonly",
        "vc:meeting.search:read",
        "vc:meeting:readonly",
        "vc:note:read",
        "minutes:minutes.search:read",
        "minutes:minutes.basic:read",
        "minutes:minutes.artifacts:read",
        "docx:document:readonly",
    }
)
# 读消息时都带上：飞书对卡片消息默认只回占位骨架，带它才回发送时的原始卡片 JSON（不影响其他类型，
# 也不需要额外权限）。
CARD_CONTENT = {"card_msg_content_type": "user_card_content"}
_PARAM = re.compile(r"\{([a-z_]+)\}")
# Path values are opaque platform IDs. No slash, query or fragment, and never "." or "..".
_SEGMENT = re.compile(r"[A-Za-z0-9_@=+-][A-Za-z0-9_.@=+-]{0,255}\Z")


@dataclass(frozen=True)
class Endpoint:
    method: str
    path: str
    kind: Kind
    scopes: tuple[str, ...]
    also: frozenset[str] = field(default_factory=frozenset)

    @cached_property
    def pattern(self) -> re.Pattern[str]:
        parts, last = [], 0
        for found in _PARAM.finditer(self.path):
            group = f"(?P<{found.group(1)}>[^/?#]+)"
            parts += [re.escape(self.path[last : found.start()]), group]
            last = found.end()
        return re.compile("".join(parts) + re.escape(self.path[last:]) + r"\Z")


def _e(method: str, path: str, kind: Kind, *scopes: str, also: tuple[str, ...] = ()) -> Endpoint:
    return Endpoint(method, path, kind, scopes, frozenset(also))


_SEND_AS_USER = ("im:message",)
_CAL_READ = ("calendar:calendar.event:read", "calendar:calendar:readonly", "calendar:calendar")
_MAILBOX = "/mail/v1/user_mailboxes/{mailbox}"
_SHEET_READ = (
    "sheets:spreadsheet:read",
    "sheets:spreadsheet:readonly",
    "sheets:spreadsheet",
    "drive:drive",
    "drive:drive:readonly",
)
_SHEET_WRITE = ("sheets:spreadsheet:write_only", "sheets:spreadsheet", "drive:drive")
_TABLE = "/bitable/v1/apps/{app_token}/tables/{table_id}"
_DASHBOARD = "/base/v3/bases/{app_token}/dashboards"
_WIKI_READ = ("wiki:wiki:readonly", "wiki:wiki")
_APPROVAL_READ = ("approval:approval:read", "approval:approval:readonly", "approval:approval")

ENDPOINTS: dict[str, Endpoint] = {
    # 消息与群
    "im.search": _e("POST", "/im/v1/messages/search", "read", "search:message"),
    "im.mget": _e("GET", "/im/v1/messages/mget", "read", "im:message:readonly"),
    "im.history": _e("GET", "/im/v1/messages", "read", "im:message:readonly"),
    # 取单条消息：合并转发的子消息只有它会返回（mget 与历史只给最外层）。权限与 im.history 同族、
    # 读消息的排第一：应用清单与授权请求都不多一项。
    "im.get": _e(
        "GET", "/im/v1/messages/{message_id}", "read", "im:message:readonly", "im:message"
    ),
    # 与 im.history 同一个读消息权限排第一：应用清单与授权请求都不多一项，已授权的人不用重授权。
    "im.reactions": _e(
        "POST",
        "/im/v1/messages/reactions/batch_query",
        "read",
        "im:message:readonly",
        "im:message.reactions:read",
    ),
    "im.send": _e("POST", "/im/v1/messages", "send", "im:message.send_as_user", also=_SEND_AS_USER),
    "im.reply": _e(
        "POST",
        "/im/v1/messages/{message_id}/reply",
        "send",
        "im:message.send_as_user",
        also=_SEND_AS_USER,
    ),
    "im.forward": _e(
        "POST",
        "/im/v1/messages/{message_id}/forward",
        "send",
        "im:message.send_as_user",
        also=_SEND_AS_USER,
    ),
    "im.recall": _e(
        "DELETE", "/im/v1/messages/{message_id}", "write", "im:message:recall", "im:message"
    ),
    "im.reaction": _e(
        "POST",
        "/im/v1/messages/{message_id}/reactions",
        "write",
        "im:message.reactions:write_only",
        "im:message",
    ),
    # 撤销表情：与添加表情用同一组权限，应用清单不变。
    "im.reaction_delete": _e(
        "DELETE",
        "/im/v1/messages/{message_id}/reactions/{reaction_id}",
        "write",
        "im:message.reactions:write_only",
        "im:message",
    ),
    "im.pin": _e("POST", "/im/v1/pins", "write", "im:message.pins:write_only", "im:message"),
    "im.chats": _e("GET", "/im/v1/chats", "read", "im:chat:read", "im:chat:readonly", "im:chat"),
    # 单个会话的名称与类型：与列会话用同一组权限，应用清单不变。
    "im.chat": _e(
        "GET", "/im/v1/chats/{chat_id}", "read", "im:chat:read", "im:chat:readonly", "im:chat"
    ),
    "im.chat_search": _e(
        "GET", "/im/v1/chats/search", "read", "im:chat:read", "im:chat:readonly", "im:chat"
    ),
    "im.chat_members": _e(
        "GET",
        "/im/v1/chats/{chat_id}/members",
        "read",
        "im:chat.members:read",
        "im:chat:readonly",
        "im:chat.group_info:readonly",
        "im:chat",
    ),
    "im.read_users": _e(
        "GET", "/im/v1/messages/{message_id}/read_users", "read", "im:message:readonly"
    ),
    "im.announcement": _e(
        "GET",
        "/im/v1/chats/{chat_id}/announcement",
        "read",
        "im:chat.announcement:read",
        "im:chat:readonly",
        "im:chat",
    ),
    # Recipients see the edited text: treated like sending.
    "im.edit": _e("PUT", "/im/v1/messages/{message_id}", "send", "im:message:update", "im:message"),
    "im.resource": _e(
        "GET",
        "/im/v1/messages/{message_id}/resources/{file_key}",
        "read",
        "im:message:readonly",
        "im:message.history:readonly",
        "im:message",
    ),
    # Uploads to IM exist only to be sent as the user.
    "im.upload_file": _e("POST", "/im/v1/files", "send", "im:resource", "im:resource:upload"),
    "im.upload_image": _e("POST", "/im/v1/images", "send", "im:resource", "im:resource:upload"),
    "im.chat_create": _e("POST", "/im/v1/chats", "write", "im:chat:create_by_user", "im:chat"),
    "im.chat_add_members": _e(
        "POST", "/im/v1/chats/{chat_id}/members", "write", "im:chat.members:write_only", "im:chat"
    ),
    # 会议、妙记
    "vc.search": _e("POST", "/vc/v1/meetings/search", "read", "vc:meeting.search:read"),
    "vc.meeting": _e(
        "GET",
        "/vc/v1/meetings/{meeting_id}",
        "read",
        "vc:meeting:readonly",
        "vc:meeting.meetingevent:read",
    ),
    "vc.note": _e("GET", "/vc/v1/notes/{note_id}", "read", "vc:note:read"),
    "vc.rooms": _e("POST", "/vc/v1/rooms/search", "read", "vc:room:readonly", "vc:room"),
    "minutes.search": _e(
        "POST", "/minutes/v1/minutes/search", "read", "minutes:minutes.search:read"
    ),
    "minutes.get": _e(
        "GET",
        "/minutes/v1/minutes/{minute_token}",
        "read",
        "minutes:minutes.basic:read",
        "minutes:minutes:readonly",
        "minutes:minutes",
    ),
    "minutes.artifacts": _e(
        "GET",
        "/minutes/v1/minutes/{minute_token}/artifacts",
        "read",
        "minutes:minutes.artifacts:read",
    ),
    # 日程
    "calendar.primary": _e(
        "POST",
        "/calendar/v4/calendars/primary",
        "read",
        "calendar:calendar:read",
        "calendar:calendar:readonly",
        "calendar:calendar",
    ),
    "calendar.list": _e(
        "GET",
        "/calendar/v4/calendars",
        "read",
        "calendar:calendar:read",
        "calendar:calendar:readonly",
        "calendar:calendar",
    ),
    "calendar.instances": _e(
        "GET", "/calendar/v4/calendars/{calendar_id}/events/instance_view", "read", *_CAL_READ
    ),
    "calendar.event": _e(
        "GET", "/calendar/v4/calendars/{calendar_id}/events/{event_id}", "read", *_CAL_READ
    ),
    "calendar.search": _e(
        "POST", "/calendar/v4/calendars/{calendar_id}/events/search_event", "read", *_CAL_READ
    ),
    "calendar.freebusy": _e(
        "POST",
        "/calendar/v4/freebusy/list",
        "read",
        "calendar:calendar.free_busy:read",
        "calendar:calendar:readonly",
        "calendar:calendar",
    ),
    "calendar.create": _e(
        "POST",
        "/calendar/v4/calendars/{calendar_id}/events",
        "write",
        "calendar:calendar.event:create",
        "calendar:calendar",
    ),
    "calendar.update": _e(
        "PATCH",
        "/calendar/v4/calendars/{calendar_id}/events/{event_id}",
        "write",
        "calendar:calendar.event:update",
        "calendar:calendar",
    ),
    "calendar.delete": _e(
        "DELETE",
        "/calendar/v4/calendars/{calendar_id}/events/{event_id}",
        "write",
        "calendar:calendar.event:delete",
        "calendar:calendar",
    ),
    "calendar.attendees": _e(
        "POST",
        "/calendar/v4/calendars/{calendar_id}/events/{event_id}/attendees",
        "write",
        "calendar:calendar.event:update",
        "calendar:calendar",
    ),
    "calendar.reply": _e(
        "POST",
        "/calendar/v4/calendars/{calendar_id}/events/{event_id}/reply",
        "write",
        "calendar:calendar.event:reply",
        "calendar:calendar",
    ),
    # 邮件（mailbox 固定为 me，只访问本人邮箱）
    "mail.profile": _e("GET", _MAILBOX + "/profile", "read", "mail:user_mailbox:readonly"),
    "mail.folders": _e(
        "GET",
        _MAILBOX + "/folders",
        "read",
        "mail:user_mailbox.folder:read",
        "mail:user_mailbox.folder:write",
    ),
    "mail.list": _e("GET", _MAILBOX + "/messages", "read", "mail:user_mailbox.message:readonly"),
    "mail.batch_get": _e(
        "POST", _MAILBOX + "/messages/batch_get", "read", "mail:user_mailbox.message:readonly"
    ),
    "mail.get": _e(
        "GET", _MAILBOX + "/messages/{message_id}", "read", "mail:user_mailbox.message:readonly"
    ),
    "mail.search": _e("POST", _MAILBOX + "/search", "read", "mail:user_mailbox.message:readonly"),
    "mail.attachment_url": _e(
        "GET",
        _MAILBOX + "/messages/{message_id}/attachments/download_url",
        "read",
        "mail:user_mailbox.message.body:read",
    ),
    "mail.draft": _e("POST", _MAILBOX + "/drafts", "write", "mail:user_mailbox.message:modify"),
    "mail.send_draft": _e(
        "POST", _MAILBOX + "/drafts/{draft_id}/send", "send", "mail:user_mailbox.message:send"
    ),
    "mail.modify": _e(
        "PUT",
        _MAILBOX + "/messages/{message_id}/modify",
        "write",
        "mail:user_mailbox.message:modify",
    ),
    "mail.trash": _e(
        "POST",
        _MAILBOX + "/messages/{message_id}/trash",
        "write",
        "mail:user_mailbox.message:modify",
    ),
    # 任务
    "task.list": _e("GET", "/task/v2/tasks", "read", "task:task:read", "task:task:write"),
    "task.search": _e("POST", "/task/v2/tasks/search", "read", "task:task:read", "task:task:write"),
    "task.related": _e(
        "GET", "/task/v2/task_v2/list_related_task", "read", "task:task:read", "task:task:write"
    ),
    "task.get": _e(
        "GET", "/task/v2/tasks/{task_guid}", "read", "task:task:read", "task:task:write"
    ),
    "task.create": _e("POST", "/task/v2/tasks", "write", "task:task:write", "task:task:writeonly"),
    "task.update": _e(
        "PATCH", "/task/v2/tasks/{task_guid}", "write", "task:task:write", "task:task:writeonly"
    ),
    "task.delete": _e(
        "DELETE", "/task/v2/tasks/{task_guid}", "write", "task:task:write", "task:task:delete"
    ),
    "task.tasklists": _e(
        "GET", "/task/v2/tasklists", "read", "task:tasklist:read", "task:tasklist:write"
    ),
    "task.tasklist_tasks": _e(
        "GET",
        "/task/v2/tasklists/{tasklist_guid}/tasks",
        "read",
        "task:tasklist:read",
        "task:tasklist:write",
    ),
    "task.subtask": _e(
        "POST",
        "/task/v2/tasks/{task_guid}/subtasks",
        "write",
        "task:task:write",
        "task:task:writeonly",
    ),
    "task.comment": _e(
        "POST", "/task/v2/comments", "write", "task:comment:write", "task:comment:writeonly"
    ),
    # 云文档：搜索、云空间、文档、评论
    "docs.search": _e("POST", "/search/v2/doc_wiki/search", "read", "search:docs:read"),
    "drive.files": _e(
        "GET",
        "/drive/v1/files",
        "read",
        "space:document:retrieve",
        "drive:drive:readonly",
        "drive:drive",
    ),
    "docx.raw": _e(
        "GET",
        "/docx/v1/documents/{document_id}/raw_content",
        "read",
        "docx:document:readonly",
        "docx:document",
    ),
    "doc.legacy": _e(
        "GET", "/doc/v2/{doc_token}/raw_content", "read", "docs:doc:readonly", "docs:doc"
    ),
    "slides.get": _e(
        "GET",
        "/slides_ai/v1/xml_presentations/{presentation_id}",
        "read",
        "slides:presentation:read",
    ),
    "mindnote.nodes": _e(
        "GET", "/mindnote/v1/mindnotes/{mindnote_id}/nodes", "read", "mindnote:node:read"
    ),
    "drive.metas": _e(
        "POST",
        "/drive/v1/metas/batch_query",
        "read",
        "drive:drive.metadata:readonly",
        "drive:drive",
    ),
    "drive.download": _e(
        "GET",
        "/drive/v1/files/{file_token}/download",
        "read",
        "drive:file:download",
        "drive:drive",
        "drive:drive:readonly",
    ),
    # 文档里的图片和附件（素材）：drive.download 只管云空间里的文件，素材要走这个接口。
    "docs.media": _e(
        "GET",
        "/drive/v1/medias/{file_token}/download",
        "read",
        "docs:document.media:download",
        "drive:drive",
        "drive:drive:readonly",
    ),
    "drive.upload": _e(
        "POST", "/drive/v1/files/upload_all", "write", "drive:file:upload", "drive:drive"
    ),
    "drive.root": _e(
        "GET",
        "/drive/explorer/v2/root_folder/meta",
        "read",
        "space:document:retrieve",
        "drive:drive",
        "drive:drive:readonly",
    ),
    "drive.move": _e(
        "POST", "/drive/v1/files/{file_token}/move", "write", "space:document:move", "drive:drive"
    ),
    "drive.copy": _e(
        "POST", "/drive/v1/files/{file_token}/copy", "write", "docs:document:copy", "drive:drive"
    ),
    "drive.rename": _e(
        "PATCH",
        "/drive/v1/files/{file_token}",
        "write",
        "docx:document:write_only",
        "sheets:spreadsheet:write_only",
        "base:app:update",
        "drive:file:upload",
        "drive:drive",
    ),
    "docx.create": _e(
        "POST", "/docx/v1/documents", "write", "docx:document:create", "docx:document"
    ),
    "docs.fetch": _e(
        "POST",
        "/docs_ai/v1/documents/{document_id}/fetch",
        "read",
        "docx:document:readonly",
        "docx:document",
    ),
    "docs.update": _e(
        "PUT",
        "/docs_ai/v1/documents/{document_id}",
        "write",
        "docx:document:write_only",
        "docx:document",
    ),
    "drive.folder": _e(
        "POST", "/drive/v1/files/create_folder", "write", "space:folder:create", "drive:drive"
    ),
    # Granting someone access to a document notifies them: treated like sending.
    "drive.share": _e(
        "POST",
        "/drive/v1/permissions/{token}/members",
        "send",
        "docs:permission.member:create",
        "drive:drive",
        "docs:doc",
        "sheets:spreadsheet",
        "bitable:app",
        "wiki:wiki",
    ),
    "docx.append": _e(
        "POST",
        "/docx/v1/documents/{document_id}/blocks/{block_id}/children",
        "write",
        "docx:document:write_only",
        "docx:document",
    ),
    "drive.comments": _e(
        "GET",
        "/drive/v1/files/{file_token}/comments",
        "read",
        "docs:document.comment:read",
        "drive:drive",
        "drive:drive:readonly",
        "docs:doc",
        "docs:doc:readonly",
        "sheets:spreadsheet",
        "sheets:spreadsheet:readonly",
    ),
    "drive.comment": _e(
        "POST",
        "/drive/v1/files/{file_token}/new_comments",
        "write",
        "docs:document.comment:create",
        "docs:document.comment:write_only",
    ),
    # 电子表格
    "sheets.query": _e(
        "GET", "/sheets/v3/spreadsheets/{spreadsheet_token}/sheets/query", "read", *_SHEET_READ
    ),
    "sheets.read": _e(
        "GET",
        "/sheets/v2/spreadsheets/{spreadsheet_token}/values_batch_get",
        "read",
        *_SHEET_READ,
    ),
    "sheets.write": _e(
        "PUT", "/sheets/v2/spreadsheets/{spreadsheet_token}/values", "write", *_SHEET_WRITE
    ),
    "sheets.append": _e(
        "POST",
        "/sheets/v2/spreadsheets/{spreadsheet_token}/values_append",
        "write",
        *_SHEET_WRITE,
    ),
    "sheets.structure": _e(
        "POST",
        "/sheets/v2/spreadsheets/{spreadsheet_token}/sheets_batch_update",
        "write",
        *_SHEET_WRITE,
    ),
    "sheets.create": _e(
        "POST",
        "/sheets/v3/spreadsheets",
        "write",
        "sheets:spreadsheet:create",
        "sheets:spreadsheet",
        "drive:drive",
    ),
    # 多维表格
    "bitable.tables": _e(
        "GET",
        "/bitable/v1/apps/{app_token}/tables",
        "read",
        "bitable:app",
        "bitable:app:readonly",
        "base:table:read",
    ),
    "bitable.fields": _e(
        "GET", _TABLE + "/fields", "read", "bitable:app", "bitable:app:readonly", "base:field:read"
    ),
    "bitable.search": _e(
        "POST",
        _TABLE + "/records/search",
        "read",
        "bitable:app",
        "bitable:app:readonly",
        "base:record:read",
    ),
    "bitable.create_table": _e(
        "POST",
        "/bitable/v1/apps/{app_token}/tables",
        "write",
        "bitable:app",
        "base:table:create",
    ),
    "bitable.create_field": _e(
        "POST", _TABLE + "/fields", "write", "bitable:app", "base:field:create"
    ),
    "bitable.create": _e("POST", _TABLE + "/records", "write", "bitable:app", "base:record:create"),
    "bitable.update": _e(
        "PUT", _TABLE + "/records/{record_id}", "write", "bitable:app", "base:record:update"
    ),
    "bitable.batch_update": _e(
        "POST", _TABLE + "/records/batch_update", "write", "bitable:app", "base:record:update"
    ),
    "bitable.delete": _e(
        "DELETE", _TABLE + "/records/{record_id}", "write", "bitable:app", "base:record:delete"
    ),
    # 多维表格仪表盘：列图表块、取单块配置（筛选、字段）、取单块算好的数据。
    "bitable.dashboard_blocks": _e(
        "GET", _DASHBOARD + "/{dashboard_id}/blocks", "read", "base:dashboard:read"
    ),
    "bitable.dashboard_block": _e(
        "GET", _DASHBOARD + "/{dashboard_id}/blocks/{block_id}", "read", "base:dashboard:read"
    ),
    "bitable.dashboard_block_data": _e(
        "GET", _DASHBOARD + "/blocks/{block_id}/data", "read", "base:dashboard:read"
    ),
    # 知识库
    "wiki.spaces": _e("GET", "/wiki/v2/spaces", "read", "wiki:space:retrieve", *_WIKI_READ),
    "wiki.node": _e("GET", "/wiki/v2/spaces/get_node", "read", "wiki:node:read", *_WIKI_READ),
    "wiki.nodes": _e(
        "GET", "/wiki/v2/spaces/{space_id}/nodes", "read", "wiki:node:retrieve", *_WIKI_READ
    ),
    "wiki.create": _e(
        "POST", "/wiki/v2/spaces/{space_id}/nodes", "write", "wiki:node:create", "wiki:wiki"
    ),
    # 通讯录
    "contact.search": _e("POST", "/contact/v3/users/search", "read", "contact:user:search"),
    "contact.departments": _e(
        "POST",
        "/contact/v3/departments/search",
        "read",
        "contact:department.base:readonly",
        "contact:contact.base:readonly",
        "contact:contact:readonly",
    ),
    "contact.department": _e(
        "GET",
        "/contact/v3/departments/{department_id}",
        "read",
        "contact:department.base:readonly",
        "contact:contact.base:readonly",
        "contact:contact:readonly",
    ),
    "contact.department_users": _e(
        "GET",
        "/contact/v3/users/find_by_department",
        "read",
        "contact:user.base:readonly",
        "contact:contact.base:readonly",
        "contact:contact:readonly",
    ),
    "contact.user": _e(
        "GET",
        "/contact/v3/users/{user_id}",
        "read",
        "contact:user.base:readonly",
        "contact:contact.base:readonly",
        "contact:contact:readonly",
    ),
    # 审批（用户级接口）
    "approval.tasks": _e("GET", "/approval/v4/tasks", "read", "approval:task:read"),
    "approval.initiated": _e(
        "GET", "/approval/v4/instances/initiated", "read", "approval:instance:read"
    ),
    "approval.instance": _e(
        "GET", "/approval/v4/instances/detail", "read", "approval:instance:read"
    ),
    "approval.approve": _e("POST", "/approval/v4/tasks/pass", "write", "approval:task:write"),
    "approval.reject": _e("POST", "/approval/v4/tasks/refuse", "write", "approval:task:write"),
    "approval.transfer": _e("POST", "/approval/v4/tasks/forward", "write", "approval:task:write"),
    "approval.templates": _e(
        "POST", "/approval/v4/approvals/search_launchable", "read", *_APPROVAL_READ
    ),
    "approval.template": _e(
        "GET", "/approval/v4/approvals/{approval_code}/detail", "read", *_APPROVAL_READ
    ),
    "approval.submit": _e(
        "POST", "/approval/v4/instances/initiate", "write", "approval:instance:write"
    ),
    "approval.recall": _e(
        "POST", "/approval/v4/instances/recall", "write", "approval:instance:write"
    ),
    "approval.remind": _e(
        "POST", "/approval/v4/instances/remind", "write", "approval:instance:write"
    ),
    # OKR
    "okr.progress_create": _e(
        "POST", "/okr/v1/progress_records/", "write", "okr:okr.progress:writeonly"
    ),
    "okr.progress_update": _e(
        "PUT",
        "/okr/v1/progress_records/{progress_id}",
        "write",
        "okr:okr.progress:writeonly",
    ),
    "okr.cycles": _e("GET", "/okr/v2/cycles", "read", "okr:okr.period:readonly"),
    "okr.objectives": _e(
        "GET", "/okr/v2/cycles/{cycle_id}/objectives", "read", "okr:okr.content:readonly"
    ),
    "okr.key_results": _e(
        "GET", "/okr/v2/objectives/{objective_id}/key_results", "read", "okr:okr.content:readonly"
    ),
    # 考勤
    "attendance.results": _e(
        "POST", "/attendance/v1/user_tasks/query", "read", "attendance:task:readonly"
    ),
}

# Needed by an API above in addition to its gating permission: reading a mail returns the
# subject, addresses and body only with their field permissions, and a colleague's
# profile carries email, departments and manager only with theirs.
EXTRA_SCOPES = frozenset(
    {
        "mail:user_mailbox.message.subject:read",
        "mail:user_mailbox.message.address:read",
        "mail:user_mailbox.message.body:read",
        "contact:user.email:readonly",
        "contact:user.department:readonly",
        "contact:user.employee:readonly",
    }
)

# Literal paths first, so `/wiki/v2/spaces/get_node` never matches as a `{space_id}`.
_ORDERED = sorted(ENDPOINTS.values(), key=lambda ep: ep.path.count("{"))


def build(endpoint: Endpoint, **values: str) -> str:
    """Fill a registered template; values must be single opaque path segments."""
    if set(_PARAM.findall(endpoint.path)) != set(values):
        raise ValueError("path_parameters_mismatch")
    for value in values.values():
        if not isinstance(value, str) or not _SEGMENT.match(value):
            raise ValueError("invalid_path_parameter")
    return _PARAM.sub(lambda found: values[found.group(1)], endpoint.path)


def match(method: str, path: str) -> Endpoint | None:
    """The registered endpoint `path` was built from, or None for anything else."""
    for endpoint in _ORDERED:
        found = endpoint.pattern.match(path) if endpoint.method == method else None
        if found is not None:
            if all(_SEGMENT.match(value) for value in found.groupdict().values()):
                return endpoint
            return None
    return None


def denied(endpoint: Endpoint, level: str, scopes: set[str] | frozenset[str]) -> str | None:
    """Why this owner's saved tier and permissions do not reach `endpoint`, or None.

    `scopes` are the permissions both selected for this tier and actually granted; legacy
    grants predate selection and are checked against their fixed read-only set instead.
    """
    if endpoint.kind == "send" and level != "all":
        return "sending_not_authorized"
    if level not in LEVELS_BY_KIND[endpoint.kind]:
        return "outside_selected_authorization"
    if level == "messages_readonly" and not MESSAGE_SCOPES.intersection(endpoint.scopes):
        return "outside_selected_authorization"
    if level == "no_messages" and endpoint.path.startswith("/im/"):
        return "outside_selected_authorization"
    if level == "legacy_readonly":
        if LEGACY_SCOPES.intersection(endpoint.scopes):
            return None
        return "outside_selected_authorization"
    if scopes.intersection(endpoint.scopes) and endpoint.also <= scopes:
        return None
    return "sending_not_authorized" if endpoint.kind == "send" else "selected_permission_missing"


def request_scopes(level: str, allowed: set[str] | frozenset[str]) -> list[str]:
    """What the tiers built from app permissions ask the owner to grant: only what the tools use.

    `allowed` is the app's enabled user permissions already narrowed to the tier. Apps
    often enable hundreds of permissions and Feishu refuses an authorization request with
    too many (error 20084), so each API contributes one permission the app has, the most
    specific one first, plus the fixed message-read set (unless the tier dropped it) and the
    extra field permissions.
    """
    chosen = set(allowed & (MESSAGE_SCOPES | EXTRA_SCOPES | {"offline_access"}))
    for endpoint in ENDPOINTS.values():
        if level not in LEVELS_BY_KIND[endpoint.kind] or not endpoint.also <= allowed:
            continue
        pick = next((scope for scope in endpoint.scopes if scope in allowed), None)
        if pick is not None:
            chosen |= {pick} | endpoint.also
    return sorted(chosen)


def manifest_scopes() -> frozenset[str]:
    """User permissions the app requests at creation: one accepted permission per API."""
    wanted = set(EXTRA_SCOPES)
    for endpoint in ENDPOINTS.values():
        wanted.add(endpoint.scopes[0])
        wanted |= endpoint.also
    return frozenset(wanted)
