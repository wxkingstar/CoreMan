"""只跑消息处理主流程的用例：合并和上线前跑这一组，全量每天定时跑（.github/workflows/full-tests.yml）。

清单是 tests/main_flow.json，按步骤列出守着它的用例；每一步的说明见 docs/message-main-flow.md。

    uv run python scripts/main-flow.py pytest -n 4     # 后端，后面的参数原样交给 pytest
    uv run python scripts/main-flow.py go              # Go 驱动
"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def listed(kind: str) -> list[str]:
    steps = json.loads((ROOT / "tests" / "main_flow.json").read_text(encoding="utf-8"))
    if unguarded := [s["step"] for s in steps if not s["py"] and not s["go"]]:
        raise SystemExit("这些步骤没有用例守着：" + "；".join(unguarded))
    return sorted({test for step in steps for test in step[kind]})


def run_pytest(extra: list[str]) -> int:
    # 用例太多，命令行放不下：写成参数文件。清单里有不存在的用例时 pytest 直接报错退出。
    with tempfile.NamedTemporaryFile("w", suffix=".txt", encoding="utf-8") as nodes:
        nodes.write("\n".join(listed("py")))
        nodes.flush()
        command = [sys.executable, "-m", "pytest", *extra, f"@{nodes.name}"]
        return subprocess.run(command, cwd=ROOT).returncode


def run_go() -> int:
    """go test 的 -run 没匹配到用例也算通过，所以逐条核对清单里的用例真的跑过并且通过。"""
    wanted = {tuple(test.split("::")) for test in listed("go")}
    packages = sorted({package for package, _ in wanted})
    names = "|".join(sorted({name for _, name in wanted}))
    done = subprocess.run(
        ["go", "test", "-count=1", "-json", "-run", f"^({names})$", *packages],
        cwd=ROOT / "runtime_daemon" / "drivers",
        stdout=subprocess.PIPE,
        text=True,
    )
    passed: set[tuple[str, str]] = set()
    output: dict[tuple[str, str], str] = {}
    failed: set[tuple[str, str]] = set()
    for line in done.stdout.splitlines():
        event = json.loads(line)
        name = str(event.get("Package") or event.get("ImportPath") or "")
        package = next((p for p in packages if name.endswith(p.removeprefix("."))), name)
        test = (package, str(event.get("Test", "")).split("/")[0])
        match event["Action"]:
            case "output" | "build-output":
                output[test] = output.get(test, "") + event["Output"]
            case "pass":
                passed.add(test)
            case "fail" | "build-fail":
                failed.add(test)
    for test in sorted(failed):
        print("失败：" + "::".join(test).rstrip(":"), output.get(test, ""), sep="\n")
    missing = sorted("::".join(test) for test in wanted - passed - failed)
    if missing:
        print("没有跑到（不存在或被跳过）：", *missing, sep="\n  ")
    print(f"Go 主流程：{len(wanted & passed)}/{len(wanted)} 通过")
    return 1 if missing or done.returncode else 0


def main(argv: list[str]) -> int:
    match argv:
        case ["pytest", *extra]:
            return run_pytest(extra)
        case ["go"]:
            return run_go()
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
