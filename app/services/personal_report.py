"""个人季度/半年/年度报告快照：确定性数据包 + 非财务事项 + 原因。"""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict
from datetime import date

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import Ledger, LifeLedger, LifeRecord, ReportSnapshot, VarianceNote
from .errors import ConflictError, NotFoundError, ValidationError
from .life import records_for_period
from .periods import require_available_report_period
from .report_comparison import compare_statement
from .report_layout import row_def
from .reports import balance_sheet, income_statement, net_assets_change
from .cashflow import cash_flow
from .variance import list_variance_notes, list_unresolved_notes, voucher_ids_list
from .variance_report import generate_period_variance

REPORT_KIND_BY_PERIOD = {
    "quarter": "quarterly",
    "half": "half",
    "year": "annual",
}
REPORT_LABELS = {
    "quarterly": "季度总结",
    "half": "半年度总结",
    "annual": "年度总结",
}
SECTIONS = (
    "balance_sheet",
    "income_statement",
    "cash_flow",
    "net_assets",
)


def _require_ledger(session: Session, ledger_id: int) -> Ledger:
    ledger = session.get(Ledger, ledger_id)
    if ledger is None:
        raise NotFoundError("账套不存在")
    return ledger


def _snapshot_hash(sections: list[dict]) -> str:
    payload = json.dumps(sections, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def build_report_snapshot(
    session: Session,
    ledger_id: int,
    period_key: str,
    *,
    review_summary: str | None = None,
    life_review: list[dict] | None = None,
    future_actions: tuple[str, ...] = (),
) -> ReportSnapshot:
    """构建报告草稿；只允许完整关账的季/半年/年区间。"""
    _require_ledger(session, ledger_id)
    period = require_available_report_period(session, ledger_id, period_key)
    kind = REPORT_KIND_BY_PERIOD.get(period.kind)
    if kind is None:
        raise ValidationError("只有季度、半年、全年可以生成个人报告")

    # 起始年度的 Q4/H2/FY 使用实际取数窗口（建账日 → 区间末），不写零期初。
    start_date, end_date = period.window

    statements = []
    for section in SECTIONS:
        if period.comparable:
            comparison = compare_statement(
                session, ledger_id, section, period.key
            )
            statement_rows = [asdict(row) for row in comparison.rows]
            prior_key = comparison.prior.key
        else:
            if section == "balance_sheet":
                result = balance_sheet(session, ledger_id, end_date)
            elif section == "income_statement":
                result = income_statement(
                    session, ledger_id, start_date, end_date
                )
            elif section == "cash_flow":
                result = cash_flow(session, ledger_id, start_date, end_date)
            else:
                result = net_assets_change(
                    session, ledger_id, start_date, end_date
                )
            statement_rows = [
                {
                    "code": row.code,
                    "label": row.label,
                    "kind": row.kind,
                    "level": row.level,
                    "current_minor": row.amount_minor,
                    "prior_minor": None,
                    "delta_minor": None,
                    "ratio_bp": None,
                    "reason_short": None,
                    "reason_id": None,
                }
                for row in result.rows
            ]
            prior_key = None
        statements.append(
            {
                "section": section,
                "label": {
                    "balance_sheet": "资产负债表",
                    "income_statement": "利润表",
                    "cash_flow": "现金流量表",
                    "net_assets": "净资产变动表",
                }[section],
                "period": period.key,
                "prior_period": prior_key,
                "rows": statement_rows,
            }
        )

    if life_review is None:
        life_rows = records_for_period(session, ledger_id, start_date, end_date)
        personal_section = {
            "title": "个人非财务事项",
            "records": [
                {
                    "id": record.id,
                    "occurred_on": record.occurred_on.isoformat(),
                    "title": record.title,
                    "category": record.category,
                    "narrative": record.narrative,
                    "amount_minor": record.amount_minor,
                }
                for record in life_rows
            ],
        }
    else:
        personal_section = {"title": "非财务总结", "paragraphs": life_review, "life_link": True}
    if period.comparable:
        generate_period_variance(session, ledger_id, period.key)
    notes = list_variance_notes(
        session, ledger_id, period_key=period.key
    )
    unresolved = list_unresolved_notes(
        session, ledger_id, period_key=period.key
    )
    by_scope = {note.scope_code: note for note in notes if note.scope_type == "statement_row"}
    for statement in statements:
        for row in statement["rows"]:
            note = by_scope.get(f"{statement['section']}:{row['code']}")
            if note and note.reason_short:
                row["reason_short"] = note.reason_short
                row["reason_id"] = note.id

    def note_label(note):
        if note.scope_type == "statement_row":
            statement, _, row_code = note.scope_code.partition(":")
            row = row_def(statement, row_code)
            if row is not None:
                return row.label
        return note.scope_code

    sections = [
        {
            "title": "本期概览",
            "period": period.to_dict(),
            "statements": statements,
        },
        personal_section,
        {
            "title": "两期变动分析",
            "notes": [
                {
                    "id": note.id,
                    "scope_code": note.scope_code,
                    "label": note_label(note),
                    "reason_short": note.reason_short,
                    "voucher_ids": list(voucher_ids_list(note)),
                    "status": note.status,
                }
                for note in notes
            ],
            "unresolved": [
                {
                    "id": note.id,
                    "scope_code": note.scope_code,
                    "delta_minor": note.delta_minor,
                }
                for note in unresolved
            ],
        },
        {
            "title": "未来应对",
            "actions": list(future_actions),
        },
    ]
    if review_summary:
        sections.insert(1, {"title": "期间总结", "body": review_summary})
    snapshot = ReportSnapshot(
        ledger_id=ledger_id,
        period_key=period.key,
        kind=kind,
        status="draft",
        data_cutoff=period.end_date,
        template_version="v1",
        source_hash=_snapshot_hash(sections),
        sections_json=json.dumps(sections, ensure_ascii=False, default=str),
    )
    session.add(snapshot)
    session.flush()
    return snapshot


def finalize_report(
    session: Session, ledger_id: int, report_id: int
) -> ReportSnapshot:
    """定稿报告；定稿前重算两期差异，计算失败必须阻断（不落 final）。

    重算走与 build_report_snapshot 相同的 generate_period_variance：
    计算/勾稽异常会抛出，快照保持 draft；不可比区间没有差异可算，正常定稿。
    """
    snapshot = session.get(ReportSnapshot, report_id)
    if snapshot is None or snapshot.ledger_id != ledger_id:
        raise NotFoundError("报告不存在")
    if snapshot.status == "final":
        return snapshot
    if snapshot.status != "draft":
        raise ConflictError("只有草稿报告可以定稿")
    period = require_available_report_period(
        session, ledger_id, snapshot.period_key
    )
    if period.comparable:
        generate_period_variance(session, ledger_id, period.key)
    snapshot.status = "final"
    from ..models.ledger import utcnow

    snapshot.finalized_at = utcnow()
    session.flush()
    return snapshot


def list_reports(
    session: Session, ledger_id: int, *, status: str | None = None
) -> list[ReportSnapshot]:
    _require_ledger(session, ledger_id)
    statement = (
        select(ReportSnapshot)
        .where(ReportSnapshot.ledger_id == ledger_id)
        .order_by(ReportSnapshot.period_key.desc(), ReportSnapshot.id.desc())
    )
    if status is not None:
        statement = statement.where(ReportSnapshot.status == status)
    return list(session.scalars(statement))


def get_report(
    session: Session, ledger_id: int, report_id: int
) -> ReportSnapshot:
    snapshot = session.get(ReportSnapshot, report_id)
    if snapshot is None or snapshot.ledger_id != ledger_id:
        raise NotFoundError("报告不存在")
    return snapshot


def report_sections(snapshot: ReportSnapshot) -> list[dict]:
    if not snapshot.sections_json:
        return []
    return json.loads(snapshot.sections_json)
