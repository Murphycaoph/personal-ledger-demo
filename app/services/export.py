"""导出：科目余额、序时账、明细账（CSV，UTF-8 BOM，Excel 可直接打开）。

金额按页面的元展示（千分位、两位小数），库内仍是整数分；导出是视图，不写库。
"""

from __future__ import annotations

import csv
import io
from datetime import date

from sqlalchemy.orm import Session

from ..money import format_cents
from .queries import account_ledger, journal, trial_balance


def _new_writer() -> tuple[io.StringIO, csv.writer]:
    buffer = io.StringIO()
    buffer.write("\ufeff")
    writer = csv.writer(buffer, lineterminator="\n")
    return buffer, writer


def trial_balance_csv(
    session: Session, ledger_id: int, start: date, end: date
) -> str:
    rows = trial_balance(session, ledger_id, start, end)
    buffer, writer = _new_writer()
    writer.writerow(
        ["科目编码", "科目名称", "类型", "期初余额", "本期借方", "本期贷方", "期末余额"]
    )
    for row in rows:
        writer.writerow(
            [
                row.code,
                row.name,
                row.type,
                format_cents(row.opening_signed),
                format_cents(row.period_debit),
                format_cents(row.period_credit),
                format_cents(row.closing_signed),
            ]
        )
    return buffer.getvalue()


def journal_csv(
    session: Session, ledger_id: int, start: date, end: date
) -> str:
    lines = journal(session, ledger_id, start, end)
    buffer, writer = _new_writer()
    writer.writerow(
        [
            "记账日期",
            "凭证号",
            "类型",
            "行号",
            "科目编码",
            "科目名称",
            "借方",
            "贷方",
            "摘要",
            "对象编号",
        ]
    )
    for line in lines:
        writer.writerow(
            [
                line.posting_date.isoformat(),
                line.number or "",
                line.kind,
                line.line_no,
                line.account_code,
                line.account_name,
                format_cents(line.debit_minor),
                format_cents(line.credit_minor),
                line.memo or "",
                line.object_code or "",
            ]
        )
    return buffer.getvalue()


def account_ledger_csv(
    session: Session,
    ledger_id: int,
    account_id: int,
    start: date,
    end: date,
) -> str:
    ledger = account_ledger(session, ledger_id, account_id, start, end)
    buffer, writer = _new_writer()
    writer.writerow(
        ["科目编码", ledger.code, "科目名称", ledger.name, "期间", f"{start}~{end}"]
    )
    writer.writerow(
        [
            "日期",
            "凭证号",
            "类型",
            "行号",
            "摘要",
            "借方",
            "贷方",
            "余额",
        ]
    )
    writer.writerow(
        ["期初", "", "", "", "", "", "", format_cents(ledger.opening_signed)]
    )
    for row in ledger.rows:
        writer.writerow(
            [
                row.posting_date.isoformat(),
                row.number or "",
                row.kind,
                row.line_no,
                row.memo or row.description or "",
                format_cents(row.debit_minor),
                format_cents(row.credit_minor),
                format_cents(row.running_signed),
            ]
        )
    writer.writerow(
        ["合计", "", "", "", "", format_cents(ledger.period_debit),
         format_cents(ledger.period_credit), format_cents(ledger.closing_signed)]
    )
    return buffer.getvalue()
