"""个人助理每轮独立的技能包，只接受平台签发的清单。"""

from __future__ import annotations

import asyncio
import gzip
import hashlib
import io
import re
import shutil
import tarfile
import uuid
from dataclasses import dataclass
from pathlib import Path

import httpx

MAX_TOTAL = 50 * 1024 * 1024
MAX_PACKAGE = 10 * 1024 * 1024
MAX_ENTRIES = 2000
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,99}")


@dataclass(frozen=True)
class Skill:
    release_id: str
    name: str
    sha256: str
    size: int


def parse(raw: object) -> tuple[Skill, ...]:
    if (
        not isinstance(raw, dict)
        or raw.keys() != {"version", "skills"}
        or type(raw["version"]) is not int
        or raw["version"] != 1
        or not isinstance(raw["skills"], list)
        or len(raw["skills"]) > 64
    ):
        raise ValueError("assistant_extensions 无效")
    skills: list[Skill] = []
    total = 0
    for item in raw["skills"]:
        if not isinstance(item, dict) or item.keys() != {"name", "release_id", "sha256", "size"}:
            raise ValueError("技能清单无效")
        skill = Skill(**item)
        if (
            not isinstance(skill.release_id, str)
            or str(uuid.UUID(skill.release_id)) != skill.release_id
            or not isinstance(skill.name, str)
            or not NAME.fullmatch(skill.name)
            or not isinstance(skill.sha256, str)
            or not re.fullmatch(r"[0-9a-f]{64}", skill.sha256)
            or type(skill.size) is not int
            or not 0 < skill.size <= MAX_PACKAGE
            or any(
                s.name.lower() == skill.name.lower() or s.release_id == skill.release_id
                for s in skills
            )
        ):
            raise ValueError("技能清单无效")
        total += skill.size
        if total > MAX_TOTAL:
            raise ValueError("技能包过大")
        skills.append(skill)
    return tuple(skills)


def extract(root: Path, skill: Skill, data: bytes, remaining: int) -> int:
    """只向尚未启动沙箱的独占目录写文件；不用 tar 的权限、属主、链接。"""
    if len(data) != skill.size or hashlib.sha256(data).hexdigest() != skill.sha256:
        raise ValueError("技能包校验失败")
    # tar 元数据（包括长路径扩展）也要限制，且在写文件前核对 gzip 尾部。
    limit = remaining + MAX_ENTRIES * 2048 + tarfile.RECORDSIZE
    with gzip.GzipFile(fileobj=io.BytesIO(data)) as compressed:
        raw = compressed.read(limit + 1)
    if len(raw) > limit:
        raise ValueError("技能包过大")
    dest = root / skill.name
    dest.mkdir()
    seen: set[str] = set()
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:") as archive:
        for member in archive:
            parts = member.name.split("/")
            if (
                len(seen) >= MAX_ENTRIES
                or member.name in seen
                or len(parts) > 64
                or any(
                    p.lower()
                    in (
                        "",
                        ".",
                        "..",
                        ".git",
                        ".claude",
                        ".codex",
                        ".agents",
                        ".mcp.json",
                        "hooks",
                        "node_modules",
                    )
                    for p in parts
                )
                or (parts[-1].lower() == "skill.md" and member.name != "SKILL.md")
                or "\\" in member.name
                or member.type not in (tarfile.REGTYPE, tarfile.AREGTYPE, tarfile.DIRTYPE)
                or member.sparse is not None
                or not 0 <= member.size <= remaining
                or (member.isdir() and member.size)
            ):
                raise ValueError("技能包成员无效")
            seen.add(member.name)
            target = dest / member.name
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            remaining -= member.size
            target.parent.mkdir(parents=True, exist_ok=True)
            with archive.extractfile(member) as src, target.open("xb") as out:
                shutil.copyfileobj(src, out)
            target.chmod(0o700 if member.mode & 0o111 else 0o600)
    # 节点没有 YAML 依赖，只接受简单的 name 字段。平台在发布时解析完整清单。
    with (dest / "SKILL.md").open(encoding="utf-8") as manifest:
        head, sep, _ = manifest.read(65536).partition("\n---")
    names = re.findall(r"^name:[ \t]*(.+?)[ \t]*$", head, re.MULTILINE)
    if (
        not head.startswith("---\n")
        or not sep
        or len(names) != 1
        or not re.fullmatch(
            rf"""(['"]?){re.escape(skill.name)}\1(?:[ \t]+#.*)?""", names[0], re.IGNORECASE
        )
    ):
        raise ValueError("技能名称不匹配")
    return remaining


async def prepare(
    client: httpx.AsyncClient, transfer: str, skills: tuple[Skill, ...], root: Path
) -> None:
    remaining = MAX_TOTAL
    for skill in skills:
        path = f"/api/runtime/assistant-skills/{transfer}/{skill.release_id}"
        data = bytearray()
        async with client.stream("GET", path, headers={"Accept-Encoding": "identity"}) as response:
            if (
                response.status_code != 200
                or response.headers.get("Content-Encoding", "identity") != "identity"
            ):
                raise ValueError("技能包不可用")
            async for chunk in response.aiter_bytes():
                if len(data) + len(chunk) > skill.size:
                    raise ValueError("技能包过大")
                data.extend(chunk)
        remaining = await asyncio.to_thread(extract, root, skill, bytes(data), remaining)
