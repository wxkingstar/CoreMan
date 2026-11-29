"""增量同步（平台一侧）的纯判断：两端节点够不够格、第二遍估多久、设置项与心跳能力位。"""

from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from coreman.api.routers.runtime_protocol import Capability
from coreman.core.relay import agent_client
from coreman.core.settings_schema import SETTING_DEFAULTS, SettingsPatch

NEW = {"workspace_delta": 1, "workspace_pack": 1}


@pytest.mark.parametrize(
    "source,target,expected",
    [
        (NEW, NEW, True),
        (NEW, {"workspace_pack": 1}, False),
        ({"workspace_pack": 1}, NEW, False),
        (NEW, {"workspace_delta": 0, "workspace_pack": 1}, False),
        # 要传的文件走整包通道：不会整包传的节点不算。
        (NEW, {"workspace_delta": 1}, False),
        ({}, {}, False),
    ],
)
def test_both_nodes_must_report_the_capability(source, target, expected):
    from coreman.core.bots.workspace_delta import supported

    assert supported(source, target) is expected


def sample(size, transfer_seconds):
    from coreman.core.bots.workspace_delta import Pass

    return Pass(
        files=1,
        size=size,
        removed=0,
        skipped=0,
        seconds=transfer_seconds + 1,
        transfer_seconds=transfer_seconds,
        mirrors=frozenset(),
    )


def test_estimate_uses_the_measured_speed_of_the_first_pass():
    from coreman.core.bots.workspace_delta import estimate_seconds

    mib = 1024 * 1024
    # 第一遍 10 秒传了 100MB（10MB/s）：还剩 200MB 要 20 秒，加收尾 10 秒。
    assert estimate_seconds(200 * mib, sample(100 * mib, 10.0)) == 30
    # 按 5 秒向上取整。
    assert estimate_seconds(1 * mib, sample(100 * mib, 10.0)) == 15
    assert estimate_seconds(0, sample(100 * mib, 10.0)) == 10
    assert estimate_seconds(33 * mib, sample(100 * mib, 10.0)) == 15


@pytest.mark.parametrize("case", ["no-first-pass", "too-small", "no-time"])
def test_no_estimate_without_a_usable_sample(case):
    """没做第一遍、第一遍传得太少、或没测到时间：不估，提示沿用原来那句。"""
    from coreman.core.bots import workspace_delta

    first = {
        "no-first-pass": lambda: None,
        "too-small": lambda: sample(workspace_delta.MIN_SAMPLE_BYTES - 1, 3.0),
        "no-time": lambda: sample(10 * 1024 * 1024, 0.0),
    }[case]()
    assert workspace_delta.estimate_seconds(50 * 1024 * 1024, first) is None
    assert workspace_delta.MIN_SAMPLE_BYTES == 256 * 1024


def test_setting_defaults_to_off_and_accepts_two_values():
    assert SETTING_DEFAULTS["workspace_delta_sync"] == "off"
    for value in ("off", "on"):
        assert SettingsPatch(workspace_delta_sync=value).changes() == {
            "workspace_delta_sync": value
        }
    with pytest.raises(ValidationError):
        SettingsPatch(workspace_delta_sync="observe")


def test_heartbeat_keeps_the_capability_flag():
    from coreman.core.bots import workspace_delta

    stored = Capability.model_validate({"workspace_delta_v1": True}).model_dump()
    assert stored["workspace_delta_v1"] is True
    assert Capability.model_validate({}).workspace_delta_v1 is False
    assert workspace_delta.RUNTIME_CAPABILITY == "workspace_delta_v1"


async def test_module_sends_every_node_call_through_the_one_name_tests_replace(monkeypatch):
    """本模块不自己导入 call_agent：替换 workspace_transfer.call_agent 的假节点（它断言操作都
    登记过）就能看到这里发的每一条命令。"""
    from coreman.core.bots import workspace_delta, workspace_transfer

    assert not hasattr(workspace_delta, "call_agent")
    assert workspace_transfer.call_agent is agent_client.call_agent
    seen = []

    async def fake(relay, cipher, operation, payload=None):
        seen.append((relay, operation, payload))
        return {"success": True}

    monkeypatch.setattr(workspace_transfer, "call_agent", fake)
    await workspace_delta.discard_stage(
        SimpleNamespace(id="b1"), "relay", "/srv/demo-bot", None, "t-1"
    )
    assert [(relay, op, p["action"]) for relay, op, p in seen] == [
        ("relay", "workspace-delta", "abort")
    ]
