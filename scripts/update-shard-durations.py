"""按 JUnit 报告重写 tests/shard_durations.json：每个测试文件的总耗时，`pytest --shard` 按它分份。

CI 的每个 Python 测试分片都把 JUnit 报告传成 artifact（pytest-junit-*），取一次 main 上的全部分片：

    gh run download <run-id> -p 'pytest-junit-*' -D /tmp/junit
    uv run python scripts/update-shard-durations.py /tmp/junit/*/junit.xml

耗时表只影响各份是否均衡；新增的测试文件按中位数估，不更新也照样跑到。
"""

from __future__ import annotations

import json
import sys
import xml.etree.ElementTree as ET
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TARGET = ROOT / "tests" / "shard_durations.json"


def test_file(classname: str) -> str | None:
    """`tests.api.test_x.TestY` → `tests/api/test_x.py`：从后往前去掉类名，直到对上一个文件。"""
    parts = classname.split(".")
    while parts:
        path = Path(*parts).with_suffix(".py")
        if (ROOT / path).is_file():
            return path.as_posix()
        parts.pop()
    return None


def main(reports: list[str]) -> int:
    if not reports:
        print(__doc__, file=sys.stderr)
        return 2
    totals: dict[str, float] = defaultdict(float)
    for report in reports:
        for case in ET.parse(report).iter("testcase"):
            name = test_file(case.get("classname", ""))
            if name is not None:
                totals[name] += float(case.get("time", "0"))
    data = {name: round(seconds, 1) for name, seconds in sorted(totals.items())}
    TARGET.write_text(json.dumps(data, ensure_ascii=False, indent=0) + "\n", encoding="utf-8")
    print(f"{len(data)} 个文件，合计 {sum(data.values()):.0f} 秒 → {TARGET.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
