"""表格数值列（number / money / percent）的文字写法。卡片与 Markdown 降级共用，免得两边对不上。"""

from __future__ import annotations

import math
import re
from collections.abc import Sequence
from typing import Any

from coreman.core.richtext.schema import TableColumn

NUMERIC_COLUMNS = frozenset({"number", "money", "percent"})
# 比例列里允许的最大值：毛利率、完成率偶尔超过 100%，再大就更像已经写成百分数。与进度图的界线一致。
_MAX_RATIO = 1.5


def cell_number(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return None if isinstance(value, float) and not math.isfinite(value) else float(value)
    if isinstance(value, str):
        text = re.sub(r"[,\s，]", "", value)
        try:
            number = float(text)
        except ValueError:
            return None
        return number if math.isfinite(number) else None
    return None


def money_symbol(column: TableColumn) -> str:
    return column.prefix or "$"


def _is_ratio(numbers: Sequence[float]) -> bool:
    """这一列写的是比例（0.25）还是百分数（25）。整列同一口径，只看认得出的数字。

    有不超过 1 的数、且最大不过 1.5 才算比例；全是 1.2、1.4 这样的数看不出是比例，按百分数。
    """
    sizes = [abs(n) for n in numbers if n]
    return bool(sizes) and min(sizes) <= 1 and max(sizes) <= _MAX_RATIO


def format_numeric_column(column: TableColumn, values: Sequence[Any]) -> list[str | None]:
    """一列每格的文字。不是数字的格子（空值、「-」「暂无」）给 None，由调用方按原文显示。"""
    decimals = column.decimals
    if column.type == "percent":
        ratio = _is_ratio([n for v in values if (n := cell_number(v)) is not None])
        places = 1 if decimals is None else decimals
        out: list[str | None] = []
        for v in values:
            n = cell_number(v)
            if n is not None:
                n = n * 100 if ratio else n
            elif isinstance(v, str):
                n = cell_number(v.replace("%", ""))  # 自带百分号的已经是百分数
            out.append(None if n is None else f"{n:.{places}f}%")
        return out

    symbol = money_symbol(column) if column.type == "money" else ""
    if decimals is None and column.type == "money":
        decimals = 2
    return [None if (n := cell_number(v)) is None else _amount(n, symbol, decimals) for v in values]


def _amount(number: float, symbol: str, decimals: int | None) -> str:
    if decimals is not None:
        number = round(number, decimals)
        text = f"{abs(number):,.{decimals}f}"
    else:
        text = f"{int(abs(number)) if number.is_integer() else abs(number):,}"
    return f"{'-' if number < 0 else ''}{symbol}{text}"
