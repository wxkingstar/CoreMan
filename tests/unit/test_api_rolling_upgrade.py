"""升级 API 时一台一台来：前一台真正健康了才动下一台，任何时候都留着一台在接请求。"""

import pytest

from tests.unit import test_coreman_script as script

env_file = script.env_file
isolated_state_dir = script.isolated_state_dir
base_stack = script.stack

# 挡在现成的假 docker 前面：每问一次健康状态就按剧本往下走一步，停在最后一个状态。
DOCKER_FRONT = r"""#!/bin/sh
line="$*"
case "$line" in
  *Labels*) ;;
  "inspect --format "*State.Health*" cid-api-"*)
    name="${line##* cid-}"
    script="$FAKE_HEALTH_DIR/$name"
    status="$(head -n 1 "$script")"
    if [ "$(wc -l < "$script")" -gt 1 ]; then
      sed 1d "$script" > "$script.next" && mv "$script.next" "$script"
    fi
    echo "$name is $status" >> "$FAKE_DOCKER_LOG"
    echo "$status"
    exit 0 ;;
esac
exec "$(dirname "$0")/docker-base" "$@"
"""


@pytest.fixture
def stack(base_stack: script.FakeStack) -> script.FakeStack:
    bin_dir = base_stack.tmp / "bin"
    (bin_dir / "docker").rename(bin_dir / "docker-base")
    # 等待间隔不真的睡。
    for name, body in (("docker", DOCKER_FRONT), ("sleep", "#!/bin/sh\nexit 0\n")):
        (bin_dir / name).write_text(body)
        (bin_dir / name).chmod(0o755)
    return base_stack


def test_the_next_api_is_replaced_only_after_the_previous_one_is_healthy(
    stack: script.FakeStack,
) -> None:
    """刚启动、探活暂时失败都不算好：这时去换另一台，两台 API 会同时接不了请求。"""
    stack.seed("v1")
    health = stack.tmp / "health"
    health.mkdir()
    (health / "api-1").write_text("starting\nunhealthy\nstarting\nhealthy\n")
    (health / "api-2").write_text("starting\nunhealthy\nhealthy\n")
    r = stack.run("upgrade", "api", "v2", FAKE_HEALTH_DIR=str(health))
    assert r.returncode == 0, r.stderr
    events = []
    for call in stack.calls():
        if call.startswith("api-"):
            events.append(call)
        elif " migrate " in call:
            events.append("migrate")
        elif " up -d " in call:
            command = call.removesuffix(" [tag=v2]").split(" up -d ")[1]
            events.append("replace " + command.removeprefix("--no-deps --pull never "))
    assert events == [
        # 新代码要用新的表结构，迁移先做完。
        "migrate",
        "replace api-1",
        "api-1 is starting",
        "api-1 is unhealthy",
        "api-1 is starting",
        "api-1 is healthy",
        "replace api-2",
        "api-2 is starting",
        "api-2 is unhealthy",
        "api-2 is healthy",
        "replace caddy",
    ]
