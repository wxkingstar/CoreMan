"""PR 标题、分支名里的任务编号怎么认。"""

from __future__ import annotations

import pytest

from coreman.core.work_tasks import local_dev


@pytest.mark.parametrize(
    ("texts", "codes"),
    [
        (("修复返回（T-123）", "main-fix"), ["T-123"]),
        (("修复", "feat/t123-t456-back"), ["T-123", "T-456"]),
        (("T-123 T-7：两件一起", "t-123"), ["T-123", "T-7"]),
        # 子任务的编号认到它自己，关联时再找整件事。
        (("T-123-2 改页面", None), ["T-123"]),
        # 不带横线的两位以内、夹在别的词里的不算。
        (("at-123 t5 const123 v1.2", "fix/part123"), []),
        ((None, ""), []),
    ],
)
def test_codes_in_titles_and_branches(texts, codes):
    assert local_dev.codes_in(*texts) == codes
