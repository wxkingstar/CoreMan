"""预检脚本里最常用的写法：解释器算出来的必须和真正的 Python 一样。

预检算错不会报错，只会让该跑的任务一直「已跳过」，或让不该跑的天天跑。
"""

import json
import time
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from coreman.core.cron import precheck
from coreman.core.cron.precheck import PrecheckError, PrecheckResult, run_precheck

CTX: dict[str, Any] = {
    "count": 3,
    "limit": 5,
    "delta": -2,
    "rate": 0.5,
    "zero": 0,
    "empty": "",
    "none": None,
    "name": "  Daily Report  ",
    "file": "orders-2026.csv",
    "tags": ["urgent", "finance"],
    "scores": {"a": 1, "b": 7},
    "raw": '{"open": [4, 9], "closed": null, "ok": true}',
}


def script(expression: str) -> str:
    return (
        "import json\n"
        "def should_trigger(ctx):\n"
        f"    value = {expression}\n"
        '    return {"trigger": True, "prompt_appendix": json.dumps(value)}\n'
    )


def python(source: str, ctx: dict[str, Any]) -> PrecheckResult:
    """同一段脚本交给真正的 Python 跑，作为对照。"""
    namespace: dict[str, Any] = {}
    exec(source, namespace)
    result = namespace["should_trigger"](json.loads(json.dumps(ctx)))
    return PrecheckResult(
        result["trigger"], result.get("prompt_appendix", ""), result.get("reason", "")
    )


@pytest.mark.parametrize(
    "expression",
    [
        # 且、或：返回的是最后算到的那个值，不只是真假
        'ctx["count"] and ctx["limit"]',
        'ctx["zero"] and ctx["limit"]',
        'ctx["count"] > 1 and ctx["limit"] > 9 and ctx["count"] > 2',
        'ctx["empty"] or ctx["file"]',
        'ctx["count"] or ctx["limit"]',
        'ctx["zero"] or ctx["empty"]',
        'ctx["zero"] or ctx["count"] and ctx["limit"]',
        '(ctx["zero"] or ctx["count"]) and ctx["empty"]',
        # 短路：后半段缺键，算到就会报错
        '"missing" in ctx and ctx["missing"] > 1',
        '"missing" not in ctx or ctx["missing"] > 1',
        # 非
        'not ctx["count"]',
        'not ctx["zero"]',
        'not (ctx["count"] > 1 and ctx["zero"])',
        # 包含、不包含
        '"urgent" in ctx["tags"]',
        '"draft" in ctx["tags"]',
        '"urgent" not in ctx["tags"]',
        '"draft" not in ctx["tags"]',
        '"2026" in ctx["file"]',
        '"b" in ctx["scores"]',
        # 是不是空
        'ctx["none"] is None',
        'ctx["count"] is None',
        'ctx["none"] is not None',
        'ctx["count"] is not None',
        # 条件表达式
        '"many" if ctx["count"] > 2 else "few"',
        '"many" if ctx["count"] > 9 else "few"',
        # 没选中的那一支、已经比不过之后的那一项都不算：算到就会报缺键
        'ctx["missing"] if "missing" in ctx else 0',
        '0 if "missing" not in ctx else ctx["missing"]',
        '5 < ctx["count"] < ctx["missing"]',
        # 正负号
        '-ctx["count"]',
        '-ctx["delta"]',
        '-ctx["rate"]',
        '+ctx["delta"]',
        'ctx["count"] - -1',
        'ctx["delta"] < -1',
        # 连着比较
        '1 < ctx["count"] < ctx["limit"]',
        '1 < ctx["count"] < 3',
    ],
)
def test_logic_matches_python(expression: str) -> None:
    source = script(expression)
    assert run_precheck(source, CTX) == python(source, CTX)


@pytest.mark.parametrize(
    "expression",
    [
        'ctx["name"].strip()',
        'ctx["name"].strip(" t")',
        'ctx["name"].lower()',
        'ctx["name"].upper()',
        'ctx["file"].startswith("orders")',
        'ctx["file"].startswith("csv")',
        'ctx["file"].endswith("csv")',
        'ctx["file"].endswith("orders")',
        'ctx["file"].split("-")',
        'ctx["name"].split()',
        'ctx["name"].strip().lower().split(" ")',
        'ctx["file"].split("-")[1]',
        'ctx.get("count")',
        'ctx.get("missing")',
        'ctx.get("missing", 7)',
        'sorted(ctx["scores"].keys())',
        'sum(ctx["scores"].values())',
        'max(ctx["scores"].values()) if "b" in ctx["scores"].keys() else 0',
        'json.loads(ctx["raw"])',
        'json.loads(ctx["raw"])["open"][1] > 5',
        'json.loads(ctx["raw"]).get("closed") is None',
    ],
)
def test_methods_match_python(expression: str) -> None:
    source = script(expression)
    assert run_precheck(source, CTX) == python(source, CTX)


@pytest.mark.parametrize("count", [0, 3, 12])
@pytest.mark.parametrize("weekend", [True, False])
@pytest.mark.parametrize("status", ["open", "CLOSED", None])
def test_a_realistic_script_decides_like_python(
    count: int, weekend: bool, status: str | None
) -> None:
    source = """import json

def should_trigger(ctx):
    data = json.loads(ctx["body"])
    if data["weekend"] or data["status"] is None:
        return {"trigger": False, "reason": "quiet"}
    urgent = data["count"] > 10 or (data["count"] > 0 and not data["status"].lower() == "closed")
    note = "urgent" if urgent and data["count"] not in [0, 3] else "normal"
    return {"trigger": urgent, "prompt_appendix": note, "reason": data["status"].upper()}
"""
    ctx = {"body": json.dumps({"count": count, "weekend": weekend, "status": status})}
    assert run_precheck(source, ctx) == python(source, ctx)


def test_clock_is_utc_and_readable(monkeypatch: pytest.MonkeyPatch) -> None:
    class Fixed(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> datetime:
            return datetime(2026, 9, 18, 1, 2, 3, tzinfo=tz)

    monkeypatch.setattr(precheck, "datetime", Fixed)
    monkeypatch.setattr(
        precheck, "time", SimpleNamespace(time=lambda: 1_790_000_000.5, monotonic=time.monotonic)
    )

    def value(expression: str) -> Any:
        source = "import time, datetime\n" + script(expression)
        return json.loads(run_precheck(source, CTX).prompt_appendix)

    assert value("time.time()") == 1_790_000_000.5
    assert value("time.time() - 1790000000 < 1") is True
    # 只有带上 UTC 偏移，脚本拿到的时间才不随 worker 所在机器的时区变。
    expected = datetime(2026, 9, 18, 1, 2, 3, tzinfo=UTC).isoformat()
    assert value("datetime.datetime.now()") == expected
    assert value('datetime.datetime.utcnow().split("T")[0]') == "2026-09-18"


@pytest.mark.parametrize(
    "expression",
    [
        '-ctx["file"]',  # 只有数字能取负
        '-(ctx["count"] > 1)',  # 真假值也不当数字用
        '~ctx["count"]',
        '+ctx["none"]',
        'ctx["count"] is 3',  # is 只用来判断是不是空
        'ctx["file"].replace("a", "b")',  # 没有逐项实现的方法
        'ctx["tags"].append("x")',
        "time.time(1)",
        "json.loads(3)",
        '"x" in ctx["count"]',
    ],
)
def test_unsupported_forms_fail_instead_of_guessing(expression: str) -> None:
    with pytest.raises(PrecheckError):
        run_precheck(script(expression), CTX)
