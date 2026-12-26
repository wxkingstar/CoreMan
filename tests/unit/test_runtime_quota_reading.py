"""向 Codex、Antigravity 的 CLI 读额度，再报给平台：CLI 用假脚本，其余都是真的。"""

import json
import os
import sys
import textwrap

import pytest

from runtime_daemon import agent as agent_module
from runtime_daemon import antigravity
from runtime_daemon import daemon as daemon_module
from runtime_daemon.agent import Agent, OperationError
from runtime_daemon.seats import DEFAULT
from tests.unit.runtime_daemon_support import make_daemon
from tests.unit.runtime_platform_support import (
    ProcessGroupProbe,
    jump_clock_when_ready,
    platform_server,
    shorten_grace,
)

LIMITS = "relay/rate-limits"
FIVE_HOURS, SEVEN_DAYS = 300, 7 * 24 * 60

# 真的 codex 是一层启动脚本带一个子进程，答完也不退出：这里同样，额度答案从账号目录里取。
FAKE_CODEX = """\
#!{python}
import json, os, signal, subprocess, sys
here = {here!r}
plan = json.load(open(os.path.join(os.environ.get("CODEX_HOME") or here, "plan.json")))
if plan.get("stubborn"):
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
alive = os.open(os.path.join(here, "alive.fifo"), os.O_WRONLY)
child = subprocess.Popen(["sleep", "20"], pass_fds=[alive], stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL)
asked = []
for line in sys.stdin:
    request = json.loads(line)
    asked.append(request["method"])
    if request.get("id") == 1:
        assert sys.argv[1:] == ["app-server"]
        open(os.path.join(here, "ready"), "w").close()
        print(json.dumps({{"id": 1, "result": {{}}}}), flush=True)
    if request.get("id") == 3:
        assert asked == ["initialize", "initialized", "account/rateLimits/read"]
        sys.stdout.write(plan["noise"])
        if "answer" in plan:
            print(json.dumps({{"id": 3, "result": plan["answer"]}}))
        sys.stdout.flush()
        if plan.get("hang_up"):
            os.close(1)
            signal.pause()
"""
# 日志混在回答前面，而且一次读不完。
NOISE = "starting " + "." * 100_000 + "\n" + json.dumps({"method": "progress"}) + "\n"


def window(minutes: int, used, resets=None) -> dict:
    return {"windowDurationMins": minutes, "usedPercent": used, "resetsAt": resets}


@pytest.fixture
def codex(tmp_path, monkeypatch):
    """PATH 里换成假 codex；返回写答案的函数，account 是账号目录（默认席位不带）。"""
    folder = tmp_path / "bin"
    folder.mkdir()
    script = folder / "codex"
    script.write_text(FAKE_CODEX.format(python=sys.executable, here=str(folder)))
    script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{folder}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.delenv("CODEX_HOME", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))  # 不碰本机真实登录的账号
    probe = ProcessGroupProbe(folder)

    def plan(answer=None, account=folder, noise=NOISE, **extra) -> None:
        body = {"noise": noise, **extra}
        if answer is not None:
            body["answer"] = answer
        (account / "plan.json").write_text(json.dumps(body))

    plan.probe, plan.ready = probe, folder / "ready"
    yield plan
    probe.close()


@pytest.fixture
def agent(tmp_path):
    root = tmp_path / "workspaces"
    root.mkdir()
    return Agent(
        root=root,
        home=tmp_path / "home",
        api_url="http://localhost",
        token="synthetic-test-token-123456789",
        relay_id="relay-1",
        provider="codex",
    )


@pytest.fixture
def platform():
    with platform_server() as server:
        yield server


# ---- Codex：认窗口 ----


@pytest.mark.parametrize("five_hours_first", [True, False])
def test_codex_windows_are_told_apart_by_their_length(agent, codex, five_hours_first):
    pair = [window(FIVE_HOURS, 0, 1_800_000_000), window(SEVEN_DAYS, 64.5, 1_800_500_000)]
    if not five_hours_first:
        pair.reverse()
    # 回答本身也一次读不完，要拼起来再认。
    limits = {"padding": "." * 100_000, "planType": "pro", "primary": pair[0], "secondary": pair[1]}
    codex({"rateLimits": limits})
    assert agent.codex_limits() == {
        "plan_type": "pro",
        "five_hour": {"used_percentage": 0, "resets_at": 1_800_000_000},
        "seven_day": {"used_percentage": 64.5, "resets_at": 1_800_500_000},
    }
    # 读完就停：常驻的 app-server 和它的子进程都不留下。
    assert codex.probe.gone()


def test_codex_quota_comes_from_the_codex_bucket_when_there_are_several(agent, codex):
    codex(
        {
            "planType": "business",
            "rateLimits": {"primary": window(FIVE_HOURS, 99)},
            "rateLimitsByLimitId": {
                "other": {"primary": window(FIVE_HOURS, 98)},
                "codex": {"primary": window(SEVEN_DAYS, 12), "secondary": None},
            },
        }
    )
    assert agent.codex_limits() == {
        "plan_type": "business",
        "seven_day": {"used_percentage": 12, "resets_at": None},
    }


def test_codex_plan_without_windows_is_no_data_not_an_error(agent, codex):
    # 按量付费的账号没有窗口；不认识的窗口长度、没给用量的窗口同样不算。
    codex({"rateLimits": {"planType": "usage_based", "primary": window(60, 5)}})
    assert agent.codex_limits() == {"plan_type": "usage_based", "read_status": "no_data"}
    codex({"rateLimits": {"planType": "pro", "primary": window(FIVE_HOURS, None)}})
    assert agent.codex_limits() == {"plan_type": "pro", "read_status": "no_data"}


@pytest.mark.parametrize("answer", [{}, {"rateLimits": {"planType": "pro <b>new</b>"}}])
def test_codex_answer_without_windows_or_plan_is_an_error(agent, codex, answer):
    codex(answer)
    with pytest.raises(OperationError, match="额度窗口缺失"):
        agent.codex_limits()


# ---- Codex：不回答、说太多、停不下来 ----


def test_codex_that_closes_its_output_without_answering_is_an_error(agent, codex):
    codex(hang_up=True)
    with pytest.raises(OperationError, match="Codex 未返回额度数据"):
        agent.codex_limits()
    assert codex.probe.gone()


def test_codex_that_never_answers_is_given_up_and_stopped(agent, codex, monkeypatch):
    codex()
    # 起来之后时钟拨到只剩 0.05 秒：不用真的等满 15 秒。
    jump_clock_when_ready(monkeypatch, codex.ready, 14.95)
    with pytest.raises(OperationError, match="Codex 未返回额度数据"):
        agent.codex_limits()
    assert codex.probe.gone()


def test_codex_that_ignores_termination_is_killed_with_its_children(agent, codex, monkeypatch):
    shorten_grace(monkeypatch)
    codex({"rateLimits": {"primary": window(FIVE_HOURS, 7)}}, stubborn=True)
    assert agent.codex_limits()["five_hour"]["used_percentage"] == 7
    assert codex.probe.gone()


def test_codex_output_has_a_size_limit(agent, codex):
    noise = "x" * (agent_module.MAX_BODY + 1) + "\n"
    codex({"rateLimits": {"primary": window(FIVE_HOURS, 7)}}, noise=noise)
    with pytest.raises(OperationError, match="额度响应过大"):
        agent.codex_limits()
    assert codex.probe.gone()


# ---- 报给平台 ----


def test_codex_quota_of_every_signed_in_seat_reaches_the_platform(tmp_path, codex, platform):
    node = make_daemon(tmp_path, api_url=platform.url)
    node.socket_dir = tmp_path
    seat = node.seats.create("codex", "B")
    node.capabilities["codex"] = {
        "installed": True,
        "seats": [{"id": DEFAULT, "login": "ready"}, {"id": seat, "login": "ready"}],
    }
    codex({"rateLimits": {"planType": "pro", "primary": window(FIVE_HOURS, 100, 1_800_000_000)}})
    # 备用席位的数字来自它自己的账号目录。
    codex(
        {"rateLimits": {"planType": "plus", "primary": window(SEVEN_DAYS, 3)}},
        account=node.seats.directory("codex", seat),
    )
    daemon_module.RuntimeAgent(node, "codex", "relay-codex").probe_rate_limits()
    assert platform.posted(LIMITS) == [
        {
            "server_id": "relay-codex",
            "rate_limits": {
                "seat_id": DEFAULT,
                "plan_type": "pro",
                "five_hour": {"used_percentage": 100, "resets_at": 1_800_000_000},
                "source": "probe",
            },
        },
        {
            "server_id": "relay-codex",
            "rate_limits": {
                "seat_id": seat,
                "plan_type": "plus",
                "seven_day": {"used_percentage": 3, "resets_at": None},
                "source": "probe",
            },
        },
    ]


@pytest.fixture
def agy(tmp_path, monkeypatch, platform):
    """假 agy；返回「按这样的输出与退出码读一次额度」的函数。"""
    folder = tmp_path / "bin"
    folder.mkdir()
    monkeypatch.setenv("PATH", f"{folder}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setattr(antigravity, "_antigravity_usage", {})
    monkeypatch.setattr(antigravity, "_NO_BROWSER_DIR", None)
    monkeypatch.setattr(antigravity.tempfile, "gettempdir", lambda: str(tmp_path))
    node = make_daemon(tmp_path, api_url=platform.url)
    node.socket_dir = tmp_path
    agent = daemon_module.RuntimeAgent(node, "antigravity", "relay-antigravity")

    def read(output: str, code: int = 0) -> dict:
        (folder / "output").write_text(output)
        script = folder / "agy"
        script.write_text(
            textwrap.dedent(
                f"""\
                #!/bin/sh
                [ "$1 $2" = "-p /usage" ] && cat '{folder}/output'
                exit {code}
                """
            )
        )
        script.chmod(0o755)
        agent.probe_rate_limits()
        [body] = platform.posted(LIMITS)
        return body["rate_limits"]

    return read


def usage(*buckets: dict) -> str:
    data = {"groups": [{"name": "Gemini Models", "buckets": list(buckets)}]}
    return json.dumps({"status": "SUCCESS", "command": {"name": "usage", "data": data}})


def test_antigravity_quota_reaches_the_platform(agy):
    reset = "2030-01-02T03:04:05Z"
    output = usage(
        {"window": "5h", "remaining_fraction": 0.25, "reset_time": reset},
        {"window": "weekly", "remaining_fraction": 0.9, "reset_time": reset},
    )
    assert agy(output) == {
        "seat_id": DEFAULT,
        "five_hour": {"used_percentage": 75.0, "resets_at": "2030-01-02T03:04:05+00:00"},
        "seven_day": {"used_percentage": 10.0, "resets_at": "2030-01-02T03:04:05+00:00"},
        "source": "probe",
    }


def test_antigravity_signed_in_without_quota_is_no_data(agy):
    assert agy(usage()) == {"seat_id": DEFAULT, "read_status": "no_data", "source": "probe"}


@pytest.mark.parametrize("output", ["Authentication required. Please visit the URL", "crashed"])
def test_antigravity_signed_out_or_unreadable_is_reported_as_an_error(agy, platform, output):
    with pytest.raises(OperationError, match="Antigravity 未返回额度数据"):
        agy(output, code=1)
    assert platform.posted(LIMITS) == [
        {
            "server_id": "relay-antigravity",
            "rate_limits": {
                "seat_id": DEFAULT,
                "source": "probe",
                "read_status": "error",
                "error_code": "quota_read_failed",
            },
        }
    ]
