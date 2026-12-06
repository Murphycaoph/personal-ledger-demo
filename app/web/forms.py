"""Web 表单解析：字符串输入 → 服务层要的日期、整数分与 EntryDraft。

所有对用户可见的解析错误都抛 ``ValidationError``（中文消息），由视图统一展示；
金额解析错误（``MoneyError``）也转成同样的业务错误，绝不让页面变成 500。
"""

from __future__ import annotations

from datetime import date
from typing import TYPE_CHECKING, Mapping

from ..money import MoneyError, parse_yuan
from ..services.errors import ValidationError
from ..services.posting import EntryDraft

if TYPE_CHECKING:  # 仅用于类型标注，避免与模型层的导入顺序纠缠
    from ..models import Ledger

#: 凭证录入页固定展示的分录行数
ROW_COUNT = 4

KIND_CHOICES: tuple[tuple[str, str], ...] = (
    ("normal", "普通凭证"),
    ("opening", "期初凭证"),
    ("opening_correction", "期初更正"),
)


def parse_date(raw: str | None, field: str, *, required: bool = True) -> date | None:
    """解析 YYYY-MM-DD；空值在 required=False 时返回 None。"""
    text = (raw or "").strip()
    if not text:
        if required:
            raise ValidationError(f"{field}不能为空")
        return None
    try:
        return date.fromisoformat(text)
    except ValueError as exc:
        raise ValidationError(f"{field}格式应为 YYYY-MM-DD：{text}") from exc


def parse_month(raw: str | None) -> tuple[int, int] | None:
    """解析 YYYY-MM 为 (year, month)；空值返回 None，格式错误抛业务错误。"""
    text = (raw or "").strip()
    if not text:
        return None
    parts = text.split("-")
    if len(parts) != 2:
        raise ValidationError(f"月份格式应为 YYYY-MM：{text}")
    try:
        year, month = int(parts[0]), int(parts[1])
    except ValueError as exc:
        raise ValidationError(f"月份格式应为 YYYY-MM：{text}") from exc
    if not 1900 <= year <= 9999 or not 1 <= month <= 12:
        raise ValidationError(f"月份格式应为 YYYY-MM：{text}")
    return year, month


def parse_amount(raw: str | None, field: str) -> int:
    """把"元"输入解析成整数分；空输入记为 0，负数直接拒绝。"""
    text = (raw or "").strip()
    if not text:
        return 0
    try:
        cents = parse_yuan(text)
    except MoneyError as exc:
        raise ValidationError(f"{field}：{exc}") from exc
    if cents < 0:
        raise ValidationError(f"{field}不能为负数")
    return cents


def parse_signed_amount(raw: str | None, field: str) -> int:
    """解析可正可负的"元"金额（对账账单余额等），返回整数分。"""
    text = (raw or "").strip()
    if not text:
        raise ValidationError(f"{field}不能为空")
    try:
        return parse_yuan(text)
    except MoneyError as exc:
        raise ValidationError(f"{field}：{exc}") from exc


def parse_int(raw: str | None, field: str) -> int:
    text = (raw or "").strip()
    if not text:
        raise ValidationError(f"{field}不能为空")
    try:
        return int(text)
    except ValueError as exc:
        raise ValidationError(f"{field}必须是整数：{text}") from exc


def parse_entries(form: Mapping[str, str]) -> list[EntryDraft]:
    """把固定 4 行的表单解析成分录草稿；完全空白的行忽略。"""
    drafts: list[EntryDraft] = []
    for index in range(1, ROW_COUNT + 1):
        account_raw = (form.get(f"account_id_{index}") or "").strip()
        debit_raw = (form.get(f"debit_{index}") or "").strip()
        credit_raw = (form.get(f"credit_{index}") or "").strip()
        memo = (form.get(f"memo_{index}") or "").strip()
        object_code = (form.get(f"object_code_{index}") or "").strip()
        if not any((account_raw, debit_raw, credit_raw, object_code)):
            continue
        if not account_raw:
            raise ValidationError(f"第 {index} 行必须选择科目")
        try:
            account_id = int(account_raw)
        except ValueError as exc:
            raise ValidationError(f"第 {index} 行科目选择不合法") from exc
        drafts.append(
            EntryDraft(
                account_id=account_id,
                debit_minor=parse_amount(debit_raw, f"第 {index} 行借方金额"),
                credit_minor=parse_amount(credit_raw, f"第 {index} 行贷方金额"),
                memo=memo or None,
                object_code=object_code or None,
            )
        )
    if len(drafts) < 2:
        raise ValidationError("凭证至少需要两条分录，请至少填写两行")
    return drafts


def voucher_form_state(
    form: Mapping[str, str], ledger: "Ledger", *, kind: str | None = None
) -> dict:
    """构造模板要回填的表单状态；失败重渲染时直接复用 request.form。"""
    effective_kind = (form.get("kind") or kind or "normal").strip()
    default_date = (
        ledger.opening_date
        if effective_kind in ("opening", "opening_correction")
        else default_posting_date(ledger)
    )
    return {
        "posting_date": (form.get("posting_date") or default_date.isoformat()).strip(),
        "transaction_date": (form.get("transaction_date") or "").strip(),
        "kind": effective_kind,
        "description": (form.get("description") or "").strip(),
        "rows": [
            {
                "index": index,
                "account_id": (form.get(f"account_id_{index}") or "").strip(),
                "debit": (form.get(f"debit_{index}") or "").strip(),
                "credit": (form.get(f"credit_{index}") or "").strip(),
                "memo": (form.get(f"memo_{index}") or "").strip(),
                "object_code": (form.get(f"object_code_{index}") or "").strip(),
            }
            for index in range(1, ROW_COUNT + 1)
        ],
    }


def default_posting_date(ledger: "Ledger") -> date:
    """默认记账日：今天，但不得早于建账日。"""
    today = date.today()
    return today if today >= ledger.opening_date else ledger.opening_date
