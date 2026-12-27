"""deploy/coreman 的升级、回退与启动：出错时停在哪一步，用哪个镜像、哪一侧网关。"""

import re

import pytest

from tests.unit import test_coreman_script as script

env_file = script.env_file
isolated_state_dir = script.isolated_state_dir
base_stack = script.stack

# 挡在现成的假 docker 前面，多模拟两件事：指定的服务一直不健康；镜像 ID 随实际镜像变化，
# 并记下每次运行排空工具时用的是哪个镜像。用 sh 写：等健康要查询几十次，每次起 Python 太慢。
DOCKER_FRONT = r"""#!/bin/sh
line="$*"
for name in ${FAKE_UNHEALTHY:-}; do
  case "$line" in
    *Labels*) ;;
    *" ps -q $name")  # 还没建出来的容器照样查不到
      grep -q "\"$name\": " "$FAKE_DOCKER_STATE" && echo "cid-$name"; exit 0 ;;
    "inspect --format "*Health*" cid-$name") echo unhealthy; exit 0 ;;
  esac
done
case "$line" in
  "inspect --format {{.Image}} cid-"*)
    exec python3 -c 'import json, os, sys
state = json.load(open(os.environ["FAKE_DOCKER_STATE"]))
print("sha256:" + state[sys.argv[1][4:]]["image"])' "$4" ;;
  *" operations "*) echo "${COREMAN_OPERATIONS_IMAGE:-}" >> "$FAKE_DOCKER_LOG.operations" ;;
esac
exec "$(dirname "$0")/docker-base" "$@"
"""

BOTH_SIDES = [*script.CORE_SERVICES, "gateway-wecom-b", "gateway-feishu-b"]


@pytest.fixture
def stack(base_stack: script.FakeStack) -> script.FakeStack:
    bin_dir = base_stack.tmp / "bin"
    (bin_dir / "docker").rename(bin_dir / "docker-base")
    for name, body in (("docker", DOCKER_FRONT), ("sleep", "#!/bin/sh\nexit 0\n")):
        (bin_dir / name).write_text(body)
        (bin_dir / name).chmod(0o755)
    return base_stack


def running_tags(stack: script.FakeStack) -> dict[str, str]:
    """运行中的 CoreMan 服务 → 镜像标签。"""
    return {
        name: str(row["image"]).split(":")[1]
        for name, row in stack.services().items()
        if row["running"] and str(row["image"]).startswith("coreman-")
    }


def set_env(stack: script.FakeStack, **values: str) -> None:
    content = stack.env_file.read_text(encoding="utf-8")
    for key, value in values.items():
        content, count = re.subn(rf"(?m)^{key}=.*$", f"{key}={value}", content)
        assert count == 1, key
    stack.env_file.write_text(content, encoding="utf-8")


# ---- 升级中途失败要停下 ----


@pytest.mark.parametrize(
    ("target", "broken", "upgraded"),
    [
        ("api", "api-1", {"api-1"}),
        ("all", "api-2", {"api-1", "api-2"}),
        ("all", "scheduler", {"api-1", "api-2", "scheduler"}),
        ("worker", "worker-b", {"worker-b"}),
    ],
)
def test_upgrade_stops_at_the_first_unhealthy_service(
    stack: script.FakeStack, target: str, broken: str, upgraded: set[str]
) -> None:
    """新版本起不来时只坏一个服务：第二台 API、worker、网关都还是旧版本，平台照常可用。"""
    stack.seed("v1")
    r = stack.run("upgrade", target, "v2", FAKE_UNHEALTHY=broken)
    assert r.returncode != 0
    assert f"等待 {broken} 健康超时" in r.stderr
    tags = running_tags(stack)
    assert {name for name, tag in tags.items() if tag == "v2"} == upgraded
    assert set(tags) == set(script.CORE_SERVICES) - {"postgres", "caddy"}
    assert stack.tag_file() == "v1" and stack.tag_file(".pending") == "v2"
    assert "coreman rollback v1" in r.stderr


def test_unhealthy_new_gateway_never_takes_over(stack: script.FakeStack) -> None:
    """新网关起不来：不去排空旧网关，机器人留在原处继续收消息。"""
    stack.seed("v1")
    r = stack.run("upgrade", "gateway", "wecom", "v2", FAKE_UNHEALTHY="gateway-wecom-b")
    assert r.returncode != 0
    assert "等待 gateway-wecom-b 健康超时" in r.stderr
    assert not any("drain" in call or " stop " in call for call in stack.calls())
    assert running_tags(stack)["gateway-wecom-a"] == "v1"
    assert script.gateway_state(stack.state_dir) is None
    assert stack.tag_file() == "v1" and stack.tag_file(".pending") == "v2"


def test_gateway_that_cannot_be_drained_is_not_stopped(stack: script.FakeStack) -> None:
    """排空失败说明还有机器人没在新网关上连好：旧网关必须留着，这次升级也不能记成完成。"""
    stack.seed("v1")
    r = stack.run(
        "upgrade", "gateway", "wecom", "v2", FAKE_DOCKER_FAIL_ON="drain --prefix gateway-wecom-a"
    )
    assert r.returncode != 0
    assert stack.services()["gateway-wecom-a"]["running"]
    assert not any("stop gateway-wecom-a" in call for call in stack.calls())
    assert script.gateway_state(stack.state_dir) is None
    assert stack.tag_file() == "v1" and stack.tag_file(".pending") == "v2"


def test_standby_gateway_that_cannot_be_drained_is_not_rebuilt(stack: script.FakeStack) -> None:
    """两侧都在跑时，备用侧手上的机器人没交还之前不能重建它。"""
    stack.seed("v1", services=BOTH_SIDES)
    r = stack.run(
        "upgrade", "gateway", "wecom", "v2", FAKE_DOCKER_FAIL_ON="drain --prefix gateway-wecom-b"
    )
    assert r.returncode != 0
    tags = running_tags(stack)
    assert tags["gateway-wecom-a"] == tags["gateway-wecom-b"] == "v1"
    assert stack.tag_file() == "v1" and stack.tag_file(".pending") == "v2"


# ---- 网关活跃侧 ----


def test_up_without_record_keeps_the_only_running_side(stack: script.FakeStack) -> None:
    """状态文件丢了：哪一侧在跑就拉起哪一侧，不再多起一侧抢连接。"""
    services = [s for s in script.CORE_SERVICES if s != "gateway-wecom-a"] + ["gateway-wecom-b"]
    stack.seed("v1", services=services)
    r = stack.run("up")
    assert r.returncode == 0, r.stderr
    gateways = {name for name in stack.services() if name.startswith("gateway-")}
    assert gateways == {"gateway-wecom-b", "gateway-feishu-a"}


def test_upgrade_hands_back_standby_before_rebuilding_it(stack: script.FakeStack) -> None:
    """上次切换失败留下两侧都在跑：备用侧先交还手上的机器人并停掉，再用新镜像重建。"""
    stack.seed("v1", services=BOTH_SIDES)
    r = stack.run("upgrade", "gateway", "wecom", "v2")
    assert r.returncode == 0, r.stderr
    calls = "\n".join(stack.calls())
    a, b = "gateway-wecom-a:host-gateway-wecom-a:", "gateway-wecom-b:host-gateway-wecom-b:"
    steps = [
        f"ready --prefix {a}",
        "update --restart=no cid-gateway-wecom-b",
        f"drain --prefix {b} --replacement {a}",
        "stop gateway-wecom-b",
        "up -d --force-recreate --no-deps --pull never gateway-wecom-b",
        "update --restart=no cid-gateway-wecom-a",
        f"drain --prefix {a} --replacement {b}",
        "stop gateway-wecom-a",
    ]
    positions = [calls.find(step) for step in steps]
    assert -1 not in positions, dict(zip(steps, positions, strict=True))
    assert positions == sorted(positions)
    assert running_tags(stack)["gateway-wecom-b"] == "v2"
    assert not stack.services()["gateway-wecom-a"]["running"]
    assert script.gateway_state(stack.state_dir) == "wecom=b\n"


# ---- 回退 ----


def test_rollback_returns_every_service_without_migrating(stack: script.FakeStack) -> None:
    """升级到一半放弃：全部回到旧镜像；旧镜像不认识新的迁移号，所以一次迁移都不能跑。"""
    stack.seed("v1", api_1="v2", api_2="v2", scheduler="v2")
    (stack.state_dir / ".coreman-image-tag.pending").write_text("v2\n")
    r = stack.run("rollback", "v1")
    assert r.returncode == 0, r.stderr
    assert not any(re.search(r"\bmigrate\b", call) for call in stack.calls())
    # 各服务都依赖 migrate：不带 --no-deps 时 compose 会顺带用旧镜像跑一次迁移。
    started = [call for call in stack.calls() if re.search(r" (up|run) -", call)]
    assert started and all(" --no-deps " in call for call in started)
    tags = running_tags(stack)
    assert set(tags.values()) == {"v1"}
    assert {"api-1", "api-2", "scheduler", "worker-a", "worker-b"} < set(tags)
    assert {"gateway-wecom-b", "gateway-feishu-b"} < set(tags)
    assert stack.tag_file() == "v1" and stack.tag_file(".pending") is None
    # 旧版本不一定带排空工具：始终用回退开始时那台 API 的镜像，哪怕 API 自己已经换回旧版本。
    used = (stack.tmp / "docker.log.operations").read_text().split()
    assert used and set(used) == {"sha256:coreman-api:v2"}


def test_rollback_needs_a_running_api(stack: script.FakeStack) -> None:
    services = [s for s in script.CORE_SERVICES if s != "api-1"]
    stack.seed("v2", services=services)
    before = stack.services()
    r = stack.run("rollback", "v1")
    assert r.returncode == 2
    assert "回退需要一个运行中的当前 API" in r.stderr
    assert stack.services() == before
    assert stack.tag_file() == "v2" and stack.tag_file(".pending") is None


# ---- 用哪个版本的镜像 ----


def compose_tags(stack: script.FakeStack) -> set[str]:
    """到目前为止每条 compose 调用带的镜像标签；看完清空记录。"""
    calls = [call for call in stack.calls() if call.startswith("compose ")]
    stack.docker_log.unlink()
    assert calls
    return {call.rsplit("[tag=", 1)[1].rstrip("]") for call in calls}


def test_commands_use_the_deployed_tag_over_env_file(stack: script.FakeStack) -> None:
    """升到 v2 之后 .env 里还写着 dev：起服务和跑管理命令都必须用 v2，不能把服务拉回旧镜像。"""
    stack.seed("v2")
    set_env(stack, COREMAN_IMAGE_TAG="dev")
    r = stack.run("up")
    assert r.returncode == 0, r.stderr
    assert compose_tags(stack) == {"v2"}
    assert set(running_tags(stack).values()) == {"v2"}
    assert stack.run("bots", "list").returncode == 0
    assert compose_tags(stack) == {"v2"}
    # 临时指定的环境变量优先
    assert stack.run("bots", "list", COREMAN_IMAGE_TAG="v3").returncode == 0
    assert compose_tags(stack) == {"v3"}


def test_env_file_tag_applies_when_nothing_was_deployed(stack: script.FakeStack) -> None:
    set_env(stack, COREMAN_IMAGE_TAG="2.1.0")
    r = stack.run("upgrade", "scheduler")
    assert r.returncode == 0, r.stderr
    assert stack.calls()[0].startswith("image inspect coreman-api:2.1.0 ")
    assert running_tags(stack) == {"scheduler": "2.1.0"}
    assert stack.tag_file() == "2.1.0"


# ---- 已有数据时不生成新的密钥 ----


@pytest.mark.parametrize(
    ("missing", "values"),
    [
        ("MASTER_KEY", {"MASTER_KEY": "", "POSTGRES_PASSWORD": "restored-password"}),
        ("POSTGRES_PASSWORD", {"MASTER_KEY": "restored-key", "POSTGRES_PASSWORD": "change-me"}),
        ("POSTGRES_PASSWORD", {"MASTER_KEY": "restored-key", "POSTGRES_PASSWORD": ""}),
    ],
)
def test_up_refuses_when_only_one_secret_is_missing(
    stack: script.FakeStack, missing: str, values: dict[str, str]
) -> None:
    """恢复配置时只漏了一项也要拦下：新的 MASTER_KEY 解不开库里已有的凭证，新的库密码登不进库。"""
    set_env(stack, **values)
    original = stack.env_file.read_bytes()
    r = stack.run("up", FAKE_DOCKER_VOLUMES="coreman_pgdata")
    assert r.returncode == 2
    assert f"需要新生成：{missing}。" in r.stderr
    assert stack.env_file.read_bytes() == original
    assert [call for call in stack.calls() if not call.startswith("volume inspect")] == []
