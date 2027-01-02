"""用户可见文案。代码里不得散落硬编码提示；测试从这里取期望值。"""

from __future__ import annotations

HELP_ZH = """📖 **命令列表**

🔄 **会话管理:**
• `reset` / `new` / `clear` / `重置` / `清空` - 重置当前会话，开始新对话
• `stop` / `停止` / `暂停` / `停` - 中断正在进行的任务
• `sessions` / `会话列表` - 查看最近会话，回复序号切换

❓ **帮助:**
• `help` / `帮助` / `?` / `？` - 显示此命令列表

命令前可加 `/`，例如 `/new`；飞书中输入 `/` 可选择已配置的斜杠指令。

💬 除以上命令外，直接输入任何内容即可与 AI 对话"""

HELP_JA = """📖 **コマンド一覧**

🔄 **セッション管理:**
• `reset` / `new` / `clear` / `重置` / `清空` - 現在のセッションをリセットして新しい会話を始める
• `stop` / `停止` / `暂停` / `停` - 実行中のタスクを中断する
• `sessions` / `会话列表` - 最近の会話を表示し、番号を返信して切り替える

❓ **ヘルプ:**
• `help` / `帮助` / `?` / `？` - このコマンド一覧を表示

コマンドの前に `/` を付けても使えます（例：`/new`）。
飛書では `/` を入力すると設定済みのスラッシュコマンドを選べます。

💬 上記以外の入力はそのまま AI との会話になります"""

MESSAGES: dict[str, dict[str, str]] = {
    "zh": {
        "session_reset_ok": "✅ 会话已重置，开始新的对话。",
        "session_reset_failed": "⚠️ 会话重置失败，请稍后重试。",
        "new_session_divider": "新会话",
        "new_session_hint": "之前的对话不再作为上下文",
        "stopped": "⏹ 已停止当前任务。",
        "nothing_running": "没有正在运行的任务。",
        "stopped_own": "⏹ 已停止你交代的任务。群里其他人交代的任务不受影响，还在继续。",
        "nothing_running_own": (
            "你没有正在执行的任务，这次没有停下任何任务。"
            "群里其他人交代的任务还在继续，要停下请交代的人自己发「停止」。"
        ),
        "task_stopped_suffix": "\n\n⏹ 任务已被用户停止。",
        "superseded_suffix": "\n\n⏹ 已收到新消息，上一个任务自动停止。",
        "session_busy": "⚠️ 上一轮任务迟迟未能停止，这条消息暂时无法处理，请稍后重新发送。",
        "observe_muted": "好的，接下来 2 小时我在这个群里只在被 @ 时说话。",
        "observe_unmuted": "好的，需要我的时候我会主动说话。",
        "help": HELP_ZH,
        "no_permission": "⚠️ 抱歉，您没有使用此机器人的权限。\n\n如需开通权限，请联系管理员。",
        "unsupported_message": "暂不支持该类型的消息，请发送文字。",
        "ask_user_unsupported": (
            "AI 需要向您提问确认，该交互功能将在下一版本开放；请换一种更明确的表述重新发送。"
        ),
        # 保留 ask_user_unsupported：提问轮已经开放（见 chat_handler._open_choice），
        # 但降级路径（平台不支持卡片）随时可能要用回它，删了就得重新翻一遍。
        "ask_user_invalid": "AI 发起了提问但内容无效，请换一种表述重新发送。",
        "choice_cancelled": "已取消选择。",
        "answer_recorded": "✓ 已记录回答：{answer}",
        "choice_generating": "已提交，结果会在此对话回复。",
        # 提交轮（choice_submit）：答案送回模型的那一轮全程主动推送，没有 stream 撑场面。
        "submit_heartbeat": "⏳ AI 仍在处理中（已耗时 {seconds} 秒），请稍候…",
        "choice_duplicate": (
            "🔄 AI 正在处理您之前提交的答案，请稍候。若长时间无响应可发送「取消」重置。"
        ),
        "choice_config_changed": "机器人配置已变更，之前的提问已失效，请重新发送消息。",
        "choice_submit_done": "已收到您的选择，处理完成。",
        # 飞书上点了往上翻出来的旧题目卡片时的点击提示。
        "choice_answered_toast": "这一题已经答过了，不用再选",
        # 限流切换卡片点完之后回给用户的告知卡：标题进 main_title.title，
        # 正文进 sub_title_text。卡面其余字样（选项、按钮）在 cards.py 里。
        "rl_expired_title": "⏰ 已过期",
        "rl_expired_desc": "卡片已过期（30 分钟有效），请重新触发",
        "rl_replaced_title": "ℹ️ 已被新卡片替代",
        "rl_replaced_desc": "您已收到更新的切换提示，请处理新卡片",
        "rl_no_option_title": "⚠️ 未选择选项",
        "rl_no_option_desc": "请重新选择",
        "rl_wait_title": "⏳ 已选择继续等待",
        "rl_wait_desc": "继续使用 **{current}** 等待额度恢复。",
        "rl_switching_title": "🔄 正在切换…",
        "rl_switching_desc": "正在将 **{current}** 切到 **{target}**，请稍候。",
        "rl_unknown_title": "⚠️ 未识别的选项",
        "rl_unknown_desc": "option={option}",
        # 模板卡片的卡面文字（cards.py 渲染）：zh 默认文案。
        "card_source_ai": "AI 助手",
        "card_source_dispatch": "服务调度",
        "card_source_ai_dispatch": "AI 助手 · 服务调度",
        "card_q_prefix": "❓ 问题",
        "card_q_single": "❓ 请选择",
        "card_option_fallback": "选项 {n}",
        "card_option_other": "其他（发消息输入）",
        "card_submit_choice": "确认选择",
        "card_answered_prefix": "✅ 已答 · 问题",
        "card_answered_single": "✅ 已回答",
        "card_answered_sub": "您的回答：{answer}",
        # 一个选项都没勾就提交时写进回执卡、也写进送回模型的答案里。
        "card_no_selection": "(未选择)",
        "card_waiting_title": "✏️ 请输入您的答案",
        "card_waiting_option": "等待输入中，请直接发送消息",
        "card_waiting_submit": "等待输入",
        "card_expired_title": "已过期",
        "card_expired_desc": "选择会话已过期，请重新发送消息",
        "brief_q_prefix": "**问题 {index}/{total}**",
        "brief_q_single": "**请选择**",
        "brief_option_other": "- **其他** — 直接发送文字作为回答",
        # 答完一轮后回给模型的文本，不是给用户看的：ja 与 zh 同文（理由同 media_prompt_*）。
        "answers_header": "[用户选择回答]",
        "answers_unanswered": "(未回答)",
        # 限流切换卡（switch_offer_card）的卡面文字。
        "rl_offer_title": "⚠️ 当前运行时已触发额度限制",
        "rl_offer_desc": (
            "运行时 **{current}** 已耗尽，是否切换到周额度更空闲的运行时 "
            "**{target}**（7天使用率 {pct}）？"
        ),
        "rl_offer_opt_switch": "切换到 {target}",
        "rl_offer_opt_wait": "保持 {current} 等待额度恢复",
        "rl_offer_submit": "确定",
        "rl_pct_unknown": "未知",
        # 额度表、倒计时与预警（rate_limit.py）：zh 默认文案。
        "rl_reset_done": "已重置",
        "rl_later": "稍后",
        "rl_ago_just_now": "刚刚",
        "rl_ago_minutes": "{n} 分钟前",
        "rl_ago_hours": "{h}h{m}m 前",
        "rl_quota_title": "\n\n---\n**📊 服务器额度总览**\n",
        "rl_quota_head": "| 运行时 | 模型 | 5小时额度 | 7天额度 |",
        "rl_quota_probed": "↳采集于 {ago}",
        "rl_quota_footer": "_📡 使用率每 15 分钟采集一次，倒计时按当前时间实时推算。_",
        "rl_probed_note": "（采集于 {ago}）",
        "rl_warn_both": (
            "\n\n---\n"
            "⚠️ **额度提醒**：本运行时额度即将耗尽{note}\n"
            "- 5 小时额度：{p5}%（约 {reset5} 后重置）\n"
            "- 7 天额度：{p7}%（约 {reset7} 后重置）"
        ),
        "rl_warn_5h": (
            "\n\n---\n⚠️ **额度提醒**：本运行时 5 小时额度已用 {pct}%{note}，约 **{reset}** 后重置"
        ),
        "rl_warn_7d": (
            "\n\n---\n⚠️ **额度提醒**：本运行时 7 天额度已用 {pct}%{note}，约 **{reset}** 后重置"
        ),
        # 切换执行完（relay_switch 任务）之后发回聊天的回执，不是卡片。
        "relay_switch_ok": (
            "✅ **已切换运行时**\n\n"
            "- 来源：{current}\n"
            "- 目标：{target}\n"
            "- 详情：{detail}\n\n"
            "_提示：{context}刚才因额度中断的那条请重新发送一次。_"
        ),
        "relay_switch_context_kept": "对话上下文已原样带过去，接着聊就行；",
        "relay_switch_context_partial": (
            "有 {n} 个对话没能原样带过去，已按最近的对话记录接上，较早的细节可能要再说一次；"
        ),
        "relay_switch_failed": (
            "❌ **切换运行时失败**\n\n"
            "- 来源：{current}\n"
            "- 目标：{target}\n"
            "- 原因：{detail}\n\n"
            "_可去管理台手动处理，或稍后重试。_"
        ),
        "relay_switch_forbidden": "权限不足，您可能已被移出该机器人的管理员",
        "relay_switch_detail": "模型：{model}",
        "relay_error": "抱歉，AI 连接出现错误（运行时 {relay}），请稍后再试。",
        "runtime_offline": (
            "抱歉，这位 AI 员工所在的运行时节点（{relay}）现在离线，这条消息没有处理。"
            "节点恢复之前重发也是一样，请等它恢复后再发，或联系管理员处理。"
        ),
        "runtime_draining": (
            "抱歉，这位 AI 员工所在的运行时节点（{relay}）正在维护，暂时不接新消息，"
            "这条消息没有处理。请等维护结束后再发，或联系管理员处理。"
        ),
        "runtime_unconfigured": (
            "抱歉，这位 AI 员工还没有配置好可用的运行时，这条消息没有处理。"
            "请联系这位 AI 员工的管理员处理。"
        ),
        "external_model_unavailable": (
            "抱歉，这位 AI 员工绑定的外部模型当前不可用（供应商或绑定可能已停用）。"
            "请联系管理员处理。"
        ),
        "runtime_busy": "抱歉，运行时 {relay} 正忙，排队等待超时仍未开始处理，请稍后再试。",
        "credential_expiring": (
            "抱歉，运行时 {relay} 的 AI 登录令牌正在更新，这条消息没有处理。"
            "请过几分钟再发一次；如果一直这样，请联系管理员检查节点上的 AI 登录。"
        ),
        "workspace_prepare_failed": (
            "抱歉，运行时 {relay} 没能准备好这个会话的工作目录，这次没有开始处理"
            "（{reason}）。重发一次多半还是这样，请联系管理员到节点上看一下，"
            "或发送 /new 开启新会话。"
        ),
        "runtime_control_lost": (
            "原因：本机运行时已放弃本轮请求（control_lost）。"
            "请检查节点的控制轮询超时、控制租约失效或运行时停止日志。"
        ),
        # 一轮做到一半被打断的收尾说明，各处同一个句式：发生了什么（interrupt_run / stuck /
        # hard_ttl / worker_lost）+ 已完成的内容在哪（interrupt_kept_*）+ 下一步。下一步只有
        # 两句：运行时有过输出、会话里记着做到哪的说 interrupt_continue，否则说 interrupt_resend。
        "interrupt_run": "这一轮中断了（运行时 {relay}），没有做完。",
        "interrupt_stuck": (
            "这一轮已经 {minutes} 分钟没有任何动静（不是在等已知的长任务），"
            "平台判断卡住了，已自动停止。"
        ),
        "interrupt_hard_ttl": (
            "这一轮已经运行了 {minutes} 分钟，超过单次最长运行时间，已自动停止。"
        ),
        "interrupt_worker_lost": "平台处理这条消息时意外中断了，这一轮没有做完。",
        "interrupt_kept_above": "已经写出的内容保留在上面。",
        "interrupt_kept_partial": "已经做的修改可能保留了一部分。",
        "interrupt_continue": "回复「继续」（群聊里请 @ 我），我会从停下的地方接着做。",
        "interrupt_resend": "这一轮还没有任何产出，请把刚才的消息重新发送一次。",
        "interrupt_run_repeat": "如果反复中断，请发送 /new 开启新会话，或把任务拆小一些。",
        "interrupt_group_notice": "刚才这条处理中断了（{reason}），详情见上面的卡片。",
        "relay_error_text": "⚠️ AI 服务返回了错误，请稍后重试。",
        "model_refused": (
            "⚠️ 这一轮被模型安全策略拒答了：模型服务判定内容可能有网络安全风险，没有继续。"
            "运行时本身正常，原样重发多半还是一样，可以交给用其他模型的 AI 员工来做。"
        ),
        "empty_stream": (
            "⚠️ AI 服务返回了空回复，可能是服务瞬时异常，请重试。"
            "若多次失败请联系管理员。📎 [查看会话记录]({url})"
        ),
        "no_text_with_tools": (
            "任务已执行（调用了 {n} 次工具），但 AI 未返回文字总结，产物可查看 [会话记录]({url})。"
        ),
        "no_text_no_tools": "AI 已完成处理，但未生成文本回复。请尝试换个方式描述您的需求。",
        "done_suffix": "\n\n✅ 回复已生成",
        "background_started_suffix": "\n\n⏳ 已在后台开始 {n} 项，完成后会逐条回复在这条消息下",
        "steered_line": "💬 已看到你的补充：{text}",
        "steered_image": "[图片]",
        "steer_waiting_title": "收到你的补充",
        "steer_waiting": "我正在跑一条命令，跑完就看。不想等的话，可以现在就停下，照你说的接着改。",
        "steer_read_title": "已看到你的补充",
        "steer_read_desc": "正在照着调整。",
        "live_joined_line": "🔁 接着后台进行中的会话处理，后台还有 {n} 项在跑",
        "live_merged_note": "\n\n（后台任务 {which} 在这一轮里完成，结果可能已并入这条回复）",
        "live_running_suffix": (
            "\n\n⏳ 后台还有 {n} 项在跑，完成后会回复在「{origin}」那条消息下并 @ 你"
        ),
        "live_running_suffix_plain": (
            "\n\n⏳ 后台还有 {n} 项在跑，完成后会回复在开工那条消息下并 @ 你"
        ),
        "background_done_prefix": "**后台任务 {which} 完成**",
        "background_turn_prefix": "**后台任务有新进展**",
        "background_stopped_notice": (
            "⏹ 后台任务已停止（已跑 {elapsed}）。没做完的：\n{lines}\n\n"
            "回复「继续」（群聊里请 @ 我），我会从停下的地方接着做。"
        ),
        "background_switched_notice": (
            "⏹ 这位 AI 员工的运行时或模型刚换过，后台任务随之停止（已跑 {elapsed}）。没做完的：\n"
            "{lines}\n\n"
            "回复「继续」（群聊里请 @ 我），我会从停下的地方接着做。"
        ),
        "background_expired_notice": (
            "⏹ 后台任务到了任务时限，已停止（已跑 {elapsed}）。没做完的：\n{lines}\n\n"
            "回复「继续」（群聊里请 @ 我），我会从停下的地方接着做。"
        ),
        "background_lost_notice": (
            "❌ 后台任务因运行节点中断而停止（已跑 {elapsed}）。工作区里已经写下的改动还在。"
            "回复「继续」（群聊里请 @ 我），我会从停下的地方接着做。"
        ),
        "busy_bg_title": "后台任务还在进行",
        "busy_bg_ask": "上一位提问人交代的 {n} 项后台任务还在跑，你的消息会等它们做完再处理。",
        "busy_bg_opt_wait": "等后台做完",
        "busy_bg_opt_stop": "停掉后台任务，先处理我的",
        "busy_bg_wait_title": "好的，等后台做完",
        "busy_bg_wait_desc": "后台任务结束后接着处理你的消息。",
        "busy_bg_stopped_title": "正在停掉后台任务",
        "busy_bg_stopped_desc": "后台任务停下后马上处理你的消息。",
        "busy_bg_done_title": "后台已经结束",
        "busy_bg_done_desc": "你的消息会照常处理。",
        "live_stop_confirm_title": "确定停下吗？",
        "live_stop_confirm_desc": "停下这次回答会同时停掉 {n} 个后台任务。",
        "live_stop_confirm_ok": "确定停下",
        "live_stop_confirm_cancel": "不停了",
        "session_link_prefix": "📎 查看实时聊天记录：[链接>>]({url})\n\n",
        "thinking_start": "🤔 正在思考中...",
        "thinking_end": "回复生成完成",
        "running_indicator": "\n\n⏳ 正在运行中...",
        "running_indicator_long": "\n\n⏳ 正在运行中，我会在完成后提醒您🔔",
        "truncated_suffix": "\n\n📎 内容较长已截断，查看完整内容：[链接>>]({url})",
        "thinking_truncated": "... (思考内容过长，仅显示最新部分) ...",
        "timeout_pre_warning": "⏳ 任务仍在处理中，即将切换为后台运行，完成后自动推送结果...",
        "timeout_background_progress": (
            "⏳ 任务耗时较长，仍在后台运行中。后续进展将自动推送，请留意消息通知。"
        ),
        "timeout_background_final": (
            "⏳ 任务耗时较长，仍在后台运行中。完成后将自动推送结果，请留意消息通知。"
        ),
        "session_link_suffix": "\n\n📎 查看实时执行过程：[链接>>]({url})",
        # 会话查看页（浏览器打开）对登录了但看不了的人显示。群聊、别人的私聊、不存在的会话
        # 共用这一段：两种情况都要讲到，又不能说出眼前这一份是哪一种。
        "session_view_denied": (
            "当前登录的账号不能查看这份会话记录。群聊的会话记录只有管理员可以查看，"
            "需要时请联系管理员；你自己私聊的记录，可以从自己私聊回复里的链接打开，"
            "别人的私聊记录不能查看。"
        ),
        "bg_progress_prefix": "⏳ 任务仍在运行中...\n\n",
        "bg_progress_prefix_at": "⏳ 任务仍在运行中 · {at}\n\n",
        "bg_degraded": (
            "⏳ 任务仍在后台运行（已推送 {n} 段进展，后续输出较多，转为低频提醒，不再逐段推送）。"
            "📎 完整执行过程见：[链接>>]({url})"
        ),
        "bg_truncated": "...(本段过长已截断，完整见 [链接>>]({url}))",
        "bg_done_prefix": "✅ 回复已生成\n\n",
        "bg_done_plain": "✅ 回复已生成",
        "bg_ttl_expired": "⏳ {notice}{link}",
        "long_task_done": "✅ 回复已生成（耗时 {seconds} 秒），请查看上方内容。",
        # 定时任务推送（cron_handler / scheduler.cron）：头尾让用户分清定时推送与对话回复。
        "cron_push_header": "**{name}**\n> 机器人：{bot} | 耗时：{seconds} 秒\n\n",
        "cron_push_footer": "\n\n---\n⏰ 此消息由定时任务自动推送，不在当前对话上下文中。",
        # 业务系统代员工发起的 API 任务：独立会话，结果发在私聊里，尾注同定时任务。
        "api_push_footer": "\n\n---\n🔗 此消息由 API 任务推送，不在当前对话上下文中。",
        "cron_failed": "**定时任务执行失败**\n> 任务：{name}\n> 机器人：{bot}\n> 原因：{reason}",
        # 接连失败的降噪、没有变化不推送（见 core.cron.quiet）。
        "cron_failed_first": "\n\n如果接着失败，每天最多提醒一次；恢复后会告诉你。",
        "cron_failed_again": (
            "\n\n已经连续失败 {count} 次。没恢复之前每天最多提醒一次，每次的原因见运行记录。"
        ),
        "cron_recovered_notice": "> ✅ 已恢复，此前连续失败 {count} 次\n\n",
        "cron_recovered": (
            "**定时任务已恢复**\n> 任务：{name}\n> 机器人：{bot}\n> 此前连续失败 {count} 次\n\n"
            "这次运行正常，没有需要推送的内容。"
        ),
        "cron_stopped": (
            "**定时任务已停用**\n> 任务：{name}\n> 机器人：{bot}\n> 停用前连续失败 {count} 次\n\n"
            "不会再执行，也不会再提醒。要继续用，请处理好失败原因后重新启用。"
        ),
        "cron_nothing_to_report": "这次运行正常，没有需要推送的内容。",
        "cron_worker_lost": "执行进程中断，请查看运行记录",
        # 跑完了但任务要的结果没做成（模型以 CRON_INCOMPLETE 行结尾，见 core.cron.outcome）。
        "cron_incomplete_notice": "> ⚠️ 本次未完成：{reason}\n\n",
        "cron_incomplete_owner": (
            "**定时任务本次未完成**\n> 任务：{name}\n> 机器人：{bot}\n> 原因：{reason}\n\n"
            "结果已按原接收人推送。如果任务需要调整，请在管理台修改。"
        ),
        "cron_result_truncated": "\n\n…（结果过长，已截断，仅保留前 {limit} 个字符）",
        "cron_delivery_truncated": "\n\n…（内容过长，已截断，完整结果见定时任务运行记录）",
        "queued_notice": "⏳ 当前使用人数较多，您的请求已排队 {seconds} 秒，现在开始处理…",
        "observe_ack": "我看一下。",
        "observe_timeout": "这个要多花些时间，需要的话 @我，我接着处理。",
        "observe_ack_vetoed": "看了一下，这个不需要我处理。",
        "observe_ack_failed": "这个我没处理成，需要的话 @我 再看。",
        "dispatch_rate_limited": (
            "我所在运行时的额度用完了，这条暂时安排不了。要找哪位同事请直接 @ 他；"
            "也请管理员给我换一个运行时。"
        ),
        "observe_intro": (
            "（我是{name}，会留意群里的消息，和我职责相关的会主动回答；"
            "不需要我时 @我 说「安静」。）"
        ),
        "inbound_lost": "抱歉，平台暂时出了点问题，刚才的消息或操作没有收到，请稍后再试一次。",
        "group_queued": "收到，我先把手上的事做完，接着就处理这个。",
        "switch_in_progress": "正在换运行时，换好后自动处理这条消息，不用重发。",
        "switch_in_progress_eta": (
            "正在换运行时，预计还要大约 {seconds} 秒，换好后自动处理这条消息，不用重发。"
        ),
        "switch_in_progress_stage": (
            "正在换运行时，现在{stage}，换好后自动处理这条消息，不用重发。"
        ),
        "switch_still": ("还在换运行时，已经 {m} 分钟了，现在{stage}。换好后自动处理，不用重发。"),
        "switch_stage_drain": "在等手上的活做完",
        "switch_stage_files": "在搬工作文件",
        "switch_stage_sessions": "在搬对话记录",
        "switch_stage_check": "在做准备和核对",
        "switch_held_toast": "正在换运行时，换好后自动处理这次点击，不用再点",
        # 额度用完时自动换运行时（全平台自动切换为「开」时）。
        "auto_switch_continuing": "额度用完了，正在换一个运行时接着做",
        "auto_switch_model_changed": "额度原因，已改用 {model} 接着处理",
        "auto_switch_waiting_at": ("各运行时的额度都用完了，预计 {time} 恢复后自动继续，不用重发"),
        "auto_switch_waiting_in": (
            "各运行时的额度都用完了，预计 {duration} 后恢复并自动继续，不用重发"
        ),
        "auto_switch_still_waiting": "额度还没恢复，恢复后自动继续，不用重发",
        "auto_switch_waiting_evacuation": (
            "额度用完了，我正排队等着迁到别的运行时，迁好后自动处理这条消息，不用重发"
        ),
        "auto_switch_wait_expired": (
            "运行时额度等了 7 天仍未恢复，这条消息没有处理，需要的话请重新发送"
        ),
        # 额度用完、没有自动切换接手的一轮，运行时的告示换成这两句（quota_exhausted_text）。
        # 前一句说发生了什么、何时恢复（告示里认不出时间就不写），后一句说现在可以怎么办。
        "quota_exhausted": "这位 AI 员工的额度用完了，这次没有处理完。",
        "quota_exhausted_at": "这位 AI 员工的额度用完了，这次没有处理完，预计 {time} 恢复。",
        "quota_exhausted_in": (
            "这位 AI 员工的额度用完了，这次没有处理完，预计 {duration} 后恢复。"
        ),
        "quota_exhausted_next": "可以等恢复后重新发送，或联系这位 AI 员工的管理员切换运行时。",
        "quota_exhausted_next_admin": "可以等恢复后重新发送，或现在切换到别的运行时。",
        # 任务会话的一轮、任务已停在等额度自动接着做的：后一句换成这句，不叫人重发。
        "quota_exhausted_next_task": "任务会在额度恢复后自动接着做，不用重新发送。",
        "assistant_private_only": (
            "这个应用是个人助理，只支持私聊，我已经退出刚才的群。有事请直接私聊我。"
        ),
        "busy_title": "上一条还在处理",
        "busy_ask": "这条要怎么处理？",
        "busy_default": "不选的话，上一条做完会接着处理这条；等得久的话，开工前会再问你一次。",
        "busy_stale_title": "这些消息等了 {m} 分钟，还要处理吗？",
        "busy_stale_more": "……前面还有 {n} 条",
        "busy_stale_hint": "不点就不处理，{h} 小时后作废。想改需求直接发新消息，会和这些一起处理。",
        "busy_opt_resume": "继续处理",
        "busy_opt_drop": "不用了",
        "busy_resumed_title": "好的，马上处理",
        "busy_resumed_desc": "这些消息会合在一起处理。",
        "busy_dropped_title": "好的，不处理了",
        "busy_dropped_desc": "需要的话请重新发送。",
        "topic_title": "这个话题要接着群里的上下文吗？",
        "topic_ask": (
            "这是我在这个话题里的第一条。选「独立开启新会话」，话题从头聊；"
            "选「继承主群会话」，我带着群里刚才聊的内容接着聊，之后话题和群里各聊各的。"
        ),
        "topic_default": "{m} 分钟内不选，或者直接接着发消息，都按独立开启新会话处理。",
        "topic_opt_new": "独立开启新会话",
        "topic_opt_fork": "继承主群会话",
        "topic_new_title": "好的，独立开启新会话",
        "topic_new_desc": "这个话题从头聊，马上处理。",
        "topic_fork_title": "好的，继承主群会话",
        "topic_fork_desc": "带着群里的上下文接着聊，马上处理。",
        "topic_nomain_desc": "群里的会话已经结束了，这个话题只能从头聊，马上处理。",
        "topic_late_title": "已经开始处理了",
        "topic_late_desc": "这个话题已经按独立会话在处理；要换成接着群里聊，请在群里直接问。",
        "busy_progress_quiet": "，最近 {elapsed} 没有新动作",
        "busy_progress_step": "最近一步：{step}",
        "busy_refresh_ahead": "你刚发的消息也排上了，前面还有 {n} 条。",
        "quiet_title": "已经 {m} 分钟没有新进展",
        "quiet_step": "最近一步：{step}",
        "quiet_waiting": "你后面还有 {n} 条消息在等。",
        "quiet_ask": "可能还在跑，也可能卡住了。要继续等吗？",
        "quiet_opt_wait": "继续等",
        "quiet_opt_stop": "停下",
        "quiet_opt_stop_next": "停下，处理下一条",
        "quiet_wait_title": "好的，继续等",
        "quiet_wait_desc": "有结果会照常回复；{m} 分钟一直没有动静的话会自动停止。",
        "quiet_stopped_title": "好的，已停下",
        "quiet_stopped_desc": "已经写出的内容留在原来的回复里。",
        "quiet_stopped_next_title": "好的，已停下",
        "quiet_stopped_next_desc": "马上处理你后面发的消息。",
        "quiet_late_title": "这一轮已经结束了",
        "quiet_late_desc": "不用再选了。",
        "busy_opt_stop": "停下，先做这条",
        "busy_opt_adjust": "现在就停下改",
        "busy_adjust_title": "好的，正在停下",
        "busy_adjust_desc": "停下后照你补充的接着改。",
        "progress_asked_tail": "还在做，做完会直接回复你。",
        "busy_opt_steer": "现在就告诉它",
        "busy_opt_wait": "等它做完，再做这条",
        "busy_opt_progress": "看看进度",
        "busy_opt_cancel": "放弃执行这条",
        "busy_progress_queued": "上一条还在排队，还没开始。",
        "busy_progress_elapsed": "上一条已经处理了 {elapsed}",
        "busy_progress_steps": "，做了 {steps} 步",
        "busy_progress_recent": "最近写到：{recent}",
        "busy_progress_done": "上一条已经处理完了，马上处理这条。",
        "busy_progress_title": "上一条的进度",
        "busy_progress_head": "已处理 {elapsed}",
        "busy_progress_head_steps": " · 做了 {steps} 步",
        "busy_progress_quiet_line": "最近 {elapsed} 没有新动作",
        "busy_progress_tools": "最近几步",
        "busy_progress_wrote": "最近写到",
        "busy_progress_dropped": "这条消息不再处理；要接着做别的，请重新发送。",
        "busy_prevdone_title": "上一条已经处理完了",
        "busy_prevdone_desc": "马上处理这条。",
        "busy_elapsed_min": "{m} 分 {s} 秒",
        "busy_elapsed_sec": "{s} 秒",
        "busy_stopped_title": "好的，先做这条",
        "busy_stopped_desc": "上一条已停下。",
        "busy_steer_title": "好的，马上告诉它",
        "busy_steer_desc": "它做完手上这一步就会看到，照着调整。没赶上的话，做完后单独处理。",
        "busy_steer_rest_title": "好的，马上告诉它",
        "busy_steer_rest_desc": "它做完手上这一步就会看到你刚补的话。之前选了等的，仍排在后面。",
        "busy_wait_title": "好的，排在后面",
        "busy_wait_desc": "上一条还在处理中，做完就接着处理这条。",
        "busy_wait_summary": "⏳ 上一条处理中，做完接着处理这条",
        "busy_late_title": "这条已经在处理了",
        "busy_late_desc": "不用再选了。",
        "busy_gone_title": "这条已经取消了",
        "busy_gone_desc": "需要的话请重新发送。",
        "busy_stale_expired": "排队的消息等了太久没有处理，已经取消；还需要的话请重新发送。",
        "worker_lost": "任务执行进程异常中断，请重试。",
        # 点了确认卡、执行到一半进程没了：每一项做到哪在卡片上。
        "card_click_lost_unknown": (
            "执行确认卡时平台进程中断了，有的操作可能已经生效。"
            "请先按卡片上的状态核对，不要直接重做。"
        ),
        "card_click_lost_not_run": (
            "执行确认卡前平台进程中断了，操作没有执行，也不会自动执行。需要的话请重新提出。"
        ),
        "card_click_lost_done": "确认卡里的操作已经全部执行完，结果见卡片。",
        "task_crashed": (
            "抱歉，平台处理这次请求时出了错，没有完成。"
            "请再试一次；还是不行请联系管理员，并提供任务编号 {task_id}。"
        ),
        "task_db_unavailable": (
            "抱歉，平台的数据库暂时连不上，这一轮没有做完。"
            "请稍后再发一次；还是不行请联系管理员，并提供任务编号 {task_id}。"
        ),
        "drain_suffix": "\n\n⏳ 服务切换中，任务继续在后台处理，稍后自动推送结果",
        "processing_done": "处理完成。",
        # sessions / 会话列表：zh 默认文案。
        "sessions_header": "📋 最近 {n} 个会话（回复序号切换，5 分钟内有效）",
        "no_sessions": "暂无历史会话",
        "session_switched": "✅ 已切换到会话 {index}：{preview}",
        "non_text_message": "[非文本消息]",
        "rt_just_now": "刚刚",
        "rt_minutes": "{n} 分钟前",
        "rt_hours": "{n} 小时前",
        "rt_yesterday": "昨天",
        "rt_days": "{n} 天前",
        # 媒体与引用消息。前半段是塞进 content parts 发给模型的
        # 提示词，随附件一起发送给模型；
        # 后半段 downloading_* / media_reason_* 才是给用户看的。
        "media_prompt_image": "请描述这张图片的内容。",
        "media_prompt_images": "请描述这些图片的内容。",
        "media_prompt_file": "[用户发送了文件: {name}] 请分析这个文件的内容。",
        "media_video_hint": (
            "这是视频，模型不能直接看：先用 ffmpeg 抽几张关键帧成图片再看图"
            "（如 ffmpeg -i 视频 -vf fps=1 frame-%03d.jpg）；"
            "没有 ffmpeg 就如实说明，请对方发截图或用文字描述。"
        ),
        "media_image_missing": "[用户发送了一张图片] 请描述这张图片的内容。",
        "media_file_missing": "[用户发送了文件: {name}] 请分析这个文件。",
        "media_mixed_empty": "[用户发送了图文混合消息]",
        "lead_in_attachments": "[@ 你之前，用户刚在群里单独发了下面这些附件，一并看]",
        "media_image_failed_item": "[图片加载失败]",
        "media_image_placeholder": "[图片]",
        "quote_image_prefix": "[引用了一张图片]\n\n{text}",
        "quote_file_prefix": "[引用了文件: {name}]\n\n{text}",
        "quote_text_prefix": "[引用消息: {quoted}]\n\n{text}",
        "self_render_prefix": "[用户发来的消息: {quoted}]\n\n{text}",
        "quote_voice_prefix": "[引用语音: {quoted}]\n\n{text}",
        "media_image_failed": "图片处理失败: {error}",
        "media_file_failed": "文件处理失败: {error}",
        "esc_media_failed": "⚠️ 媒体下载失败，请尝试直接用文字回复。",
        "esc_media_interrupted": "⚠️ 媒体处理未完成，请重新发送或用文字回复。",
        "esc_quote_reply": ("请引用本条消息回复"),
        "esc_direct_reply": ("直接回复本应用即可"),
        "esc_sender": ("（发起人：{name}）"),
        "esc_ask": (
            "{bot} 向你发来求助{sender}\n\n{question}\n\n{reply_hint}。已线下处理可回复「已处理」。"
        ),
        "esc_completed": ("✅ 这条求助已处理，感谢你的帮助。"),
        "esc_cancelled": ("这条求助已取消，无需继续回复。"),
        "esc_expired_replied": ("这条求助已结束。已保存你的回复。"),
        "esc_expired_empty": ("这条求助已结束。暂未收到回复，如有需要会重新联系。"),
        "esc_followup": ("补充问题（第 {round} 轮）\n\n{question}\n\n{reply_hint}。"),
        "esc_nudge": (
            "⏰ 仍在等待你的回复：\n\n{question}\n\n{reply_hint}，或回复「已处理」结束。"
        ),
        "esc_nudge_final": (
            "⏰ 这条求助 5 分钟后将超时：\n\n{question}\n\n{reply_hint}，或回复「已处理」结束。"
        ),
        "alert_firing": "CoreMan 运行告警",
        "alert_recovered": "CoreMan 告警恢复",
        "alert_queue": "任务持续积压，请检查 worker 容量与运行状态。",
        "alert_queue_blocked": (
            "对话被卡住的任务挡住：AI 员工「{bot}」的任务 {task} 已经 {minutes} 分钟没有输出，"
            "同一对话里有 {waiting} 条消息在等它。这不是 worker 容量问题，"
            "请查看这条任务，确认卡死后停止它。"
        ),
        "alert_queue_blocked_recovered": "任务 {task} 不再挡住对话。",
        "alert_queue_held": (
            "有任务一直轮不到处理，不是 worker 容量问题：AI 员工{bots}的工作目录没有就绪，"
            "或同一对话前面的任务被推迟了（等额度、等重试）。任务 {tasks}。"
        ),
        "alert_queue_held_recovered": "一直轮不到处理的任务已经恢复。",
        "alert_outbox": "存在发送失败消息，请检查通知权限、应用可用范围与失败出站记录。",
        "alert_task_failure": "最近十分钟任务失败率超过阈值，请查看运行记录。",
        "alert_reaper": "检测到 worker 失联任务，已由看护流程收尾。",
        "alert_relay": (
            "运行时「{runtime}」的 {provider} 异常已持续 {minutes} 分钟以上。\n原因：{reason}"
        ),
        "alert_relay_recovered": "运行时「{runtime}」的 {provider} 已恢复正常，无需处理。",
        "alert_relay_gone": "之前告警的运行时已停用、删除或改为私有，不再监控。",
        "alert_release_switch": (
            "运行时「{runtime}」的版本切换没有完成，现在仍是旧版本。\n原因：{reason}\n"
            "在节点上用 coreman-runtime --status 查看，处理后重新安排。"
        ),
        "alert_release_switch_recovered": (
            "之前没完成的运行时版本切换已重新安排、已升级，或该运行时已停用。"
        ),
        "alert_gateway": "机器人连接异常或凭证被拒绝，请检查租约和平台配置。",
        "alert_auto_switch_cross_backend": (
            "有 AI 员工被换到了另一种 AI（模型变了）：运行时额度用完时平台自动换的，"
            "或管理员迁出节点时换的。用 coreman bots auto-switch-log 查看是哪几位。"
        ),
        "alert_auto_switch_no_capacity": (
            "各运行时的额度都用完了，有消息在排队等额度恢复。请检查席位与账号的额度。"
        ),
        "alert_auto_switch_failed": (
            "自动换运行时没有成功：候选都没换成，消息在排队等待。"
            "用 coreman bots auto-switch-log --outcome failed 查看原因。"
        ),
        "alert_workspace_oversize": (
            "有 AI 员工的工作目录超过了换运行时的上限，额度用完时可能换不动。"
            "用 coreman runtimes workspace-usage 查看是哪几位、大在哪里。"
        ),
        "alert_workspace_disk": (
            "有运行时节点的磁盘剩余不足 10%。用 coreman runtimes workspace-usage 和 "
            "coreman runtimes workspace-copies 查看占用与可清理的旧副本。"
        ),
        "alert_wecom_provision": (
            "扫码创建企业微信机器人的接口返回了无法识别的结构，可能已经改版。"
            "可在平台设置中关闭扫码创建，改为手动填写 Bot ID 与 Secret。"
        ),
        "stream_recovered": "处理已结束，回复连接已恢复。",
        "stream_interrupted": "本次处理已中断，以上为已保存的内容。",
        "voice_unsupported": "暂不支持语音消息，请发送文字。",
        "voice_empty": "未能识别语音内容，请重试。",
        "voice_transcribing": "正在识别语音…",
        "voice_heard": "🎤 识别为：{text}",
        "downloading_image": "正在下载图片...",
        "downloading_file": "正在下载文件...",
        "processing_mixed": "正在处理图文消息...",
        "downloading_quote_image": "正在下载引用图片...",
        "downloading_quote_file": "正在下载引用文件...",
        # 与 MediaError.reason 同名，ContentBuilder 直接拼 media_reason_{reason}
        "media_reason_timeout": "下载超时",
        "media_reason_too_large": "文件超过 100 MB",
        "media_reason_download_failed": "下载失败",
        "media_reason_permission_denied": (
            "飞书应用缺少媒体读取权限，请管理员开通 "
            "im:message.history:readonly、im:message:readonly 或 im:message，发布后重试"
        ),
        "media_reason_resource_unavailable": "资源不存在或已不可用",
        "media_reason_resource_expired": "资源已过期",
        "media_reason_decrypt_failed": "解密失败",
        "media_reason_invalid_key": "密钥无效",
        "unknown_filename": "未知",
    },
    "ja": {
        "session_reset_ok": "✅ セッションをリセットしました。新しい会話を始めます。",
        "session_reset_failed": (
            "⚠️ セッションのリセットに失敗しました。しばらくしてから再試行してください。"
        ),
        "stopped": "⏹ 現在のタスクを停止しました。",
        "new_session_divider": "新しい会話",
        "new_session_hint": "これまでの会話は文脈として使われません",
        "nothing_running": "実行中のタスクはありません。",
        "stopped_own": (
            "⏹ あなたが依頼したタスクを停止しました。"
            "グループの他の人が依頼したタスクには影響せず、そのまま続行します。"
        ),
        "nothing_running_own": (
            "あなたが依頼した実行中のタスクはないため、何も停止していません。"
            "グループの他の人が依頼したタスクは続行中です。"
            "止めるには、依頼した本人が「停止」と送信してください。"
        ),
        "task_stopped_suffix": "\n\n⏹ タスクはユーザーによって停止されました。",
        "superseded_suffix": "\n\n⏹ 新しいメッセージを受信したため、前のタスクは自動停止しました。",
        "help": HELP_JA,
        "no_permission": (
            "⚠️ 申し訳ありません。このボットを利用する権限がありません。\n\n"
            "権限が必要な場合は管理者にご連絡ください。"
        ),
        "unsupported_message": "この種類のメッセージには未対応です。テキストを送信してください。",
        "ask_user_unsupported": (
            "AI が確認の質問を必要としています。この対話機能は次のバージョンで提供予定です。"
            "より明確な表現で再送信してください。"
        ),
        "ask_user_invalid": (
            "AI が質問を送信しましたが、内容が無効です。別の表現で再送信してください。"
        ),
        "choice_cancelled": "選択をキャンセルしました。",
        "answer_recorded": "✓ 回答を記録しました：{answer}",
        "choice_generating": "送信しました。結果はこの会話に返信されます。",
        "submit_heartbeat": "⏳ AI が処理中です（経過 {seconds} 秒）。少々お待ちください…",
        "choice_duplicate": (
            "🔄 先ほど送信された回答を AI が処理中です。少々お待ちください。"
            "長時間応答がない場合は「取消」と送信するとリセットできます。"
        ),
        "choice_config_changed": (
            "ボットの設定が変更されたため、先ほどの質問は無効になりました。"
            "メッセージを送り直してください。"
        ),
        "choice_submit_done": "選択を受け付けました。処理が完了しました。",
        "choice_answered_toast": "この質問は回答済みです。選び直す必要はありません",
        "rl_expired_title": "⏰ 期限切れ",
        "rl_expired_desc": "カードの有効期限（30 分）が切れました。もう一度実行してください",
        "rl_replaced_title": "ℹ️ 新しいカードに置き換わりました",
        "rl_replaced_desc": "新しい切替の案内が届いています。そちらをご確認ください",
        "rl_no_option_title": "⚠️ 選択肢が未選択です",
        "rl_no_option_desc": "もう一度選択してください",
        "rl_wait_title": "⏳ 待機を選択しました",
        "rl_wait_desc": "**{current}** のまま利用枠の回復を待ちます。",
        "rl_switching_title": "🔄 切替中…",
        "rl_switching_desc": (
            "**{current}** から **{target}** へ切り替えています。少々お待ちください。"
        ),
        "rl_unknown_title": "⚠️ 不明な選択肢です",
        "rl_unknown_desc": "option={option}",
        "card_source_ai": "AI アシスタント",
        "card_source_dispatch": "サービス調整",
        "card_source_ai_dispatch": "AI アシスタント · サービス調整",
        "card_q_prefix": "❓ 質問",
        "card_q_single": "❓ 選択してください",
        "card_option_fallback": "選択肢 {n}",
        "card_option_other": "その他（自由入力）",
        "card_submit_choice": "選択を確定",
        "card_answered_prefix": "✅ 回答済み · 質問",
        "card_answered_single": "✅ 回答済み",
        "card_answered_sub": "ご回答：{answer}",
        "card_no_selection": "(未選択)",
        "card_waiting_title": "✏️ 回答を入力してください",
        "card_waiting_option": "入力待ちです。メッセージを送信してください",
        "card_waiting_submit": "入力待ち",
        "card_expired_title": "期限切れ",
        "card_expired_desc": "選択セッションの有効期限が切れました。メッセージを送り直してください",
        "brief_q_prefix": "**質問 {index}/{total}**",
        "brief_q_single": "**選択してください**",
        "brief_option_other": "- **その他** — テキストを直接送信して回答",
        # モデルに送り返す本文なので ja も中国語のまま（zh 表の説明を参照）。
        "answers_header": "[用户选择回答]",
        "answers_unanswered": "(未回答)",
        "rl_offer_title": "⚠️ 現在のインスタンスが利用枠の上限に達しました",
        "rl_offer_desc": (
            "インスタンス **{current}** の枠を使い切りました。"
            "週間枠に余裕のある **{target}**（7日間使用率 {pct}）に切り替えますか？"
        ),
        "rl_offer_opt_switch": "{target} に切り替える",
        "rl_offer_opt_wait": "{current} のまま回復を待つ",
        "rl_offer_submit": "確定",
        "rl_pct_unknown": "不明",
        "rl_reset_done": "リセット済み",
        "rl_later": "後ほど",
        "rl_ago_just_now": "たった今",
        "rl_ago_minutes": "{n} 分前",
        "rl_ago_hours": "{h}h{m}m 前",
        "rl_quota_title": "\n\n---\n**📊 サーバー利用枠の一覧**\n",
        "rl_quota_head": "| インスタンス | モデル | 5時間枠 | 7日間枠 |",
        "rl_quota_probed": "↳取得 {ago}",
        "rl_quota_footer": (
            "_📡 使用率は 15 分ごとに取得し、カウントダウンは現在時刻から算出しています。_"
        ),
        "rl_probed_note": "（取得：{ago}）",
        "rl_warn_both": (
            "\n\n---\n"
            "⚠️ **利用枠のお知らせ**：本インスタンスの枠がまもなく尽きます{note}\n"
            "- 5 時間枠：{p5}%（約 {reset5} 後にリセット）\n"
            "- 7 日間枠：{p7}%（約 {reset7} 後にリセット）"
        ),
        "rl_warn_5h": (
            "\n\n---\n⚠️ **利用枠のお知らせ**：本インスタンスの 5 時間枠を {pct}% "
            "使用しました{note}。約 **{reset}** 後にリセットされます"
        ),
        "rl_warn_7d": (
            "\n\n---\n⚠️ **利用枠のお知らせ**：本インスタンスの 7 日間枠を {pct}% "
            "使用しました{note}。約 **{reset}** 後にリセットされます"
        ),
        "relay_switch_ok": (
            "✅ **ランタイム インスタンスを切り替えました**\n\n"
            "- 切替元：{current}\n"
            "- 切替先：{target}\n"
            "- 詳細：{detail}\n\n"
            "_ご注意：{context}"
            "利用上限で中断したメッセージはもう一度送信してください。_"
        ),
        "relay_switch_context_kept": "会話の文脈はそのまま引き継がれました。続けて話せます。",
        "relay_switch_context_partial": (
            "{n} 件の会話はそのまま引き継げなかったため、直近のやり取りの記録で続きを補いました。"
            "古い内容はもう一度伝える必要があるかもしれません。"
        ),
        "relay_switch_failed": (
            "❌ **ランタイム インスタンスの切替に失敗しました**\n\n"
            "- 切替元：{current}\n"
            "- 切替先：{target}\n"
            "- 理由：{detail}\n\n"
            "_管理コンソールから手動で対応するか、しばらくしてから再試行してください。_"
        ),
        "relay_switch_forbidden": (
            "権限が不足しています。このボットの管理者から外された可能性があります"
        ),
        "relay_switch_detail": "モデル：{model}",
        "relay_error": (
            "申し訳ありません。AI 接続でエラーが発生しました（インスタンス {relay}）。"
            "しばらくしてから再試行してください。"
        ),
        "runtime_offline": (
            "申し訳ありません。この AI 社員が動作しているランタイムのノード（{relay}）が"
            "現在オフラインのため、このメッセージは処理されていません。復旧するまでは"
            "再送しても同じ結果になります。復旧後にもう一度送信するか、管理者にご連絡ください。"
        ),
        "runtime_draining": (
            "申し訳ありません。この AI 社員が動作しているランタイムのノード（{relay}）は"
            "現在メンテナンス中で、新しいメッセージを受け付けていないため、このメッセージは"
            "処理されていません。メンテナンス終了後にもう一度送信するか、管理者にご連絡ください。"
        ),
        "runtime_unconfigured": (
            "申し訳ありません。この AI 社員には利用できるランタイムがまだ設定されていないため、"
            "このメッセージは処理されていません。この AI 社員の管理者にご連絡ください。"
        ),
        "external_model_unavailable": (
            "申し訳ありません。この AI 社員に紐づけた外部モデルは現在利用できません"
            "（プロバイダーまたは紐づけが無効になっている可能性があります）。管理者にご連絡ください。"
        ),
        "runtime_busy": (
            "申し訳ありません。インスタンス {relay} が混み合っており、待機時間内に処理を"
            "開始できませんでした。しばらくしてから再試行してください。"
        ),
        "credential_expiring": (
            "申し訳ありません。インスタンス {relay} の AI ログイントークンを更新中のため、"
            "このメッセージは処理されていません。数分後にもう一度送信してください。"
            "繰り返す場合は、管理者にノードの AI ログインの確認をご依頼ください。"
        ),
        "workspace_prepare_failed": (
            "申し訳ありません。インスタンス {relay} がこのセッションの作業ディレクトリを"
            "準備できず、処理を開始できませんでした（{reason}）。再送しても同じ結果になる"
            "可能性が高いため、管理者にノードの確認を依頼するか、/new で新しいセッションを"
            "開始してください。"
        ),
        "runtime_control_lost": (
            "原因：実行ノードが今回のリクエストを放棄しました（control_lost）。"
            "ノードの制御ポーリングのタイムアウト、制御リースの失効、"
            "または実行ノードの停止ログを確認してください。"
        ),
        "interrupt_run": "この回は中断され（インスタンス {relay}）、完了していません。",
        "interrupt_stuck": (
            "この回は {minutes} 分間まったく動きがなく（既知の長時間処理の待機ではありません）、"
            "停止したとプラットフォームが判断したため、自動的に停止しました。"
        ),
        "interrupt_hard_ttl": (
            "この回は {minutes} 分間実行され、1 回あたりの最長実行時間を超えたため、"
            "自動的に停止しました。"
        ),
        "interrupt_worker_lost": (
            "プラットフォーム側でこのメッセージの処理が予期せず中断され、この回は完了していません。"
        ),
        "interrupt_kept_above": "ここまでに書き出した内容は上に残っています。",
        "interrupt_kept_partial": "すでに行った変更は一部残っている可能性があります。",
        "interrupt_continue": (
            "「続けて」と返信すると（グループでは @ を付けてください）、"
            "止まったところから再開します。"
        ),
        "interrupt_resend": (
            "この回はまだ何も出力していないため、先ほどのメッセージをもう一度送信してください。"
        ),
        "interrupt_run_repeat": (
            "繰り返し中断する場合は /new で新しいセッションを開始するか、"
            "タスクを小さく分けてください。"
        ),
        "interrupt_group_notice": (
            "先ほどの処理は中断されました（{reason}）。詳細は上のカードをご覧ください。"
        ),
        "model_refused": (
            "⚠️ このターンはモデルの安全ポリシーにより回答が拒否されました。モデル側が内容に"
            "サイバーセキュリティ上のリスクがある可能性があると判定しました。ランタイム自体は"
            "正常です。そのまま再送しても同じ結果になる可能性が高いため、別のモデルを使う"
            " AI 社員に依頼してください。"
        ),
        "relay_error_text": (
            "⚠️ AI サービスがエラーを返しました。しばらくしてから再試行してください。"
        ),
        "empty_stream": (
            "⚠️ AI サービスから空の応答が返されました。一時的な障害の可能性があります。"
            "再試行してください。繰り返し失敗する場合は管理者にご連絡ください。"
            "📎 [会話ログを見る]({url})"
        ),
        "no_text_with_tools": (
            "タスクは実行されました（ツールを {n} 回呼び出し）が、"
            "AI はテキストの要約を返しませんでした。"
            "成果物は [会話ログ]({url}) で確認できます。"
        ),
        "no_text_no_tools": (
            "AI は処理を完了しましたが、テキスト応答を生成しませんでした。"
            "別の表現でご要望をお試しください。"
        ),
        "done_suffix": "\n\n✅ 返信を生成しました",
        "background_started_suffix": (
            "\n\n⏳ バックグラウンドで {n} 件を開始しました。完了ごとにこのメッセージへ返信します"
        ),
        "steered_line": "💬 追加の内容を確認しました：{text}",
        "steered_image": "[画像]",
        "steer_waiting_title": "追加の内容を受け取りました",
        "steer_waiting": (
            "コマンドを実行中です。終わり次第確認します。待てない場合は、今すぐ止めて内容に沿って直します。"
        ),
        "steer_read_title": "追加の内容を確認しました",
        "steer_read_desc": "内容に合わせて調整しています。",
        "live_joined_line": (
            "🔁 進行中のバックグラウンド会話の続きで処理します（残り {n} 件実行中）"
        ),
        "background_done_prefix": "**バックグラウンドタスク {which} が完了しました**",
        "live_merged_note": (
            "\n\n（バックグラウンドタスク {which} がこの間に完了しました。"
            "結果はこの返信に含まれている場合があります）"
        ),
        "live_running_suffix": (
            "\n\n⏳ バックグラウンドで残り {n} 件を実行中です。"
            "完了したら「{origin}」のメッセージに返信してメンションします"
        ),
        "live_running_suffix_plain": (
            "\n\n⏳ バックグラウンドで残り {n} 件を実行中です。"
            "完了したら開始時のメッセージに返信してメンションします"
        ),
        "background_turn_prefix": "**バックグラウンドタスクに進展がありました**",
        "background_stopped_notice": (
            "⏹ バックグラウンドタスクを停止しました（実行時間 {elapsed}）。未完了：\n{lines}\n\n"
            "「続けて」と返信すると（グループでは @ を付けてください）、"
            "止まったところから再開します。"
        ),
        "background_switched_notice": (
            "⏹ この AI 社員のランタイムまたはモデルが切り替わったため、バックグラウンドタスクを"
            "停止しました（実行時間 {elapsed}）。未完了：\n{lines}\n\n"
            "「続けて」と返信すると（グループでは @ を付けてください）、"
            "止まったところから再開します。"
        ),
        "background_expired_notice": (
            "⏹ タスクの制限時間に達したため停止しました（実行時間 {elapsed}）。"
            "未完了：\n{lines}\n\n"
            "「続けて」と返信すると（グループでは @ を付けてください）、"
            "止まったところから再開します。"
        ),
        "background_lost_notice": (
            "❌ 実行ノードが中断したため、バックグラウンドタスクが停止しました"
            "（実行時間 {elapsed}）。"
            "作業ディレクトリに書かれた変更は残っています。"
            "「続けて」と返信すると（グループでは @ を付けてください）、"
            "止まったところから再開します。"
        ),
        "busy_bg_title": "バックグラウンドタスク実行中",
        "busy_bg_ask": (
            "前の依頼者のバックグラウンドタスク {n} 件が実行中です。"
            "終わってからこのメッセージを処理します。"
        ),
        "busy_bg_opt_wait": "終わるまで待つ",
        "busy_bg_opt_stop": "バックグラウンドを止めて先に処理",
        "busy_bg_wait_title": "了解、終わるまで待ちます",
        "busy_bg_wait_desc": "バックグラウンドタスクが終わったら処理します。",
        "busy_bg_stopped_title": "バックグラウンドタスクを停止しています",
        "busy_bg_stopped_desc": "停止したらすぐにこのメッセージを処理します。",
        "busy_bg_done_title": "バックグラウンドは終了しています",
        "busy_bg_done_desc": "このメッセージは通常どおり処理します。",
        "live_stop_confirm_title": "停止しますか？",
        "live_stop_confirm_desc": "この回答を止めると、バックグラウンドタスク {n} 件も停止します。",
        "live_stop_confirm_ok": "停止する",
        "live_stop_confirm_cancel": "やめる",
        "session_link_prefix": "📎 リアルタイムの会話ログ：[リンク>>]({url})\n\n",
        "thinking_start": "🤔 考え中...",
        "thinking_end": "回答の生成が完了しました",
        "running_indicator": "\n\n⏳ 実行中...",
        "running_indicator_long": "\n\n⏳ 実行中です。完了したらお知らせします🔔",
        "truncated_suffix": "\n\n📎 内容が長いため省略しました。全文はこちら：[リンク>>]({url})",
        "thinking_truncated": "... (思考内容が長いため最新部分のみ表示) ...",
        "timeout_pre_warning": (
            "⏳ タスクはまだ処理中です。まもなくバックグラウンド実行に切り替わり、"
            "完了後に結果を自動送信します..."
        ),
        "timeout_background_progress": (
            "⏳ タスクに時間がかかっており、バックグラウンドで実行中です。"
            "進捗は自動的に送信されます。通知にご注意ください。"
        ),
        "timeout_background_final": (
            "⏳ タスクに時間がかかっており、バックグラウンドで実行中です。"
            "完了後に結果を自動送信します。通知にご注意ください。"
        ),
        "session_link_suffix": "\n\n📎 リアルタイムの実行過程：[リンク>>]({url})",
        "session_view_denied": (
            "ログイン中のアカウントでは、この会話記録を表示できません。"
            "グループの会話記録を表示できるのは管理者だけです。必要な場合は管理者にご連絡ください。"
            "ご自身の個別チャットの記録は、その個別チャットの返信にあるリンクから開けます。"
            "他の人の個別チャットの記録は表示できません。"
        ),
        "bg_progress_prefix": "⏳ タスクは実行中です...\n\n",
        "bg_progress_prefix_at": "⏳ タスクは実行中です · {at}\n\n",
        "bg_degraded": (
            "⏳ タスクはバックグラウンドで実行中です（{n} 件の進捗を送信済み。"
            "出力が多いため低頻度の通知に切り替え、段落ごとの送信は停止します）。"
            "📎 完全な実行過程：[リンク>>]({url})"
        ),
        "bg_truncated": "...(この段落は長いため省略。全文は [リンク>>]({url}))",
        "bg_done_prefix": "✅ 返信を生成しました\n\n",
        "bg_done_plain": "✅ 返信を生成しました",
        "bg_ttl_expired": "⏳ {notice}{link}",
        "long_task_done": "✅ 返信を生成しました（所要 {seconds} 秒）。上の内容をご確認ください。",
        "observe_muted": (
            "承知しました。これから 2 時間、このグループでは @ されたときだけ発言します。"
        ),
        "observe_unmuted": "承知しました。必要なときは自分から発言します。",
        "session_busy": (
            "⚠️ 前回のタスクが停止しないため、このメッセージを処理できませんでした。"
            "しばらくしてから再送してください。"
        ),
        "cron_push_header": "**{name}**\n> ボット：{bot} | 所要：{seconds} 秒\n\n",
        "cron_push_footer": (
            "\n\n---\n⏰ このメッセージは定期タスクによる自動送信で、"
            "現在の会話の文脈には含まれません。"
        ),
        "api_push_footer": (
            "\n\n---\n🔗 このメッセージは API タスクによる送信で、"
            "現在の会話の文脈には含まれません。"
        ),
        "cron_failed": (
            "**定期タスクの実行に失敗しました**\n"
            "> タスク：{name}\n> ボット：{bot}\n> 原因：{reason}"
        ),
        "cron_failed_first": (
            "\n\n失敗が続く場合の通知は 1 日 1 回までです。復旧したらお知らせします。"
        ),
        "cron_failed_again": (
            "\n\n{count} 回連続で失敗しています。復旧するまでの通知は 1 日 1 回までです。"
            "各回の原因は実行履歴をご確認ください。"
        ),
        "cron_recovered_notice": "> ✅ 復旧しました（直前まで {count} 回連続で失敗）\n\n",
        "cron_recovered": (
            "**定期タスクが復旧しました**\n> タスク：{name}\n> ボット：{bot}\n"
            "> 直前まで {count} 回連続で失敗\n\n"
            "今回は正常に実行され、お知らせする内容はありません。"
        ),
        "cron_stopped": (
            "**定期タスクは停止されました**\n> タスク：{name}\n> ボット：{bot}\n"
            "> 停止前に {count} 回連続で失敗\n\n今後は実行も通知もされません。"
            "引き続き使う場合は、原因を解消してから有効にしてください。"
        ),
        "cron_nothing_to_report": "今回は正常に実行され、お知らせする内容はありません。",
        "cron_worker_lost": "実行プロセスが中断されました。実行履歴を確認してください",
        "cron_incomplete_notice": "> ⚠️ 今回は未完了：{reason}\n\n",
        "cron_incomplete_owner": (
            "**定期タスクは今回未完了です**\n> タスク：{name}\n> ボット：{bot}\n"
            "> 原因：{reason}\n\n"
            "結果は通常の宛先に送信済みです。タスクの変更が必要な場合は管理画面で修正してください。"
        ),
        "cron_result_truncated": ("\n\n…（結果が長すぎるため、先頭 {limit} 文字のみ保持しました）"),
        "cron_delivery_truncated": (
            "\n\n…（内容が長すぎるため省略しました。全文は定期タスクの実行履歴をご確認ください）"
        ),
        "queued_notice": (
            "⏳ 現在利用者が多いため、リクエストは {seconds} 秒待機しました。処理を開始します…"
        ),
        "observe_ack": "確認します。",
        "observe_timeout": (
            "少し時間がかかります。必要なら @メンション してください。続けて対応します。"
        ),
        "observe_ack_vetoed": "確認しましたが、これは私の対応は不要です。",
        "observe_ack_failed": "うまく対応できませんでした。必要なら @メンション で再度確認します。",
        "dispatch_rate_limited": (
            "私のランタイムの利用枠を使い切ったため、いまは割り振りできません。"
            "担当者を直接 @メンション してください。管理者はランタイムの切り替えをお願いします。"
        ),
        "observe_intro": (
            "（{name}です。グループのメッセージを見ていて、担当に関わるものには自分から答えます。"
            "不要なときは @メンション で「静かに」と伝えてください。）"
        ),
        "inbound_lost": (
            "申し訳ありません。プラットフォームに一時的な問題があり、先ほどのメッセージまたは操作を"
            "受け付けられませんでした。しばらくしてからもう一度お試しください。"
        ),
        "group_queued": "了解です。今の作業が終わったら続けてこれに対応します。",
        "switch_in_progress": (
            "ランタイムを切り替え中です。完了後にこのメッセージを自動で処理しますので、再送は不要です。"
        ),
        "switch_in_progress_eta": (
            "ランタイムを切り替え中です。あと約 {seconds} 秒の見込みです。"
            "完了後にこのメッセージを自動で処理しますので、再送は不要です。"
        ),
        "switch_in_progress_stage": (
            "ランタイムを切り替え中です（{stage}）。"
            "完了後にこのメッセージを自動で処理しますので、再送は不要です。"
        ),
        "switch_still": (
            "まだランタイムを切り替え中です（{m} 分経過、{stage}）。"
            "完了後に自動で処理しますので、再送は不要です。"
        ),
        "switch_stage_drain": "実行中の作業の完了待ち",
        "switch_stage_files": "作業ファイルを移動中",
        "switch_stage_sessions": "会話の記録を移動中",
        "switch_stage_check": "準備と確認中",
        "switch_held_toast": "ランタイムを切り替え中です。完了後に自動で処理します",
        "auto_switch_continuing": "利用枠を使い切りました。別のランタイムに切り替えて続けます",
        "auto_switch_model_changed": "利用枠の都合により、{model} に切り替えて続けています",
        "auto_switch_waiting_at": (
            "すべてのランタイムの利用枠を使い切りました。{time} ごろ回復したら自動で続けます。"
            "再送は不要です"
        ),
        "auto_switch_waiting_in": (
            "すべてのランタイムの利用枠を使い切りました。"
            "約 {duration} 後に回復したら自動で続けます。再送は不要です"
        ),
        "auto_switch_still_waiting": (
            "利用枠はまだ回復していません。回復したら自動で続けます。再送は不要です"
        ),
        "auto_switch_waiting_evacuation": (
            "利用枠を使い切りました。別のランタイムへの移行を順番待ちしています。"
            "移行後にこのメッセージを自動で処理しますので、再送は不要です"
        ),
        "auto_switch_wait_expired": (
            "ランタイムの利用枠が 7 日待っても回復しなかったため、"
            "このメッセージは処理していません。必要であれば再送してください"
        ),
        "quota_exhausted": ("この AI 社員の利用枠を使い切ったため、今回の処理は完了していません。"),
        "quota_exhausted_at": (
            "この AI 社員の利用枠を使い切ったため、今回の処理は完了していません。"
            "{time} ごろ回復する見込みです。"
        ),
        "quota_exhausted_in": (
            "この AI 社員の利用枠を使い切ったため、今回の処理は完了していません。"
            "約 {duration} 後に回復する見込みです。"
        ),
        "quota_exhausted_next": (
            "回復後にもう一度送信するか、この AI 社員の管理者にランタイムの切り替えを"
            "依頼してください。"
        ),
        "quota_exhausted_next_admin": (
            "回復後にもう一度送信するか、今すぐ別のランタイムに切り替えてください。"
        ),
        "quota_exhausted_next_task": (
            "タスクは利用枠の回復後に自動で続行されます。再送信は不要です。"
        ),
        "assistant_private_only": (
            "このアプリは個人アシスタントで、個別チャットのみ対応しています。"
            "先ほどのグループからは退出しました。ご用の際は直接メッセージをお送りください。"
        ),
        "busy_title": "前のメッセージを処理中です",
        "busy_ask": "このメッセージをどうしますか？",
        "busy_default": (
            "選ばない場合は、前の作業が終わり次第こちらに対応します。"
            "長く待った場合は、始める前にもう一度確認します。"
        ),
        "busy_stale_title": "{m} 分待っているメッセージがあります。対応しますか？",
        "busy_stale_more": "……ほかに {n} 件",
        "busy_stale_hint": (
            "押さない場合は対応せず、{h} 時間後に無効になります。"
            "変更があれば新しいメッセージを送ると、まとめて対応します。"
        ),
        "busy_opt_resume": "対応する",
        "busy_opt_drop": "不要",
        "busy_resumed_title": "すぐに対応します",
        "busy_resumed_desc": "これらのメッセージはまとめて対応します。",
        "busy_dropped_title": "対応を取りやめました",
        "busy_dropped_desc": "必要な場合はもう一度送ってください。",
        "topic_title": "このスレッドはグループの文脈を引き継ぎますか？",
        "topic_ask": (
            "このスレッドでの最初のメッセージです。"
            "「新しい会話を始める」ならスレッドは最初から、"
            "「グループの会話を引き継ぐ」ならグループで話していた内容を踏まえて続けます。"
            "その後スレッドとグループはそれぞれ別に進みます。"
        ),
        "topic_default": (
            "{m} 分以内に選ばない場合、またはそのまま続けて送った場合は、"
            "新しい会話として対応します。"
        ),
        "topic_opt_new": "新しい会話を始める",
        "topic_opt_fork": "グループの会話を引き継ぐ",
        "topic_new_title": "新しい会話を始めます",
        "topic_new_desc": "このスレッドは最初から始め、すぐに対応します。",
        "topic_fork_title": "グループの会話を引き継ぎます",
        "topic_fork_desc": "グループの文脈を踏まえて、すぐに対応します。",
        "topic_nomain_desc": (
            "グループの会話はすでに終了しているため、最初から始めてすぐに対応します。"
        ),
        "topic_late_title": "すでに対応を始めています",
        "topic_late_desc": (
            "このスレッドは新しい会話として対応中です。"
            "グループの文脈が必要な場合はグループで直接聞いてください。"
        ),
        "busy_progress_quiet": "、直近 {elapsed} は動きがありません",
        "busy_progress_step": "直近のステップ：{step}",
        "busy_refresh_ahead": "いまのメッセージも順番に入りました。前に {n} 件あります。",
        "quiet_title": "{m} 分間、新しい動きがありません",
        "quiet_step": "直近のステップ：{step}",
        "quiet_waiting": "このあとに {n} 件のメッセージが待っています。",
        "quiet_ask": "まだ実行中か、止まっている可能性があります。このまま待ちますか？",
        "quiet_opt_wait": "このまま待つ",
        "quiet_opt_stop": "止める",
        "quiet_opt_stop_next": "止めて次に進む",
        "quiet_wait_title": "了解、このまま待ちます",
        "quiet_wait_desc": (
            "結果が出たら通常どおり返信します。{m} 分間動きがなければ自動で停止します。"
        ),
        "quiet_stopped_title": "停止しました",
        "quiet_stopped_desc": "それまでの内容は元の返信に残っています。",
        "quiet_stopped_next_title": "停止しました",
        "quiet_stopped_next_desc": "続けて次のメッセージに対応します。",
        "quiet_late_title": "この処理はすでに終わっています",
        "quiet_late_desc": "選び直す必要はありません。",
        "busy_opt_stop": "止めてこちらを先に",
        "busy_opt_adjust": "今すぐ止めて直す",
        "busy_adjust_title": "止めています",
        "busy_adjust_desc": "止まり次第、追加の内容に沿って続けます。",
        "progress_asked_tail": "まだ作業中です。終わり次第お返事します。",
        "busy_opt_steer": "今すぐ伝える",
        "busy_opt_wait": "終わってからこちらを",
        "busy_opt_progress": "進捗を見る",
        "busy_opt_cancel": "こちらは取りやめる",
        "busy_progress_queued": "前の作業はまだ順番待ちで、始まっていません。",
        "busy_progress_elapsed": "前の作業は {elapsed} 経過",
        "busy_progress_steps": "、{steps} ステップ実行済み",
        "busy_progress_recent": "直近の内容：{recent}",
        "busy_progress_done": "前の作業は終わりました。すぐにこちらに対応します。",
        "busy_progress_title": "前の作業の進捗",
        "busy_progress_head": "{elapsed} 経過",
        "busy_progress_head_steps": " · {steps} ステップ実行済み",
        "busy_progress_quiet_line": "直近 {elapsed} は動きがありません",
        "busy_progress_tools": "直近のステップ",
        "busy_progress_wrote": "直近の内容",
        "busy_progress_dropped": "このメッセージは対応しません。別の依頼はもう一度送ってください。",
        "busy_prevdone_title": "前の作業は終わりました",
        "busy_prevdone_desc": "すぐにこちらに対応します。",
        "busy_elapsed_min": "{m}分{s}秒",
        "busy_elapsed_sec": "{s}秒",
        "busy_stopped_title": "こちらを先に対応します",
        "busy_stopped_desc": "前の作業は止めました。",
        "busy_steer_title": "すぐに伝えます",
        "busy_steer_desc": (
            "いまのステップが終わり次第確認し、内容に合わせて調整します。"
            "間に合わない場合は、終わってから個別に対応します。"
        ),
        "busy_steer_rest_title": "すぐに伝えます",
        "busy_steer_rest_desc": (
            "いまのステップが終わり次第、追加の内容を確認します。"
            "先に「終わってから」を選んだものは、そのまま順番を待ちます。"
        ),
        "busy_wait_title": "順番に対応します",
        "busy_wait_desc": "前の作業はまだ処理中です。終わり次第、こちらに対応します。",
        "busy_wait_summary": "⏳ 前の作業を処理中。終わり次第こちらに対応します",
        "busy_late_title": "すでに対応を始めています",
        "busy_late_desc": "選び直す必要はありません。",
        "busy_gone_title": "このメッセージは取り消されました",
        "busy_gone_desc": "必要な場合はもう一度送ってください。",
        "busy_stale_expired": (
            "順番待ちのメッセージは長時間処理されなかったため、取り消しました。"
            "必要な場合はもう一度送ってください。"
        ),
        "worker_lost": "タスクの実行プロセスが異常終了しました。再試行してください。",
        "card_click_lost_unknown": (
            "確認カードの実行中にプロセスが中断されました。一部の操作はすでに反映されている"
            "可能性があります。カードの状態を確認し、そのままやり直さないでください。"
        ),
        "card_click_lost_not_run": (
            "確認カードの実行前にプロセスが中断されました。操作は実行されておらず、自動でも"
            "実行されません。必要であれば改めて依頼してください。"
        ),
        "card_click_lost_done": (
            "確認カードの操作はすべて実行済みです。結果はカードをご覧ください。"
        ),
        "task_crashed": (
            "申し訳ありません。プラットフォーム側でこのリクエストの処理中にエラーが発生し、"
            "完了できませんでした。もう一度お試しください。解決しない場合は、"
            "タスク番号 {task_id} を添えて管理者にご連絡ください。"
        ),
        "task_db_unavailable": (
            "申し訳ありません。プラットフォームのデータベースに一時的に接続できず、"
            "今回の処理を完了できませんでした。しばらくしてからもう一度送ってください。"
            "解決しない場合は、タスク番号 {task_id} を添えて管理者にご連絡ください。"
        ),
        "drain_suffix": (
            "\n\n⏳ サービス切替中です。"
            "タスクはバックグラウンドで継続し、後ほど結果を自動送信します"
        ),
        "processing_done": "処理が完了しました。",
        "sessions_header": "📋 直近 {n} 件の会話（番号を返信すると切り替わります。5 分間有効）",
        "no_sessions": "過去の会話はありません",
        "session_switched": "✅ 会話 {index} に切り替えました：{preview}",
        "non_text_message": "[テキスト以外のメッセージ]",
        "rt_just_now": "たった今",
        "rt_minutes": "{n} 分前",
        "rt_hours": "{n} 時間前",
        "rt_yesterday": "昨日",
        "rt_days": "{n} 日前",
        # 前半段是发给模型的提示词，日文环境下同样保持中文原文（见 zh 表里的说明）。
        "media_prompt_image": "请描述这张图片的内容。",
        "media_prompt_images": "请描述这些图片的内容。",
        "media_prompt_file": "[用户发送了文件: {name}] 请分析这个文件的内容。",
        "media_video_hint": (
            "这是视频，模型不能直接看：先用 ffmpeg 抽几张关键帧成图片再看图"
            "（如 ffmpeg -i 视频 -vf fps=1 frame-%03d.jpg）；"
            "没有 ffmpeg 就如实说明，请对方发截图或用文字描述。"
        ),
        "media_image_missing": "[用户发送了一张图片] 请描述这张图片的内容。",
        "media_file_missing": "[用户发送了文件: {name}] 请分析这个文件。",
        "media_mixed_empty": "[用户发送了图文混合消息]",
        "lead_in_attachments": (
            "[あなたを @ する前に、ユーザーがグループに単独で送った添付ファイルです。"
            "あわせて確認してください]"
        ),
        "media_image_failed_item": "[图片加载失败]",
        "media_image_placeholder": "[图片]",
        "quote_image_prefix": "[引用了一张图片]\n\n{text}",
        "quote_file_prefix": "[引用了文件: {name}]\n\n{text}",
        "quote_text_prefix": "[引用消息: {quoted}]\n\n{text}",
        "self_render_prefix": "[ユーザーから届いたメッセージ: {quoted}]\n\n{text}",
        "quote_voice_prefix": "[引用语音: {quoted}]\n\n{text}",
        "media_image_failed": "画像の処理に失敗しました: {error}",
        "media_file_failed": "ファイルの処理に失敗しました: {error}",
        "esc_media_failed": "⚠️ 添付ファイルを取得できませんでした。テキストで返信してください。",
        "esc_media_interrupted": (
            "⚠️ 添付処理が中断されました。再送するか、テキストで返信してください。"
        ),
        "esc_quote_reply": ("このメッセージを引用して返信してください"),
        "esc_direct_reply": ("このアプリに返信してください"),
        "esc_sender": ("（依頼者：{name}）"),
        "esc_ask": (
            "{bot} からの確認依頼です{sender}\n\n{question}"
            "\n\n{reply_hint}。対応済みの場合は「対応済み」と返信してく"
            "ださい。"
        ),
        "esc_completed": ("✅ この依頼への対応が完了しました。ご協力ありがとうございました。"),
        "esc_cancelled": ("この依頼は取り消されました。返信は不要です。"),
        "esc_expired_replied": ("この依頼は終了しました。返信内容は保存済みです。"),
        "esc_expired_empty": (
            "この依頼は終了しました。返信を確認できませんでした。必要に応じて再度ご連絡します。"
        ),
        "esc_followup": ("追加の質問（第 {round} 回）\n\n{question}\n\n{reply_hint}。"),
        "esc_nudge": (
            "⏰ 返信をお待ちしています：\n\n{question}\n\n{reply_"
            "hint}。終了するには「対応済み」と返信してください。"
        ),
        "esc_nudge_final": (
            "⏰ この依頼はあと5分で期限切れになります：\n\n{question}\n"
            "\n{reply_hint}。終了するには「対応済み」と返信してください"
            "。"
        ),
        "alert_firing": "CoreMan 運用アラート",
        "alert_recovered": "CoreMan アラート復旧",
        "alert_queue": ("タスクの滞留が続いています。worker の容量と稼働状態を確認してください。"),
        "alert_queue_blocked": (
            "止まっているタスクが会話をふさいでいます：AI 社員「{bot}」のタスク {task} は "
            "{minutes} 分間出力がなく、同じ会話で {waiting} 件のメッセージが待っています。"
            "worker の容量の問題ではありません。タスクを確認し、固まっていれば停止してください。"
        ),
        "alert_queue_blocked_recovered": "タスク {task} は会話をふさがなくなりました。",
        "alert_queue_held": (
            "処理の順番が回ってこないタスクがあります。worker の容量の問題ではありません："
            "AI 社員{bots}の作業ディレクトリが準備できていないか、同じ会話の前のタスクが"
            "延期されています（利用枠や再試行の待ち）。タスク {tasks}。"
        ),
        "alert_queue_held_recovered": "順番待ちだったタスクは復旧しました。",
        "alert_outbox": (
            "送信失敗があります。通知権限、アプリの利用範囲、送信履歴を確認してください。"
        ),
        "alert_task_failure": (
            "直近10分のタスク失敗率が閾値を超えました。実行履歴を確認してください。"
        ),
        "alert_reaper": "応答しない worker のタスクを検出し、監視処理で終了しました。",
        "alert_relay": (
            "ランタイム「{runtime}」の {provider} で異常が {minutes} 分以上続いています。\n"
            "原因：{reason}"
        ),
        "alert_relay_recovered": (
            "ランタイム「{runtime}」の {provider} は復旧しました。対応は不要です。"
        ),
        "alert_relay_gone": (
            "アラート中だったランタイムは停止、削除、または非公開になったため、監視を終了しました。"
        ),
        "alert_release_switch": (
            "ランタイム「{runtime}」のバージョン切り替えが完了せず、旧バージョンのままです。\n"
            "原因：{reason}\nノードで coreman-runtime --status を確認し、再度予約してください。"
        ),
        "alert_release_switch_recovered": (
            "完了していなかったランタイムのバージョン切り替えは、再予約・更新済み、"
            "またはランタイムが停止されています。"
        ),
        "alert_gateway": (
            "ボットの接続または認証に問題があります。"
            "リースとプラットフォーム設定を確認してください。"
        ),
        "alert_auto_switch_cross_backend": (
            "AI 社員が別の AI に切り替えられました（モデルが変わっています）。ランタイムの利用枠が"
            "尽きたときの自動切り替え、または管理者によるノードからの退避によるものです。"
            "coreman bots auto-switch-log で確認してください。"
        ),
        "alert_auto_switch_no_capacity": (
            "すべてのランタイムの利用枠を使い切り、回復待ちのメッセージがあります。"
            "シートとアカウントの利用枠を確認してください。"
        ),
        "alert_auto_switch_failed": (
            "ランタイムの自動切り替えに失敗しました。候補はいずれも切り替えられず、"
            "メッセージが待機しています。"
            "coreman bots auto-switch-log --outcome failed で原因を確認してください。"
        ),
        "alert_workspace_oversize": (
            "作業ディレクトリがランタイム切り替えの上限を超えている AI 社員がいます。"
            "利用枠が尽きたときに切り替えられない可能性があります。"
            "coreman runtimes workspace-usage で対象と内訳を確認してください。"
        ),
        "alert_workspace_disk": (
            "ディスクの空きが 10% を下回っているランタイムノードがあります。"
            "coreman runtimes workspace-usage と coreman runtimes workspace-copies で"
            "使用量と整理できる古いコピーを確認してください。"
        ),
        "alert_wecom_provision": (
            "WeCom ボットの QR 作成 API が想定外の応答を返しました。"
            "仕様が変わった可能性があります。プラットフォーム設定で QR 作成をオフにし、"
            "Bot ID と Secret の手動入力に切り替えてください。"
        ),
        "stream_recovered": "処理は終了しました。返信の接続を復旧しました。",
        "stream_interrupted": "処理が中断されました。上記は保存済みの内容です。",
        "voice_unsupported": "音声メッセージにはまだ対応していません。テキストを送信してください。",
        "voice_empty": "音声を認識できませんでした。もう一度お試しください。",
        "voice_transcribing": "音声を認識しています…",
        "voice_heard": "🎤 認識結果：{text}",
        "downloading_image": "画像をダウンロード中...",
        "downloading_file": "ファイルをダウンロード中...",
        "processing_mixed": "画像付きメッセージを処理中...",
        "downloading_quote_image": "引用された画像をダウンロード中...",
        "downloading_quote_file": "引用されたファイルをダウンロード中...",
        "media_reason_timeout": "ダウンロードがタイムアウトしました",
        "media_reason_too_large": "ファイルが 100 MB を超えています",
        "media_reason_download_failed": "ダウンロードに失敗しました",
        "media_reason_permission_denied": (
            "Feishu アプリにメディア読み取り権限がありません。管理者が "
            "im:message.history:readonly、im:message:readonly、または im:message を追加し、"
            "公開後に再試行してください"
        ),
        "media_reason_resource_unavailable": "リソースが存在しないか、利用できません",
        "media_reason_resource_expired": "リソースの有効期限が切れています",
        "media_reason_decrypt_failed": "復号に失敗しました",
        "media_reason_invalid_key": "鍵が無効です",
        "unknown_filename": "不明",
    },
}


def msg(key: str, locale: str = "zh", **kwargs: object) -> str:
    """取一条文案：locale 未知回落 zh，key 未知抛 KeyError，只在给了参数时才 format。"""
    table = MESSAGES.get(locale) or MESSAGES["zh"]
    template = table[key]
    return template.format(**kwargs) if kwargs else template
