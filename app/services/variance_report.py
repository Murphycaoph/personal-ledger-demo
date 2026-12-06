"""把报表两期变动转成 VarianceNote。

三态口径（审计 A12）：

- 无差异：四张报表都算完，没有达到重要性门槛的行；
- 不可比：起始年度或上期覆盖月份不同，属正常结果，必须带中文原因；
- 计算失败：底层取数/勾稽抛错。业务异常汇总成
  VarianceCalculationError（带失败报表清单），其他异常原样传播；绝不把
  失败折叠成空列表，失败时不写原因库。

只对已全部关账的正式区间生成：未结账开放月不写原因库，也不做 AI 分析。
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from sqlalchemy.orm import Session

from ..models import VarianceNote
from .errors import LedgerError, ValidationError
from .periods import ReportPeriod, require_available_report_period
from .report_comparison import (
    STATEMENT_LABELS,
    STATEMENT_SECTIONS,
    compare_statement,
)
from .variance import VarianceRow, generate_variance_notes, is_material

STATE_NOT_COMPARABLE = "not_comparable"
STATE_NO_DIFFERENCE = "no_difference"
STATE_DIFFERENCES = "differences"

NO_PRIOR_REASON = "没有可比上期，不做环比"


@dataclass(frozen=True)
class VarianceFailure:
    """一张报表的计算失败；section 与报表骨架一致。"""

    section: str
    label: str
    error: str


class VarianceCalculationError(ValidationError):
    """差异计算失败：显式携带失败报表清单，调用方据此阻断定稿。"""

    def __init__(
        self, period_key: str, failures: Sequence[VarianceFailure]
    ) -> None:
        self.period_key = period_key
        self.failures = tuple(failures)
        detail = "；".join(
            f"{item.label}：{item.error}" for item in self.failures
        )
        super().__init__(f"{period_key} 差异计算失败，失败报表：{detail}")


@dataclass(frozen=True)
class PeriodVarianceResult:
    """一个区间的差异计算结果；state 区分无差异/有差异/不可比。"""

    period_key: str
    rows: tuple[VarianceRow, ...] = ()
    not_comparable_reason: str | None = None

    @property
    def comparable(self) -> bool:
        return self.not_comparable_reason is None

    @property
    def has_differences(self) -> bool:
        return bool(self.rows)

    @property
    def state(self) -> str:
        if not self.comparable:
            return STATE_NOT_COMPARABLE
        if self.rows:
            return STATE_DIFFERENCES
        return STATE_NO_DIFFERENCE


def _not_comparable_reason(period: ReportPeriod) -> str:
    return (
        period.not_comparable_reason
        or period.prior_disabled_reason
        or NO_PRIOR_REASON
    )


def build_period_variance(
    session: Session, ledger_id: int, period_key: str
) -> PeriodVarianceResult:
    """计算一个已关账区间的差异；不可比返回带原因的空结果。

    业务异常（LedgerError）按报表汇总后抛 VarianceCalculationError；
    其他异常不捕获，原样传播。
    """
    period = require_available_report_period(session, ledger_id, period_key)
    if not period.comparable:
        return PeriodVarianceResult(
            period_key=period.key,
            not_comparable_reason=_not_comparable_reason(period),
        )

    rows: list[VarianceRow] = []
    failures: list[VarianceFailure] = []
    for section in STATEMENT_SECTIONS:
        try:
            comparison = compare_statement(
                session, ledger_id, section, period.key
            )
        except LedgerError as exc:
            failures.append(
                VarianceFailure(
                    section=section,
                    label=STATEMENT_LABELS[section],
                    error=str(exc),
                )
            )
            continue
        for row in comparison.rows:
            if row.kind != "basic":
                continue
            material, _ = is_material(row.current_minor, row.prior_minor)
            if not material:
                continue
            rows.append(
                VarianceRow(
                    scope_type="statement_row",
                    scope_code=f"{section}:{row.code}",
                    current_minor=row.current_minor,
                    prior_minor=row.prior_minor,
                )
            )

    if failures:
        raise VarianceCalculationError(period.key, failures)
    return PeriodVarianceResult(period_key=period.key, rows=tuple(rows))


def period_variance_rows(
    session: Session, ledger_id: int, period_key: str
) -> list[VarianceRow]:
    """兼容入口：失败抛错，不吞异常。

    不可比时返回空行；需要区分“不可比”和“无差异”请用
    build_period_variance 读取 state / not_comparable_reason。
    """
    return list(build_period_variance(session, ledger_id, period_key).rows)


def generate_period_variance(
    session: Session, ledger_id: int, period_key: str
) -> list[VarianceNote]:
    """重算差异并写原因库；不可比时正常返回空且不写。

    计算失败会在写原因库之前抛出，库内不留半套原因。
    """
    result = build_period_variance(session, ledger_id, period_key)
    if not result.comparable:
        return []
    return generate_variance_notes(
        session,
        ledger_id,
        result.period_key,
        list(result.rows),
    )
