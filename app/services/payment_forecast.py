"""首页月度付款计划，按来源保留结算证据。

合同兜底月份与义务计划共用 contracts.iter_contract_payment_months 的边界
（A05）：从 max(查询起始月, 合同起始日所在月) 到合同结束日所在月；每月
应付日 = min(条款 due_day, 当月最后一天)，只有应付日 <= 合同结束日才计入。
因此未来起租不会出现在起租前月份；合同在月中结束且应付日晚于结束日时，
终止月不列整月（例：2027-05-19 到期、due_day=20 不列 2027-05）。付款按
整月列示，不做按天折算；起始月即使应付日已过也列（首期付款发生在起租月）。
"""

from __future__ import annotations

import calendar
from dataclasses import dataclass
from datetime import date

from sqlalchemy import case, func, select
from sqlalchemy.orm import Session, aliased

from ..models import (
    CardTransaction,
    Contract,
    EconomicEvent,
    EventSchedule,
    EventVoucher,
    ObligationSchedule,
    RentContractTerms,
    Voucher,
)
from .contracts import iter_contract_payment_months
from .errors import ValidationError
from .installments import outstanding_schedule

CONTRACT_KIND_LABELS = {"rent": "房租", "property_fee": "物业费", "deposit": "押金", "other": "合同付款"}


@dataclass(frozen=True)
class Payment:
    source: str
    source_id: int
    label: str
    amount_minor: int
    month: date


@dataclass(frozen=True)
class PaymentMonth:
    month: date
    contract_minor: int
    installment_minor: int
    items: tuple[Payment, ...]

    @property
    def total_minor(self) -> int:
        return self.contract_minor + self.installment_minor


@dataclass(frozen=True)
class PaymentForecast:
    months: tuple[PaymentMonth, ...]
    has_card_activity: bool


def _is_unreversed(voucher_id, as_of: date):
    reversal = aliased(Voucher)
    return ~select(reversal.id).where(
        reversal.reversal_of_id == voucher_id,
        reversal.status == "posted",
        reversal.posting_date <= as_of,
    ).exists()


def _contract_payments(
    session: Session, ledger_id: int, as_of: date, start_month: date
) -> list[Payment]:
    posted_payments = (
        select(
            EventVoucher.event_id,
            func.sum(func.coalesce(EventVoucher.amount_minor, 0)).label("amount_minor"),
        )
        .join(Voucher, Voucher.id == EventVoucher.voucher_id)
        .where(
            EventVoucher.role == "settlement",
            Voucher.ledger_id == ledger_id,
            Voucher.status == "posted",
            Voucher.posting_date <= as_of,
            _is_unreversed(Voucher.id, as_of),
        )
        .group_by(EventVoucher.event_id)
        .subquery()
    )
    paid_by_schedule = (
        select(
            EventSchedule.schedule_id,
            func.sum(EventSchedule.amount_minor).label("paid"),
            func.max(case((posted_payments.c.amount_minor != EconomicEvent.amount_minor, 1), else_=0)).label("ambiguous"),
        )
        .join(EconomicEvent, EconomicEvent.id == EventSchedule.event_id)
        .join(posted_payments, posted_payments.c.event_id == EconomicEvent.id)
        .join(ObligationSchedule, ObligationSchedule.id == EventSchedule.schedule_id)
        .where(
            EconomicEvent.ledger_id == ledger_id,
            EconomicEvent.contract_id == ObligationSchedule.contract_id,
            EconomicEvent.status == "posted",
            EconomicEvent.business_date <= as_of,
            EventSchedule.role == "settlement",
        )
        .group_by(EventSchedule.schedule_id)
        .subquery()
    )
    rows = session.execute(
        select(ObligationSchedule, Contract, func.coalesce(paid_by_schedule.c.paid, 0), paid_by_schedule.c.ambiguous)
        .join(Contract, Contract.id == ObligationSchedule.contract_id)
        .outerjoin(paid_by_schedule, paid_by_schedule.c.schedule_id == ObligationSchedule.id)
        .where(
            Contract.ledger_id == ledger_id,
            Contract.domain == "rent",
            Contract.status.in_(("active", "ended")),
            ObligationSchedule.status.in_(("planned", "accrued")),
            ObligationSchedule.due_date >= start_month,
            ObligationSchedule.amount_minor > 0,
        )
        .order_by(ObligationSchedule.due_date, ObligationSchedule.id)
    )
    items = []
    for schedule, contract, paid, ambiguous in rows:
        if ambiguous or not 0 <= paid <= schedule.amount_minor:
            raise ValidationError(f"合同计划 {schedule.id} 的已付款金额与计划不一致")
        unpaid = schedule.amount_minor - paid
        if unpaid:
            label = f"{contract.title} · {CONTRACT_KIND_LABELS[schedule.kind]}"
            if schedule.period_start:
                label += f" · {schedule.period_start:%Y-%m}所属期"
            items.append(Payment(
                "rent", contract.id, label, unpaid, schedule.due_date.replace(day=1),
            ))
    return items


def _contract_gap_payments(
    session: Session, ledger_id: int, as_of: date, start_month: date
) -> list[Payment]:
    """合同已签但尚未生成义务计划的未来付款月份，按合同月租兜底。

    只做展示，不写 ObligationSchedule / 凭证。月份边界与
    contracts.iter_contract_payment_months 共用（A05）：从
    max(查询起始月, 合同起始日所在月) 到合同结束日所在月，且每月
    应付日 = min(due_day, 当月最后一天) 必须 <= 合同结束日；合同在月中
    结束且应付日晚于结束日时终止月不列整月（2027-05-19 到期、due_day=20
    不列 2027-05）；起始月即使应付日已过也列。覆盖判定与
    contracts.ensure_rent_schedules 一致：任一现有 rent 计划的
    [period_start, period_end] 与目标自然月相交即视为已覆盖，不再兜底；
    这样 20 日起算等非月首计划覆盖到的月份不会重复出现。
    """
    rows = session.execute(
        select(Contract, RentContractTerms)
        .join(RentContractTerms, RentContractTerms.contract_id == Contract.id)
        .where(
            Contract.ledger_id == ledger_id,
            Contract.domain == "rent",
            Contract.status.in_(("active", "ended")),
            RentContractTerms.monthly_rent_minor > 0,
        )
        .order_by(Contract.id)
    )
    items: list[Payment] = []
    for contract, terms in rows:
        covered_intervals = [
            (interval_start, interval_end or interval_start)
            for interval_start, interval_end in session.execute(
                select(
                    ObligationSchedule.period_start,
                    ObligationSchedule.period_end,
                ).where(
                    ObligationSchedule.contract_id == contract.id,
                    ObligationSchedule.kind == "rent",
                    ObligationSchedule.period_start.is_not(None),
                )
            )
        ]
        for month_due in iter_contract_payment_months(
            contract, terms, start=start_month
        ):
            month_start = month_due.month
            last_day = calendar.monthrange(month_start.year, month_start.month)[1]
            month_end = date(month_start.year, month_start.month, last_day)
            covered = any(
                interval_start <= month_end and interval_end >= month_start
                for interval_start, interval_end in covered_intervals
            )
            if covered:
                continue
            items.append(
                Payment(
                    "rent",
                    contract.id,
                    f"{contract.title} · 房租 · {month_start:%Y-%m}所属期",
                    terms.monthly_rent_minor,
                    month_due.due_date.replace(day=1),
                )
            )
    return items


def _installment_payments(
    session: Session, ledger_id: int, as_of: date, start_month: date
) -> list[Payment]:
    """按有效核销分配后的未还本金列示未来分期付款。

    唯一真源是付款分录分配，不按“已付期次”简单少列：同一付款只核销
    实际本金，部分还款按剩余本金列示，付款冲销后自动恢复未还。
    """
    items = []
    for row in outstanding_schedule(session, ledger_id, as_of):
        period = row["period"]
        plan = row["plan"]
        if (period.due_year, period.due_month) < (
            start_month.year,
            start_month.month,
        ):
            continue
        amount = row["outstanding_minor"] + period.interest_minor
        if not amount:
            continue
        try:
            month = date(period.due_year, period.due_month, 1)
        except ValueError as exc:
            raise ValidationError(f"分期计划 {plan.id} 的到期年月无效") from exc
        items.append(
            Payment(
                "installment",
                plan.id,
                f"{plan.name} · 第 {period.period_no} 期",
                amount,
                month,
            )
        )
    return items


def build_payment_forecast(session: Session, ledger_id: int, as_of: date) -> PaymentForecast:
    """按原计划月份汇总本月起尚未结清的付款。"""
    start_month = as_of.replace(day=1)
    contracts = _contract_payments(session, ledger_id, as_of, start_month)
    contracts += _contract_gap_payments(session, ledger_id, as_of, start_month)
    installments = _installment_payments(session, ledger_id, as_of, start_month)
    grouped: dict[date, list[Payment]] = {}
    for item in contracts + installments:
        grouped.setdefault(item.month, []).append(item)

    months = tuple(
        PaymentMonth(
            month,
            sum(item.amount_minor for item in items if item.source == "rent"),
            sum(item.amount_minor for item in items if item.source == "installment"),
            tuple(items),
        )
        for month, items in sorted(grouped.items())
    )
    if any(month.total_minor != sum(item.amount_minor for item in month.items) for month in months):
        raise ValidationError("未来付款的月份汇总与付款明细不一致")
    has_card_activity = bool(session.scalar(select(
        select(CardTransaction.id).where(
            CardTransaction.ledger_id == ledger_id,
            CardTransaction.transaction_date <= as_of,
            CardTransaction.statement_status != "void",
        ).exists()
    )))
    return PaymentForecast(months, has_card_activity)
