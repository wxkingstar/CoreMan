"""个人工具各调飞书的哪个接口：方法与路径的独立对照表。

`endpoints.py` 是唯一的登记处，工具也从那里取路径；只拿它核对它自己，路径写错看不出来，上线后
对应的工具全部报错。所以这里另写一份：每个工具跑一次样例参数，真正要发给飞书的请求必须与表里一致。
改接口时两处都要改，改之前先对一遍飞书开放平台的文档。
"""

import pytest

from coreman.core.feishu_personal import endpoints
from tests.unit.test_feishu_personal_toolsets import (  # noqa: F401
    SAMPLES,
    calls,
    invoke,
    upstream,
)

PRIMARY = "POST /calendar/v4/calendars/primary"
EVENTS = "/calendar/v4/calendars/cal_primary/events"
MAILBOX = "/mail/v1/user_mailboxes/me"
TABLES = "/bitable/v1/apps/app1/tables"

# 路径里的编号来自 SAMPLES；没给日历编号的工具先问一次主日历。
REQUESTS: dict[str, list[str]] = {
    # 消息与群
    "feishu_search_messages": ["POST /im/v1/messages/search"],
    "feishu_read_messages": ["GET /im/v1/messages/mget"],
    "feishu_chat_history": ["GET /im/v1/messages"],
    "feishu_read_merge_forward": ["GET /im/v1/messages/om_mf"],
    "feishu_send_message": ["POST /im/v1/messages"],
    "feishu_reply_message": ["POST /im/v1/messages/om_1/reply"],
    "feishu_forward_message": ["POST /im/v1/messages/om_1/forward"],
    "feishu_edit_message": ["PUT /im/v1/messages/om_1"],
    "feishu_recall_message": ["DELETE /im/v1/messages/om_1"],
    "feishu_add_reaction": ["POST /im/v1/messages/om_1/reactions"],
    "feishu_list_reactions": ["POST /im/v1/messages/reactions/batch_query"],
    "feishu_pin_message": ["POST /im/v1/pins"],
    "feishu_message_read_users": ["GET /im/v1/messages/om_1/read_users"],
    "feishu_download_message_file": ["GET /im/v1/messages/om_1/resources/fk_1"],
    "feishu_send_file": ["POST /im/v1/files", "POST /im/v1/messages"],
    "feishu_list_chats": ["GET /im/v1/chats/search"],
    "feishu_chat_members": ["GET /im/v1/chats/oc_1/members"],
    "feishu_chat_announcement": ["GET /im/v1/chats/oc_1/announcement"],
    "feishu_create_chat": ["POST /im/v1/chats"],
    "feishu_add_chat_members": ["POST /im/v1/chats/oc_1/members"],
    # 会议、妙记
    "feishu_search_meetings": ["POST /vc/v1/meetings/search"],
    "feishu_read_meeting": ["GET /vc/v1/meetings/m1"],
    "feishu_read_note": ["GET /vc/v1/notes/n1"],
    "feishu_meeting_rooms": ["POST /vc/v1/rooms/search"],
    "feishu_search_minutes": ["POST /minutes/v1/minutes/search"],
    "feishu_read_minutes": [
        "GET /minutes/v1/minutes/t1",
        "GET /minutes/v1/minutes/t1/artifacts",
    ],
    # 日程
    "feishu_calendar_list": ["GET /calendar/v4/calendars"],
    "feishu_calendar_events": [PRIMARY, f"GET {EVENTS}/instance_view"],
    "feishu_calendar_event": [PRIMARY, f"GET {EVENTS}/ev_0"],
    "feishu_calendar_search": [PRIMARY, f"POST {EVENTS}/search_event"],
    "feishu_calendar_freebusy": ["POST /calendar/v4/freebusy/list"],
    "feishu_calendar_create_event": [PRIMARY, f"POST {EVENTS}"],
    "feishu_calendar_update_event": [PRIMARY, f"PATCH {EVENTS}/ev_0"],
    "feishu_calendar_delete_event": [PRIMARY, f"DELETE {EVENTS}/ev_0"],
    "feishu_calendar_add_attendees": [PRIMARY, f"POST {EVENTS}/ev_0/attendees"],
    "feishu_calendar_reply": [PRIMARY, f"POST {EVENTS}/ev_0/reply"],
    # 邮件
    "feishu_mail_folders": [f"GET {MAILBOX}/folders"],
    "feishu_mail_list": [f"GET {MAILBOX}/messages", f"POST {MAILBOX}/messages/batch_get"],
    "feishu_mail_search": [f"POST {MAILBOX}/search"],
    "feishu_mail_read": [f"GET {MAILBOX}/messages/TWFpbA=="],
    "feishu_mail_create_draft": [f"GET {MAILBOX}/profile", f"POST {MAILBOX}/drafts"],
    "feishu_mail_send": [
        f"GET {MAILBOX}/profile",
        f"POST {MAILBOX}/drafts",
        f"POST {MAILBOX}/drafts/d1/send",
    ],
    "feishu_mail_modify": [f"PUT {MAILBOX}/messages/m1/modify"],
    "feishu_mail_trash": [f"POST {MAILBOX}/messages/m1/trash"],
    "feishu_download_mail_attachment": [f"GET {MAILBOX}/messages/m1/attachments/download_url"],
    # 任务
    "feishu_task_list": ["GET /task/v2/tasks"],
    "feishu_task_search": ["POST /task/v2/tasks/search"],
    "feishu_task_get": ["GET /task/v2/tasks/t-1"],
    "feishu_task_create": ["POST /task/v2/tasks"],
    "feishu_task_update": ["PATCH /task/v2/tasks/t-1"],
    "feishu_task_delete": ["DELETE /task/v2/tasks/t-1"],
    "feishu_task_add_subtask": ["POST /task/v2/tasks/t-1/subtasks"],
    "feishu_task_comment": ["POST /task/v2/comments"],
    "feishu_tasklists": ["GET /task/v2/tasklists"],
    "feishu_tasklist_tasks": ["GET /task/v2/tasklists/tl-1/tasks"],
    # 云文档与云空间
    "feishu_search_docs": ["POST /search/v2/doc_wiki/search"],
    "feishu_read_document": ["POST /docs_ai/v1/documents/doc1/fetch"],
    "feishu_edit_document": ["PUT /docs_ai/v1/documents/doc1"],
    "feishu_create_document": ["POST /docx/v1/documents"],
    "feishu_append_document": ["POST /docx/v1/documents/doc1/blocks/doc1/children"],
    "feishu_document_comments": ["GET /drive/v1/files/doc1/comments"],
    "feishu_add_document_comment": ["POST /drive/v1/files/doc1/new_comments"],
    "feishu_share_document": ["POST /drive/v1/permissions/doc1/members"],
    "feishu_drive_files": ["GET /drive/v1/files"],
    "feishu_file_info": ["POST /drive/v1/metas/batch_query"],
    "feishu_create_folder": ["POST /drive/v1/files/create_folder"],
    "feishu_move_file": ["POST /drive/v1/files/doc1/move"],
    "feishu_copy_file": ["POST /drive/v1/files/doc1/copy"],
    "feishu_rename_file": ["PATCH /drive/v1/files/doc1"],
    "feishu_download_drive_file": ["GET /drive/v1/files/box1/download"],
    "feishu_download_doc_media": ["GET /drive/v1/medias/box2/download"],
    "feishu_save_to_drive": [
        "GET /drive/explorer/v2/root_folder/meta",
        "POST /drive/v1/files/upload_all",
    ],
    # 电子表格、多维表格
    "feishu_create_sheet": ["POST /sheets/v3/spreadsheets"],
    "feishu_sheet_info": ["GET /sheets/v3/spreadsheets/sht1/sheets/query"],
    "feishu_sheet_read": ["GET /sheets/v2/spreadsheets/sht1/values_batch_get"],
    "feishu_sheet_write": ["PUT /sheets/v2/spreadsheets/sht1/values"],
    "feishu_sheet_append": ["POST /sheets/v2/spreadsheets/sht1/values_append"],
    "feishu_sheet_manage": ["POST /sheets/v2/spreadsheets/sht1/sheets_batch_update"],
    "feishu_base_tables": [f"GET {TABLES}"],
    "feishu_base_create_table": [f"POST {TABLES}"],
    "feishu_base_fields": [f"GET {TABLES}/tbl1/fields"],
    "feishu_base_create_field": [f"POST {TABLES}/tbl1/fields"],
    "feishu_base_search": [f"POST {TABLES}/tbl1/records/search"],
    "feishu_base_create_record": [f"POST {TABLES}/tbl1/records"],
    "feishu_base_update_record": [f"PUT {TABLES}/tbl1/records/rec1"],
    "feishu_base_batch_update_records": [f"POST {TABLES}/tbl1/records/batch_update"],
    "feishu_base_delete_record": [f"DELETE {TABLES}/tbl1/records/rec1"],
    "feishu_base_dashboard": ["GET /base/v3/bases/app1/dashboards/blk1/blocks"],
    # 知识库
    "feishu_wiki_spaces": ["GET /wiki/v2/spaces"],
    "feishu_wiki_node": ["GET /wiki/v2/spaces/get_node"],
    "feishu_wiki_nodes": ["GET /wiki/v2/spaces/sp1/nodes"],
    "feishu_wiki_create_node": ["POST /wiki/v2/spaces/sp1/nodes"],
    # 通讯录
    "feishu_search_users": ["POST /contact/v3/users/search"],
    "feishu_get_user": ["GET /contact/v3/users/ou_1"],
    "feishu_search_departments": ["POST /contact/v3/departments/search"],
    "feishu_get_department": ["GET /contact/v3/departments/od-1"],
    "feishu_department_members": ["GET /contact/v3/users/find_by_department"],
    # 审批
    "feishu_approval_tasks": ["GET /approval/v4/tasks"],
    "feishu_approval_initiated": ["GET /approval/v4/instances/initiated"],
    "feishu_approval_instance": ["GET /approval/v4/instances/detail"],
    "feishu_approval_approve": ["POST /approval/v4/tasks/pass"],
    "feishu_approval_reject": ["POST /approval/v4/tasks/refuse"],
    "feishu_approval_transfer": ["POST /approval/v4/tasks/forward"],
    "feishu_approval_templates": ["POST /approval/v4/approvals/search_launchable"],
    "feishu_approval_template": ["GET /approval/v4/approvals/LEAVE-1/detail"],
    "feishu_approval_submit": ["POST /approval/v4/instances/initiate"],
    "feishu_approval_recall": ["POST /approval/v4/instances/recall"],
    "feishu_approval_remind": ["POST /approval/v4/instances/remind"],
    # OKR、考勤
    "feishu_okr_cycles": ["GET /okr/v2/cycles"],
    "feishu_okr_objectives": ["GET /okr/v2/cycles/c1/objectives"],
    "feishu_okr_key_results": ["GET /okr/v2/objectives/o1/key_results"],
    "feishu_okr_add_progress": ["POST /okr/v1/progress_records/"],
    "feishu_okr_update_progress": ["PUT /okr/v1/progress_records/p1"],
    "feishu_attendance": ["POST /attendance/v1/user_tasks/query"],
    # 只签发平台自己的上传链接，不碰飞书
    "feishu_prepare_upload": [],
}
# 样例参数走不到的接口：换一种参数才会用、只在某类文档上用，或由平台自己调。
OTHERS = {
    "im.chats": "GET /im/v1/chats",
    "im.chat": "GET /im/v1/chats/{chat_id}",
    "im.upload_image": "POST /im/v1/images",
    "im.reaction_delete": "DELETE /im/v1/messages/{message_id}/reactions/{reaction_id}",
    "task.related": "GET /task/v2/task_v2/list_related_task",
    "docx.raw": "GET /docx/v1/documents/{document_id}/raw_content",
    "doc.legacy": "GET /doc/v2/{doc_token}/raw_content",
    "slides.get": "GET /slides_ai/v1/xml_presentations/{presentation_id}",
    "mindnote.nodes": "GET /mindnote/v1/mindnotes/{mindnote_id}/nodes",
    "bitable.dashboard_block": (
        "GET /base/v3/bases/{app_token}/dashboards/{dashboard_id}/blocks/{block_id}"
    ),
    "bitable.dashboard_block_data": (
        "GET /base/v3/bases/{app_token}/dashboards/blocks/{block_id}/data"
    ),
}


@pytest.mark.parametrize("name", sorted(SAMPLES))
async def test_each_tool_asks_feishu_for_the_right_thing(upstream, name):  # noqa: F811
    await invoke(name, SAMPLES[name])
    assert [f"{method} {path}" for method, path, _ in calls(upstream)] == REQUESTS[name]


def test_every_registered_endpoint_is_listed_here():
    """新增接口要在上面两张表里各归一处，否则它的路径就又没有第二处核对了。"""
    used = {
        key
        for requests in REQUESTS.values()
        for request in requests
        for key, item in endpoints.ENDPOINTS.items()
        if item is endpoints.match(*request.split(" ", 1))
    }
    left = {
        key: f"{item.method} {item.path}"
        for key, item in endpoints.ENDPOINTS.items()
        if key not in used
    }
    assert left == OTHERS
