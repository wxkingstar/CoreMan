"""Wiki 页面拆成句：不丢条目编号、能原样拼回去、状态和说明取得对。"""

from __future__ import annotations

from coreman.core.kb import pages, wiki

ORDERS = """# 订单系统

「（待确认）」表示任务或群聊里提到过，未必已经上线。

负责订单查询（规则文档 订单助手，K-1）。
第二行还是同一段（K-2）。

## 归属
- 由[订单助手](../bots/alpha.md)负责（名录，K-3）；退款也归它（T-1，K-4）
  折行写的后半截（K-5）
  - 下一级（K-6）
- （待确认）能导出报表（群聊 2026-12-01，K-7）

| 场景 | 找谁 |
| --- | --- |
| 退款 | 订单助手（K-8） |

### 发布门禁（T-2，K-9）
1. 先评审（K-10）

```
- K-11 代码块里的不是列表
```

## 已变更
- 2026-12-02 前归运营（K-12）
### 更早
- 归财务（K-13）
"""


def test_a_page_is_split_without_losing_anything() -> None:
    page = pages.parse("systems/orders", ORDERS)

    assert (page.title, page.topic) == ("订单系统", "systems")
    cites = [sorted(s.cites) for s in page.statements]
    assert cites == [[], [1, 2], [3, 4, 5], [6], [7], [8], [9], [10], [11], [12], [13]]
    assert [s.status for s in page.statements] == (
        ["current"] * 4 + ["unconfirmed"] + ["current"] * 4 + ["superseded"] * 2
    )
    assert page.statements[7].section == "## 归属\n### 发布门禁（T-2，K-9）"
    # 拼回去和原文逐行一致（空行除外），一级标题单独存。
    lines = [line for line in ORDERS.splitlines() if line.strip()]
    text = pages.render([(s.section, s.text) for s in page.statements])
    assert [line for line in text.splitlines() if line.strip()] == lines[1:]


def test_tree_skips_logs_and_takes_summaries_from_the_index() -> None:
    found = pages.parse_tree(
        {
            "AGENTS.md": "# 人写的",
            "docs/index.md": "- [订单](systems/orders.md) — 查订单归属时读（名录，K-1）\n",
            "docs/index-场景.md": "- [退款](./playbooks/refund.md#a)：怎么退\n",
            "docs/log.md": "- K-1",
            "docs/log-归档-1.md": "- K-2",
            "docs/systems/orders.md": "# 订单\n负责订单（K-1）\n",
            "docs/playbooks/refund.md": "# 退款\n原路退（K-2）\n",
            "docs/roles-运营.md": "没有标题，见[订单](systems/orders.md)（名录，K-3）\n",
            "docs/systems/orders-已变更.md": "# 旧\n- 以前的说法（K-4）\n",
            "docs/notes.txt": "不是页面",
        }
    )
    assert {page.path: page.summary for page in found} == {
        "playbooks/refund": "怎么退",
        "roles-运营": "没有标题，见订单",
        "systems/orders": "查订单归属时读",
        "systems/orders-已变更": "",
    }
    by_path = {page.path: page for page in found}
    assert by_path["roles-运营"].title == "roles-运营" and by_path["roles-运营"].topic == "roles"
    assert by_path["systems/orders-已变更"].statements[0].status == "superseded"


def test_real_looking_ids_survive_parsing() -> None:
    page = pages.parse("a", ORDERS)
    assert set().union(*(s.cites for s in page.statements)) == wiki.cited({"a": ORDERS})


def test_sensitive_words_match_whole_english_words() -> None:
    words = ("hr", "财务")
    assert pages.words_in("Chrome 与 three", words) == []
    assert pages.words_in("HR 与财务口径", words) == ["hr", "财务"]
