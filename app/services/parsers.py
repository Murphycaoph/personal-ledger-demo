"""账单解析器：首批支持「一种银行 CSV」和「一种信用卡 CSV」。

由于还没有真实样本，格式先按合成模板固定（见 docs/IMPORT_FORMATS.md）：

银行 CSV 列：交易日期、交易时间、交易类型、交易对手、交易摘要、收入、支出、余额、交易流水号
- 收入非空 = 流入（正）；支出非空 = 流出（负）；两者都空的行跳过（表尾合计等）

信用卡 CSV 列：交易日、入账日、交易描述、金额、收支方向、流水号
- 收支方向：支出/消费/取现 = 负；还款/退款/存入 = 正

金额支持 ¥、千分位；日期支持 YYYY-MM-DD、YYYY/MM/DD、YYYYMMDD。
解析失败要带行号和具体原因，整份文件不落库。
"""

from __future__ import annotations

import csv
import io
from dataclasses import dataclass, field
from datetime import date, datetime

from .errors import ValidationError
from ..money import MoneyError, parse_yuan


@dataclass(frozen=True)
class RawRow:
    transaction_date: date
    signed_minor: int
    external_id: str | None = None
    posting_date: date | None = None
    counterparty: str | None = None
    memo: str | None = None
    raw: dict | None = None

ENCODINGS = ("utf-8-sig", "gbk")
DATE_FORMATS = ("%Y-%m-%d", "%Y/%m/%d", "%Y%m%d")

BANK_COLUMNS = (
    "交易日期",
    "交易时间",
    "交易类型",
    "交易对手",
    "交易摘要",
    "收入",
    "支出",
    "余额",
    "交易流水号",
)
CREDIT_COLUMNS = ("交易日", "入账日", "交易描述", "金额", "收支方向", "流水号")

CREDIT_NEGATIVE = {"支出", "消费", "取现", "消费支出"}
CREDIT_POSITIVE = {"还款", "退款", "存入", "还款入账"}


@dataclass(frozen=True)
class ParseResult:
    source_kind: str
    rows: list[RawRow] = field(default_factory=list)
    skipped: int = 0


def parse_statement(data: bytes, source_kind: str) -> ParseResult:
    if source_kind == "bank":
        return _parse_bank(data)
    if source_kind == "credit":
        return _parse_credit(data)
    raise ValidationError(f"不支持的账单类型：{source_kind}")


def _decode(data: bytes) -> str:
    for encoding in ENCODINGS:
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise ValidationError("文件编码无法识别（支持 UTF-8 与 GBK）")


def _reader(data: bytes, required: tuple[str, ...]):
    text = _decode(data)
    reader = csv.DictReader(io.StringIO(text))
    headers = [name.strip() for name in (reader.fieldnames or [])]
    missing = [name for name in required if name not in headers]
    if missing:
        raise ValidationError("账单缺少列：" + "、".join(missing))
    reader.fieldnames = headers
    return reader


def _parse_date(text: str, line_no: int) -> date:
    value = text.strip()
    for fmt in DATE_FORMATS:
        try:
            return datetime.strptime(value, fmt).date()
        except ValueError:
            continue
    raise ValidationError(f"第 {line_no} 行日期无法识别：{value!r}")


def _parse_amount(text: str | None, line_no: int, field_name: str) -> int:
    value = (text or "").strip()
    if not value:
        return 0
    try:
        return parse_yuan(value)
    except MoneyError as exc:
        raise ValidationError(f"第 {line_no} 行{field_name}无法识别：{value!r}") from exc


def _parse_bank(data: bytes) -> ParseResult:
    rows: list[RawRow] = []
    skipped = 0
    for line_no, raw in enumerate(_reader(data, BANK_COLUMNS), start=2):
        date_text = (raw.get("交易日期") or "").strip()
        income = _parse_amount(raw.get("收入"), line_no, "收入")
        expense = _parse_amount(raw.get("支出"), line_no, "支出")
        if not date_text:
            skipped += 1
            continue
        try:
            transaction_date = _parse_date(date_text, line_no)
        except ValidationError:
            # 表尾「合计」这类没有金额也没有合法日期的行，跳过而不是报错
            if not income and not expense:
                skipped += 1
                continue
            raise
        if income and expense:
            raise ValidationError(f"第 {line_no} 行收入与支出同时有值")
        if not income and not expense:
            skipped += 1
            continue
        signed = income - expense
        rows.append(
            RawRow(
                transaction_date=transaction_date,
                signed_minor=signed,
                external_id=(raw.get("交易流水号") or "").strip() or None,
                counterparty=(raw.get("交易对手") or "").strip() or None,
                memo=(raw.get("交易摘要") or "").strip() or None,
                raw=dict(raw),
            )
        )
    return ParseResult(source_kind="bank", rows=rows, skipped=skipped)


def _parse_credit(data: bytes) -> ParseResult:
    rows: list[RawRow] = []
    skipped = 0
    for line_no, raw in enumerate(_reader(data, CREDIT_COLUMNS), start=2):
        date_text = (raw.get("交易日") or "").strip()
        amount = _parse_amount(raw.get("金额"), line_no, "金额")
        if not date_text:
            skipped += 1
            continue
        try:
            transaction_date = _parse_date(date_text, line_no)
        except ValidationError:
            if amount == 0:
                skipped += 1
                continue
            raise
        if amount == 0:
            skipped += 1
            continue
        direction = (raw.get("收支方向") or "").strip()
        if direction in CREDIT_NEGATIVE:
            signed = -abs(amount)
        elif direction in CREDIT_POSITIVE:
            signed = abs(amount)
        else:
            raise ValidationError(
                f"第 {line_no} 行收支方向无法识别：{direction!r}"
            )
        posting_text = (raw.get("入账日") or "").strip()
        posting_date = (
            _parse_date(posting_text, line_no) if posting_text else None
        )
        rows.append(
            RawRow(
                transaction_date=transaction_date,
                posting_date=posting_date,
                signed_minor=signed,
                external_id=(raw.get("流水号") or "").strip() or None,
                counterparty=None,
                memo=(raw.get("交易描述") or "").strip() or None,
                raw=dict(raw),
            )
        )
    return ParseResult(source_kind="credit", rows=rows, skipped=skipped)
