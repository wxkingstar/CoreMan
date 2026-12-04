import json
import subprocess
import threading
from datetime import UTC, datetime

import pytest

from runtime_daemon import agent as agent_module


@pytest.fixture
def agent(tmp_path):
    root = tmp_path / "workspaces"
    root.mkdir()
    return agent_module.Agent(
        root=root,
        home=tmp_path / "home",
        api_url="https://coreman.example",
        token="synthetic-test-token-123456789",
        relay_id="test-relay",
    )


def test_workspace_and_git_sources_fail_closed(agent, tmp_path):
    assert agent.workspace("test") == agent.root / "test"
    for path in (str(tmp_path), "../escape", str(agent.root)):
        with pytest.raises(agent_module.OperationError):
            agent.workspace(path)
    (agent.root / "link").symlink_to(tmp_path)
    with pytest.raises(agent_module.OperationError):
        agent.workspace("link")
    assert agent.git_source("git@github.com:example/skills.git@my-skill") == (
        "git@github.com:example/skills.git",
        "my-skill",
    )
    for url in (
        "file:///tmp/repo",
        "https://evil.example/repo",
        "https://user:secret@github.com/repo",
        "--upload-pack=evil",
    ):
        with pytest.raises(agent_module.OperationError):
            agent.git_source(url)


def test_memory_batch_validates_before_writes_and_preserves_file_contents(agent):
    bot = agent.root / "bot"
    bot.mkdir()
    with pytest.raises(agent_module.OperationError):
        agent.deploy_memory(
            [
                {"working_dir": str(bot), "file_name": "ok.md", "content": "ok"},
                {"working_dir": str(bot), "file_name": "../bad.md", "content": "bad"},
            ]
        )
    assert not (agent.memory_dir(str(bot)) / "ok.md").exists()
    assert (
        agent.deploy_memory([{"working_dir": str(bot), "file_name": "ok.md", "content": "Content"}])
        == 1
    )
    collected = agent.collect_memory(str(bot))
    assert len(collected) == 1 and collected[0]["content"] == "Content"
    assert collected[0]["working_dir"] == str(bot)
    assert len(collected[0]["content_hash"]) == 64


def test_pull_refuses_dirty_repo_without_reset_or_clean(agent, monkeypatch):
    repo = agent.root / "bot"
    (repo / ".git").mkdir(parents=True)
    calls = []

    def run(command, *args, **kwargs):
        calls.append(command)
        return "https://github.com/example/bot.git" if "remote" in command else " M work.py"

    monkeypatch.setattr(agent_module, "run_command", run)
    with pytest.raises(agent_module.OperationError):
        agent.pull({"git_url": "https://github.com/example/bot.git", "working_dir": str(repo)})
    assert len(calls) == 2
    assert all("reset" not in c and "clean" not in c for c in calls)


def test_initialize_repo_commits_explicit_docs_even_when_locally_excluded(agent, monkeypatch):
    repo = agent.root / "bot"
    (repo / ".git/info").mkdir(parents=True)
    agent.prepare_workspace(repo)
    commands = []
    monkeypatch.setattr(
        agent_module, "run_command", lambda command, *a, **k: commands.append(command) or ""
    )
    monkeypatch.setattr(agent, "pull", lambda data: {"working_dir": str(repo)})
    agent.initialize_repo(
        {"git_url": "https://github.com/example/bot.git", "content": "instructions"}
    )
    assert ["git", "add", "-f", "--", "CLAUDE.md", "AGENTS.md"] in commands
    assert (repo / "AGENTS.md").read_text() == "instructions"


def run_schedule_once(agent, monkeypatch) -> list[str]:
    started: list[str] = []

    def record(name, function):
        started.append(name)
        agent.stop.set()
        return {"success": True}

    monkeypatch.setattr(agent, "start_background", record)
    monkeypatch.setenv("COREMAN_MEMORY_SYNC", "1")
    # 刚开机的主机 monotonic 很小（CI 虚拟机即如此），第一轮仍应在启动后立即排上。
    monkeypatch.setattr(agent_module.time, "monotonic", lambda: 5.0)
    agent.stop.clear()
    agent.start_schedules()
    for thread in threading.enumerate():
        if thread.name == "coreman-agent-schedules":
            thread.join(timeout=5)
    return started


def test_quota_refresh_is_scheduled_for_both_providers(agent, monkeypatch):
    # Claude 的额度随健康检查上报，不再单独排额度探测。
    started = run_schedule_once(agent, monkeypatch)
    assert "health-check" in started and "probe-rate-limits" not in started
    agent.provider = "codex"
    assert "probe-rate-limits" in run_schedule_once(agent, monkeypatch)


def test_quota_cache_alone_does_not_suppress_model_check(agent, monkeypatch):
    driver = {"value": None}
    monkeypatch.setattr(agent, "claude_limits", lambda: driver["value"])
    calls = []
    monkeypatch.setattr(agent, "health_check", lambda: calls.append("health"))
    monkeypatch.setattr(agent, "probe_rate_limits", lambda: calls.append("probe"))
    monkeypatch.setattr(agent_module.time, "time", lambda: 1_800_000_000)

    def stamp(age):
        moment = datetime.fromtimestamp(1_800_000_000 - age, UTC)
        return moment.strftime("%Y-%m-%dT%H:%M:%SZ")

    # 还没有任何请求：照常检查。
    agent.check_claude()
    assert calls == ["health", "probe"]
    # 缓存时间不能证明模型刚成功调用；是否跳过由席位匹配的 model_activity 决定。
    calls.clear()
    driver["value"] = {"five_hour": {"used_percentage": 1}, "observed_at": stamp(300)}
    agent.check_claude()
    assert calls == ["health", "probe"]
    calls.clear()
    # 15 分钟以前的：照常检查。
    driver["value"]["observed_at"] = stamp(16 * 60)
    agent.check_claude()
    assert calls == ["health", "probe"]
    # 刚上报过的是上次检查自己的数据，不算对话刷新。
    calls.clear()
    driver["value"]["observed_at"] = stamp(60)
    agent._claude_quota_cursor = (None, stamp(60))
    agent.check_claude()
    assert calls == ["health", "probe"]


def test_background_failure_log_keeps_operation_messages_only(agent, capsys):
    def raising(exc):
        def function():
            raise exc

        return function

    failures = (
        ("known", agent_module.OperationError("额度探测没有刷新数据")),
        ("unknown", ValueError("/home/someone/private-path")),
    )
    for name, exc in failures:
        agent.start_background(name, raising(exc))
        for thread in threading.enumerate():
            if thread.name == name:
                thread.join(timeout=5)
    events = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert events == [
        {
            "event": "agent_operation_failed",
            "operation": "known",
            "error": "OperationError",
            "message": "额度探测没有刷新数据",
        },
        {"event": "agent_operation_failed", "operation": "unknown", "error": "ValueError"},
    ]


def test_claude_quota_is_reported_only_when_the_driver_saw_new_data(agent, monkeypatch):
    driver = {"value": None}
    monkeypatch.setattr(agent, "claude_limits", lambda: driver["value"])
    reports = []
    monkeypatch.setattr(agent, "report", lambda *a: reports.append(a))
    # 无数据单独上报，不伪造额度值或成功观测时间。
    agent.probe_rate_limits()
    window = {"used_percentage": 57.5, "resets_at": 1792468800}
    driver["value"] = {"seven_day": window, "five_hour": None, "observed_at": "t1"}
    agent.probe_rate_limits()
    agent.probe_rate_limits()
    assert reports == [
        (
            "relay/rate-limits",
            {"rate_limits": {"source": "driver_cache", "read_status": "no_data"}},
        ),
        (
            "relay/rate-limits",
            {"rate_limits": {"seven_day": window, "observed_at": "t1", "source": "driver_cache"}},
        ),
    ]
    driver["value"] = {"seven_day": window, "observed_at": "t2"}
    agent.probe_rate_limits()
    assert len(reports) == 3


def test_failed_quota_report_is_retried(agent, monkeypatch):
    monkeypatch.setattr(
        agent, "claude_limits", lambda: {"five_hour": {"used_percentage": 1}, "observed_at": "t1"}
    )

    def fail(*a):
        raise agent_module.OperationError("上报失败（HTTP 502）")

    monkeypatch.setattr(agent, "report", fail)
    with pytest.raises(agent_module.OperationError):
        agent.probe_rate_limits()
    reports = []
    monkeypatch.setattr(agent, "report", lambda *a: reports.append(a))
    agent.probe_rate_limits()
    assert len(reports) == 1


def test_plain_agent_has_no_claude_quota_source(agent, monkeypatch):
    reports = []
    monkeypatch.setattr(agent, "report", lambda *args: reports.append(args))
    with pytest.raises(agent_module.OperationError):
        agent.probe_rate_limits()
    assert reports[0][1]["rate_limits"]["read_status"] == "error"


def test_command_errors_do_not_echo_output_or_credentials():
    with pytest.raises(agent_module.OperationError) as exc:
        agent_module.run_command(["/bin/sh", "-c", "echo synthetic-secret; exit 3"])
    assert "synthetic-secret" not in str(exc.value)
    assert "3" in str(exc.value)


@pytest.mark.parametrize(
    "output",
    [
        "fatal: could not read Username for 'https://git.example.com': terminal prompts disabled",
        "remote: HTTP Basic: Access denied\nfatal: Authentication failed for 'x'",
    ],
)
def test_git_auth_failures_get_a_fixed_hint(output):
    with pytest.raises(agent_module.OperationError) as exc:
        agent_module.run_command(
            ["/bin/sh", "-c", f'echo "{output}" synthetic-secret; exit 128'],
            git_auth=True,
        )
    assert str(exc.value) == agent_module.GIT_AUTH_FAILURE
    with pytest.raises(agent_module.OperationError) as exc:
        agent_module.run_command(["/bin/sh", "-c", "echo not found; exit 128"], git_auth=True)
    assert "128" in str(exc.value)


@pytest.mark.parametrize("username", ["a:b", "a b", 3])
def test_skill_install_rejects_invalid_git_username(agent, monkeypatch, username):
    bot = agent.root / "bad-user-bot"
    bot.mkdir()
    monkeypatch.setattr(agent_module, "run_command", lambda *a, **k: pytest.fail("ran"))
    with pytest.raises(agent_module.OperationError):
        agent.install_skill(
            {
                "project_dir": str(bot),
                "git_url": "https://github.com/example/tools.git",
                "skill_name": "query",
                "git_access_token": "test-token",
                "git_username": username,
            }
        )


def test_commands_do_not_inherit_agent_identity(monkeypatch):
    import sys

    monkeypatch.setenv("COREMAN_AGENT_TOKEN", "synthetic-agent-secret")
    monkeypatch.setenv("COREMAN_API_URL", "https://coreman.invalid")
    monkeypatch.setenv("COREMAN_RELAY_ID", "synthetic-relay")
    result = agent_module.run_command(
        [
            sys.executable,
            "-c",
            "import os,json; print(json.dumps({'agent': "
            "[k for k in os.environ if k.startswith('COREMAN_')], "
            "'path': bool(os.environ.get('PATH'))}))",
        ]
    )
    assert json.loads(result) == {"agent": [], "path": True}


def test_memory_v2_conflict_preflight_delete_and_mtime(agent):
    import hashlib
    import os
    import time

    bot = agent.root / "bot"
    bot.mkdir()
    now = time.time()
    row = {
        "working_dir": str(bot),
        "file_name": "note.md",
        "content": "first",
        "content_hash": hashlib.sha256(b"first").hexdigest(),
        "file_mtime": now - 10,
        "deleted": False,
    }
    assert agent.dispatch({"type": "ping"})["memory_protocol"] == 2
    agent.deploy_memory([row], 2)
    path = agent.memory_dir(str(bot)) / "note.md"
    assert abs(path.stat().st_mtime - row["file_mtime"]) < 0.001
    path.write_text("newer local")
    os.utime(path, (now, now))
    with pytest.raises(agent_module.OperationError, match="不能覆盖"):
        agent.deploy_memory([row], 2)
    assert path.read_text() == "newer local"
    # 换机时以源记忆为准，较新的目标文件也覆盖。
    assert agent.dispatch({"type": "ping"})["workspace_replace"] is True
    agent.deploy_memory([row], 2, overwrite=True)
    assert path.read_text() == "first"
    path.write_text("newer local")
    os.utime(path, (now, now))
    row.update(
        content="", content_hash=hashlib.sha256(b"").hexdigest(), deleted=True, file_mtime=now + 1
    )
    agent.deploy_memory([row], 2)
    assert not path.exists()
    assert agent.deploy_memory([row], 2) == 1


def test_memory_snapshot_does_not_report_or_hold_lock_during_report(agent, monkeypatch):
    bot = agent.root / "bot"
    bot.mkdir()
    agent.deploy_memory([{"working_dir": str(bot), "file_name": "note.md", "content": "note"}])
    seen = []

    def report(endpoint, body):
        assert agent.lock.acquire(blocking=False), "report must release agent operation lock"
        agent.lock.release()
        seen.append(endpoint)
        return {"success": True}

    monkeypatch.setattr(agent, "report", report)
    snapshot = agent.dispatch({"type": "read-memory", "working_dir": str(bot)})
    assert snapshot["memories"][0]["content"] == "note" and seen == []
    assert agent.dispatch({"type": "collect-memory", "working_dir": str(bot)})["count"] == 1
    assert seen == ["memories/collect"]


def test_skill_install_selects_only_requested_catalog_entry(agent, monkeypatch):
    bot = agent.root / "bot"
    bot.mkdir()
    source = bot / ".agents/skills/query"
    source.mkdir(parents=True)
    (source / "SKILL.md").write_text("query")
    calls = []
    monkeypatch.setattr(
        agent_module, "run_command", lambda command, *args, **kwargs: calls.append(command)
    )
    agent.install_skill(
        {
            "project_dir": str(bot),
            "git_url": "https://github.com/example/tools.git",
            "skill_name": "query",
        }
    )
    assert calls[0][-3:] == ["--skill", "query", "-y"]
    with pytest.raises(agent_module.OperationError):
        agent.install_skill(
            {
                "project_dir": str(bot),
                "git_url": "https://github.com/example/tools.git",
                "skill_name": "--all",
            }
        )


def test_skill_sources_skip_host_whitelist_but_keep_format_checks(agent, monkeypatch):
    bot = agent.root / "internal-bot"
    source = bot / ".agents/skills/query"
    source.mkdir(parents=True)
    (source / "SKILL.md").write_text("query")
    calls = []
    monkeypatch.setattr(
        agent_module, "run_command", lambda command, *args, **kwargs: calls.append(command)
    )
    for url in (
        "https://git.corp.example/skills/tools.git",
        "git@git.corp.example:skills/tools.git",
    ):
        agent.install_skill({"project_dir": str(bot), "git_url": url, "skill_name": "query"})
        assert calls[-1][4] == url
    # 工作区的 Git 操作仍受白名单约束。
    with pytest.raises(agent_module.OperationError, match="白名单"):
        agent.pull({"git_url": "https://git.corp.example/skills/tools.git"})
    for url in (
        "file:///tmp/repo",
        "https://user:secret@git.corp.example/repo",
        "https:///repo",
        "--upload-pack=evil",
    ):
        with pytest.raises(agent_module.OperationError):
            agent.install_skill({"project_dir": str(bot), "git_url": url, "skill_name": "query"})
    assert len(calls) == 2


def test_automatic_memory_report_reads_only_assigned_workspaces(agent, monkeypatch):
    mine = agent.root / "mine"
    unrelated = agent.root / "unrelated"
    mine.mkdir()
    unrelated.mkdir()
    for folder in (mine, unrelated):
        agent.deploy_memory(
            [{"working_dir": str(folder), "file_name": "note.md", "content": folder.name}]
        )
    monkeypatch.setattr(agent, "assigned_workspaces", lambda: [str(mine)])
    sent = []
    monkeypatch.setattr(agent, "report", lambda endpoint, body: sent.extend(body["memories"]))
    assert agent.dispatch({"type": "collect-memory"})["count"] == 1
    assert [row["content"] for row in sent] == ["mine"]


@pytest.mark.parametrize("username", [None, "demo-user"])
def test_skill_token_only_reaches_git_clone_not_installer(agent, monkeypatch, username):
    bot = agent.root / "token-bot"
    bot.mkdir()
    source = bot / ".agents/skills/query"
    source.mkdir(parents=True)
    (source / "SKILL.md").write_text("query")
    calls, answers = [], []

    def run(command, *args, **kwargs):
        calls.append((command, kwargs))
        env = kwargs.get("env_override")
        if env and "GIT_ASKPASS" in env:
            # askpass 脚本随临时目录删除，只能在命令运行期间调用。
            for prompt in (
                "Username for 'https://github.com': ",
                "Password for 'https://github.com': ",
            ):
                answers.append(
                    subprocess.run(
                        [env["GIT_ASKPASS"], prompt], env=env, capture_output=True, text=True
                    ).stdout
                )

    monkeypatch.setattr(agent_module, "run_command", run)
    data = {
        "project_dir": str(bot),
        "git_url": "https://github.com/example/tools.git",
        "skill_name": "query",
        "git_access_token": "test-token",
    }
    if username:
        data["git_username"] = username
    agent.install_skill(data)
    clone, install = calls
    assert clone[0][0] == "git" and "clone" in clone[0]
    assert "test-token" not in str(clone[0])
    assert {"credential.helper=", "http.proxy=", "http.followRedirects=false"} <= set(clone[0])
    # GIT_CONFIG_COUNT 要 Git 2.31+，旧版会静默忽略、克隆时不带令牌。
    assert "GIT_CONFIG_COUNT" not in clone[1]["env_override"]
    assert answers == [f"{username or 'oauth2'}\n", "test-token\n"]
    assert "env_override" not in install[1]
    assert "test-token" not in str(install)
    assert install[0][4].startswith("/")
    assert install[0][-3:] == ["--skill", "query", "-y"]


@pytest.mark.parametrize("with_token", [False, True])
def test_skill_install_links_claude_to_canonical_skills(agent, monkeypatch, with_token):
    bot = agent.root / "linked-bot"
    bot.mkdir()

    def install(command, *args, **kwargs):
        if command[0] == "npx":
            source = bot / ".agents/skills/query"
            source.mkdir(parents=True, exist_ok=True)
            (source / "SKILL.md").write_text("query instructions")

    monkeypatch.setattr(agent_module, "run_command", install)
    data = {
        "project_dir": str(bot),
        "git_url": "https://github.com/example/tools.git",
        "skill_name": "query",
    }
    if with_token:
        data["git_access_token"] = "test-token"
    for _ in range(2):
        assert agent.install_skill(data)["success"]
        alias = bot / ".claude/skills/query"
        assert alias.is_symlink()
        assert (alias / "SKILL.md").read_text() == "query instructions"
        assert alias.resolve() == bot / ".agents/skills/query"


def test_skill_link_preserves_existing_claude_directory(agent):
    bot = agent.root / "conflict"
    source = bot / ".agents/skills/query"
    source.mkdir(parents=True)
    (source / "SKILL.md").write_text("new")
    target = bot / ".claude/skills/query"
    target.mkdir(parents=True)
    (target / "SKILL.md").write_text("existing")
    with pytest.raises(agent_module.OperationError):
        agent.link_claude_skills(bot, "query")
    assert (target / "SKILL.md").read_text() == "existing"


def test_skill_link_rejects_outside_directory(agent, tmp_path):
    bot = agent.root / "escape-bot"
    source = bot / ".agents/skills/query"
    source.mkdir(parents=True)
    (source / "SKILL.md").write_text("query")
    (bot / ".claude").symlink_to(tmp_path)
    with pytest.raises(agent_module.OperationError):
        agent.link_claude_skills(bot, "query")
    assert not (tmp_path / "skills").exists()


def test_skill_install_rejects_conflict_before_running_installer(agent, monkeypatch):
    bot = agent.root / "conflict-before-install"
    (bot / ".claude/skills/query").mkdir(parents=True)
    calls = []
    monkeypatch.setattr(agent_module, "run_command", lambda *a, **k: calls.append(a))
    with pytest.raises(agent_module.OperationError, match="不能覆盖"):
        agent.install_skill(
            {
                "project_dir": str(bot),
                "git_url": "https://github.com/example/tools.git",
                "skill_name": "query",
            }
        )
    assert not calls


def test_skill_install_cannot_report_success_without_files(agent, monkeypatch):
    bot = agent.root / "missing-files"
    bot.mkdir()
    monkeypatch.setattr(agent_module, "run_command", lambda *a, **k: "")
    with pytest.raises(agent_module.OperationError, match="SKILL.md"):
        agent.install_skill(
            {
                "project_dir": str(bot),
                "git_url": "https://github.com/example/tools.git",
                "skill_name": "query",
            }
        )


def test_skill_links_all_entries_with_relative_targets(agent):
    import os

    bot = agent.root / "all-skills"
    for name in ("one", "two"):
        source = bot / ".agents/skills" / name
        source.mkdir(parents=True)
        (source / "SKILL.md").write_text(name)
    agent.link_claude_skills(bot, None)
    for name in ("one", "two"):
        assert os.readlink(bot / ".claude/skills" / name) == f"../../.agents/skills/{name}"


def test_skill_link_rejects_wrong_alias_without_changing_it(agent):
    bot = agent.root / "wrong-alias"
    source = bot / ".agents/skills/query"
    source.mkdir(parents=True)
    (source / "SKILL.md").write_text("query")
    target = bot / ".claude/skills/query"
    target.parent.mkdir(parents=True)
    target.symlink_to("../../.agents/skills/other")
    with pytest.raises(agent_module.OperationError, match="其他位置"):
        agent.link_claude_skills(bot, "query")
    assert target.is_symlink()


def test_mcp_install_does_not_require_skill_directories(agent):
    bot = agent.root / "mcp-only"
    bot.mkdir()
    assert agent.install_skill(
        {
            "project_dir": str(bot),
            "install_type": "mcp",
            "skill_name": "query",
            "mcp_config": {"command": "example"},
        }
    )["success"]
    assert not (bot / ".claude/skills").exists()
    assert json.loads((bot / ".mcp.json").read_text())["mcpServers"]["query"] == {
        "command": "example"
    }


def test_skill_install_repairs_skills_link_left_broken_by_transfer(agent, monkeypatch):
    """换机清单不带空目录：只剩 .claude/skills -> ../.agents/skills 断链的工作目录照样能装。"""
    bot = agent.root / "moved-bot"
    (bot / ".claude").mkdir(parents=True)
    (bot / ".claude/skills").symlink_to("../.agents/skills", target_is_directory=True)

    def install(command, *args, **kwargs):
        if command[0] == "npx":
            source = bot / ".agents/skills/query"
            source.mkdir(parents=True, exist_ok=True)
            (source / "SKILL.md").write_text("query instructions")

    monkeypatch.setattr(agent_module, "run_command", install)
    data = {"project_dir": str(bot), "git_url": "https://github.com/example/tools.git"}
    assert agent.install_skill({**data, "skill_name": "query"})["success"]
    assert (bot / ".claude/skills/query/SKILL.md").read_text() == "query instructions"


def test_skill_link_still_rejects_other_broken_links(agent):
    bot = agent.root / "other-link"
    (bot / ".claude").mkdir(parents=True)
    (bot / ".claude/skills").symlink_to("../elsewhere/skills", target_is_directory=True)
    with pytest.raises(agent_module.OperationError, match="链接已失效"):
        agent.link_claude_skills(bot, "query", validate_only=True)
    assert not (bot / ".agents").exists() and not (bot / "elsewhere").exists()


def test_workspace_init_repairs_broken_skills_link(tmp_path):
    from runtime_daemon.workspace import link_skills

    (tmp_path / ".claude").mkdir()
    (tmp_path / ".claude/skills").symlink_to("../.agents/skills", target_is_directory=True)
    (tmp_path / ".git").mkdir()  # 仓库里克隆回来的也一样：Git 不记空目录
    link_skills(tmp_path)
    assert (tmp_path / ".agents/skills").is_dir()
    assert (tmp_path / ".claude/skills").resolve() == (tmp_path / ".agents/skills").resolve()
    # .agents 被文件占着时不动
    other = tmp_path / "other"
    (other / ".claude").mkdir(parents=True)
    (other / ".claude/skills").symlink_to("../.agents/skills", target_is_directory=True)
    (other / ".agents").write_text("x")
    link_skills(other)
    assert (other / ".agents").is_file()


def finishes(fn, path, seconds: float = 5.0):
    """在线程里跑 fn：卡在管道 `path` 上就打开写端放开它，再判失败。

    返回 fn 抛的异常（没抛为 None）。"""
    import os

    box: dict = {}

    def run() -> None:
        try:
            fn()
        except Exception as exc:  # noqa: BLE001 交给断言
            box["error"] = exc

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    thread.join(seconds)
    hung = thread.is_alive()
    if hung:
        fd = os.open(path, os.O_WRONLY | os.O_NONBLOCK)
        os.close(fd)
        thread.join(seconds)
    assert not hung, "blocked"
    return box.get("error")


def test_a_fifo_mcp_config_never_hangs_install_skill(agent):
    import os

    bot = agent.root / "bot"
    bot.mkdir()
    os.mkfifo(bot / ".mcp.json")
    error = finishes(
        lambda: agent.install_skill(
            {
                "project_dir": str(bot),
                "install_type": "mcp",
                "skill_name": "docs",
                "mcp_config": {"url": "https://example.com/mcp"},
            }
        ),
        bot / ".mcp.json",
    )
    assert isinstance(error, agent_module.OperationError)


def test_a_fifo_memory_file_never_hangs_deploy_or_collect(agent):
    import hashlib
    import os
    import time

    bot = agent.root / "bot"
    bot.mkdir()
    folder = agent.memory_dir(str(bot))
    folder.mkdir(parents=True, exist_ok=True)
    fifo = folder / "note.md"
    os.mkfifo(fifo)
    now = time.time()
    os.utime(fifo, (now, now))
    row = {
        "working_dir": str(bot),
        "file_name": "note.md",
        "content": "first",
        "content_hash": hashlib.sha256(b"first").hexdigest(),
        "file_mtime": now - 10,
        "deleted": False,
    }
    # 读不了目标上较新的那份：当作已改过，不覆盖。
    error = finishes(lambda: agent.deploy_memory([row], 2), fifo)
    assert isinstance(error, agent_module.OperationError)
    assert finishes(lambda: agent.collect_memory(str(bot)), fifo) is None


def test_ping_reports_package_digest_and_cli_commands(agent, tmp_path, monkeypatch):
    manifest = tmp_path / "SOURCE-MANIFEST.json"
    monkeypatch.setattr(agent_module, "SOURCE_MANIFEST", manifest)
    bin_dir = tmp_path / "cli-bin"
    bin_dir.mkdir()
    monkeypatch.setenv("PATH", str(bin_dir))
    pong = agent.dispatch({"type": "ping"})
    assert pong["source_digest"] is None and pong["cli_commands"] == []

    manifest.write_text(json.dumps({"source_digest": "abc123", "files": {}}))
    command = bin_dir / "coreman-worktree"
    command.write_text("#!/bin/sh\n")
    command.chmod(0o700)
    pong = agent.dispatch({"type": "ping"})
    assert pong["source_digest"] == "abc123" and pong["cli_commands"] == ["coreman-worktree"]
