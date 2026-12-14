"""What a write's confirmation card shows of its request: one row per value the request sets.

Nested objects are opened down to their last level (`filter_config.visual_filter.enabled`), so a
row never holds a JSON object cut in the middle. A row is named by the business system's own API
description of that field when it has one (`可视化筛选 · 启用`), else by its path. The value after
comes from the staged request itself; the value before is what the AI read, matched by path.
"""

from __future__ import annotations

import json
import re
from typing import Any

from coreman.core.systems_catalog import uploads

# Deeper levels are shown as one value.
DEPTH_MAX = 6
LABEL_MAX = 16
# A row's value is cut to this many characters.
VALUE_MAX = 80
# Where an API description's first phrase ends.
_CUT = re.compile(r"[。；;，,：:（(\n]")


def flatten(value: Any, prefix: str = "", depth: int = 0) -> list[tuple[str, Any]]:
    """(dotted path, value) of every last-level value: objects are opened, lists are not."""
    if isinstance(value, dict) and value and depth < DEPTH_MAX:
        out: list[tuple[str, Any]] = []
        for key, sub in value.items():
            out += flatten(sub, f"{prefix}.{key}" if prefix else str(key), depth + 1)
        return out
    return [(prefix, value)]


def short(description: Any) -> str:
    """A field's name from its API description: the first phrase, at most `LABEL_MAX` long."""
    if not isinstance(description, str):
        return ""
    text = _CUT.split(description.strip(), maxsplit=1)[0].strip()
    return text[:LABEL_MAX]


def _walk(schema: Any, prefix: str, out: dict[str, str], depth: int) -> None:
    if not isinstance(schema, dict) or depth >= DEPTH_MAX:
        return
    properties = schema.get("properties")
    if not isinstance(properties, dict):
        return
    for name, sub in properties.items():
        path = f"{prefix}.{name}" if prefix else name
        if isinstance(sub, dict) and (label := short(sub.get("description"))):
            out[path] = label
        _walk(sub, path, out, depth + 1)


def labels(op: dict[str, Any], paths: set[str]) -> dict[str, str]:
    """Names from the operation's API description, for `paths` and the objects above them."""
    detail = op.get("detail") or {}
    found: dict[str, str] = {}
    for param in detail.get("parameters") or []:
        if isinstance(param, dict) and param.get("in") == "query":
            if label := short(param.get("description")):
                found[str(param.get("name"))] = label
    _walk((detail.get("body") or {}).get("schema"), "", found, 0)
    wanted = {".".join(p.split(".")[: n + 1]) for p in paths for n in range(p.count(".") + 1)}
    return {path: label for path, label in found.items() if path in wanted}


def name(path: str, names: dict[str, str]) -> str:
    """`可视化筛选 · 启用` when every level has a name, the levels' keys where they have none,
    and the path as is when none has."""
    parts = path.split(".")
    prefixes = [".".join(parts[: n + 1]) for n in range(len(parts))]
    if not any(p in names for p in prefixes):
        return path
    return " · ".join(names.get(p, part) for p, part in zip(prefixes, parts, strict=True))


def show(value: Any, limit: int = VALUE_MAX) -> str:
    """A value in a row: strings as they are, lists by their length, the rest as JSON."""
    from coreman.core.systems_catalog.confirm import _plain

    if isinstance(value, list):
        if not value:
            return "（空列表）"
        text = json.dumps(value, ensure_ascii=False, default=str)
        return _plain(f"{len(value)} 项：{text}", limit)
    if value == {}:
        return "（空）"
    if isinstance(value, str):
        return _plain(value, limit) if value else "（空字符串）"
    return _plain(value, limit)


def fields(item: dict[str, Any]) -> list[tuple[str, Any]]:
    """What the request sets: its query, then its body, opened to the last level. Uploaded
    files are left out: the card lists them by name and size."""
    out = flatten(item.get("query") or {}) if item.get("query") else []
    body = item.get("body")
    files = {file["field"] for file in item.get("files") or []}
    if files and uploads.is_ref(body):
        return out
    if isinstance(body, dict):
        body = {key: value for key, value in body.items() if key not in files}
        out += flatten(body) if body else []
    elif body is not None:
        out.append(("请求体", body))
    return out


def befores(item: dict[str, Any]) -> dict[str, Any]:
    """The values before, by path: a batch line's `before`, and the AI's changes that name the
    field they are about (`key`, or `field` when it is the path itself)."""
    out = dict(flatten(item.get("before") or {})) if item.get("before") else {}
    for change in (item.get("note") or {}).get("changes") or []:
        key = change.get("key") or change.get("field")
        if key and change.get("before") is not None:
            out.setdefault(str(key), change["before"])
    return out


def rows(item: dict[str, Any], names: dict[str, str]) -> list[tuple[str, str, str]]:
    """(name, before, after) of every value the request sets; before is "—" when not given."""
    before = befores(item)
    return [
        (name(path, names), show(before[path]) if path in before else "—", show(value))
        for path, value in fields(item)
    ]


def unmatched(item: dict[str, Any]) -> list[dict[str, Any]]:
    """The AI's changes that name no field of the request: shown apart, as its own words."""
    paths = {path for path, _ in fields(item)}
    return [
        change
        for change in (item.get("note") or {}).get("changes") or []
        if (change.get("key") or change.get("field")) not in paths
    ]


def line(row: tuple[str, str, str]) -> str:
    label, before, after = row
    return f"{label}：{after}" if before == "—" else f"{label}：{before} → {after}"


def table(rows_: list[tuple[str, str, str]]) -> dict[str, Any]:
    """A field | before | after table; plain text cells, every row on one page."""
    columns = [("field", "字段"), ("before", "原值"), ("after", "新值")]
    return {
        "tag": "table",
        "page_size": max(1, len(rows_)),
        "row_height": "auto",
        "header_style": {
            "background_style": "grey",
            "text_color": "grey",
            "bold": True,
            "text_size": "normal",
        },
        "columns": [
            {"name": key, "display_name": title, "data_type": "text"} for key, title in columns
        ],
        "rows": [
            {"field": label, "before": before, "after": after} for label, before, after in rows_
        ],
    }
