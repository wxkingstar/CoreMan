"""示例配置里的每个名字程序或部署编排都认：不认识的名字会被忽略，照填了也不生效、没有提示。"""

from __future__ import annotations

import re
from pathlib import Path

from coreman.core.config import Settings

ROOT = Path(__file__).resolve().parents[2]
# 含注释掉的可选项。
_NAME = re.compile(r"^(?:#\s*)?([A-Z][A-Z0-9_]*)=", re.M)
# 编排文件里的 ${NAME} 和 ${NAME:-默认值}。
_COMPOSE = re.compile(r"\$\{([A-Z][A-Z0-9_]*)")
# 不经 Settings、用到时直接读环境变量的。
_DIRECT = re.compile(r"""(?:getenv\(|environ\[|environ\.get\()\s*["']([A-Z][A-Z0-9_]*)["']""")


def _settings_names() -> set[str]:
    return {(field.alias or name).upper() for name, field in Settings.model_fields.items()}


def test_every_name_in_the_example_is_understood() -> None:
    names = _NAME.findall((ROOT / ".env.example").read_text(encoding="utf-8"))
    # 几类来源、含注释掉的，都真的读到了。
    assert {"SESSION_SECRET", "S3_ADDRESSING", "PRIVATE_MCP_BOT_ID"} <= set(names)
    compose = (ROOT / "deploy" / "docker-compose.yml").read_text(encoding="utf-8")
    known = _settings_names() | set(_COMPOSE.findall(compose))
    for source in (ROOT / "coreman").rglob("*.py"):
        known |= set(_DIRECT.findall(source.read_text(encoding="utf-8")))
    assert [name for name in names if name not in known] == []


def test_required_settings_are_in_the_example() -> None:
    """没有默认值的配置，示例里得有：照抄示例填好就能启动。"""
    text = (ROOT / ".env.example").read_text(encoding="utf-8")
    given = set(re.findall(r"^([A-Z][A-Z0-9_]*)=", text, re.M))
    required = {
        (field.alias or name).upper()
        for name, field in Settings.model_fields.items()
        if field.is_required()
    }
    assert required and required <= given
