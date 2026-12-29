import asyncio
import json

import pytest

from coreman.runtime.gateway_feishu.channel import DurableChannel


async def test_ack_waits_for_committed_callback_and_errors_request_redelivery():
    entered, committed = asyncio.Event(), asyncio.Event()

    async def accept(raw):
        assert raw == {"header": {"event_id": "event1"}}
        entered.set()
        await committed.wait()

    channel = DurableChannel(accept=accept, app_id="cli_test", app_secret="synthetic")
    job = asyncio.create_task(
        asyncio.to_thread(channel._on_p2_im_message_receive_v1, {"header": {"event_id": "event1"}})
    )
    await asyncio.wait_for(entered.wait(), timeout=1)
    assert not job.done()
    committed.set()
    await job

    async def fail(raw):
        raise ValueError("synthetic secret SQL payload")

    channel._accept = fail
    with pytest.raises(RuntimeError, match="redelivery") as exc:
        await asyncio.to_thread(channel._on_p2_im_message_receive_v1, {})
    assert "synthetic" not in str(exc.value)


async def test_ack_timeout_cancels_uncommitted_work():
    cancelled = asyncio.Event()

    async def accept(raw):
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    channel = DurableChannel(
        accept=accept, app_id="cli_test", app_secret="synthetic", ack_timeout=0.05
    )
    with pytest.raises(RuntimeError, match="timed out"):
        await asyncio.to_thread(channel._on_p2_im_message_receive_v1, {})
    await asyncio.wait_for(cancelled.wait(), timeout=1)


async def test_actual_sdk_dispatcher_preserves_header_and_waits_for_handler():
    from tests.unit.test_feishu_inbound import RAW

    accepted = []

    async def accept(raw):
        accepted.append(raw)

    channel = DurableChannel(accept=accept, app_id="cli_a", app_secret="synthetic")
    payload = json.dumps({"schema": "2.0", **RAW}).encode()
    await asyncio.to_thread(channel.dispatcher._do_without_validation, payload)
    assert accepted[0]["header"]["app_id"] == "cli_a"
    assert accepted[0]["event"]["message"]["message_id"] == "om1"


async def test_card_toasts_report_what_happened_to_the_click():
    results = iter(["queued", "duplicate", "not_requester", None, "unexpected"])

    async def accept(raw):
        return next(results)

    channel = DurableChannel(accept=accept, app_id="cli_test", app_secret="synthetic")
    toasts = [
        (await asyncio.to_thread(channel._on_p2_card_action_trigger, {})).toast for _ in range(5)
    ]
    # 已收下不等于已发送：worker 还可能拒绝（停用、白名单），所以说「已收到」。
    assert [(t.type, t.content) for t in toasts] == [
        ("success", "已收到，马上处理"),
        ("info", "已选过"),
        ("warning", "只有提问人可以选择"),
        ("info", "已收到"),
        ("info", "已收到"),
    ]


async def test_accepted_offer_card_is_replaced_by_one_without_a_button():
    results = iter(["provision_started", "provision_expired", "queued"])

    async def accept(raw):
        return next(results)

    channel = DurableChannel(accept=accept, app_id="cli_test", app_secret="synthetic")
    started, expired, queued = [
        await asyncio.to_thread(channel._on_p2_card_action_trigger, {}) for _ in range(3)
    ]
    assert started.toast.content == "正在开通，好了会在这里告诉你"
    assert started.card.type == "raw"
    assert started.card.data["header"]["title"]["content"] == "开通个人助理"
    assert "button" not in json.dumps(started.card.data)
    # 失效与其他卡片的点击不换卡片。
    assert expired.card is None and queued.card is None


async def test_busy_card_toasts_name_the_button_that_was_clicked():
    keys = ["busy_wait", "busy_stop", "busy_progress", "busy_cancel", "busy_resume", "busy_drop"]
    keys += ["quiet_wait", "quiet_stop", "busy_steer"]
    results = iter(keys)

    async def accept(raw):
        return next(results)

    channel = DurableChannel(accept=accept, app_id="cli_test", app_secret="synthetic")
    toasts = [(await asyncio.to_thread(channel._on_p2_card_action_trigger, {})).toast for _ in keys]
    contents = [t.content for t in toasts]
    # 每个按钮一句不同的话，不再是同一个对勾。
    assert "✓" not in contents and len(set(contents)) == len(keys)
    assert contents[2] == "正在查看进度…"


def test_dead_connections_are_found_and_replaced_quickly():
    from lark_oapi.ws import client as ws_client
    from lark_oapi.ws.model import ClientConfig

    kwargs = ws_client._ws_connect_kwargs()
    assert kwargs["ping_interval"] == 10 and kwargs["ping_timeout"] == 10
    client = ws_client.Client("cli_test", "synthetic")
    # Feishu's own values arrive on every handshake; waits are shortened, the rest kept.
    client._configure(
        ClientConfig(
            {
                "ReconnectCount": -1,
                "ReconnectInterval": 120,
                "ReconnectNonce": 30,
                "PingInterval": 90,
            }
        )
    )
    assert (client._reconnect_nonce, client._reconnect_interval) == (2, 10)
    assert (client._reconnect_count, client._ping_interval) == (-1, 90)
    client._configure(ClientConfig({"ReconnectInterval": 5, "ReconnectNonce": 1}))
    assert (client._reconnect_nonce, client._reconnect_interval) == (1, 5)


async def test_reconnects_are_logged_with_how_long_the_bot_was_offline():
    from structlog.testing import capture_logs

    async def accept(raw):
        return None

    channel = DurableChannel(accept=accept, app_id="cli_test", app_secret="synthetic")
    with capture_logs() as logs:
        channel._notify_reconnecting()
        channel._lost_at -= 7.5  # 断开 7.5 秒后才连上
        channel._notify_reconnected()
    assert [(e["event"], e["log_level"], e.get("offline_s")) for e in logs] == [
        ("feishu_ws_reconnecting", "warning", None),
        ("feishu_ws_reconnected", "warning", pytest.approx(7.5, abs=0.5)),
    ]
    assert all(e["app_id"] == "cli_test" for e in logs)


def test_every_click_outcome_has_its_own_toast():
    from typing import get_args

    from coreman.runtime.gateway_feishu.channel import DEFAULT_TOAST, TOASTS
    from coreman.runtime.gateway_feishu.reply_buttons import Outcome

    # 每种点击结果都配了一句话，不会掉到兜底；兜底也不再是一个对勾。
    assert set(get_args(Outcome)) == set(TOASTS)
    assert DEFAULT_TOAST["content"] != "✓"
    assert all(t["type"] in {"info", "success", "warning", "error"} for t in TOASTS.values())


async def test_reaction_events_are_handled_quietly():
    async def accept(raw):
        raise AssertionError("reaction events are not persisted")

    channel = DurableChannel(accept=accept, app_id="cli_test", app_secret="synthetic")
    handlers = channel._build_dispatcher()._processorMap
    # 不注册的话飞书 SDK 每次都打 processor not found 的 ERROR。
    for kind in ("created", "deleted"):
        assert f"p2.im.message.reaction.{kind}_v1" in handlers
