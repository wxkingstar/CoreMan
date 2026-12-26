"""deploy/coreman 各步骤的先后、失败时的结果，以及交给 docker 的完整参数。"""

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

from tests.fakes import image_build
from tests.unit import test_coreman_script as script
from tests.unit.test_coreman_script import CORE_SERVICES, ROOT, SCRIPT, FakeStack

# 沿用那边的假 docker 环境：stack 依赖另外两个夹具，三个都要在本模块里可见。
isolated_state_dir = script.isolated_state_dir
env_file = script.env_file
stack = script.stack

COMPOSE_FILE = ROOT / "deploy" / "docker-compose.yml"
SERVICES = yaml.safe_load(COMPOSE_FILE.read_text(encoding="utf-8"))["services"]


def position(calls: list[str], text: str) -> int:
    """第几次调用带有这段文字；没有就让用例失败并列出全部调用。"""
    found = [index for index, call in enumerate(calls) if text in call]
    assert found, f"没有调用 {text}：\n" + "\n".join(calls)
    return found[0]


# ---- up ----


def test_up_starts_every_long_running_service(stack: FakeStack) -> None:
    """漏掉一个服务，启动照样显示成功：例如少了调度器，定时任务和失联回收全都不工作。"""
    one_shot = {
        name
        for service in SERVICES.values()
        if isinstance(needs := service.get("depends_on"), dict)
        for name, wait in needs.items()
        if wait["condition"] == "service_completed_successfully"
    }
    wanted = {name for name, service in SERVICES.items() if "profiles" not in service} - one_shot
    assert "scheduler" in wanted and "migrate" not in wanted
    r = stack.run("up")
    assert r.returncode == 0, r.stderr
    assert set(stack.services()) == wanted


def test_up_fails_when_services_do_not_become_healthy(stack: FakeStack) -> None:
    r = stack.run("up", FAKE_DOCKER_FAIL_ON="up -d --wait --wait-timeout")
    assert r.returncode == 1
    assert "300 秒内健康" in r.stderr
    assert "coreman status" in r.stderr and "coreman logs" in r.stderr
    assert "已启动" not in r.stdout


# ---- status ----


def fake_curl(stack: FakeStack, exit_code: int) -> Path:
    log = stack.tmp / "curl.log"
    curl = stack.tmp / "bin" / "curl"
    # 和真的 curl 一样：接口返回 500 时，带了 -f 才算失败。
    curl.write_text(
        f'#!/bin/sh\necho "$*" >> "{log}"\necho health-body\n'
        f'case "$1" in -*f*) exit {exit_code} ;; esac\n'
    )
    return log


def test_status_fails_when_the_api_is_unhealthy(stack: FakeStack) -> None:
    """文档让人用 status 判断部署好没好：API 不通必须返回失败，前面的现场照样打印。"""
    stack.seed("v1")
    requests = fake_curl(stack, 22)
    r = stack.run("status")
    assert r.returncode != 0
    assert "部署标签：v1" in r.stdout and "网关活跃侧：" in r.stdout
    assert requests.read_text().split()[-1] == "http://127.0.0.1:8081/health"

    fake_curl(stack, 0)
    healthy = stack.run("status")
    assert healthy.returncode == 0, healthy.stderr
    assert "health-body" in healthy.stdout


@pytest.mark.parametrize(
    ("database", "message"),
    [
        ({"FAKE_DOCKER_FAIL_ON": "exec -T postgres"}, "PostgreSQL 连接：无法查询"),
        ({"FAKE_PG": ""}, "PostgreSQL 连接：无法解析查询结果"),
        ({"FAKE_PG": "3|0"}, "PostgreSQL 连接：无法解析查询结果"),
    ],
    ids=["query-fails", "empty-result", "no-limit"],
)
def test_status_goes_on_without_the_database(
    database: dict[str, str], message: str, stack: FakeStack
) -> None:
    stack.seed("v1")
    fake_curl(stack, 0)
    r = stack.run("status", **database)
    assert r.returncode == 0, r.stderr
    assert message in r.stdout
    assert r.stdout.index(message) < r.stdout.index("health-body")


def test_status_warns_about_an_unfinished_upgrade(stack: FakeStack) -> None:
    stack.seed("v1")
    assert "未完成的升级" not in stack.run("status").stdout
    (stack.state_dir / ".coreman-image-tag.pending").write_text("v2\n")
    r = stack.run("status")
    assert r.returncode == 0, r.stderr
    warning = next(line for line in r.stdout.splitlines() if "未完成的升级" in line)
    assert warning.startswith("警告") and "v2" in warning


def test_status_shows_the_active_gateway_sides(stack: FakeStack) -> None:
    services = [s for s in CORE_SERVICES if s != "gateway-wecom-a"] + ["gateway-wecom-b"]
    stack.seed("v1", services=services)
    (stack.state_dir / ".coreman-gateway-active").write_text("wecom=b\nfeishu=a\n")
    assert "网关活跃侧：wecom=b feishu=a\n" in stack.run("status").stdout


# ---- upgrade ----


def test_upgrade_api_migrates_before_replacing_any_api(stack: FakeStack) -> None:
    """新代码要的列得先建好：迁移用新镜像跑，跑完才换第一台 API。"""
    stack.seed("v1")
    r = stack.run("upgrade", "api", "v2")
    assert r.returncode == 0, r.stderr
    calls = stack.calls()
    migrate = position(calls, "--pull never migrate")
    assert calls[migrate].endswith("run --rm --no-deps --pull never migrate [tag=v2]")
    assert migrate < position(calls, "--pull never api-1")


def test_failed_migration_leaves_the_running_api_alone(stack: FakeStack) -> None:
    stack.seed("v1")
    r = stack.run("upgrade", "api", "v2", FAKE_DOCKER_FAIL_ON="--pull never migrate")
    assert r.returncode != 0
    assert {stack.services()[s]["image"] for s in ("api-1", "api-2")} == {"coreman-api:v1"}
    assert not any(" up -d " in call for call in stack.calls())
    assert stack.tag_file() == "v1" and stack.tag_file(".pending") == "v2"


def test_gateway_restart_is_disabled_before_draining(stack: FakeStack) -> None:
    """旧网关排空后自己退出；自动重启没关，它会被拉起来重新去抢机器人。"""
    stack.seed("v1", services=[*CORE_SERVICES, "gateway-feishu-b"])  # 上次切换留下的 b 侧还在
    r = stack.run("upgrade", "gateway", "feishu")
    assert r.returncode == 0, r.stderr
    calls = stack.calls()
    for side in ("b", "a"):
        name = f"gateway-feishu-{side}"
        disabled = position(calls, f"update --restart=no cid-{name}")
        assert disabled < position(calls, f"drain --prefix {name}:")


# ---- build ----


def test_build_refuses_the_tag_of_an_unfinished_upgrade(stack: FakeStack) -> None:
    stack.seed("v1")
    (stack.state_dir / ".coreman-image-tag.pending").write_text("v2\n")
    r = stack.run("build", "--tag", "v2")
    assert r.returncode == 2
    assert "拒绝覆盖" in r.stderr and "待定升级" in r.stderr
    assert not any(" build " in call for call in stack.calls())


@pytest.mark.parametrize("unfinished", [False, True])
def test_build_does_not_claim_an_untracked_deployment(unfinished: bool, stack: FakeStack) -> None:
    """已有部署却没有标签文件时，把刚构建的标签记成已部署，下次 up 会不经排空直接全换掉。"""
    if unfinished:
        (stack.state_dir / ".coreman-image-tag.pending").write_text("v2\n")
    else:
        stack.seed("v1")
        (stack.state_dir / ".coreman-image-tag").unlink()
    r = stack.run("build")
    assert r.returncode == 0, r.stderr
    assert stack.tag_file() is None
    assert "coreman upgrade all abc1234" in r.stdout


def git(repo: Path, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env |= {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
    identity = ["-c", "user.name=demo", "-c", "user.email=demo@example.com"]
    done = subprocess.run(
        ["git", "-C", str(repo), *identity, *args],
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    return done.stdout.strip()


@pytest.fixture
def checkout(tmp_path: Path) -> Path:
    """真实的 Git 仓库：脚本加上镜像用到的每个路径，都已提交。"""
    repo = tmp_path / "checkout"
    (repo / "deploy").mkdir(parents=True)
    shutil.copy2(SCRIPT, repo / "deploy" / "coreman")
    for name in ("coreman", "migrations", "runtime_daemon", "web", "docs", "tests"):
        (repo / name).mkdir()
        (repo / name / "kept.txt").write_text("one\n")
    for name in ("pyproject.toml", "uv.lock", "alembic.ini", "README.md", "LICENSE", "AGENTS.md"):
        (repo / name).write_text("one\n")
    (repo / "THIRD_PARTY_NOTICES.md").write_text("one\n")
    (repo / ".gitignore").write_text("__pycache__/\n")
    git(repo, "init", "-q", "-b", "main")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "base")
    return repo


def built_tag(checkout: Path, stack: FakeStack) -> str:
    """在这个仓库里构建一次，返回镜像标签。"""
    stack.docker_log.unlink(missing_ok=True)
    (stack.tmp / "bin" / "git").unlink(missing_ok=True)  # 换回真的 git
    env = {
        **{k: v for k, v in os.environ.items() if not k.startswith("GIT_")},
        "PATH": f"{stack.tmp / 'bin'}{os.pathsep}{os.environ['PATH']}",
        "FAKE_DOCKER_STATE": str(stack.docker_state),
        "FAKE_DOCKER_LOG": str(stack.docker_log),
        "GIT_CONFIG_GLOBAL": os.devnull,
        "COREMAN_ENV_FILE": str(stack.env_file),
        "LC_ALL": "C",
    }
    command = [str(checkout / "deploy" / "coreman"), "build"]
    r = subprocess.run(command, env=env, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    calls = stack.calls()
    match = re.search(r"\[tag=(.+)\]$", calls[position(calls, " build migrate worker-a")])
    assert match
    return match.group(1)


def image_sources() -> list[str]:
    """两个镜像从仓库里拷的顶层路径，外加构建方法本身所在的 deploy。"""
    copied = [
        name.split("/")[0]
        for image in image_build.IMAGES
        for stage in image_build.stages(image)
        for name in image_build.copied(stage)
    ]
    return sorted({*copied, "deploy"})


def test_build_tag_is_the_commit_when_only_other_files_changed(
    checkout: Path, stack: FakeStack
) -> None:
    commit = git(checkout, "rev-parse", "--short", "HEAD")
    (checkout / "docs" / "kept.txt").write_text("two\n")
    (checkout / "tests" / "new.txt").write_text("new\n")
    # 跑过一次就会有的缓存文件不算改动，否则标签永远带 -dirty。
    (checkout / "coreman" / "__pycache__").mkdir()
    (checkout / "coreman" / "__pycache__" / "kept.pyc").write_text("cache\n")
    assert built_tag(checkout, stack) == commit


@pytest.mark.parametrize("name", image_sources())
def test_build_tag_is_dirty_when_an_image_source_changed(
    name: str, checkout: Path, stack: FakeStack
) -> None:
    """还没提交的代码进了镜像却标着干净的提交号，出问题时按提交号查代码对不上。"""
    commit = git(checkout, "rev-parse", "--short", "HEAD")
    path = checkout / name
    if path.is_dir():
        path = path / "new.txt"  # 没跟踪过的新文件，例如刚写的迁移
        assert not path.exists()
    path.write_text("two\n")
    assert built_tag(checkout, stack) == f"{commit}-dirty"


def test_build_tag_is_dirty_when_changes_are_staged(checkout: Path, stack: FakeStack) -> None:
    """git add 之后文件不再是「没跟踪」，但一样还没提交。"""
    commit = git(checkout, "rev-parse", "--short", "HEAD")
    (checkout / "migrations" / "new.txt").write_text("new\n")
    git(checkout, "add", "-A")
    assert built_tag(checkout, stack) == f"{commit}-dirty"


# ---- 交给 docker 的完整参数与环境变量 ----

RECORDING_DOCKER = r"""#!/usr/bin/env python3
import json, os, sys

if sys.argv[1:2] == ["compose"]:
    with open(os.environ["FAKE_DOCKER_LOG"], "a", encoding="utf-8") as log:
        env = {k: v for k, v in os.environ.items() if k.startswith("COREMAN_")}
        log.write(json.dumps({"args": sys.argv[1:], "env": env}) + "\n")
sys.exit(int(os.environ.get("FAKE_DOCKER_EXIT", "0")))
"""


@pytest.fixture
def recorded(stack: FakeStack) -> FakeStack:
    (stack.tmp / "bin" / "docker").write_text(RECORDING_DOCKER)
    return stack


def only_call(stack: FakeStack, text: str) -> tuple[list[str], dict[str, str]]:
    calls = [json.loads(line) for line in stack.calls()]
    (call,) = [c for c in calls if text in c["args"]]
    return call["args"], call["env"]


def test_compose_reads_the_configured_env_file(recorded: FakeStack) -> None:
    """COREMAN_ENV_FILE 给相对路径时，compose 自己读的和传给各服务的必须是同一个文件。"""
    custom = recorded.tmp / "custom" / "prod.env"
    custom.parent.mkdir()
    shutil.copyfile(recorded.env_file, custom)
    env = {
        **os.environ,
        "PATH": f"{recorded.tmp / 'bin'}{os.pathsep}{os.environ['PATH']}",
        "FAKE_DOCKER_LOG": str(recorded.docker_log),
        "COREMAN_ENV_FILE": "custom/prod.env",
    }
    r = subprocess.run([str(SCRIPT), "logs", "api-1"], cwd=recorded.tmp, env=env)
    assert r.returncode == 0
    args, passed = only_call(recorded, "logs")
    options = dict(zip(args[1:7:2], args[2:8:2], strict=True))
    assert Path(options["--project-directory"]) == ROOT
    assert Path(options["-f"]) == COMPOSE_FILE
    assert Path(options["--env-file"]).is_absolute()
    assert Path(options["--env-file"]).samefile(custom)
    assert passed["COREMAN_ENV_FILE"] == options["--env-file"]


def test_every_service_that_reads_the_config_follows_the_env_file() -> None:
    """排空工具也要连库：漏了它，用自定义配置文件的部署升级时会读错配置。"""
    connected = {
        name
        for name, service in SERVICES.items()
        if "coreman-" in service["image"] and service.get("network_mode") != "none"
    }
    assert {"operations", "migrate", "api-2", "worker-b"} <= connected
    for name in connected:
        assert SERVICES[name].get("env_file") == "${COREMAN_ENV_FILE:-.env}", name


@pytest.mark.parametrize("group", ["feishu-cards", "rules-backup", "knowledge"])
def test_forwarded_groups_keep_every_argument(group: str, recorded: FakeStack) -> None:
    r = recorded.run(group, "run", "--chat", "产品 讨论群", "--apply")
    assert r.returncode == 0, r.stderr
    args, _ = only_call(recorded, "run")
    container = args[args.index("run", 7) :]
    assert container == [
        *("run", "--rm", "migrate", "/app/.venv/bin/python", "-m", "coreman.cli"),
        *(group, "run", "--chat", "产品 讨论群", "--apply"),
    ]
    assert recorded.run(group, "run", FAKE_DOCKER_EXIT="7").returncode == 7


@pytest.mark.parametrize(("dirty", "suffix"), [("0", ""), ("1", "-dirty")])
def test_local_build_reports_its_commit(
    dirty: str, suffix: str, recorded: FakeStack, monkeypatch: pytest.MonkeyPatch
) -> None:
    """在本机构建的镜像，版本号里带构建时的提交；分不清线上跑的是哪一版就没法核对。"""
    r = recorded.run("build", FAKE_GIT_DIRTY=dirty)
    assert r.returncode == 0, r.stderr
    args, env = only_call(recorded, "build")
    services = args[args.index("build") + 1 :]
    images = set()
    for name in services:
        build = SERVICES[name]["build"]
        image = f"coreman-{build['dockerfile'].rsplit('.', 1)[1]}"
        images.add(image)
        build_args = {
            key: re.sub(r"\$\{(\w+):-(.*?)\}", lambda m: env.get(m[1]) or m[2], value)
            for key, value in build["args"].items()
        }
        version = image_build.reported_version(image, build_args, monkeypatch)
        assert version.endswith(f"+abc1234def56{suffix}"), name
    assert images == set(image_build.IMAGES)
