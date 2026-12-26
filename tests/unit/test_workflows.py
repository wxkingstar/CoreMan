"""工作流里写错了作业照样全绿的规则：分片有没有跑全、陌生代码在哪台机器上跑、发布时标什么版本。"""

import hashlib
import os
import re
import shlex
import shutil
import subprocess
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

from tests import conftest
from tests.fakes import image_build

ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS: dict[str, dict[Any, Any]] = {
    path.name: yaml.safe_load(path.read_text(encoding="utf-8"))
    for path in sorted((ROOT / ".github" / "workflows").glob("*.yml"))
}
REPO = "example/coreman"


def triggers(workflow: dict[Any, Any]) -> set[str]:
    on = workflow.get("on", workflow.get(True))  # YAML 1.1 把裸写的 on 读成 True
    return {on} if isinstance(on, str) else set(on)


def all_jobs() -> Iterator[tuple[str, dict[Any, Any], dict[str, Any]]]:
    for file, workflow in WORKFLOWS.items():
        for name, job in workflow["jobs"].items():
            yield f"{file}:{name}", workflow, job


# ---- ${{ }} 表达式：只认这几个工作流用到的写法 ----

TOKEN = re.compile(r"\s*('(?:[^']|'')*'|&&|\|\||[=!]=|[!(),]|[A-Za-z_][\w.-]*)\s*")
FUNCTIONS: dict[str, Callable[..., Any]] = {
    "contains": lambda whole, part: part in (whole or ""),
    "fromJSON": yaml.safe_load,
}


def evaluate(expression: str, context: dict[str, str]) -> Any:
    """按 GitHub 的规则求值：`&&`、`||` 返回操作数本身，取不到的值当作空。"""
    tokens: list[str] = []
    position = 0
    while position < len(expression):
        match = TOKEN.match(expression, position)
        assert match, f"不认识的写法：{expression[position:]}"
        tokens.append(match.group(1))
        position = match.end()

    def took(token: str) -> bool:
        if tokens[:1] == [token]:
            tokens.pop(0)
            return True
        return False

    def either() -> Any:
        value = both()
        while took("||"):
            other = both()
            value = value or other
        return value

    def both() -> Any:
        value = equal()
        while took("&&"):
            other = equal()
            value = value and other
        return value

    def equal() -> Any:
        value = single()
        if took("=="):
            return value == single()
        if took("!="):
            return value != single()
        return value

    def single() -> Any:
        if took("!"):
            return not single()
        if took("("):
            value = either()
            assert took(")")
            return value
        token = tokens.pop(0)
        if token.startswith("'"):
            return token[1:-1].replace("''", "'")
        if took("("):
            arguments = [either()]
            while took(","):
                arguments.append(either())
            assert took(")")
            return FUNCTIONS[token](*arguments)
        return context.get(token)

    result = either()
    assert not tokens
    return result


def render(template: Any, context: dict[str, str]) -> Any:
    """整个值就是一个表达式时返回它的结果，夹在文字里的替换成文字。"""
    text = str(template).strip()
    if whole := re.fullmatch(r"\$\{\{((?:(?!\}\}).)*)\}\}", text, re.S):
        return evaluate(whole.group(1), context)

    def as_text(match: re.Match[str]) -> str:
        value = evaluate(match.group(1), context)
        return str(value).lower() if isinstance(value, bool) else str(value or "")

    return re.sub(r"\$\{\{(.*?)\}\}", as_text, text, flags=re.S)


# ---- 分片 ----


def sharded_jobs() -> dict[str, tuple[int, list[int]]]:
    """按矩阵拆份跑测试的作业：命令 → (命令里写的份数, 矩阵实际排了哪几份)。"""
    found = {}
    for where, _, job in all_jobs():
        for step in job.get("steps", []):
            command = str(step.get("run", ""))
            if split := re.search(r"--shard[ =]\$\{\{ *matrix\.shard *\}\}/(\d+)", command):
                runner = "vitest" if "vitest" in command else "pytest"
                found[f"{where} {runner}"] = (int(split[1]), job["strategy"]["matrix"]["shard"])
    return found


NARROWING_OPTIONS = {
    *("-k", "-m", "--ignore", "--ignore-glob", "--deselect", "--lf", "--last-failed", "--co"),
    *("-t", "--testNamePattern", "--exclude", "--changed", "--dir", "--project"),
}


def test_matrix_runs_every_shard_the_command_splits_into() -> None:
    jobs = sharded_jobs()
    assert {name.split()[-1] for name in jobs} == {"pytest", "vitest"}
    for name, (parts, matrix) in jobs.items():
        assert sorted(matrix) == list(range(1, parts + 1)), name


def test_sharded_commands_are_not_limited_to_some_tests() -> None:
    """分片都在跑、命令却只挑了一个目录或一类用例，作业照样是绿的。"""
    checked = set()
    for where, _, job in all_jobs():
        base = ROOT / job.get("defaults", {}).get("run", {}).get("working-directory", "")
        for step in job.get("steps", []):
            command = str(step.get("run", ""))
            if "--shard" not in command:
                continue
            words = shlex.split(re.sub(r"\$\{\{.*?\}\}", "1", command))
            runner = "vitest" if "vitest" in words else "pytest"
            arguments = words[words.index(runner) + 1 :]
            assert [w for w in arguments if (base / w).exists()] == [], where
            options = {word.split("=")[0] for word in arguments if word.startswith("-")}
            assert not options & NARROWING_OPTIONS, where
            checked.add(runner)
    assert checked == {"pytest", "vitest"}


def test_each_test_file_is_collected_by_exactly_one_shard() -> None:
    parts = {count for name, (count, _) in sharded_jobs().items() if name.endswith("pytest")}
    files = sorted((ROOT / "tests").rglob("test_*.py"))
    for count in parts:
        collected: dict[Path, list[int]] = {path: [] for path in files}
        for shard in range(1, count + 1):
            config: Any = SimpleNamespace(getoption=lambda _, k=shard, n=count: f"{k}/{n}")
            for path in files:
                if not conftest.pytest_ignore_collect(path, config):
                    collected[path].append(shard)
        assert [str(path) for path, shards in collected.items() if len(shards) != 1] == []
        assert {shards[0] for shards in collected.values()} == set(range(1, count + 1))


# ---- 自托管机器只跑本仓库自己的代码 ----


def event(name: str, *, head: str = "", actor: str = "maintainer", enabled: bool = True) -> Any:
    return {
        "vars.CI_SELF_HOSTED": "true" if enabled else "",
        "github.event_name": name,
        "github.actor": actor,
        "github.repository": REPO,
        "github.event.pull_request.head.repo.full_name": head,
    }


@pytest.mark.parametrize(
    "context",
    [
        pytest.param(event("pull_request", head="someone/coreman", actor="someone"), id="fork"),
        pytest.param(event("pull_request", head=REPO, actor="dependabot[bot]"), id="dependabot"),
        pytest.param(event("pull_request", head=REPO, enabled=False), id="switched-off"),
    ],
)
def test_untrusted_pull_requests_stay_on_hosted_runners(context: dict[str, str]) -> None:
    """公开仓库谁都能提 PR：默认规则改坏后，陌生代码会在维护者的机器上执行。"""
    checked = 0
    for where, workflow, job in all_jobs():
        # workflow_call 的作业跑在调用方的事件里，也算能被 PR 触发。
        if not triggers(workflow) & {"pull_request", "pull_request_target", "workflow_call"}:
            continue
        if "runs-on" in job:
            assert str(render(job["runs-on"], context)).startswith("ubuntu-"), where
            checked += 1
    assert checked


def test_own_branches_use_the_self_hosted_runners() -> None:
    """条件收得过紧时本仓库的分支也回到公用机器上排队，自托管机器一直空着。"""
    labels = {
        f"{where} {name}": render(job["runs-on"], event(name, head=head))
        for name, head in (("push", ""), ("pull_request", REPO))
        for where, workflow, job in all_jobs()
        if name in triggers(workflow) and "vars.CI_SELF_HOSTED" in str(job.get("runs-on"))
    }
    assert labels
    assert {where: ["self-hosted", "coreman-ci"] for where in labels} == labels


# ---- 发布：镜像标签与平台 ----

IMAGES_JOB = WORKFLOWS["release.yml"]["jobs"]["images"]
BUNDLES_JOB = WORKFLOWS["release.yml"]["jobs"]["runtime-bundles"]


def step_using(job: dict[str, Any], action: str) -> dict[str, Any]:
    found: dict[str, Any] = next(
        step["with"] for step in job["steps"] if step.get("uses", "").startswith(f"{action}@")
    )
    return found


@pytest.mark.parametrize(("tag", "moves_latest"), [("v1.2.0", True), ("v1.2.0-rc.1", False)])
def test_only_final_versions_move_the_latest_image(tag: str, moves_latest: bool) -> None:
    meta = step_using(IMAGES_JOB, "docker/metadata-action")
    rules = [
        dict(part.split("=", 1) for part in render(line, {"env.TAG": tag}).split(","))
        for line in meta["tags"].splitlines()
    ]
    published = {r["value"] for r in rules if r["type"] == "raw" and r.get("enable") != "false"}
    assert published == ({tag, "latest"} if moves_latest else {tag})
    # 不关掉的话，metadata-action 会按自己的规则再决定一次要不要带 latest。
    assert meta["flavor"].split() == ["latest=false"]


def test_images_are_published_for_both_architectures() -> None:
    build = step_using(IMAGES_JOB, "docker/build-push-action")
    assert set(build["platforms"].split(",")) == {"linux/amd64", "linux/arm64"}
    built = {
        render(build["file"], {"matrix.image": n})
        for n in IMAGES_JOB["strategy"]["matrix"]["image"]
    }
    assert {ROOT / name for name in built} == set(image_build.IMAGES.values())


# ---- 发布：真的执行各步骤里的脚本，docker、git、gh 换成记录调用的假命令 ----

COMMIT = "abc1234def5678abc1234def5678abc1234def56"
TOOLS = {
    "git": f'#!/bin/sh\ncase "$1" in rev-parse) echo {COMMIT} ;; log) echo {"f" * 40} ;; esac\n',
    "docker": """#!/bin/sh
case "$1" in
  create) echo container ;;
  cp) cp -R "$PUBLISHED_BUNDLES/." "$3" ;;
esac
""",
    "gh": """#!/bin/sh
echo "$*" >> "$GH_LOG"
case "$1 $2" in
  "release view") exit "$GH_VIEW_EXIT" ;;
  "release upload") exit "$GH_UPLOAD_EXIT" ;;
esac
""",
}


@dataclass
class ReleaseMachine:
    """执行发布作业的机器：依次执行作业里的脚本，有一步失败就停，和 GitHub 一样。"""

    work: Path
    bundles: Path

    def run_job(self, job: dict[str, Any], tag: str, **extra: str) -> tuple[str, list[str]]:
        """返回失败那一步的输出（全部成功时为空）和发给 GitHub 的命令。"""
        env = {
            **os.environ,
            "PATH": f"{self.work / 'bin'}{os.pathsep}{os.environ['PATH']}",
            "TAG": tag,
            "GITHUB_REPOSITORY": REPO,
            "GITHUB_REPOSITORY_OWNER": "example",
            "GITHUB_OUTPUT": str(self.work / "output"),
            "PUBLISHED_BUNDLES": str(self.bundles),
            "GH_LOG": str(self.work / "gh.log"),
            "GH_VIEW_EXIT": "0",
            "GH_UPLOAD_EXIT": "0",
            **extra,
        }
        failed = ""
        for script in [step["run"] for step in job["steps"] if "run" in step]:
            # macOS 自带的 bash 3.2 不认 ${x,,}；这里的 owner 本来就是小写。
            script = script.replace("GITHUB_REPOSITORY_OWNER,,", "GITHUB_REPOSITORY_OWNER")
            result = subprocess.run(
                ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", script],
                cwd=self.work,
                env=env,
                capture_output=True,
                text=True,
            )
            if result.returncode:
                failed = f"退出码 {result.returncode}：{result.stdout}{result.stderr}"
                break
        log = self.work / "gh.log"
        return failed, log.read_text().splitlines() if log.exists() else []

    def outputs(self) -> dict[str, str]:
        lines = (self.work / "output").read_text().splitlines()
        return dict(line.split("=", 1) for line in lines)


@pytest.fixture
def machine(tmp_path: Path) -> ReleaseMachine:
    (tmp_path / "bin").mkdir()
    tools = dict(TOOLS)
    if shutil.which("sha256sum") is None:
        tools["sha256sum"] = '#!/bin/sh\nexec shasum -a 256 "$@"\n'
    for name, body in tools.items():
        (tmp_path / "bin" / name).write_text(body)
        (tmp_path / "bin" / name).chmod(0o755)
    (tmp_path / "deploy").symlink_to(ROOT / "deploy", target_is_directory=True)
    bundles = tmp_path / "published"
    bundles.mkdir()
    return ReleaseMachine(work=tmp_path, bundles=bundles)


BUNDLE = "coreman-runtime-linux-amd64.tar.gz"


def publish_bundle(machine: ReleaseMachine) -> None:
    (machine.bundles / BUNDLE).write_bytes(b"bundle")
    digest = hashlib.sha256(b"bundle").hexdigest()
    (machine.bundles / f"{BUNDLE}.sha256").write_text(f"{digest}\n")


ASSETS = {f"dist/{name}" for name in ("SHA256SUMS", "compose.yaml", BUNDLE, f"{BUNDLE}.sha256")}


def assets(call: str) -> set[str]:
    return {word for word in call.split() if word.startswith("dist/")}


@pytest.mark.parametrize("tag", ["v1.2.0", "v1.2.0-rc.1"])
def test_existing_release_becomes_latest_only_after_its_assets(
    tag: str, machine: ReleaseMachine
) -> None:
    """README 的下载链接跟着「最新」走：先标最新，附件传完之前链接都是 404。"""
    publish_bundle(machine)
    failed, calls = machine.run_job(BUNDLES_JOB, tag)
    assert failed == ""
    _, upload, *rest = calls
    assert upload.startswith(f"release upload {tag} ") and assets(upload) == ASSETS
    # 校验和清单要覆盖其余每个安装包和 compose.yaml，漏了的文件下载后没法核对。
    dist = machine.work / "dist"
    sums = (line.split() for line in (dist / "SHA256SUMS").read_text().splitlines())
    assert {name: digest for digest, name in sums} == {
        name: hashlib.sha256((dist / name).read_bytes()).hexdigest()
        for name in ("compose.yaml", BUNDLE)
    }
    assert rest == ([] if "-" in tag else [f"release edit {tag} --repo {REPO} --latest"])


def test_failed_upload_does_not_mark_the_release_latest(machine: ReleaseMachine) -> None:
    publish_bundle(machine)
    failed, calls = machine.run_job(BUNDLES_JOB, "v1.2.0", GH_UPLOAD_EXIT="1")
    assert failed
    assert any("release upload" in call for call in calls)
    assert not any("--latest" in call for call in calls)


@pytest.mark.parametrize("tag", ["v1.2.0", "v1.2.0-rc.1"])
def test_new_release_is_created_with_its_assets(tag: str, machine: ReleaseMachine) -> None:
    publish_bundle(machine)
    failed, calls = machine.run_job(BUNDLES_JOB, tag, GH_VIEW_EXIT="1")
    assert failed == ""
    (create,) = calls[1:]
    assert create.startswith(f"release create {tag} ") and assets(create) == ASSETS
    assert ("--prerelease" in create, "--latest" in create) == ("-" in tag, "-" not in tag)


@pytest.mark.parametrize("problem", ["checksum mismatch", "no runtime bundles found"])
def test_broken_bundles_are_not_released(problem: str, machine: ReleaseMachine) -> None:
    if problem == "checksum mismatch":
        publish_bundle(machine)
        (machine.bundles / BUNDLE).write_bytes(b"truncated")
    failed, calls = machine.run_job(BUNDLES_JOB, "v1.2.0")
    assert problem in failed
    assert calls == []


@pytest.mark.parametrize("image", ["api", "runtime"])
def test_published_images_report_the_released_version(
    image: str, machine: ReleaseMachine, monkeypatch: pytest.MonkeyPatch
) -> None:
    failed, _ = machine.run_job(IMAGES_JOB, "v1.0.7", IMAGE=image)
    assert failed == ""
    context = {f"steps.bundle.outputs.{k}": v for k, v in machine.outputs().items()}
    lines = step_using(IMAGES_JOB, "docker/build-push-action")["build-args"].splitlines()
    args = dict(render(line, context).split("=", 1) for line in lines)
    version = image_build.reported_version(f"coreman-{image}", args, monkeypatch)
    assert version == f"1.0.7+{COMMIT[:12]}"
