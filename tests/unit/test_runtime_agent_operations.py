"""节点操作的外圈：目录名单、定时任务的排期、重复与取消、命令超时、记忆落盘前的核对。"""

import hashlib
import math
import os
import threading
import time

import pytest

from runtime_daemon import agent as agent_module
from runtime_daemon import daemon as daemon_module
from runtime_daemon.agent import COMMAND_CANCEL, Agent, OperationError
from tests.unit.runtime_daemon_support import make_daemon
from tests.unit.runtime_platform_support import (
    WORKSPACES,
    ProcessGroupProbe,
    jump_clock_when_ready,
    platform_server,
    shorten_grace,
)

TOKEN = "synthetic-test-token-123456789"


@pytest.fixture
def platform():
    with platform_server() as server:
        yield server


@pytest.fixture
def agent(tmp_path, platform):
    root = tmp_path / "workspaces"
    root.mkdir()
    return Agent(
        root=root,
        home=tmp_path / "home",
        api_url=platform.url,
        token=TOKEN,
        relay_id="relay-1",
    )


def memory_folder(agent, name: str):
    """建一个员工目录，返回它放记忆的位置。"""
    (agent.root / name).mkdir()
    return agent.memory_dir(name)


# ---- 本实例的目录名单 ----


def test_memory_of_every_page_of_assigned_employees_is_reported(agent, platform):
    for name in ("alpha", "beta", "gamma"):
        (memory_folder(agent, name) / "note.md").write_text(name)
    # 翻页期间名单变动，同一个目录可能在两页里都出现。
    platform.assign(["beta", "alpha"], ["alpha", "gamma"])
    assert agent.dispatch({"type": "collect-memory"})["count"] == 3
    asked = [r for r in platform.requests if r.endpoint == WORKSPACES]
    assert [(r.method, r.query) for r in asked] == [
        ("GET", {"server_id": "relay-1", "page": "1"}),
        ("GET", {"server_id": "relay-1", "page": "2"}),
    ]
    assert {r.authorization for r in platform.requests} == {"Bearer " + TOKEN}
    reported = [
        row["content"] for body in platform.posted("memories/collect") for row in body["memories"]
    ]
    assert reported == ["beta", "alpha", "gamma"]


@pytest.mark.parametrize("status", [302, 401, 503])
def test_directory_list_is_refused_unless_the_platform_answers_200(agent, platform, status):
    body = {"code": 0, "data": {"working_dirs": ["alpha"], "has_more": False}}
    platform.answer(WORKSPACES, body, status, Location=platform.url + "/elsewhere")
    with pytest.raises(OperationError, match="无法读取本实例的记忆目录分配"):
        agent.assigned_workspaces()
    # 带着令牌的请求不跟着跳转走。
    assert len(platform.requests) == 1


@pytest.mark.parametrize(
    "body",
    [
        {"code": 1, "data": {"working_dirs": ["alpha"]}},
        {"code": 0},
        {"code": 0, "data": {"working_dirs": "alpha"}},
        {"code": 0, "data": {"working_dirs": ["alpha", None]}},
        {"code": 0, "data": {"working_dirs": ["alpha"] * 501}},
    ],
)
def test_unusable_directory_list_is_an_error_not_an_empty_list(agent, platform, body):
    """当成空名单的话，占用上报和旧副本判断会把在用的目录当成没人用。"""
    platform.answer(WORKSPACES, body)
    with pytest.raises(OperationError, match="目录分配响应无效"):
        agent.assigned_workspaces()


def test_a_full_page_of_directories_is_accepted(agent, platform):
    """平台一页最多给 500 个：正好装满的一页不是坏响应。"""
    first = [f"bot-{number}" for number in range(500)]
    platform.assign(first, ["last"])
    assert agent.assigned_workspaces() == [*first, "last"]


def test_directory_list_has_size_and_page_limits(agent, platform):
    page = {"code": 0, "data": {"working_dirs": ["alpha"], "has_more": False}}
    platform.answer(WORKSPACES, {**page, "padding": "x" * agent_module.MAX_BODY})
    with pytest.raises(OperationError, match="响应过大"):
        agent.assigned_workspaces()
    # 一直说还有下一页：到上限就停，不能永远翻下去。
    platform.requests.clear()
    page["data"]["has_more"] = True
    platform.answer(WORKSPACES, page)
    with pytest.raises(OperationError, match="超过上限"):
        agent.assigned_workspaces()
    assert len(platform.requests) == 100


# ---- 定时任务的排期 ----


class SteppedStop:
    """调度循环每轮等 10 秒：这里把等的时间直接拨到假时钟上，走满 hours 小时就停。"""

    def __init__(self, hours: float) -> None:
        self.now, self.end = 5.0, 5.0 + hours * 3600

    def is_set(self) -> bool:
        return self.now > self.end

    def wait(self, seconds: float) -> None:
        self.now += seconds


def run_schedules(agent, monkeypatch, hours: float) -> dict[str, list[int]]:
    """走 hours 小时的排期，返回每件事实际在启动后第几秒做的。"""
    clock = agent.stop = SteppedStop(hours)
    monkeypatch.setattr(agent_module.time, "monotonic", lambda: clock.now)
    monkeypatch.setenv("COREMAN_MEMORY_SYNC", "0")
    ran: dict[str, list[int]] = {}

    def job(name):
        return lambda: ran.setdefault(name, []).append(round(clock.now - 5))

    for name in (
        "refresh_worktrees",
        "archive_deliverables",
        "clean_node",
        "report_usage",
        "check_claude",
    ):
        monkeypatch.setattr(agent, name, job(name))
    # 在调度线程里当场做完：时间点才对得上。
    monkeypatch.setattr(agent, "start_background", lambda name, function: function())
    agent.start_schedules()
    for thread in threading.enumerate():
        if thread.name == "coreman-agent-schedules":
            thread.join(30)
    return ran


def test_archive_cleanup_and_usage_repeat_on_their_own_intervals(agent, monkeypatch):
    ran = run_schedules(agent, monkeypatch, 13)
    hourly = [hour * 3600 for hour in range(14)]
    assert ran["archive_deliverables"] == hourly
    assert ran["clean_node"] == hourly
    assert ran["refresh_worktrees"] == [half * 1800 for half in range(27)]
    # 测占用要走一遍所有目录：启动 10 分钟后才第一次，之后 6 小时一次。
    assert ran["report_usage"] == [600, 600 + 6 * 3600, 600 + 12 * 3600]


def test_assistant_only_node_leaves_working_directories_alone(tmp_path, monkeypatch):
    node = make_daemon(tmp_path, assistant_only=True)
    agent = daemon_module.RuntimeAgent(node, "claude", "relay-claude")
    assert set(run_schedules(agent, monkeypatch, 7)) == {"check_claude"}


# ---- 手动触发、重复触发 ----


def test_manual_health_check_reports_health_and_quota_probe_reports_quota(tmp_path, platform):
    """管理台两个按钮各做各的：驱动没起来时，健康检查报「不可用」，采集额度报读取失败。"""
    node = make_daemon(tmp_path, api_url=platform.url)
    agent = daemon_module.RuntimeAgent(node, "claude", "relay-claude")
    node.socket_dir = tmp_path  # 里面没有驱动的 socket
    started = {"success": True, "message": "任务已启动"}
    assert agent.dispatch({"type": "health-check"}) == started
    assert platform.wait_posted("relay/health")["status"] == "down"
    assert not platform.posted("relay/rate-limits")

    platform.requests.clear()
    assert agent.dispatch({"type": "probe-rate-limits"}) == started
    limits = platform.wait_posted("relay/rate-limits")["rate_limits"]
    assert limits["error_code"] == "quota_read_failed"
    assert not platform.posted("relay/health")


@pytest.mark.parametrize("failing", [False, True])
def test_a_job_still_running_is_not_started_twice(agent, monkeypatch, failing):
    release, runs = threading.Event(), []

    def check():
        runs.append("health")
        assert release.wait(10)
        if failing:
            raise OperationError("检查没做成")

    monkeypatch.setattr(agent, "health_check", check)
    quota = threading.Event()
    monkeypatch.setattr(agent, "probe_rate_limits", quota.set)
    click = {"type": "health-check"}
    assert agent.dispatch(click)["message"] == "任务已启动"
    assert agent.dispatch(click) == {"success": True, "message": "同类任务已在运行"}
    # 只挡同名的，别的照常。
    agent.dispatch({"type": "probe-rate-limits"})
    assert quota.wait(10)
    release.set()
    # 上一个结束（包括出错结束）之后又能启动。
    deadline = time.monotonic() + 10
    while agent.dispatch(click)["message"] != "任务已启动":
        assert time.monotonic() < deadline
        time.sleep(0.005)
    while len(runs) < 2:
        assert time.monotonic() < deadline
        time.sleep(0.005)
    assert runs == ["health", "health"]


# ---- 平台已经放弃的操作 ----


class AnnouncedLock:
    """真的锁，只多报一声有人在排队：好在它排上之后再取消。"""

    def __init__(self) -> None:
        self.lock, self.queued = threading.Lock(), threading.Event()

    def __enter__(self):
        if not self.lock.acquire(blocking=False):
            self.queued.set()
            self.lock.acquire()

    def __exit__(self, *exc) -> None:
        self.lock.release()


def dispatch_cancellable(agent, data, cancelled) -> tuple[threading.Thread, list]:
    outcome: list = []

    def run():
        COMMAND_CANCEL.set(cancelled)
        try:
            outcome.append(agent.dispatch(data))
        except OperationError as exc:
            outcome.append(str(exc))

    thread = threading.Thread(target=run)
    thread.start()
    return thread, outcome


@pytest.mark.parametrize("cancel", [True, False])
def test_operation_cancelled_while_queued_writes_nothing(agent, cancel):
    agent.lock = AnnouncedLock()
    note = memory_folder(agent, "alpha") / "note.md"
    note.write_text("later result")
    row = {"working_dir": "alpha", "file_name": "note.md", "content": "old request"}
    cancelled = threading.Event()
    with agent.lock:
        thread, outcome = dispatch_cancellable(
            agent, {"type": "deploy-memory", "memories": [row]}, cancelled
        )
        assert agent.lock.queued.wait(10)
        if cancel:
            cancelled.set()
    thread.join(10)
    if cancel:
        assert outcome == ["操作已取消"] and note.read_text() == "later result"
    else:
        assert outcome[0]["count"] == 1 and note.read_text() == "old request"


def test_operation_cancelled_before_it_starts_does_not_run(agent, platform):
    (memory_folder(agent, "alpha") / "note.md").write_text("alpha")
    platform.assign(["alpha"])
    cancelled = threading.Event()
    cancelled.set()
    thread, outcome = dispatch_cancellable(agent, {"type": "collect-memory"}, cancelled)
    thread.join(10)
    assert outcome == ["操作已取消"] and platform.requests == []


def test_reading_a_workspace_also_stops_once_cancelled(agent, monkeypatch):
    """不抢操作锁的只读操作另有一处检查：在它记下收到时刻的当口取消。"""
    from runtime_daemon import workspace

    (agent.root / "alpha").mkdir()
    request = {"type": "workspace-list", "working_dir": "alpha", "bot_id": "b1"}
    assert agent.dispatch(request)["success"] is True
    cancelled, now = threading.Event(), workspace.now

    def cancel_now():
        cancelled.set()
        return now()

    monkeypatch.setattr(workspace, "now", cancel_now)
    thread, outcome = dispatch_cancellable(agent, request, cancelled)
    thread.join(10)
    assert outcome == ["操作已取消"]


# ---- 命令超时 ----


@pytest.fixture
def stuck_command(tmp_path, monkeypatch):
    """一个卡住的命令（自己再起一个子进程）；它准备好之后，时钟才跳到 60 秒以后。"""
    ready = tmp_path / "ready"
    probe = ProcessGroupProbe(tmp_path)

    def command(on_term: str) -> list[str]:
        script = (
            f"trap '{on_term}' TERM\n"
            f"exec 9>'{probe.path}'\n"
            # 由子进程自己报准备好：刚分出来、还没换成新程序时收到的信号会被 shell 吞掉。
            f"/bin/sh -c ': > \"{ready}\"; exec sleep 20' &\n"
            # 收到信号后 wait 会提前返回：再等一次，直到子进程真的没了。
            "wait; wait\n"
        )
        return ["/bin/sh", "-c", script]

    jump_clock_when_ready(monkeypatch, ready, 60.5)
    yield command, probe
    probe.close()


def test_command_that_ignores_termination_is_killed_with_its_children(stuck_command, monkeypatch):
    command, probe = stuck_command
    shorten_grace(monkeypatch)
    # 空的 trap 是忽略信号，子进程也继承忽略：只有强杀整个进程组才停得下来。
    with pytest.raises(OperationError, match="操作超时，子进程已停止"):
        agent_module.run_command(command(""), timeout=60)
    assert probe.gone()


def test_command_gets_a_chance_to_clean_up_when_it_times_out(stuck_command, tmp_path):
    command, probe = stuck_command
    lock = tmp_path / "index.lock"
    lock.touch()
    with pytest.raises(OperationError, match="操作超时，子进程已停止"):
        agent_module.run_command(command(f'rm "{lock}"; exit 0'), timeout=60)
    assert probe.gone() and not lock.exists()


def test_command_within_its_limit_is_left_to_finish(tmp_path):
    assert agent_module.run_command(["/bin/sh", "-c", "sleep 0.3; echo done"], timeout=30) == (
        "done\n"
    )


# ---- 记忆落盘前的核对 ----


def memory_row(name: str, content: str, **extra) -> dict:
    return {
        "working_dir": "alpha",
        "file_name": name,
        "content": content,
        "content_hash": hashlib.sha256(content.encode()).hexdigest(),
        "file_mtime": time.time() - 60,
        "deleted": False,
        **extra,
    }


def deploy(agent, *rows, **extra) -> dict:
    return agent.dispatch(
        {"type": "deploy-memory", "protocol_version": 2, "memories": list(rows), **extra}
    )


@pytest.mark.parametrize(
    "broken",
    [
        {"content": "damaged on the way"},
        {"content_hash": None},
        {"file_mtime": None},
        {"file_mtime": True},
        {"file_mtime": 0},
        {"file_mtime": math.inf},
        # 记成未来的时间，员工之后写的都会被当成更旧的。
        {"file_mtime": 4_102_444_800},
        {"deleted": "false"},
    ],
    ids=str,
)
def test_memory_snapshot_that_does_not_add_up_writes_nothing(agent, broken):
    folder = memory_folder(agent, "alpha")
    (folder / "kept.md").write_text("mine")
    os.utime(folder / "kept.md", (1_000_000, 1_000_000))
    bad = {**memory_row("kept.md", "theirs"), **broken}
    with pytest.raises(OperationError, match="记忆快照字段或校验值不合法"):
        deploy(agent, memory_row("first.md", "fine"), bad)
    assert sorted(p.name for p in folder.iterdir()) == ["kept.md"]
    assert (folder / "kept.md").read_text() == "mine"


def test_memory_from_a_node_with_a_slightly_fast_clock_is_accepted(agent):
    # 两台节点的时钟差一两分钟很常见，不能因此部署不了记忆。
    folder, row = memory_folder(agent, "alpha"), memory_row("note.md", "fine")
    row["file_mtime"] = time.time() + 120
    assert deploy(agent, row)["count"] == 1
    assert (folder / "note.md").read_text() == "fine"


@pytest.mark.parametrize("case", ["overwrite", "created", "delete"])
def test_memory_written_while_a_snapshot_lands_is_kept(agent, monkeypatch, case):
    """核对过之后、轮到这个文件之前，员工又写了一次：不能拿旧快照盖掉或删掉。"""
    folder = memory_folder(agent, "alpha")
    second = folder / "second.md"
    if case != "created":
        second.write_text("before")
        os.utime(second, (1_000_000, 1_000_000))
    write = agent_module.atomic_write

    def write_then_employee_edits(path, content, **kwargs):
        write(path, content, **kwargs)
        if path.name == "first.md":
            second.write_text("just written by the employee")

    monkeypatch.setattr(agent_module, "atomic_write", write_then_employee_edits)
    row = memory_row("second.md", "" if case == "delete" else "old", deleted=case == "delete")
    with pytest.raises(OperationError, match="部署期间目标记忆已变更"):
        deploy(agent, memory_row("first.md", "one"), row, overwrite=True)
    assert second.read_text() == "just written by the employee"
    # 重新来一次（没人再改）就能照常落盘。
    monkeypatch.setattr(agent_module, "atomic_write", write)
    assert deploy(agent, memory_row("first.md", "one"), row, overwrite=True)["count"] == 2
    assert second.exists() is (case != "delete")
