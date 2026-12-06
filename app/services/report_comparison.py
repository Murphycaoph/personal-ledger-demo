"""V2 报表两期口径与两期变动行。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date

from sqlalchemy.orm import Session

from .cashflow import cash_flow
from .errors import ValidationError
from .periods import ReportPeriod, require_available_report_period
from .reports import balance_sheet, income_statement, net_assets_change

STATEMENT_SECTIONS = ("balance_sheet", "income_statement", "cash_flow", "net_assets")
STATEMENT_LABELS = {
    "balance_sheet": "资产负债表",
    "income_statement": "利润表",
    "cash_flow": "现金流量表",
    "net_assets": "净资产变动表",
}


@dataclass(frozen=True)
class ComparisonRow:
    code: str
    label: str
    kind: str
    level: int
    current_minor: int
    prior_minor: int
    delta_minor: int
    ratio_bp: int | None
    reason_short: str | None = None
    reason_id: int | None = None


@dataclass(frozen=True)
class StatementComparison:
    section: str
    label: str
    period: ReportPeriod
    prior: ReportPeriod
    rows: tuple[ComparisonRow, ...]
    is_balance_sheet: bool

    @property
    def current_end(self) -> date:
        return self.period.end_date

    @property
    def prior_end(self) -> date:
        return self.prior.end_date


def _load_statement(session: Session, ledger_id: int, section: str, start: date, end: date):
    if section == "balance_sheet":
        return balance_sheet(session, ledger_id, end)
    if section == "income_statement":
        return income_statement(session, ledger_id, start, end)
    if section == "cash_flow":
        return cash_flow(session, ledger_id, start, end)
    if section == "net_assets":
        return net_assets_change(session, ledger_id, start, end)
    raise ValidationError(f"不支持的报表：{section}")


def compare_statement(
    session: Session,
    ledger_id: int,
    section: str,
    period_key: str,
) -> StatementComparison:
    """当前区间 vs 上期可比区间；仅允许已关账且上期可比。"""
    if section not in STATEMENT_SECTIONS:
        raise ValidationError(f"不支持的报表：{section}")
    period = require_available_report_period(session, ledger_id, period_key)
    if not period.comparable:
        raise ValidationError(
            f"{period.key} 不能环比：{period.prior_disabled_reason or '没有可用上期'}"
        )
    assert period.prior_key is not None
    prior = require_available_report_period(
        session, ledger_id, period.prior_key
    )
    # 实际取数窗口：起始年度的 Q4/H2/FY 从建账日起算，不写零期初。
    current_result = _load_statement(
        session, ledger_id, section, *period.window
    )
    prior_result = _load_statement(
        session, ledger_id, section, *prior.window
    )
    prior_by_code = {row.code: row.amount_minor for row in prior_result.rows}
    rows = []
    for row in current_result.rows:
        prior_amount = prior_by_code.get(row.code, 0)
        delta = row.amount_minor - prior_amount
        ratio = (
            round(delta * 10_000 / abs(prior_amount))
            if prior_amount != 0
            else None
        )
        rows.append(
            ComparisonRow(
                code=row.code,
                label=row.label,
                kind=row.kind,
                level=row.level,
                current_minor=row.amount_minor,
                prior_minor=prior_amount,
                delta_minor=delta,
                ratio_bp=ratio,
            )
        )
    return StatementComparison(
        section=section,
        label=STATEMENT_LABELS[section],
        period=period,
        prior=prior,
        rows=tuple(rows),
        is_balance_sheet=section == "balance_sheet",
    )
