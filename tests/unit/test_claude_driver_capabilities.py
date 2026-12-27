"""Claude 驱动 /health 声明的每项能力，守护进程都要认得并原样上报。

清单与驱动自己的用例共用一份（cmd/relay-claude/testdata/health_capabilities.json）：驱动声明了、
守护进程表里没有，等于没有这项能力，平台就不会给节点发对应的功能。
"""

import json
from pathlib import Path

from tests.unit.test_runtime_daemon_health import (
    declare_capabilities,
    healing_daemon,  # noqa: F401
)

DECLARED = json.loads(
    (
        Path(__file__).parents[2]
        / "runtime_daemon/drivers/cmd/relay-claude/testdata/health_capabilities.json"
    ).read_text()
)


async def test_daemon_reports_every_capability_the_claude_driver_declares(
    healing_daemon,  # noqa: F811
    monkeypatch,
):
    daemon = healing_daemon
    declare_capabilities(daemon, monkeypatch, "claude", dict.fromkeys(DECLARED, True))
    await daemon.discover()
    reported = daemon.heartbeat_body()["claude"]
    assert {flag: reported.get(flag) for flag in DECLARED} == dict.fromkeys(DECLARED, True)
