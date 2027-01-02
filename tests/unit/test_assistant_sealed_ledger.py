"""内容表（`sealed.COLUMNS` 里登记的模型）的读写入口台账。

个人助理的内容列在库里是密文。`session.get` / `session.scalar` 取整行会自动还原；
`session.scalars(select(<模型>))`、`session.execute(select(<模型>))`、只取内容列、裸 SQL 都不会，
写入也只在点名的几个文件里封存。这里按语法树扫 `coreman/` 下的全部代码，新增一处时会失败：
先决定这一处要不要 `sealed.open_rows` / `open_value`（读）或 `sealed.seal_values`（写），再更新
台账。各处的处理方式当时写在执行计划 `2026-11-11-personal-assistant-1c-encryption.md`
的「加解密所在的层」里；执行计划不随主干保留，可在 git 历史里查。
"""

from __future__ import annotations

import ast
import re
from collections.abc import Iterator
from pathlib import Path

from coreman.core.assistants import sealed

ROOT = Path(__file__).resolve().parents[2]
# 模型名 → 登记的内容列。
CONTENT = {model.__name__: frozenset(columns) for model, columns in sealed.COLUMNS.items()}
TABLES = "|".join(sorted(str(model.__tablename__) for model in sealed.COLUMNS))  # type: ignore[attr-defined]
CONTENT_WORDS = re.compile(rf"\b(?:{'|'.join(sorted(set().union(*CONTENT.values())))})\b")
RAW_SQL = re.compile(rf"\b(?:UPDATE|INTO|FROM|JOIN)\s+(?:{TABLES})\b", re.IGNORECASE)

# 文件 → 取整行的 select 条数（实体出现在 select(...) 的任意位置）。
ENTITY_SELECTS = {
    "coreman/api/routers/chat_logs.py": 2,  # 只对所有者还原
    "coreman/api/routers/cron_jobs.py": 2,  # 只读状态
    "coreman/api/routers/dev.py": 1,  # 只对所有者还原
    "coreman/api/routers/infra_notify.py": 1,  # 不绑机器人的通知
    # 转录：上传时取整行（不取转录本身），session.scalar 自动还原
    "coreman/core/assistants/transcripts.py": 1,
    "coreman/api/routers/infra_push.py": 1,  # 显式还原
    "coreman/api/routers/runtime.py": 2,  # 运维列表，只出元数据
    "coreman/api/routers/self_reminders.py": 1,  # 只读状态
    # 批量写操作的批次列表：个人助理不开放批量，没有封存的行；只出元数据
    "coreman/api/routers/system_batches.py": 1,
    "coreman/core/api_tasks/service.py": 1,  # session.scalar，自动还原
    # 任务卡片的发送记录：session.scalar 取出站项整行（自动还原），只读 _feishu_message_id 与
    # 机器人；个人助理不接任务
    "coreman/core/work_tasks/cards.py": 1,
    # 群里的进展卡：两处都是 session.scalar 取出站项整行（自动还原），任务卡片不属于个人助理
    "coreman/core/work_tasks/progress.py": 2,
    # 群里没人答的提问卡：session.scalar 取那张卡的出站项整行（自动还原），只读消息编号与所在群
    "coreman/core/work_tasks/due.py": 1,
    # 业务系统发起的任务里的写操作批次：显式还原后只读状态与业务系统、操作名
    "coreman/core/api_tasks/writes.py": 1,
    # 调度员代切运行时：作业结束时 session.scalar 取确认卡状态整行（自动还原）回写那一行；
    # 只有调度员有这个工具，不属于个人助理
    "coreman/core/work_tasks/runtime_switch.py": 1,
    # 引用回复载入原任务：原任务会话第一轮和最后一轮的回复，session.scalar（自动还原）
    "coreman/core/api_tasks/recall.py": 1,
    # 「给我的建议」：只取普通员工（Bot.kind == standard）的非私密对话，没有封存
    "coreman/core/usage_advice.py": 1,
    # 调度单：同一份内容有没有在途的单，session.scalar（自动还原）
    "coreman/core/assistants/approvals/dispatching.py": 1,
    # 审批单：去重、决定与平台自动撤回是 session.scalar（自动还原）；列表、清理附件与取合单的
    # 各项显式还原；撤回与过期只改状态
    "coreman/core/assistants/approvals/service.py": 8,
    # 下班编译：被拒与已执行的审批单，显式还原后把摘要写进子任务的交代（密文列）
    "coreman/core/assistants/compiling.py": 1,
    # 投递：到点的条目、绑在一轮上的条目；都显式还原，读不出来的跳过
    "coreman/core/assistants/delivery.py": 2,
    # 事项总表：在途的审批单、挂在待跟进上的子任务、挂在条目下的在途审批单；都显式还原
    "coreman/core/assistants/board.py": 3,
    # 摘要：没发出的汇报；显式还原，读不出来的跳过
    "coreman/core/assistants/digest.py": 1,
    # 首次上手引导：只看标准员工最近一条对话记录的状态与错误；session.scalar 取整行（自动还原
    # error_message），助理员工不在查询范围内（kind == "standard"）
    "coreman/core/onboarding.py": 1,
    "coreman/core/assistants/feedback.py": 1,  # 只读设置行的时区算所有者当地日期，不碰内容列
    # 待跟进：取一条是 session.scalar（自动还原）；列表显式还原
    "coreman/core/assistants/followups.py": 2,
    # 从现在开始：取未结的待跟进只改状态与时间，不碰内容列
    "coreman/core/assistants/reset.py": 1,
    # 缺口：取一条与登记时查重是 session.scalar（自动还原）；解决、列出显式还原
    "coreman/core/assistants/gaps.py": 4,
    # 子任务：取一条、按结果任务号取一条都是 session.scalar（自动还原）；列表显式还原
    "coreman/core/assistants/jobs.py": 3,
    # 知识库：按路径摘要取一页、列出各页；都显式还原，读不出来的行报错或跳过
    "coreman/core/assistants/notes.py": 2,
    # 所有者反馈：编译时列出窗口里的反馈，显式还原，读不出来的不给原话
    "coreman/core/assistants/owner_feedback.py": 1,
    # 「我的助理」页的审批单：显式还原，且只对所有者本人（viewer）还原
    "coreman/core/assistants/owner_view.py": 1,
    # 盯消息：认领一行是 session.scalar（自动还原上一轮的会话顺序与游标）
    "coreman/core/assistants/watch.py": 1,
    "coreman/core/bus/outbox.py": 1,  # 运维列表
    "coreman/core/bus/streams.py": 2,  # 显式还原，跳过不可读的行
    "coreman/core/bus/tasks.py": 3,  # 两处显式还原 + 运维列表
    "coreman/core/chat/bot_collaboration.py": 2,  # 群协作；只读状态与时间
    "coreman/core/cloud_proxy/decisions.py": 1,  # 云服务审批：session.scalar，自动还原
    "coreman/core/cloud_proxy/resume.py": 1,  # 定时来源的续跑：助理没有定时任务
    "coreman/core/cloud_proxy/service.py": 1,  # 只读状态与编号
    "coreman/core/chat/busy_choice.py": 1,  # 只读状态与时间
    "coreman/core/chat/switch_notice.py": 1,  # 显式还原；换运行时期间排着的消息
    "coreman/core/chat/topics.py": 1,  # 话题只在群里，助理不收群消息；session.scalar
    "coreman/core/chat/collaboration_setup.py": 1,  # 群协作
    "coreman/core/chat/human_collaboration.py": 2,  # session.scalar，自动还原
    "coreman/core/chat/interactions.py": 2,  # 交互状态：显式还原，读不出来的当作没有
    "coreman/core/chat/session_carry.py": 1,  # 显式还原
    # 接续摘要的输入：只读普通员工的对话记录（先按员工类型挡掉个人助理，助理的行一概不读）
    "coreman/core/chat/handoff.py": 1,
    "coreman/core/escalations/media_recovery.py": 1,  # session.scalar
    "coreman/core/escalations/service.py": 2,  # session.scalar；只读状态
    "coreman/core/knowledge/installation.py": 1,  # session.scalar
    "coreman/core/reminders.py": 1,  # 交互状态，session.scalar
    # 写操作确认批次与任务回合收尾查待确认，session.scalar；过期与保留期满的清理取整行后显式还原
    # 文件授权卡补发按机器人和去重键取失败的出站项，session.scalar 后显式还原。
    "coreman/core/systems_catalog/confirm.py": 4,
    # 浏览器审批续接按机器人与原入站事件或任务取原任务，session.scalar 自动还原。
    "coreman/core/assistants/extension_tools.py": 1,
    # 任务页看写操作全文、查这件事有没有正在写测试系统的一批；个人助理不接任务，没有封存的行
    "coreman/core/systems_catalog/work_writes.py": 2,
    # 没送到的任务卡：只取失败的出站项里平台写的明文记号；个人助理不接任务
    "coreman/core/work_tasks/reach.py": 1,
    # 首次授权与上传确认去重，session.scalar 只读状态。
    "coreman/core/feishu_personal/browser_files.py": 1,
    # 成员本机写操作走 Tower：决定是 session.scalar；改发飞书、执行中断后收口取整行（公共机器人
    # 不是个人助理，没有封存的行）
    "coreman/core/systems_catalog/member_tower.py": 3,
    # 成员本机写操作 Tower 批准后执行：session.scalar（自动还原）
    "coreman/runtime/worker/member_write_tower.py": 1,
    "coreman/runtime/gateway_common/inbound.py": 1,  # session.scalar
    # 入队时打的「处理中」表情由回复接手：session.scalar（自动还原），只读平台自己写的表情 id
    "coreman/runtime/gateway_feishu/reactions.py": 1,
    # 都是 session.scalar（置灰回复按钮、建议追问到期置灰）
    "coreman/runtime/gateway_feishu/reply_buttons.py": 5,
    # 显式还原，跳过不可读的行；确认卡的消息流卡片标记是 session.scalar（自动还原）
    "coreman/runtime/gateway_feishu/transport.py": 2,
    "coreman/runtime/scheduler/notifications.py": 1,  # 不绑机器人的通知
    "coreman/runtime/scheduler/reaper.py": 2,  # 显式还原
    "coreman/runtime/worker/chat/capacity.py": 1,  # 显式还原；沙箱里的助理轮次不续跑
    "coreman/runtime/worker/chat/api.py": 1,  # session.scalar
    "coreman/runtime/worker/chat/feishu_quote.py": 2,  # session.scalar
    "coreman/runtime/worker/chat/queued_batch.py": 1,  # 显式还原
    "coreman/core/chat/steering.py": 2,  # 显式还原；中途插话、选择卡管着的几条
    "coreman/runtime/worker/chat/steering.py": 2,  # 同上；另一处取等待提示卡，只读消息编号
    "coreman/runtime/worker/chat/lead_in.py": 1,  # 显式还原；@ 之前刚发的附件消息
    "coreman/runtime/worker/chat/wecom_personal.py": 1,  # 交互状态，session.scalar
    "coreman/runtime/worker/choice_flow.py": 1,  # session.scalar
    "coreman/runtime/worker/cron_handler.py": 1,  # session.scalar
    "coreman/runtime/worker/escalation_media.py": 1,  # session.scalar
    "coreman/runtime/worker/group_write_cards.py": 1,  # 交互状态，session.scalar
    "coreman/runtime/worker/personal_cards.py": 1,  # 交互状态，session.scalar
    "coreman/runtime/worker/skill_install.py": 1,  # session.scalar
    "coreman/runtime/worker/systems_write_cards.py": 1,  # 交互状态，session.scalar
    "coreman/runtime/worker/member_write_cards.py": 1,  # 交互状态，session.scalar
    "coreman/runtime/worker/cloud_write_cards.py": 1,  # 交互状态，session.scalar
    "coreman/runtime/worker/work_task_create_cards.py": 1,  # 交互状态，session.scalar
    "coreman/runtime/worker/work_task_group_cards.py": 1,  # 解散确认的交互状态，session.scalar
    "coreman/runtime/worker/assistant_write_cards.py": 1,  # 交互状态，session.scalar
    # 进展卡的出站记录：只取明文载荷键 _feishu_message_id（调度员不是个人助理，实际不封存）；
    # 清「等你处理」「待确认」消息流卡片：只看出站记录的目标与明文载荷键 _feed
    "coreman/core/work_tasks/nudges.py": 3,
    # 任务附件：读群消息入站事件的 parts 找文件（调度员与执行员工不是个人助理，载荷不封存；
    # 封存的取不到 parts，就当没有文件）
    "coreman/core/work_tasks/attachments.py": 1,
    # 依据消息撤回后找重发：读同一人在群里的入站事件 parts（调度员与执行员工不是个人助理，
    # 载荷不封存）
    "coreman/core/work_tasks/sources.py": 1,
    # 按批收尾：排在后面的任务回合换到新的一批，只改会话键和载荷里的任务编号（调度员不是
    # 个人助理，载荷不封存）
    "coreman/core/work_tasks/batches.py": 1,
    # 任务会话的一轮断了：取它、取后面排着的和等着重来的，看并改载荷里的说明；交付前看断掉的
    # 一轮还排着没有（个人助理不接任务，载荷不封存）
    "coreman/core/work_tasks/turns.py": 4,
    # 新来的说明并进任务会话里排着的一轮：读并改载荷里的说明（个人助理不接任务，载荷不封存）
    "coreman/core/work_tasks/folding.py": 1,
    # 牵头的转来补充时看那件任务的一轮在不在跑：只读明文的触发方式（个人助理不接任务，载荷不封存）
    "coreman/core/work_tasks/lead_note.py": 1,
    # 一轮收尾时排在它后面的那一轮：把先前定下来的写进说明（个人助理不接任务，载荷不封存）
    "coreman/core/work_tasks/people.py": 1,
    # 自动切换记录页的排队中切换：取还没结束的 relay_switch 作业读载荷里的 auto；只列普通
    # 员工（Bot.kind == standard），个人助理的载荷不在其中
    "coreman/api/routers/auto_switch.py": 1,
}
# 文件 → 语句里直接引用内容列（`<模型>.<内容列>`）的次数：过滤只能用留明文的键，取值要还原。
COLUMN_REFERENCES = {
    # 巡检的新问法：取子任务正在跑的那一轮的计划与活动；个人助理不接任务，没有封存的行
    "coreman/core/work_tasks/judging.py": 2,
    # 没人管的事：进展卡上画着哪些要人处理的，和那一轮出不出声；
    # 都是任务平台写的明文键，不属于个人助理
    "coreman/core/work_tasks/nobody.py": 2,
    # 本人点击的文件确认卡，只用明文记账键 _feishu_message_id 匹配送达记录。
    "coreman/runtime/worker/browser_file_cards.py": 1,
    # 群里的进展卡：按明文载荷键 _progress_stub 跳过换成链接的旧卡；个人助理不接任务
    "coreman/core/work_tasks/progress.py": 1,
    # 「待确认」消息流卡片 24 小时清理：按明文载荷键 _feed 筛出站记录
    "coreman/core/work_tasks/nudges.py": 1,
    # 平台自己排的切换作业各去了哪：只按明文载荷键 origin / target_relay_server_id
    # 筛 relay_switch 作业；个人助理只换席位，不会有这种作业。按人数（`_incoming`）和按预留的
    # 额度（`_reserved`，另取明文载荷键 auto.weight）各算一遍
    "coreman/core/bots/auto_switch_act.py": 5,
    # 自动切换记录页的排队中切换：按明文载荷键 auto 筛 relay_switch 作业；只列普通员工
    "coreman/api/routers/auto_switch.py": 1,
    # 同一台节点迁出的作业排队、某位员工有没有排着的迁出作业：只按明文载荷键 evacuate_node 筛
    # relay_switch 作业；个人助理不迁出
    "coreman/core/bots/evacuate.py": 2,
    # 取消群承接任务：按明文载荷键 api_task_id 找群主会话里它的续接轮；群承接不用于个人助理
    "coreman/core/api_tasks/control.py": 1,
    # 群承接任务的写操作：按明文载荷键 api_task_id 筛群主会话里的轮次；群承接不用于个人助理
    "coreman/core/api_tasks/writes.py": 1,
    # 引用的是哪个 API 任务：只按明文键 _feishu_message_id 找出站项，取的是 dedupe_key
    "coreman/core/api_tasks/recall.py": 1,
    # 首次上手引导：飞书回复改发文本后送没送到，只按明文键 _typing_task_id 找出站项，
    # 取 status / last_error；引导只看 standard 员工，个人助理不在内
    "coreman/core/onboarding.py": 1,
    "coreman/api/routers/chat_logs.py": 2,  # 关键词 ILIKE：助理记录搜不到，接受
    # 批量任务按发起人过滤：只用留明文的键 user_id
    "coreman/api/routers/system_batches.py": 1,
    # 补排执行中的批次：只看有没有 chunk、finished_at 两个键；个人助理不开放批量，没有封存的行
    "coreman/core/systems_catalog/batch.py": 2,
    "coreman/core/assistants/delivery_checks.py": 1,  # 盯消息的游标：取值后 open_value
    # 摘要卡片置灰：只按下划线开头的明文键（消息编号、平台写的待跟进编号）过滤与取值
    "coreman/core/assistants/digest.py": 2,
    "coreman/core/assistants/notes.py": 1,  # 列索引时 defer 掉正文，不读它
    "coreman/core/assistants/transcripts.py": 1,  # 上传时 defer 掉旧的转录，不读它
    # 明文键 serialize_session、stale_hold；提前等额度的任务按 quota_wait_since 筛：只有普通员工的
    # 载荷里这个键是明文，个人助理的筛不到，照旧等到原定时间；work_redo 只有任务会话的一轮才有
    "coreman/core/bus/tasks.py": 5,
    "coreman/core/work_tasks/turns.py": 1,  # 明文键 work_original：只有任务会话的一轮才有
    "coreman/core/work_tasks/folding.py": 1,  # 明文键 work_task_id：只有任务会话的一轮才有
    # 明文键 work_triggered_by / work_trigger / work_redo：只有任务会话的一轮才有
    "coreman/core/work_tasks/people.py": 4,
    # 过期没点的卡：任务会话里发的（个人助理不接任务，不封存），按 user_id / undelivered 取；
    # 已发出的卡只取明文键 _feishu_message_id
    "coreman/core/work_tasks/expiry.py": 3,
    "coreman/core/chat/busy_choice.py": 1,  # 明文键 platform_user_id
    "coreman/core/chat/quiet_notice.py": 1,  # 明文键 platform_user_id
    # 后台阶段的观察任务、排队消息：明文键 run_id / background_hold；个人助理不进后台阶段
    "coreman/core/chat/background_runs.py": 4,
    # 只处理群消息，助理不收群消息；别的机器人卡片的存档只取普通机器人的行（没有封存）
    "coreman/core/chat/group_observe.py": 3,
    # patch_state：助理的行取值后 open_value 再整块封存；普通机器人的行在库里 `||` 合并
    "coreman/core/chat/interactions.py": 2,
    "coreman/core/chat/session_switch.py": 2,  # 取值后 open_value
    "coreman/core/chat/topics.py": 1,  # 话题挂起标记：话题只在群里，助理不收群消息
    "coreman/core/escalations/media_recovery.py": 2,  # 明文键 escalation_id、message_id
    "coreman/core/escalations/service.py": 1,  # 下划线开头的明文键
    "coreman/core/feishu_docs/access.py": 2,  # 明文键 doc_links（取回的封装顶层就有）
    "coreman/core/feishu_docs/consent.py": 1,  # 下划线开头的明文键
    # 知识库读群对话：入站消息和对话记录都只取普通机器人的行（没有封存），个人助理的一概不读
    # 任务载荷只看明文键 solo（调度员的一轮）
    "coreman/core/kb/chats.py": 4,
    # 「给我的建议」读本人对话：只取普通员工（Bot.kind == standard）的行，个人助理的不读
    "coreman/core/usage_advice.py": 4,
    "coreman/core/knowledge/installation.py": 1,  # 明文键 skill_id
    "coreman/core/personal_schedules.py": 1,  # 明文键 user_id
    "coreman/core/reminders.py": 1,  # 明文键 user_id
    # 确认卡过期时找到发出去的那张卡：只按下划线开头的明文键（消息编号）取值
    "coreman/core/systems_catalog/confirm.py": 1,
    # 任务页看写操作全文、查正在写测试系统的一批：按暂存批次和任务回合的明文键筛；个人助理不接任务
    "coreman/core/systems_catalog/work_writes.py": 4,
    # 没送到的任务卡：按出站项里平台写的明文记号筛；个人助理不接任务
    "coreman/core/work_tasks/reach.py": 2,
    # 成员本机写操作待确认数：按明文键 user_id 计数（成员的确认单不属于个人助理）
    "coreman/core/systems_catalog/member_writes.py": 1,
    # 私聊建任务待确认数：按明文键 user_id 计数（个人助理不接任务工具）
    "coreman/core/work_tasks/chat_create.py": 1,
    # 调度员建任务群待确认数：同上，按明文键 user_id 计数（只有调度员有这个工具）
    "coreman/core/work_tasks/group_create.py": 1,
    # 调度员代切运行时待确认数：同上，按明文键 user_id 计数（只有调度员有这个工具）
    "coreman/core/work_tasks/runtime_switch.py": 1,
    # 因为节点断了给他排的切换作业做完没有：按明文载荷键 auto.trigger 筛 relay_switch 作业；
    # 个人助理不接任务
    "coreman/core/work_tasks/wakeups.py": 1,
    # 成员本机写操作改发飞书、执行中断后收口：按明文键 route、fallback_refused、result 筛选（成员的
    # 确认单不属于个人助理）
    "coreman/core/systems_catalog/member_tower.py": 3,
    # 明文键；后台阶段的排队（background_hold / background_offer）只给飞书普通员工；
    # 更新已发的排队卡片：下划线开头的消息编号与 card.task_id 的明文镜像
    "coreman/runtime/gateway_common/inbound.py": 15,
    "coreman/runtime/gateway_feishu/assistant_inbound.py": 1,  # 下划线开头的明文键
    # 下划线开头的明文键；任务提问卡点击按消息编号与 card.task_id 的明文镜像核对（同 card_actions）
    "coreman/runtime/gateway_feishu/reply_buttons.py": 4,
    "coreman/runtime/gateway_feishu/transport.py": 2,  # 下划线开头的明文键
    "coreman/runtime/scheduler/reaper.py": 1,  # 任务报错：取值后 open_value
    "coreman/runtime/worker/busy_choice.py": 2,  # 明文键 platform_user_id
    # 批准之后的那一轮排上了没有：按载荷键 work_trigger 筛；个人助理不接任务，没有封存的行
    "coreman/runtime/worker/chat/work.py": 1,
    # 判断任务的明文载荷键 mentioned：只有群聊调度员的判断任务带，个人助理不旁听群聊
    "coreman/runtime/worker/group_observe.py": 1,
    # 停下前的确认卡：下划线开头的明文键（消息编号、目标任务）
    "coreman/runtime/worker/stream_stop.py": 2,
    "coreman/runtime/worker/card_actions.py": 2,  # 明文键与 card.task_id 的明文镜像
    "coreman/runtime/worker/chat/feishu_quote.py": 4,  # 两处取值后 open_value，两处明文键过滤
    # 等确认的消息到期收卡：只取下划线开头的明文键（消息编号），按 card.task_id 的明文镜像筛
    "coreman/runtime/worker/chat/queued_batch.py": 2,
    # 中途插话：明文键 platform_user_id
    "coreman/core/chat/steering.py": 2,
    "coreman/runtime/worker/chat/steering.py": 1,
    "coreman/runtime/worker/choice_flow.py": 1,  # card.task_id 的明文镜像
}
# 文件 → 提到内容列的裸 SQL 条数。
RAW_STATEMENTS = {
    # 认领：只读明文键；久等的任务各在等什么：载荷的明文键与 activity 的明文键 at
    "coreman/core/bus/tasks.py": 2,
    "coreman/core/escalations/media_recovery.py": 1,  # 只读明文键
    "coreman/runtime/worker/chat/feishu_docs.py": 1,  # `payload || …` 追加明文键 doc_links
    # `payload || …` / `payload - …` 加减明文键 solo_group；只对普通员工（个人助理不判断）
    "coreman/runtime/worker/chat/solo.py": 2,
    # `payload || …` 追加明文键 private_log：对话记录跟着来源那一轮只给本人看
    "coreman/core/chat/solo_group.py": 1,
    "coreman/runtime/worker/credential_cards.py": 2,  # `#-` 之后对助理的行再经 ORM 删一次
}
# 文件 → insert / update / 构造这些模型的语句条数：内容列都经过 sealed.seal_values，或只写元数据。
# 在已登记的文件里新增一条写语句同样会失败。
WRITE_STATEMENTS = {
    # 文件确认经 ORM 新建交互状态，参数已加密，个人助理的状态再由 flush 钩子封存。
    "coreman/core/feishu_personal/browser_files.py": 1,
    # 受管扩展仅更新交接范围和读取计数，不取转录内容或个人配置。
    "coreman/core/assistants/extensions.py": 1,
    "coreman/core/assistants/extension_tools.py": 1,
    "coreman/core/api_tasks/service.py": 1,  # 合成入站事件，载荷封存
    "coreman/core/work_tasks/execute.py": 1,  # 任务开工的合成入站事件，载荷封存
    # 调度单：经 ORM 新建（flush 钩子封存目标员工与问题）
    "coreman/core/assistants/approvals/dispatching.py": 1,
    # 代理写操作的审批单：经 ORM 新建（flush 钩子封存完整请求）
    "coreman/core/assistants/approvals/proxied.py": 1,
    # 审批单：经 ORM 新建（flush 钩子封存）；本轮结束时合并提交的各项（含没提交成、另建的失败行）
    # 同样经 ORM 新建
    "coreman/core/assistants/approvals/service.py": 3,
    # 一轮里暂存的飞书写：经 ORM 新建与修改，flush 钩子用所有者的数据密钥封存暂存的内容；
    # 作废没交出去的批次时记一条待汇报，同样经 ORM 新建
    "coreman/core/assistants/approvals/batch.py": 2,
    # 投递：绑定任务号、记「交回过」、记已交回、放回、作废，五条都只写元数据
    "coreman/core/assistants/delivery.py": 5,
    # 摘要：待汇报经 ORM 新建（flush 钩子封存正文）；另一条只写发出时间
    "coreman/core/assistants/digest.py": 2,
    # 顺带检查：入提醒条目（摘要封存）；交回后被撤回的条目作废（只写状态）
    "coreman/core/assistants/delivery_checks.py": 2,
    # 调度公共员工：经 ORM 新建一行求助（flush 钩子封存问题与标题）
    "coreman/core/assistants/dispatch.py": 1,
    # 待跟进：经 ORM 新建（flush 钩子封存）；另三条只把到期的推后条目改回未结、
    # 刷新被外部事件推动的条目的进展时间、审批单有了决定时按 id 刷新进展时间
    "coreman/core/assistants/followups.py": 4,
    # 缺口：经 ORM 新建（flush 钩子封存要什么）；之后的改动同样经 ORM
    "coreman/core/assistants/gaps.py": 1,
    # 子任务：经 ORM 新建（flush 钩子封存）；之后的改动同样经 ORM
    "coreman/core/assistants/jobs.py": 1,
    # 知识库：经 ORM 新建（flush 钩子封存）；改写同样经 ORM
    "coreman/core/assistants/notes.py": 1,
    # 所有者反馈：经 ORM 新建（flush 钩子封存原话）
    "coreman/core/assistants/owner_feedback.py": 1,
    # 从现在开始：已结束子任务记为不必投回，只写投回状态与时间
    "coreman/core/assistants/reset.py": 1,
    "coreman/core/assistants/settings.py": 1,  # 按默认值建行，不写内容列
    # 转录：派出前写交接编号、没到过节点的轮次清掉交接编号（都是元数据）；内容经 ORM 写入，
    # flush 钩子封存
    "coreman/core/assistants/transcripts.py": 2,
    # 盯消息：登记缺行的助理、意外失败后往后推，都只写调度用的列
    "coreman/core/assistants/watch.py": 2,
    # 收件箱：入箱经 seal_values 封存摘要；压着与四种作废只改级别、状态与时间
    "coreman/core/assistants/watch_inbox.py": 6,
    "coreman/core/bus/outbox.py": 8,  # add 封存载荷；其余只写状态与 last_error
    "coreman/core/bus/streams.py": 6,  # update_state / complete 封存；其余只写元数据
    # enqueue / finish 封存；其余只写状态（含逐个与整批两条心跳），或把等额度、等重来的任务的
    # run_after 提前
    "coreman/core/bus/tasks.py": 9,
    # 交互状态：open_state 经 ORM 新建（flush 钩子封存）、patch_state 两条（助理的封存后写回）；
    # 其余只写状态
    "coreman/core/chat/interactions.py": 5,
    "coreman/core/chat/chat_logs.py": 5,  # 五处都封存
    # 后台阶段结束时放行排队的消息：只改 run_after、去掉明文键 background_hold；个人助理不进后台阶段
    "coreman/core/chat/background_runs.py": 1,
    "coreman/core/pricing.py": 1,  # 补算成本：只写 cost_usd
    # 云服务审批的挂起单：新建时没有理由；另一条只写状态。理由经 ORM 写入，flush 钩子封存
    "coreman/core/cloud_proxy/service.py": 2,
    # 个人助理云服务写操作确认：经 ORM 新建与修改，flush 钩子用所有者的数据密钥封存暂存的请求
    "coreman/core/cloud_proxy/confirm.py": 1,
    # 外部系统的写操作确认：新建挂起单，没有理由；说明是明文列，个人助理的不写进去
    "coreman/core/cloud_proxy/outside.py": 1,
    "coreman/core/feishu_docs/confirm.py": 1,  # 群聊写入确认：经 ORM 新建，flush 钩子封存
    "coreman/core/work_tasks/chat_create.py": 1,  # 私聊建任务确认：经 ORM 新建，flush 钩子封存
    # 调度员建任务群确认：经 ORM 新建，flush 钩子封存（调度员不是个人助理，实际不封存）
    "coreman/core/work_tasks/group_create.py": 1,
    # 任务群解散确认：经 ORM 新建，flush 钩子封存（调度员不是个人助理，实际不封存）
    "coreman/core/work_tasks/group_manage.py": 1,
    # 按批收尾：上一批没点的解散群确认卡作废，只写状态
    "coreman/core/work_tasks/batches.py": 1,
    # 调度员代切运行时确认：经 ORM 新建，flush 钩子封存（调度员不是个人助理，实际不封存）
    "coreman/core/work_tasks/runtime_switch.py": 1,
    # 业务系统写操作确认：经 ORM 新建与修改，flush 钩子封存（暂存的请求另以任务为 AAD 加密）
    "coreman/core/systems_catalog/confirm.py": 1,
    # 成员本机写操作确认：经 ORM 新建，flush 钩子封存（暂存的请求另以确认单与成员为 AAD 加密）
    "coreman/core/systems_catalog/member_writes.py": 1,
    # 批量写操作的批次：经 ORM 新建与修改（各项在自己的表里按批次和行号加密）；个人助理不开放
    "coreman/core/systems_catalog/batch.py": 1,
    "coreman/runtime/gateway_common/inbound.py": 1,  # 入站事件，载荷封存
    # 已发消息的正文存档，封存；建投递行时没有内容（layout 之后经 ORM 改，由 flush 钩子封存）
    "coreman/runtime/gateway_feishu/transport.py": 2,
    "coreman/runtime/scheduler/reaper.py": 1,  # 结掉漏网的进行中记录，报错信息封存
    "coreman/runtime/worker/assistant_bot_help.py": 1,  # 入站事件的替身：不加入会话、不落库
    "coreman/runtime/worker/platform_turn.py": 1,  # 入站事件的替身：不加入会话、不落库
}


def _model(node: ast.expr) -> str | None:
    """`Task` 或 `models.Task` 这样的引用指向的模型名。"""
    name = (
        node.id
        if isinstance(node, ast.Name)
        else node.attr
        if isinstance(node, ast.Attribute)
        else None
    )
    return name if name in CONTENT else None


def _called(node: ast.Call) -> str:
    func = node.func
    return (
        func.id
        if isinstance(func, ast.Name)
        else func.attr
        if isinstance(func, ast.Attribute)
        else ""
    )


def _sources() -> Iterator[tuple[str, ast.AST]]:
    for path in sorted((ROOT / "coreman").rglob("*.py")):
        relative = path.relative_to(ROOT).as_posix()
        if relative.startswith("coreman/core/db/models/"):
            continue
        yield relative, ast.parse(path.read_text(encoding="utf-8"))


def _is_entity_select(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Call)
        and _called(node) == "select"
        and any(_model(arg) for arg in node.args)
    )


def _is_column_reference(node: ast.AST) -> bool:
    if not isinstance(node, ast.Attribute):
        return False
    model = _model(node.value)
    return model is not None and node.attr in CONTENT[model]


def _is_raw_statement(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and RAW_SQL.search(node.value) is not None
        and CONTENT_WORDS.search(node.value) is not None
    )


def _is_write(node: ast.AST) -> bool:
    if not isinstance(node, ast.Call):
        return False
    if _called(node) in CONTENT:
        return True
    return (
        _called(node).endswith(("insert", "update"))
        and bool(node.args)
        and bool(_model(node.args[0]))
    )


def _count(matches: object) -> dict[str, int]:
    assert callable(matches)
    found: dict[str, int] = {}
    for relative, tree in _sources():
        count = sum(1 for node in ast.walk(tree) if matches(node))
        if count:
            found[relative] = count
    return found


def test_every_entity_select_is_reviewed() -> None:
    assert _count(_is_entity_select) == ENTITY_SELECTS


def test_every_content_column_reference_is_reviewed() -> None:
    assert _count(_is_column_reference) == COLUMN_REFERENCES


def test_every_raw_statement_on_content_is_reviewed() -> None:
    assert _count(_is_raw_statement) == RAW_STATEMENTS


def test_writes_stay_in_the_sealing_layer() -> None:
    assert _count(_is_write) == WRITE_STATEMENTS
