"""金额处理：对外是"元"，内部一律整数分。

规则（与 AGENTS.md 一致）：

- 入库、运算、比较只用 int 分，禁止 float。
- 只接受小数点后两位以内；超过两位直接报错，不静默四舍五入。
- 分录金额必须为正；借贷方向由分录的 direction 表达，不用负数金额表达方向。
- 带符号解析只用于少数场景（如报表差额），业务入账前必须再校验正数。
"""

from __future__ import annotations

import re
from decimal import Decimal

MAX_CENTS = 100_000_000_000_00  # 1000 亿元，拦截手误输入的天文数字

_CLEAN = re.compile(r"[,\s¥￥]")
_AMOUNT = re.compile(r"^(?P<sign>[+-]?)(?P<whole>\d{1,15})(?:\.(?P<frac>\d{1,2}))?$")


class MoneyError(ValueError):
    """金额格式或范围不合法。"""


def parse_yuan(value: str | int | Decimal) -> int:
    """把"元"解析成整数分。int 输入按"元"解释（100 -> 10000）。"""
    if isinstance(value, bool):
        raise MoneyError("金额不能是布尔值")
    if isinstance(value, int):
        cents = value * 100
    else:
        text = format(value, "f") if isinstance(value, Decimal) else str(value)
        text = _CLEAN.sub("", text.strip())
        if not text:
            raise MoneyError("金额为空")
        match = _AMOUNT.match(text)
        if match is None:
            raise MoneyError(f"金额格式不合法：{value!r}")
        sign = -1 if match.group("sign") == "-" else 1
        whole = int(match.group("whole"))
        frac = int((match.group("frac") or "").ljust(2, "0") or "0")
        cents = sign * (whole * 100 + frac)
    if abs(cents) > MAX_CENTS:
        raise MoneyError(f"金额超出允许范围：{value!r}")
    return cents


def require_positive(cents: int, field: str = "金额") -> int:
    """业务金额必须为正整数分。"""
    if not isinstance(cents, int) or isinstance(cents, bool):
        raise MoneyError(f"{field}必须是整数分")
    if cents <= 0:
        raise MoneyError(f"{field}必须大于零")
    if cents > MAX_CENTS:
        raise MoneyError(f"{field}超出允许范围")
    return cents


def format_cents(cents: int, *, thousands: bool = True) -> str:
    """整数分格式化成元，默认带千分位与两位小数。"""
    if not isinstance(cents, int) or isinstance(cents, bool):
        raise MoneyError("格式化的金额必须是整数分")
    sign = "-" if cents < 0 else ""
    whole, frac = divmod(abs(cents), 100)
    whole_text = f"{whole:,}" if thousands else str(whole)
    return f"{sign}{whole_text}.{frac:02d}"
