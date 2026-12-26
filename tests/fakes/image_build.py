"""照 Dockerfile 推出镜像里有什么文件、什么环境变量，不真的构建镜像。

只认 deploy/ 下两个 Dockerfile 用到的写法；真正的构建要联网下载依赖，放不进单元测试。
"""

from __future__ import annotations

import fnmatch
import functools
import os
import posixpath
import re
import runpy
import shutil
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

import pytest

ROOT = Path(__file__).resolve().parents[2]
IMAGES = {
    "coreman-api": ROOT / "deploy" / "Dockerfile.api",
    "coreman-runtime": ROOT / "deploy" / "Dockerfile.runtime",
}


@dataclass
class Stage:
    name: str
    steps: list[tuple[str, str]] = field(default_factory=list)

    def of(self, instruction: str) -> list[str]:
        return [rest for name, rest in self.steps if name == instruction]

    @property
    def workdir(self) -> str:
        return self.of("WORKDIR")[-1]


def stages(image: str) -> list[Stage]:
    text = IMAGES[image].read_text(encoding="utf-8")
    lines = [line for line in text.splitlines() if line.strip() and not line.startswith("#")]
    found: list[Stage] = []
    for line in "\n".join(lines).replace("\\\n", " ").splitlines():
        instruction, rest = line.split(None, 1)
        if instruction == "FROM":
            name = re.search(r" AS (\S+)$", rest)
            found.append(Stage(name.group(1) if name else ""))
        found[-1].steps.append((instruction, rest))
    return found


def environment(image: str, build_args: dict[str, str]) -> dict[str, str]:
    """容器启动时的环境变量：构建参数只有在最后一个阶段用 ARG 声明过才取得到。"""
    known: dict[str, str] = {}
    env: dict[str, str] = {}
    for instruction, rest in stages(image)[-1].steps:
        if instruction == "ARG":
            name, _, default = rest.partition("=")
            known[name] = build_args.get(name, default)
        elif instruction == "ENV":
            values = {**known, **env}
            for pair in rest.split():
                name, _, value = pair.partition("=")
                env[name] = re.sub(r"\$\{(\w+)\}", lambda m, v=values: v.get(m[1], ""), value)
    return env


def reported_version(
    image: str, build_args: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> str:
    """用这些构建参数做出来的镜像，健康检查和实例列表里显示的版本号。"""
    env = environment(image, build_args)
    for name in ("COREMAN_BUILD_VERSION", "COREMAN_BUILD_REVISION"):
        monkeypatch.setenv(name, env.get(name, ""))
    version: str = runpy.run_path(str(ROOT / "coreman" / "__init__.py"))["__version__"]
    return version


@functools.cache
def _ignore_patterns() -> list[str]:
    lines = (ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
    patterns = [line.strip().rstrip("/") for line in lines]
    return [pattern for pattern in patterns if pattern and not pattern.startswith("#")]


def _ignored(path: str) -> bool:
    """path 会不会被 .dockerignore 挡在构建上下文外面。"""
    parts = PurePosixPath(path).parts
    prefixes = ["/".join(parts[: i + 1]) for i in range(len(parts))]
    for pattern in _ignore_patterns():
        anywhere = pattern.startswith("**/")
        if any(
            fnmatch.fnmatchcase(p, pattern.removeprefix("**/"))
            for p in (parts if anywhere else prefixes)
        ):
            return True
    return False


def copied(stage: Stage) -> list[str]:
    """这个阶段从仓库里拷的路径（不含从别的阶段、别的镜像拿的）。"""
    return [
        word.rstrip("/")
        for rest in stage.of("COPY")
        if "--from=" not in rest
        for word in rest.split()[:-1]
        if not word.startswith("--")
    ]


GENERATED = {"node_modules", "dist", "bin", "__pycache__"}  # 构建产物，本来就不该进上下文


def missing_from_context(name: str) -> list[str]:
    """要拷的路径里，有哪些文件不存在或被 .dockerignore 挡住：挡住的不报错，镜像里悄悄少一块。"""
    source = ROOT / name
    if not source.exists() or _ignored(name):
        return [name]
    missing = []
    for folder, folders, files in os.walk(source):
        folders[:] = [f for f in folders if f not in GENERATED and not f.startswith(".")]
        paths = [(Path(folder) / file).relative_to(ROOT).as_posix() for file in files]
        missing += [path for path in paths if _ignored(path)]
    return missing


def _produced(stage: Stage) -> str:
    """前面的构建阶段把产物放在哪个目录。"""
    commands = " ".join(stage.of("RUN"))
    if output := re.search(r"runtime_daemon/build\.py --output (\S+)", commands):
        return output.group(1)
    assert "npm run build" in commands, f"不认识的构建阶段：{stage.name}"
    return posixpath.join(stage.workdir, "dist")


def lay_out(image: str, target: Path, built: dict[str, Path]) -> Path:
    """按 COPY 指令把文件摆进 target（当作镜像的根目录），返回工作目录对应的位置。

    built 是各构建阶段的产物，按阶段名给一个现成的目录。
    """
    *earlier, final = stages(image)
    sources = {stage.name: stage for stage in earlier}
    for rest in final.of("COPY"):
        flags = [word for word in rest.split() if word.startswith("--")]
        *names, dest = [word for word in rest.split() if not word.startswith("--")]
        origin = next((f.removeprefix("--from=") for f in flags if f.startswith("--from=")), None)
        if origin is not None and origin not in sources:
            continue  # 从别的镜像里拿的工具
        inside = target / posixpath.join(final.workdir, dest).lstrip("/")
        for name in names:
            if origin is None:
                source = ROOT / name
                assert source.exists() and not _ignored(name), f"构建上下文里没有 {name}"
            else:
                assert name == _produced(sources[origin]), f"{origin} 阶段的产物不在 {name}"
                source = built[origin]
            to = inside / source.name if dest.endswith("/") and source.is_file() else inside
            to.parent.mkdir(parents=True, exist_ok=True)
            if source.is_dir():
                to.symlink_to(source, target_is_directory=True)
            else:
                shutil.copyfile(source, to)
    return target / final.workdir.lstrip("/")
