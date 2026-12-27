"""技能仓库里的插件清单：写坏的整份拒绝并说明原因，不把错的登记进目录；刚好到上限的照常读。"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from coreman.core.knowledge.catalog_sync import read_catalog

MCP = {"type": "http", "url": "https://mcp.example.com/mcp"}
LIMIT = 256 * 1024


@pytest.fixture
def root(tmp_path: Path) -> Path:
    """仓库放在子目录里：旁边的位置就是「仓库之外」。"""
    path = tmp_path / "repo"
    path.mkdir()
    return path


def write(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding="utf-8")


def marketplace(root: Path, *entries: Any) -> Path:
    path = root / ".claude-plugin/marketplace.json"
    write(path, {"plugins": list(entries)})
    return path


def plugin(root: Path, directory: str, **values: Any) -> Path:
    path = root / "plugins" / directory / ".claude-plugin/plugin.json"
    write(path, {"name": directory, "description": "demo", "version": "1.0"} | values)
    return path


def entry(directory: str, **values: Any) -> dict[str, Any]:
    return {"name": directory, "source": f"./plugins/{directory}"} | values


def pad(path: Path, size: int) -> None:
    """用空白把 JSON 文件补到 `size` 字节，内容不变。"""
    path.write_bytes(path.read_bytes().ljust(size))


def outside_link(root: Path) -> None:
    write(root.parent / "elsewhere.json", {"name": "query", "description": "不在仓库里"})
    path = plugin(root, "query")
    path.unlink()
    path.symlink_to(root.parent / "elsewhere.json")


def outside_mcp(root: Path) -> None:
    write(root.parent / "elsewhere.json", {"mcpServers": {"a": MCP}})
    plugin(root, "query")
    (root / "plugins/query/.mcp.json").symlink_to(root.parent / "elsewhere.json")


def same_name(root: Path) -> None:
    plugin(root, "query", description="前一个")
    plugin(root, "again", name="query", description="后一个")
    # 清单条目不写名称时，只有读到插件自己的名称才看得出重复。
    marketplace(root, entry("query"), {"source": "./plugins/again"})


def too_big(root: Path) -> None:
    pad(plugin(root, "query"), LIMIT + 1)


def too_many(root: Path) -> None:
    names = [f"p{n}" for n in range(501)]
    for name in names:
        plugin(root, name)
    marketplace(root, *(entry(name) for name in names))


def not_a_list(root: Path) -> None:
    write(root / ".claude-plugin/marketplace.json", {"plugins": {"query": "./plugins/query"}})


def not_an_object(root: Path) -> None:
    write(root / ".claude-plugin/marketplace.json", [entry("query")])


def fields(**values: Any) -> Callable[[Path], None]:
    def change(root: Path) -> None:
        plugin(root, "query", **values)

    return change


def listed(*entries: Any) -> Callable[[Path], None]:
    def change(root: Path) -> None:
        marketplace(root, *entries)

    return change


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        pytest.param(outside_link, "清单路径越界或文件不存在", id="plugin-outside"),
        pytest.param(outside_mcp, "清单路径越界或文件不存在", id="mcp-outside"),
        pytest.param(
            listed(entry("query"), entry("missing")),
            "清单路径越界或文件不存在",
            id="plugin-missing",
        ),
        pytest.param(too_big, "清单超过 256 KiB", id="too-big"),
        pytest.param(not_an_object, "清单必须为对象", id="not-an-object"),
        pytest.param(not_a_list, "插件清单无效或超过 500 项", id="not-a-list"),
        pytest.param(too_many, "插件清单无效或超过 500 项", id="too-many"),
        pytest.param(listed("./plugins/query"), "目前仅支持仓库内插件目录", id="plain-text"),
        pytest.param(
            listed(entry("query", source={"source": "github", "repo": "example/query"})),
            "目前仅支持仓库内插件目录",
            id="remote-source",
        ),
        pytest.param(
            listed(entry("query", source="/plugins/query")), "插件目录不能越界", id="absolute"
        ),
        pytest.param(same_name, "插件名称重复或与清单不一致", id="same-name"),
        pytest.param(
            listed(entry("query", name="other")), "插件名称重复或与清单不一致", id="other-name"
        ),
        pytest.param(fields(description="字" * 4_001), "插件描述无效或过长", id="long-text"),
        pytest.param(fields(description=["demo"]), "插件描述无效或过长", id="text-type"),
        pytest.param(fields(version="1" * 101), "插件版本无效", id="long-version"),
        pytest.param(fields(version=2), "插件版本无效", id="version-type"),
        pytest.param(
            fields(mcpServers="../again/mcp.json"), "MCP 配置路径不能越界", id="mcp-escape"
        ),
        pytest.param(
            fields(mcpServers={"a": MCP, "b": MCP}), "一个插件只能声明一个 MCP 服务", id="mcp-two"
        ),
        pytest.param(fields(mcpServers=[MCP]), "mcpServers 必须为对象", id="mcp-list"),
        pytest.param(fields(mcpServers={"a": "npx demo"}), "MCP 配置必须为对象", id="mcp-text"),
    ],
)
def test_broken_manifest_is_refused_with_its_reason(
    root: Path, change: Callable[[Path], None], reason: str
) -> None:
    marketplace(root, entry("query"))
    plugin(root, "query")
    write(root / "plugins/again/mcp.json", {"a": MCP})
    assert [item["name"] for item in read_catalog(root)] == ["query"]
    change(root)
    with pytest.raises(ValueError, match=reason):
        read_catalog(root)


def test_manifest_right_at_the_limits_is_read(root: Path) -> None:
    names = [f"p{n}" for n in range(500)]
    for name in names:
        plugin(root, name)
    edge = plugin(root, names[0], description="字" * 4_000, version="1" * 100)
    pad(edge, LIMIT)
    # 仓库里面的软链照常跟；不写名称和版本的插件也收。
    shared = root / "shared/plugin.json"
    write(shared, {"name": names[1], "mcpServers": {"a": MCP}})
    linked = root / "plugins" / names[1] / ".claude-plugin/plugin.json"
    linked.unlink()
    linked.symlink_to(shared)
    marketplace(root, *({"source": f"./plugins/{name}"} for name in names))
    found = read_catalog(root)
    assert [item["name"] for item in found] == names
    assert found[0]["description"] == "字" * 4_000 and found[0]["version"] == "1" * 100
    assert found[1] == {"name": names[1], "description": "", "version": None, "mcp_config": MCP}
