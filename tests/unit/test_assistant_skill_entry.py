"""技能沙箱里的入口：先收紧资源上限，再把标准输入交付的参数和变量交给技能脚本。

沙箱（bubblewrap）只有 Linux 有，这里直接起子进程跑真正的入口文件，只把 /skill 换成临时目录。
"""

import json
import subprocess
import sys
from pathlib import Path

import pytest

from runtime_daemon import assistant_skill_run as skills
from tests.unit.test_assistant_skill_run import payload

ENTRY = Path(skills.__file__).with_name("skill_entry.py")
# macOS 的内核不接受收紧 RLIMIT_AS，那一项改成只记下入口要求的值；Linux 上全部是真的。
LAUNCH = """
import resource, runpy, sys
package, entry = sys.argv[1:]
run_path = runpy.run_path
if sys.platform == "darwin":
    setrlimit, getrlimit, asked = resource.setrlimit, resource.getrlimit, {}
    memory = resource.RLIMIT_AS
    resource.setrlimit = lambda kind, value: (
        asked.update({kind: value}) if kind == memory else setrlimit(kind, value)
    )
    resource.getrlimit = lambda kind: asked.get(kind) or getrlimit(kind)

def in_package(path, **options):
    assert path.startswith("/skill/"), path
    return run_path(package + path[len("/skill"):], **options)

runpy.run_path = in_package
run_path(entry, run_name="__main__")
"""
REPORT = """
import json, os, resource, sys

LIMITS = ("CORE", "CPU", "AS", "FSIZE", "NOFILE", "NPROC")
if __name__ == "__main__":
    print(json.dumps({
        "script": sys.argv[0],
        "args": sys.argv[1:],
        "variables": {name: os.environ.get(name) for name in ("ACCESS_TOKEN", "REGION")},
        "limits": {n: resource.getrlimit(getattr(resource, "RLIMIT_" + n)) for n in LIMITS},
        "stdin": sys.stdin.read(),
    }))
"""


def command(package: Path) -> list[str]:
    # 解释器选项与沙箱里一致：不读用户目录和环境变量里的 Python 设置。
    return [sys.executable, "-I", "-S", "-c", LAUNCH, str(package), str(ENTRY)]


def run_entry(package: Path, request: dict) -> subprocess.CompletedProcess:
    return subprocess.run(
        command(package),
        input=json.dumps(request),
        env={"LANG": "C.UTF-8", "REGION": "from-the-node"},
        capture_output=True,
        text=True,
        timeout=60,
    )


def test_skill_gets_its_arguments_and_variables_under_tight_limits(tmp_path):
    script = tmp_path / "tools/run.py"
    script.parent.mkdir()
    script.write_text(REPORT)
    result = run_entry(
        tmp_path,
        {
            "entrypoint": "tools/run.py",
            "args": ["--name", "两个 词", "$literal"],
            "env": {"ACCESS_TOKEN": "synthetic-test-only", "REGION": "demo"},
        },
    )
    assert result.returncode == 0, result.stderr
    seen = json.loads(result.stdout)
    assert seen["script"] == str(script)
    assert seen["args"] == ["--name", "两个 词", "$literal"]
    assert seen["variables"] == {"ACCESS_TOKEN": "synthetic-test-only", "REGION": "demo"}
    assert seen["stdin"] == ""
    # 软、硬上限一起设，脚本自己放不宽；写坏的技能拖不垮整台节点。
    megabyte = 1024 * 1024
    assert seen["limits"] == {
        "CORE": [0, 0],
        "CPU": [15, 15],
        "AS": [256 * megabyte] * 2,
        "FSIZE": [8 * megabyte] * 2,
        "NOFILE": [64, 64],
        "NPROC": [0, 0],
    }


@pytest.mark.parametrize(
    ("body", "code", "error"),
    [("raise SystemExit(9)", 9, ""), ("raise ValueError('bad input')", 1, "bad input")],
)
def test_a_failing_skill_is_reported_as_failed(tmp_path, body, code, error):
    (tmp_path / "run.py").write_text(body)
    result = run_entry(tmp_path, {"entrypoint": "run.py", "args": [], "env": {}})
    assert result.returncode == code and error in result.stderr


def test_a_request_goes_through_the_entry_to_the_skill(monkeypatch):
    # 请求的检查、解包、交付和收结果都是真的，技能脚本自己核对收到的参数和变量。
    monkeypatch.setattr(skills, "_argv", lambda package, run_dir: command(package))
    assert skills.run(payload(), None) == {"ok": True, "output": "done\n"}
