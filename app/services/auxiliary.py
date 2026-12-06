"""辅助账与总账控制科目勾稽。

新增辅助台账时，实现一个 ``reconcile_xxx`` 函数并注册到
``AUX_RECONCILERS``，返回 ``AuxCheck`` 列表即可；关账门禁和页面自动纳入。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Callable

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..models import Account, CardTransaction, Contract, InstallmentPlan, Voucher, VoucherEntry
from .card_reconciliation import effective_repayment_voucher_ids
from .errors import ValidationError
from .installments import remaining_principal
from .reconciliation import account_balance
from .rent import schedule_progress


@dataclass(frozen=True)
class AuxCheck:
    group: str
    label: str
    gl_minor: int
    aux_minor: int
    detail: str = ""

    @property
    def difference_minor(self) -> int:
        return self.gl_minor - self.aux_minor

    @property
    def is_balanced(self) -> bool:
        return self.difference_minor == 0


AUX_RECONCILERS: list[Callable[[Session, int, date], list[AuxCheck]]] = []


def register_aux_reconciler(fn):
    AUX_RECONCILERS.append(fn)
    return fn


def _account(session: Session, ledger_id: int, code: str) -> Account | None:
    return session.scalar(
        select(Account).where(
            Account.ledger_id == ledger_id, Account.code == code
        )
    )


def _balance(session: Session, ledger_id: int, code: str, end: date) -> int:
    account = _account(session, ledger_id, code)
    if account is None:
        return 0
    return account_balance(session, ledger_id, account.id, end)


def _business_balance(
    session: Session, ledger_id: int, code: str, end: date
) -> int:
    """费用类勾稽取业务发生额，排除结转/关账凭证。"""
    account = _account(session, ledger_id, code)
    if account is None:
        return 0
    value = session.scalar(
        select(
            func.coalesce(
                func.sum(VoucherEntry.debit_minor - VoucherEntry.credit_minor),
                0,
            )
        )
        .join(Voucher, Voucher.id == VoucherEntry.voucher_id)
        .where(
            Voucher.ledger_id == ledger_id,
            Voucher.status == "posted",
            Voucher.posting_date <= end,
            Voucher.is_closing.is_(False),
            VoucherEntry.account_id == account.id,
        )
    )
    return int(value or 0)


@register_aux_reconciler
def reconcile_card(session: Session, ledger_id: int, end: date) -> list[AuxCheck]:
    card = _account(session, ledger_id, "2001010101")
    if card is None:
        return []
    plans = list(
        session.scalars(
            select(InstallmentPlan).where(
                InstallmentPlan.ledger_id == ledger_id,
                InstallmentPlan.creditor_account_id == card.id,
                InstallmentPlan.status != "void",
            )
        )
    )
    plan_remaining = sum(remaining_principal(session, plan.id) for plan in plans)
    rows = list(
        session.scalars(
            select(CardTransaction).where(
                CardTransaction.ledger_id == ledger_id,
                CardTransaction.card_account_id == card.id,
                CardTransaction.transaction_date <= end,
                CardTransaction.statement_status.in_(("unbilled", "billed")),
            )
        )
    )
    if not plans and not rows:
        # 未启用分期/卡流水的账套不强行接管信用卡科目
        return []
    # Phase 6：已由有效还款凭证核销的流水不再构成未清负债。
    # 还款凭证被冲销后，凭证集合立即失效，流水重新计入（总账也因冲销恢复）。
    effective_settled = effective_repayment_voucher_ids(
        session, (row.settled_voucher_id for row in rows)
    )
    non_installment = sum(
        -row.signed_minor
        for row in rows
        if row.installment_plan_id is None
        and row.settled_voucher_id not in effective_settled
    )
    gl = account_balance(session, ledger_id, card.id, end)
    aux = plan_remaining + non_installment
    return [
        AuxCheck(
            "credit_card",
            "信用卡控制科目",
            gl,
            aux,
            f"分期剩余 {plan_remaining / 100:,.2f}；未核销非分期 {non_installment / 100:,.2f}",
        )
    ]


@register_aux_reconciler
def reconcile_bnpl(session: Session, ledger_id: int, end: date) -> list[AuxCheck]:
    bnpl = _account(session, ledger_id, "20020101")
    if bnpl is None:
        return []
    plans = list(
        session.scalars(
            select(InstallmentPlan).where(
                InstallmentPlan.ledger_id == ledger_id,
                InstallmentPlan.creditor_account_id == bnpl.id,
                InstallmentPlan.status != "void",
            )
        )
    )
    if not plans:
        return []
    aux = sum(remaining_principal(session, plan.id) for plan in plans)
    gl = account_balance(session, ledger_id, bnpl.id, end)
    return [AuxCheck("bnpl", "白条控制科目", gl, aux, f"分期剩余 {aux / 100:,.2f}")]


@register_aux_reconciler
def reconcile_rent(session: Session, ledger_id: int, end: date) -> list[AuxCheck]:
    contracts = list(
        session.scalars(
            select(Contract).where(
                Contract.ledger_id == ledger_id,
                Contract.domain == "rent",
                Contract.status == "active",
            )
        )
    )
    accrued = 0
    paid = 0
    for contract in contracts:
        for row in schedule_progress(session, contract.id, end=end):
            if row["schedule"].kind != "rent":
                continue
            accrued += row["accrued_minor"]
            paid += row["paid_minor"]
    if not contracts:
        return []
    prepaid_aux = max(paid - accrued, 0)
    payable_aux = max(accrued - paid, 0)
    checks = [
        AuxCheck(
            "rent",
            "房租-预付",
            _balance(session, ledger_id, "12020301", end),
            prepaid_aux,
            f"已付 {paid / 100:,.2f} − 已提 {accrued / 100:,.2f}",
        ),
        AuxCheck(
            "rent",
            "房租-应付",
            _balance(session, ledger_id, "22010102", end),
            payable_aux,
            f"已提 {accrued / 100:,.2f} − 已付 {paid / 100:,.2f}",
        ),
        AuxCheck(
            "rent",
            "房租-费用",
            _business_balance(session, ledger_id, "61020101", end),
            accrued,
            "已过账计提合计",
        ),
    ]
    return checks


def reconcile_auxiliary(
    session: Session, ledger_id: int, end: date
) -> list[AuxCheck]:
    checks: list[AuxCheck] = []
    for reconciler in AUX_RECONCILERS:
        checks.extend(reconciler(session, ledger_id, end))
    return checks


def assert_auxiliary_reconciled(
    session: Session, ledger_id: int, end: date
) -> None:
    bad = [check for check in reconcile_auxiliary(session, ledger_id, end) if not check.is_balanced]
    if not bad:
        return
    detail = "；".join(
        f"{check.label} 总账 {check.gl_minor / 100:,.2f} / 辅助 {check.aux_minor / 100:,.2f}"
        for check in bad
    )
    raise ValidationError(f"辅助账勾稽不平：{detail}")
