"""文档站内的链接都跳得到：页面存在，锚点对得上那一页的某个标题。"""

from __future__ import annotations

import html
import re
from pathlib import Path
from urllib.parse import unquote

import pytest

from coreman import docs_site

ROOT = Path(__file__).resolve().parents[2]
BASE = "https://coreman.example.com"
_HREF = re.compile(r'<a [^>]*?href="([^"]*)"')
_SCRIPT = re.compile(r"<script\b.*?</script>", re.S)
_ID = re.compile(r'<h[1-6] id="([^"]*)"')
# 管理台源码里写死的文档地址。
_CONSOLE = re.compile(r"""["'`](/docs(?:[/#?][^"'`\s]*)?)["'`]""")


@pytest.fixture(scope="module")
def site() -> docs_site.DocsSite:
    return docs_site.DocsSite(BASE)


def _missing(site: docs_site.DocsSite, page: str, link: str) -> str:
    """站内链接跳不到时写明为什么；外站的、跳得到的返回空。"""
    target = unquote(html.unescape(link)).removeprefix(BASE)
    if re.match(r"[a-z]+:", target):
        return ""
    path, _, anchor = target.partition("#")
    if path and path != "/docs" and not path.startswith("/docs/"):
        # 管理台页面、公开说明的旧地址；相对地址都该在渲染时改写成 /docs/ 了。
        return "" if path.startswith("/") else f"{page}: {link} 没有这个页面"
    slug = page if not path else path.removeprefix("/docs").strip("/").removesuffix(".md")
    slug = slug or "index"
    if slug in ("llms.txt", "llms-full.txt"):
        return ""
    if slug not in site.pages:
        return f"{page}: {link} 没有这个页面"
    anchors = {html.unescape(found) for found in _ID.findall(site.pages[slug].body)}
    return f"{page}: {link} 没有这一节" if anchor and anchor not in anchors else ""


def test_links_inside_the_docs_resolve(site: docs_site.DocsSite) -> None:
    links = [
        (slug, link)
        for slug in site.pages
        for link in _HREF.findall(_SCRIPT.sub("", site.html(slug)))
    ]
    # 真的收集到了跨页、带锚点的，不是一个链接都没认出来。
    bodies = [link for slug in site.pages for link in _HREF.findall(site.pages[slug].body)]
    assert any(link.startswith("/docs/") for link in bodies)
    assert any(link.startswith("#") for link in bodies)
    assert [found for slug, link in links if (found := _missing(site, slug, link))] == []


def test_links_from_the_console_to_the_docs_resolve(site: docs_site.DocsSite) -> None:
    links = [
        (path.name, link)
        for path in sorted((ROOT / "web" / "src").rglob("*"))
        if path.suffix in (".vue", ".ts")
        for link in _CONSOLE.findall(path.read_text(encoding="utf-8"))
    ]
    assert any("#" in link for _, link in links)
    assert [found for name, link in links if (found := _missing(site, name, link))] == []
