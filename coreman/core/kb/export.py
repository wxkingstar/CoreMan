"""把平台保管的知识库导出成 Markdown，每天进规则备份仓库：在平台之外也有一份能读的。

扣下和隐藏的页不导出；清除过的内容不会再出现，但仓库的提交历史里还留着以前的样子。
"""

from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.kb import editions, pages, search

ROOT = "knowledge"


async def files(session: AsyncSession) -> dict[str, str] | None:
    """路径 → 正文；正本还在工作目录里时返回 None（那边已经在备份）。"""
    if await editions.source_of(session) != editions.PLATFORM:
        return None
    book = await editions.load(session, editions.LIVE)
    out: dict[str, str] = {}
    listed: list[str] = []
    for path, page in book.pages.items():
        rows = [row for row in book.on_page[page.id] if row.text]
        if page.visibility not in search.READABLE or not rows:
            continue
        out[f"{ROOT}/{path}.md"] = f"# {page.title}\n\n{pages.show(rows)}"
        listed.append(f"- [{page.title}]({path}.md)：{page.summary}")
    if out:
        out[f"{ROOT}/index.md"] = "\n".join(
            ["# 公司知识库", "", "CoreMan 每天自动导出，请勿手动修改。", "", *listed, ""]
        )
    return out
