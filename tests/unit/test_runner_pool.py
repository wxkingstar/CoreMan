"""scripts/ci-runner/runner-pool.sh：用假的 colima、docker、gh 跑真实脚本。"""

import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts/ci-runner/runner-pool.sh"

# 状态文件记着虚拟机、默认 docker context、各空位上的容器和 GitHub 上登记的 runner；
# 每次调用追加一行到日志。假 sleep 代表守护循环的一轮：按 plan 依次改状态，用完就停掉守护。
FAKE_TOOLS = r'''
import json, os, re, signal, sys

tool, args = sys.argv[1], sys.argv[2:]
state_path = os.environ["FAKE_STATE"]
state = json.load(open(state_path))
with open(os.environ["FAKE_LOG"], "a", encoding="utf-8") as log:
    log.write(json.dumps([tool, *args]) + "\n")


def save():
    with open(state_path + ".new", "w") as f:
        json.dump(state, f)
    os.replace(state_path + ".new", state_path)


def after(flag, default=None):
    return args[args.index(flag) + 1] if flag in args else default


def jq(expr, value):
    """只认脚本里用到的几种写法；不认识的直接报错，免得悄悄放过。"""
    rows = [value]
    for step in expr.split(" | "):
        if m := re.fullmatch(r"\.(\w+)\[\]", step):
            rows = [item for row in rows for item in row[m[1]]]
        elif m := re.fullmatch(r"\.(\w+)", step):
            rows = [row[m[1]] for row in rows]
        elif m := re.fullmatch(r'select\(\.(\w+) == "([^"]*)"\)', step):
            rows = [row for row in rows if row[m[1]] == m[2]]
        elif m := re.fullmatch(r'select\(any\(\.(\w+)\[\]; \.(\w+) == "([^"]*)"\)\)', step):
            rows = [row for row in rows if any(item[m[2]] == m[3] for item in row[m[1]])]
        else:
            sys.exit(f"假 gh 不认识的 jq：{step}")
    return rows


def colima():
    sub = args[0]
    if sub == "status":
        sys.exit(0 if state["vm"] else 1)
    if sub in ("start", "restart"):
        profile = after("-p")
        if sub == "start":
            # 与真实的 colima 一样：不写 --mount 就把家目录可写地挂进去
            mount = after("--mount", "~:w")
            state["mounts"] = [] if mount == "none" else [mount]
            state["ssh_agent"] = "--ssh-agent" in args or "-s" in args
        state["vm"], state["context"] = True, "colima-" + profile
    if sub == "stop":
        state["vm"] = False
    save()


def docker():
    global args
    if args[:2] == ["context", "show"]:
        print(state["context"])
        return
    if args[:2] == ["context", "use"]:
        state["context"] = args[2]
        return save()
    assert args[:2] == ["--context", "colima-coreman-ci"], args
    args = args[2:]
    if args[0] == "info":
        print("\n".join(state["mirrors"]))
    elif args[:2] in (["image", "inspect"], ["volume", "inspect"]):
        sys.exit(0)
    elif args[0] == "ps":
        label, _, slot = after("--filter").removeprefix("label=").partition("=")
        assert label == "coreman-ci-slot"
        print("\n".join(f"cid-{n}" for n in state["slots"] if slot in ("", str(n))))
    elif args[0] == "stop":
        state["slots"].remove(int(args[-1].removeprefix("cid-")))
        save()
    elif args[0] == "run" and "stat" in args:
        print(991)
    elif args[0] == "run" and "-d" in args:
        state["slots"].append(int(after("--label").partition("=")[2]))
        state["containers"].append(args)
        save()


def gh():
    path = next(a for a in args[1:] if a.startswith("repos/"))
    if path.endswith("/generate-jitconfig"):
        if state["jit_failures"]:
            state["jit_failures"] -= 1
            save()
            sys.exit("HTTP 503")
        state["registered"].append(
            [a.partition("=")[2] for a in args if a.startswith("labels[]=")]
        )
        save()
        print("one-time-config")
    elif after("-X") == "DELETE":
        state["deleted"].append(path)
        save()
    elif path.endswith("/actions/runners"):
        # 与 GitHub 一样：不带 --paginate 只给第一页 30 个
        runners = state["runners"] if "--paginate" in args else state["runners"][:30]
        for row in jq(after("--jq"), {"runners": runners}):
            print(row)
    else:
        sys.exit("HTTP 404")


def sleep():
    if state["plan"]:
        state.update(state["plan"].pop(0))
        return save()
    os.kill(os.getppid(), signal.SIGTERM)


globals()[tool]()
'''

COLIMA_YAML = """\
# 虚拟机规格
cpu: 14
memory: 32
{docker}
# 端口转发方式
portForwarder: ssh
mounts: []
env:
  LANG: C
"""


@dataclass
class Pool:
    home: Path
    bin: Path

    @property
    def state(self) -> dict[str, Any]:
        loaded: dict[str, Any] = json.loads((self.home / "state.json").read_text())
        return loaded

    def seed(self, **changes: Any) -> None:
        state = {
            "vm": True,
            "context": "desktop-linux",
            "mounts": [],
            "ssh_agent": False,
            "mirrors": [],
            "slots": [],
            "containers": [],
            "runners": [],
            "deleted": [],
            "registered": [],
            "jit_failures": 0,
            "plan": [],
        }
        (self.home / "state.json").write_text(json.dumps(state | changes))

    def run(self, command: str, **extra: str) -> subprocess.CompletedProcess[str]:
        env = {
            "PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}",
            "HOME": str(self.home),
            "LC_ALL": "C",
            "CI_RUNNER_REPO": "example/demo",
            "FAKE_STATE": str(self.home / "state.json"),
            "FAKE_LOG": str(self.home / "calls.log"),
            **extra,
        }
        return subprocess.run(
            [str(SCRIPT), command], env=env, capture_output=True, text=True, timeout=60
        )

    def calls(self, tool: str) -> list[list[str]]:
        lines = (self.home / "calls.log").read_text(encoding="utf-8").splitlines()
        return [call[1:] for line in lines if (call := json.loads(line))[0] == tool]

    @property
    def vm_config(self) -> Path:
        return self.home / ".colima/coreman-ci/colima.yaml"


@pytest.fixture
def pool(tmp_path: Path) -> Pool:
    bin_dir, home = tmp_path / "bin", tmp_path / "home"
    bin_dir.mkdir()
    home.mkdir()
    fake = tmp_path / "fake_tools.py"
    fake.write_text(FAKE_TOOLS, encoding="utf-8")
    # python3 也包一层：HOME 换掉以后，按 HOME 找版本的 python3 垫片会失效。
    commands = {name: f'"{fake}" {name}' for name in ("colima", "docker", "gh", "sleep")}
    for name, target in {**commands, "python3": ""}.items():
        path = bin_dir / name
        path.write_text(f'#!/bin/sh\nexec "{sys.executable}" -S {target} "$@"\n')
        path.chmod(0o755)
    made = Pool(home=home, bin=bin_dir)
    made.seed()
    return made


def runner(number: int, status: str, *labels: str) -> dict[str, Any]:
    return {
        "id": number,
        "status": status,
        "labels": [{"name": name} for name in ("self-hosted", *labels)],
    }


# ---- 隔离：CI 任务能操作虚拟机的 Docker，所以虚拟机里不能有宿主机的东西 ----


def test_new_vm_cannot_see_the_host(pool: Pool) -> None:
    pool.seed(vm=False, mounts=None, ssh_agent=None)
    r = pool.run("up")
    assert r.returncode == 0, r.stderr
    state = pool.state
    assert state["vm"] is True
    assert state["mounts"] == []
    assert state["ssh_agent"] is False
    # colima 会把默认 docker 切到这台虚拟机，跑完要切回日常用的
    assert state["context"] == "desktop-linux"


def test_vm_restarted_by_the_daemon_cannot_see_the_host_either(pool: Pool) -> None:
    pool.seed(slots=[1], mounts=None, plan=[{"vm": False, "slots": []}, {}])
    r = pool.run("run", CI_RUNNER_SLOTS="1")
    assert r.returncode == 0, r.stderr
    state = pool.state
    assert state["vm"] is True and state["mounts"] == []
    assert state["context"] == "desktop-linux"
    assert state["slots"] == [1]


def test_job_containers_only_get_docker_and_named_cache_volumes(pool: Pool) -> None:
    r = pool.run("run", CI_RUNNER_SLOTS="1")
    assert r.returncode == 0, r.stderr
    (container,) = pool.state["containers"]
    volumes = [container[i + 1].split(":")[0] for i, arg in enumerate(container) if arg == "-v"]
    assert [v for v in volumes if v.startswith(("/", "~", "."))] == ["/var/run/docker.sock"]
    assert "--rm" in container and "--privileged" not in container
    # 一次性注册配置只交给容器，不进日志
    assert container[-1] == "one-time-config"
    assert "one-time-config" not in r.stdout + r.stderr


# ---- 补齐空位 ----


def started_slots(pool: Pool) -> list[int]:
    labels = [c[c.index("--label") + 1] for c in pool.state["containers"]]
    return [int(label.removeprefix("coreman-ci-slot=")) for label in labels]


def test_daemon_fills_only_the_empty_slots(pool: Pool) -> None:
    """1、3 号在跑：第一轮只补 2、4；1 号跑完后下一轮只补 1。"""
    pool.seed(slots=[1, 3], plan=[{"slots": [3, 2, 4]}])
    r = pool.run("run")
    assert r.returncode == 0, r.stderr
    assert started_slots(pool) == [2, 4, 1]
    assert sorted(pool.state["slots"]) == [1, 2, 3, 4]


def test_runners_register_with_the_labels_ci_jobs_ask_for(pool: Pool) -> None:
    """标签少一个，GitHub 就不会把任务派过来：runner 在线，CI 却一直排队。"""
    r = pool.run("run", CI_RUNNER_SLOTS="1")
    assert r.returncode == 0, r.stderr
    (registered,) = pool.state["registered"]
    for name, job in (("ci.yml", "main-flow"), ("full-tests.yml", "python")):
        workflow = yaml.safe_load((ROOT / ".github/workflows" / name).read_text(encoding="utf-8"))
        wanted = re.search(r"fromJSON\('(\[[^']+\])'\)", workflow["jobs"][job]["runs-on"])
        assert wanted, name
        assert set(json.loads(wanted.group(1))) <= set(registered)


def test_slot_without_registration_is_retried_next_round(pool: Pool) -> None:
    """签不到注册配置只影响那一个空位，下一轮再补。"""
    pool.seed(jit_failures=1, plan=[{}])
    r = pool.run("run", CI_RUNNER_SLOTS="2")
    assert r.returncode == 0, r.stderr
    assert "空位 1 签发注册配置失败：HTTP 503" in r.stdout
    assert started_slots(pool) == [2, 1]


# ---- 注销离线 runner ----


@pytest.mark.parametrize("command", ["run", "down"])
def test_only_our_own_offline_runners_are_removed(pool: Pool, command: str) -> None:
    pool.seed(
        runners=[
            runner(11, "offline", "coreman-ci"),
            runner(12, "online", "coreman-ci"),
            runner(13, "offline", "other-pool"),
            runner(14, "online", "other-pool"),
            *(runner(100 + n, "online", "other-pool") for n in range(30)),
            runner(15, "offline", "coreman-ci", "extra"),  # 排在第二页
        ]
    )
    r = pool.run(command, CI_RUNNER_SLOTS="1")
    assert r.returncode == 0, r.stderr
    assert pool.state["deleted"] == [
        "repos/example/demo/actions/runners/11",
        "repos/example/demo/actions/runners/15",
    ]


def test_down_stops_the_containers_then_the_vm(pool: Pool) -> None:
    pool.seed(slots=[1, 2])
    r = pool.run("down")
    assert r.returncode == 0, r.stderr
    assert pool.state["slots"] == [] and pool.state["vm"] is False


# ---- 换镜像站 ----

MIRRORS = "https://b.example.com,https://a.example.com/"


@pytest.mark.parametrize(
    "docker_block",
    ["docker: {}\n", "docker:\n  registry-mirrors:\n    - https://old.example.com\n"],
    ids=["empty", "replaced"],
)
def test_changing_mirrors_only_rewrites_the_docker_section(pool: Pool, docker_block: str) -> None:
    pool.vm_config.parent.mkdir(parents=True)
    original = COLIMA_YAML.format(docker=docker_block)
    pool.vm_config.write_text(original, encoding="utf-8")
    r = pool.run("up", CI_RUNNER_REGISTRY_MIRRORS=MIRRORS)
    assert r.returncode == 0, r.stderr
    content = pool.vm_config.read_text(encoding="utf-8")
    before, after = yaml.safe_load(original), yaml.safe_load(content)
    assert after.pop("docker") == {"registry-mirrors": MIRRORS.split(",")}
    before.pop("docker")
    assert after == before
    # 注释和其余各段逐字保留
    head, tail = original.split(docker_block)
    assert content.startswith(head) and content.endswith(tail)
    # 重启后才生效；重启也会切默认 docker，同样要切回来
    assert ["restart", "-p", "coreman-ci"] in pool.calls("colima")
    assert pool.state["context"] == "desktop-linux"


def test_mirrors_already_in_place_do_not_restart_the_vm(pool: Pool) -> None:
    """虚拟机里登记的地址总带结尾斜杠、顺序也可能不同，都算一样；否则每次 up 都会打断在跑的任务。"""
    pool.vm_config.parent.mkdir(parents=True)
    pool.vm_config.write_text(COLIMA_YAML.format(docker="docker: {}\n"), encoding="utf-8")
    before = pool.vm_config.read_bytes()
    pool.seed(mirrors=["https://a.example.com/", "https://b.example.com/"])
    r = pool.run("up", CI_RUNNER_REGISTRY_MIRRORS=MIRRORS)
    assert r.returncode == 0, r.stderr
    assert pool.vm_config.read_bytes() == before
    assert [call for call in pool.calls("colima") if call[0] != "status"] == []
