"""SDK transport adapter: commit the durable inbox before acknowledging an event.

The SDK default schedules callbacks and ACKs immediately. These synchronous entry
points run on its WS thread; the application database loop is a separate thread.
No SDK in-memory dedup or batching precedes PostgreSQL's unique inbox constraint.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import json
import threading
import time
from collections.abc import Awaitable, Callable
from typing import Any

from lark_oapi.channel import FeishuChannel
from lark_oapi.core.enum import LogLevel
from lark_oapi.core.json import JSON
from lark_oapi.event.callback.model.p2_card_action_trigger import P2CardActionTriggerResponse
from lark_oapi.event.dispatcher_handler import EventDispatcherHandler
from lark_oapi.ws import client as ws_client

from coreman.core.assistants import provisioning
from coreman.core.i18n.messages import msg
from coreman.core.logging import get_logger

# 长连接断了飞书不会重投卡片回调，断连到重连之间的点击直接报「目标回调服务当前未在线」，
# 所以尽量缩短这段时间。websockets 默认 20 秒一次心跳、20 秒没回应才判断断开；
# 重连前随机等待和失败后的重试间隔由飞书下发（约 30 秒、120 秒）。每个机器人一个子进程、
# 一条连接，同时重连的只有这台机器上的几条，不需要那么长的错峰。
WS_PING_INTERVAL_SECONDS = 10
WS_PING_TIMEOUT_SECONDS = 10
RECONNECT_JITTER_SECONDS = 2
RECONNECT_INTERVAL_SECONDS = 10
_sdk_connect_kwargs = ws_client._ws_connect_kwargs


def _connect_kwargs() -> dict[str, Any]:
    return {
        **_sdk_connect_kwargs(),
        "ping_interval": WS_PING_INTERVAL_SECONDS,
        "ping_timeout": WS_PING_TIMEOUT_SECONDS,
    }


_sdk_configure = ws_client.Client._configure


def _configure(self: Any, conf: Any) -> None:
    """飞书每次握手都会下发重连参数；照收，只把等待时间压短。"""
    _sdk_configure(self, conf)
    _shorten_reconnect(self)


def _shorten_reconnect(client: Any) -> None:
    client._reconnect_nonce = min(client._reconnect_nonce, RECONNECT_JITTER_SECONDS)
    client._reconnect_interval = min(client._reconnect_interval, RECONNECT_INTERVAL_SECONDS)


ws_client._ws_connect_kwargs = _connect_kwargs
ws_client.Client._configure = _configure

# 回复按钮点击的应答：已收下（worker 还可能拒绝，所以不说「已发送」）、这一行点过了、
# 只有提问人能点。其余卡片按点的按钮回一句：应答时 worker 还没处理（可能过期、执行失败），
# 所以只说收到了、接下来会怎样，不说「已完成」；结果由后续卡片更新。
TOASTS: dict[str, dict[str, str]] = {
    "queued": {"type": "success", "content": "已收到，马上处理"},
    "duplicate": {"type": "info", "content": "已选过"},
    "not_requester": {"type": "warning", "content": "只有提问人可以选择"},
    "not_asked": {"type": "warning", "content": "这件事在等被问的人来定，你可以在群里说你的意见"},
    "follow_denied": {
        "type": "warning",
        "content": "没有开工：只有这件事的发起人、代表人、执行人、验收人或管理员能点",
    },
    "busy_steer": {"type": "success", "content": "好的，马上告诉它"},
    "busy_wait": {"type": "success", "content": "好的，排在后面"},
    "busy_stop": {"type": "info", "content": "正在停下上一条…"},
    "busy_adjust": {"type": "info", "content": "正在停下…"},
    "busy_progress": {"type": "info", "content": "正在查看进度…"},
    "busy_cancel": {"type": "info", "content": "正在放弃这条…"},
    "busy_resume": {"type": "success", "content": "好的，继续处理"},
    "busy_drop": {"type": "info", "content": "好的，不处理了"},
    "busy_bg_wait": {"type": "success", "content": "好的，等后台做完"},
    "busy_bg_stop": {"type": "info", "content": "正在停掉后台任务…"},
    "quiet_wait": {"type": "success", "content": "好的，继续等"},
    "quiet_stop": {"type": "info", "content": "正在停下…"},
    "provision_started": {"type": "success", "content": "正在开通，好了会在这里告诉你"},
    "provision_expired": {"type": "warning", "content": "这张卡片已失效，给我发条消息会收到新的"},
    "write_confirm": {"type": "success", "content": "已确认，正在执行…"},
    "write_cancel": {"type": "info", "content": "已取消，不会执行"},
    "write_resend": {"type": "info", "content": "正在重新发起确认…"},
    "schedule_confirm": {"type": "success", "content": "已确认，正在保存定时任务…"},
    "schedule_cancel": {"type": "info", "content": "已取消，定时任务没有改动"},
    "topic_new": {"type": "success", "content": "好的，开新会话"},
    "topic_fork": {"type": "success", "content": "好的，接着主群的会话"},
    "cold_start_answer": {"type": "success", "content": "已提交，正在记下…"},
    "cold_start_skip": {"type": "info", "content": "已跳过这一题"},
    "assistant_stop": {"type": "warning", "content": "正在停用，完成后会通知你"},
    "gap_request_submit": {"type": "info", "content": "正在提交申请…"},
    "gap_request_drop": {"type": "info", "content": "好的，不提交"},
    "credential_submit": {"type": "success", "content": "已加密提交"},
    "credential_confirm": {"type": "success", "content": "已确认，正在提交…"},
    "credential_decline": {"type": "info", "content": "已取消"},
    "authorize_link": {"type": "info", "content": "正在生成授权链接…"},
    "choice_submit": {"type": "success", "content": "已提交你的选择"},
    "choice_other": {"type": "info", "content": "好的，直接发消息告诉我"},
    "choice_answered": {"type": "info", "content": msg("choice_answered_toast")},
    "switch_runtime": {"type": "info", "content": "正在切换运行时…"},
    "switch_wait": {"type": "info", "content": "好的，继续等额度恢复"},
    "switch_held": {"type": "info", "content": msg("switch_held_toast")},
    "not_initiator": {"type": "warning", "content": "只有发起人可以确认"},
    "write_lapsed": {
        "type": "warning",
        "content": "这件事已经不由你确认了，这张卡不再生效，没有执行",
    },
    "stream_stop": {"type": "info", "content": "正在停止…"},
    "stream_stop_denied": {"type": "warning", "content": "只有提问人可以停止"},
    "stream_stop_late": {"type": "info", "content": "这条已经结束了"},
    "live_stop_confirm": {"type": "warning", "content": "会同时停掉后台任务，请在弹出的卡片上确认"},
    "background_stop": {"type": "info", "content": "正在停止…"},
    "background_stop_denied": {"type": "warning", "content": "只有提问人和员工管理员可以停止"},
    "background_stop_late": {"type": "info", "content": "后台任务已经结束了"},
    "reply_expired": {"type": "info", "content": "这条建议已过期，直接发消息问我就好"},
    "work_task_answer": {"type": "success", "content": "已提交，正在记下…"},
    "batch_retry": {"type": "info", "content": "正在重试，结果会更新在这张卡片上"},
    "card_stale": {
        "type": "warning",
        "content": "这张卡片已失效，没有记下，请到任务页或群里最新的卡片上操作",
    },
}
# 认不出的点击（新加的卡片漏配也一样）：至少说一句收到了，不只是一个对勾。
DEFAULT_TOAST = {"type": "info", "content": "已收到"}


def card_toast(accepted: object) -> dict[str, str]:
    """回调应答里的 toast：按 accept 报告的点击结果选文案。"""
    toast = TOASTS.get(accepted) if isinstance(accepted, str) else None
    return dict(toast or DEFAULT_TOAST)


def card_response(accepted: object) -> dict[str, Any]:
    """回调应答：toast 之外，开通卡片点过后当场换成没有按钮的卡片（已在开通中的再点也一样）。"""
    response: dict[str, Any] = {"toast": card_toast(accepted)}
    if accepted == "provision_started":
        response["card"] = {"type": "raw", "data": provisioning.accepted_card()}
    return response


def _ignore(_data: Any) -> None:
    """收到就丢的事件。"""
    return None


class DurableChannel(FeishuChannel):  # type: ignore[misc]  # SDK has no py.typed marker
    def __init__(
        self,
        *,
        accept: Callable[[dict[str, Any]], Awaitable[object]],
        app_id: str,
        app_secret: str,
        encrypt_key: str = "",
        verification_token: str = "",
        ack_timeout: float = 2.0,
    ) -> None:
        self._application_loop = asyncio.get_running_loop()
        self._application_thread = threading.get_ident()
        self._accept = accept
        self._ack_timeout = ack_timeout
        super().__init__(
            app_id=app_id,
            app_secret=app_secret,
            encrypt_key=encrypt_key,
            verification_token=verification_token,
            log_level=LogLevel.ERROR,
        )
        self._log = get_logger(__name__).bind(app_id=app_id)
        self._lost_at: float | None = None
        self.on("reconnecting", self._on_reconnecting)
        self.on("reconnected", self._on_reconnected)

    def _on_reconnecting(self) -> None:
        """SDK 判定连接断开、开始重连时调用（在它的 WS 线程上），随后才读重连参数。"""
        self._lost_at = time.monotonic()
        client = getattr(self, "_ws_client", None)
        if client is not None:  # 首次连接就失败时还没收到过飞书下发的参数
            _shorten_reconnect(client)
        self._log.warning("feishu_ws_reconnecting")

    def _on_reconnected(self) -> None:
        lost_at, self._lost_at = self._lost_at, None
        offline = round(time.monotonic() - lost_at, 1) if lost_at is not None else None
        self._log.warning("feishu_ws_reconnected", offline_s=offline)

    def _build_dispatcher(self) -> Any:
        return (
            EventDispatcherHandler.builder(
                self._config.encrypt_key or "",
                self._config.verification_token or "",
                LogLevel.ERROR,
            )
            .register_p2_im_message_receive_v1(self._on_p2_im_message_receive_v1)
            .register_p2_card_action_trigger(self._on_p2_card_action_trigger)
            .register_p2_im_chat_member_bot_added_v1(self._on_p2_bot_added)
            .register_p2_im_chat_access_event_bot_p2p_chat_entered_v1(self._persist_before_ack)
            # 应用订阅了表情回应（给消息加表情要用这类权限），但我们不处理这两个事件：
            # 不注册的话飞书 SDK 每次都打一行 processor not found 的 ERROR。
            .register_p2_im_message_reaction_created_v1(_ignore)
            .register_p2_im_message_reaction_deleted_v1(_ignore)
            .build()
        )

    def _persist_before_ack(self, data: Any) -> object:
        """落库提交之后才应答；返回 accept 的结果（回复按钮点击的处理结果，其余为 None）。"""
        if threading.get_ident() == self._application_thread:
            raise RuntimeError("durable event callback requires transport thread")
        try:
            raw = json.loads(JSON.marshal(data) or "{}")
            if not isinstance(raw, dict):
                raise ValueError
        except (ValueError, TypeError) as exc:
            raise RuntimeError("invalid platform event") from exc

        async def persist() -> object:
            return await self._accept(raw)

        future = asyncio.run_coroutine_threadsafe(persist(), self._application_loop)
        try:
            return future.result(timeout=self._ack_timeout)
        except concurrent.futures.TimeoutError:
            future.cancel()
            raise RuntimeError("durable inbox timed out; redelivery required") from None
        except Exception:
            # SDK logs this exception. Never propagate payload, SQL parameters or credentials.
            raise RuntimeError("durable inbox unavailable; redelivery required") from None

    def _on_p2_im_message_receive_v1(self, data: Any) -> None:
        self._persist_before_ack(data)

    def _on_p2_card_action_trigger(self, data: Any) -> P2CardActionTriggerResponse:
        # 3 秒应答窗口：这里只落库，改卡片（置灰已点的按钮）交给出站循环。
        accepted = self._persist_before_ack(data)
        return P2CardActionTriggerResponse(card_response(accepted))

    def _on_p2_bot_added(self, data: Any) -> None:
        self._persist_before_ack(data)
