import json

import pytest

from coreman.core.chat.redaction import PLACEHOLDER, redact
from coreman.core.relay.sse import SseParser, ToolUseStart


def _call(name: str, arguments: object = None, **extra: object) -> str:
    call = {"id": "t1", "type": "function", "function": {"name": name}, **extra}
    if arguments is not None:
        call["function"]["arguments"] = (  # type: ignore[index]
            arguments if isinstance(arguments, str) else json.dumps(arguments)
        )
    delta = {"role": "assistant", "content": None, "tool_calls": [call]}
    return "data: " + json.dumps({"choices": [{"delta": delta, "finish_reason": None}]})


def _target(name: str, arguments: object = None, **extra: object) -> str:
    (event,) = SseParser("claude").feed_line(_call(name, arguments, **extra))
    assert isinstance(event, ToolUseStart)
    return event.target


@pytest.mark.parametrize(
    ("name", "arguments", "expected"),
    [
        # Claude 的 Bash、Codex 的 shell：命令。多行命令只取第一行。
        ("Bash", {"command": "npm test\necho done", "description": "跑测试"}, "npm test"),
        ("shell", {"command": ["bash", "-lc", "ls docs"]}, "bash -lc ls docs"),
        # OpenCode 把整份参数带过来：文件路径优先于别的键。
        ("edit", {"filePath": "src/app.py", "oldString": "a", "newString": "b"}, "src/app.py"),
        ("grep", {"pattern": "TODO", "path": "src"}, "TODO"),
        ("list", {"path": "docs"}, "docs"),
        ("web_search", {"query": "alembic add column"}, "alembic add column"),
        # Codex 的 file_change：第一个文件，并注明一共几个。
        (
            "file_change",
            {"changes": [{"path": "a.py", "kind": "update"}, {"path": "b.py", "kind": "add"}]},
            "a.py 等 2 个文件",
        ),
        ("file_change", {"changes": [{"path": "a.py", "kind": "update"}]}, "a.py"),
        # 键名大小写、下划线不同的也认（如 CommandLine）。
        ("run_command", {"CommandLine": "make build"}, "make build"),
        # 认不出来的参数、不是 JSON 的参数、没有参数：空串。
        ("update_plan", {"items": [{"text": "x"}]}, ""),
        ("Bash", "not json", ""),
        ("Read", None, ""),
        ("Read", {"file_path": 3}, ""),
    ],
)
def test_target_comes_from_the_arguments_the_stream_already_carries(
    name: str, arguments: object, expected: str
) -> None:
    assert _target(name, arguments) == expected


def test_target_given_by_the_driver_wins_over_the_arguments() -> None:
    assert _target("Read", {"file_path": "ignored.py"}, x_target="docs/guide.md") == "docs/guide.md"
    # 驱动给的不是字符串或是空白：当没给。
    assert _target("Read", {"file_path": "a.py"}, x_target=7) == "a.py"
    assert _target("Read", {"file_path": "a.py"}, x_target="  ") == "a.py"


def _trace(*calls: tuple[str, str, str], secrets: frozenset[str] = frozenset()) -> list[dict]:
    from coreman.core.chat import tool_trace

    trace: list[dict[str, str]] = []
    for name, target, summary in calls:
        tool_trace.add(
            trace, name=name, target=target, summary=summary, redact=lambda t: redact(t, secrets)
        )
    return trace


def test_trace_entry_has_the_tool_and_a_short_target_and_falls_back_to_the_summary() -> None:
    trace = _trace(
        ("Bash", "npm test", "跑测试"),
        ("Task", "", "整理发布说明"),
        ("update_plan", "", ""),
        ("x" * 200, "y" * 500, ""),
    )
    assert trace[:3] == [
        {"tool": "Bash", "target": "npm test"},
        {"tool": "Task", "target": "整理发布说明"},
        {"tool": "update_plan", "target": ""},
    ]
    assert len(trace[3]["tool"]) == 80
    assert len(trace[3]["target"]) == 120 and trace[3]["target"].endswith("…")


def test_trace_keeps_the_last_entries() -> None:
    trace = _trace(*[("Bash", f"step {i}", "") for i in range(215)])
    assert len(trace) == 200
    assert trace[0]["target"] == "step 15" and trace[-1]["target"] == "step 214"


def test_trace_entry_records_when_the_call_started() -> None:
    from coreman.core.chat import tool_trace

    trace: list[dict] = []
    for name, target, at in (("Bash", "make test", 12.345), ("Read", "a.py", -1)):
        tool_trace.add(trace, name=name, target=target, summary="", redact=lambda t: t, at=at)
    assert trace == [
        {"tool": "Bash", "target": "make test", "t": 12.3},
        {"tool": "Read", "target": "a.py", "t": 0.0},
    ]
    assert tool_trace.render(trace) == "Bash（make test）；Read（a.py）"


def test_trace_is_redacted_before_it_is_cut_short() -> None:
    secret = "s3cr3t-" + "k" * 60
    # 凭据从第 70 个字符附近开始、到第 120 个字符之后才结束：先截短再脱敏的话会留下半截。
    command = "curl " + "a" * 55 + f" -H 'X-Key: {secret}' https://api.example.com"
    assert command.index(secret) < 120 < command.index(secret) + len(secret)
    (entry,) = _trace(("Bash", command, ""), secrets=frozenset({secret}))
    # 头部写法的凭据随后还会被固定的模式换成 ***，两种屏蔽都算。
    assert "s3cr3t" not in entry["target"]
    assert PLACEHOLDER in entry["target"] or "***" in entry["target"]
    # JWT 形状的串不在本轮凭据里也一样屏蔽。
    jwt = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ6cyJ9.c2lnbmF0dXJl"
    command = f"curl -H 'Authorization: Bearer {jwt}' https://api.example.com"
    (entry,) = _trace(("Bash", command, ""))
    assert "eyJ" not in entry["target"]
    assert PLACEHOLDER in entry["target"] or "***" in entry["target"]


def test_render_writes_one_line_and_tolerates_unexpected_shapes() -> None:
    from coreman.core.chat import tool_trace

    trace = [{"tool": "Bash", "target": "npm test"}, {"tool": "Read", "target": ""}, "junk", {}]
    assert tool_trace.render(trace) == "Bash（npm test）；Read"
    assert tool_trace.render(None) == "" and tool_trace.render({"tool": "x"}) == ""


def test_render_can_keep_only_the_last_calls_and_says_how_many_it_left_out() -> None:
    from coreman.core.chat import tool_trace

    trace = _trace(*[("Bash", f"step {i}", "") for i in range(5)])
    assert (
        tool_trace.render(trace, last=2) == "（更早的 3 次调用略）；Bash（step 3）；Bash（step 4）"
    )
    assert tool_trace.render(trace, last=5) == tool_trace.render(trace)


def test_trace_replaces_characters_that_cannot_be_encoded() -> None:
    (entry,) = _trace(("Bash\ud800", "echo a\ud800b", ""))
    for text in entry.values():
        text.encode("utf-8")
    assert entry["target"].startswith("echo a") and entry["target"].endswith("b")


_VALUE = "Zq9Xv7Lm2Kd8Wp4Rt6Yb1Nc5Hf3Gj0Sa8Ue"


@pytest.mark.parametrize(
    "prefix",
    [
        "curl -H 'Authorization: Bearer ",
        "curl -H 'Proxy-Authorization: Basic ",
        "curl -H 'X-Api-Key: ",
        "curl -H 'X-Auth-Token: ",
        "curl -H 'X-Client-Secret: ",
        "mysql -u root -p",
        "tool --password ",
        "tool --password=",
        "tool --passwd ",
        "tool --pass=",
        "tool --token ",
        "tool --api-key=",
        "tool --apikey ",
        "tool --secret=",
        "tool --client-secret ",
        "tool --access-key=",
        "export GITHUB_TOKEN=",
        "DB_PASSWORD=",
        "AWS_SECRET_ACCESS_KEY=",
        "export my_api_key=",
        "SIGNING_PRIVATE_KEY=",
        "SERVICE_CREDENTIAL=",
        "curl https://api.example.com/v1?a=1&access_token=",
        "curl https://api.example.com/v1?key=",
        "curl https://api.example.com/v1?X-Amz-Signature=",
        "curl https://api.example.com/v1?x-amz-credential=",
        "curl https://app:",
        "echo -----BEGIN PRIVATE KEY----- ",
    ],
)
def test_trace_masks_common_credential_shapes_that_straddle_the_cut(prefix: str) -> None:
    tail = "@db.example.com/x" if prefix.endswith("app:") else " --next"
    command = "x" * (100 - len(prefix) % 100) + " " + prefix + _VALUE + tail
    assert command.index(_VALUE) < 120 < command.index(_VALUE) + len(_VALUE)
    (entry,) = _trace(("Bash", command, ""))
    assert _VALUE[:6] not in entry["target"] and "***" in entry["target"]


@pytest.mark.parametrize(
    ("command", "shown"),
    [
        (f"连接串是postgres://app:{_VALUE}@db/x", "连接串是postgres://app:***@db/x"),
        (f"先用mysql -p{_VALUE} shop", "先用mysql -p*** shop"),
    ],
)
def test_trace_masks_credentials_right_after_chinese_text(command: str, shown: str) -> None:
    (entry,) = _trace(("Bash", command, ""))
    assert entry["target"] == shown


@pytest.mark.parametrize(
    ("command", "shown"),
    [
        (f"mysql -h db -p'{_VALUE}' shop", "mysql -h db -p*** shop"),
        (f'mysql -h db -p"{_VALUE}" shop', "mysql -h db -p*** shop"),
        (f"mysqldump -p'two {_VALUE}' shop", "mysqldump -p*** shop"),
        (f'sh -c \\"mysql -p\\"{_VALUE}\\" shop', 'sh -c \\"mysql -p*** shop'),
        ("mysql -h db -p shop", "mysql -h db -p shop"),
        ("mysql -h db -p -e 'select 1'", "mysql -h db -p -e 'select 1'"),
    ],
)
def test_trace_masks_quoted_mysql_passwords(command: str, shown: str) -> None:
    (entry,) = _trace(("Bash", command, ""))
    assert entry["target"] == shown


def test_trace_leaves_look_alikes_without_a_secret_word_alone() -> None:
    command = "tool --pass-through KEY_NAME=x --keyword=abc https://api.example.com/?page=2"
    (entry,) = _trace(("Bash", command, ""))
    assert entry["target"] == command


def test_trace_drops_nul_characters() -> None:
    (entry,) = _trace(("Ba\x00sh", "echo a\x00b", ""))
    assert entry == {"tool": "Bash", "target": "echo ab"}


def test_render_never_shows_the_personal_tools_mark() -> None:
    """「这一轮挂了本人的个人工具」的记号只给平台自己看：轨迹写成一行时不出现。"""
    from coreman.core.chat import tool_trace

    mark = {"tool": tool_trace.PERSONAL_MARK}
    assert tool_trace.render([mark]) == ""
    trace = [mark, *_trace(*[("Bash", f"step {i}", "") for i in range(3)])]
    assert tool_trace.render(trace) == "Bash（step 0）；Bash（step 1）；Bash（step 2）"
    left_out = "（更早的 1 次调用略）；Bash（step 1）；Bash（step 2）"
    assert tool_trace.render(trace, last=2) == left_out
    assert tool_trace.PERSONAL_MARK not in tool_trace.render(trace, last=1)
