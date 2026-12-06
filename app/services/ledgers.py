"""台账卡片服务：资产、债务、预付/待摊、应收/应付、账户对账属性。

台账只存参数与计划；金额余额从分录汇总（见 AGENTS.md 勾稽铁律）。
每次创建/变更都写 `ledger_object_revisions` 留痕。
"""

from __future__ import annotations

import json
from datetime import date

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import (
    Account,
    AccountProfile,
    AssetCard,
    Ledger,
    LedgerObject,
    LedgerObjectAccount,
    LedgerObjectRevision,
    LoanCard,
    PrepaidCard,
    ReceivableCard,
)
from .errors import ConflictError, NotFoundError, ValidationError

REPAYMENT_MODES = ("equal_installment", "equal_principal", "interest_only", "manual")
DIRECTIONS = ("receivable", "payable")


def _require_ledger(session: Session, ledger_id: int) -> Ledger:
    ledger = session.get(Ledger, ledger_id)
    if ledger is None:
        raise NotFoundError("账套不存在")
    return ledger


def _require_account(session: Session, ledger_id: int, code: str) -> Account:
    account = session.scalar(
        select(Account).where(Account.ledger_id == ledger_id, Account.code == code)
    )
    if account is None:
        raise NotFoundError(f"科目不存在：{code}")
    if not account.is_leaf:
        raise ValidationError(f"必须使用末级科目：{code} {account.name}")
    return account


def _new_object(
    session: Session,
    ledger_id: int,
    *,
    code: str,
    name: str,
    object_type: str,
    accounts: list[tuple[str, str]],
    note: str | None = None,
) -> LedgerObject:
    _require_ledger(session, ledger_id)
    existing = session.scalar(
        select(LedgerObject.id).where(
            LedgerObject.ledger_id == ledger_id, LedgerObject.code == code
        )
    )
    if existing is not None:
        raise ConflictError(f"台账编号已存在：{code}")

    ledger_object = LedgerObject(
        ledger_id=ledger_id,
        code=code,
        object_type=object_type,
        name=name,
        note=note,
    )
    session.add(ledger_object)
    session.flush()
    for account_code, purpose in accounts:
        account = _require_account(session, ledger_id, account_code)
        session.add(
            LedgerObjectAccount(
                object_id=ledger_object.id,
                account_id=account.id,
                purpose=purpose,
            )
        )
    session.flush()
    return ledger_object


def create_asset(
    session: Session,
    ledger_id: int,
    *,
    code: str,
    name: str,
    cost_account_code: str,
    accum_depreciation_account_code: str,
    depreciation_expense_account_code: str,
    acquired_date: date,
    in_service_date: date,
    useful_life_months: int,
    residual_minor: int = 0,
    category: str | None = None,
    note: str | None = None,
) -> LedgerObject:
    if useful_life_months <= 0:
        raise ValidationError("使用寿命必须大于零")
    if residual_minor < 0:
        raise ValidationError("残值不能为负数")
    ledger_object = _new_object(
        session,
        ledger_id,
        code=code,
        name=name,
        object_type="asset",
        accounts=[
            (cost_account_code, "cost"),
            (accum_depreciation_account_code, "accum_depreciation"),
            (depreciation_expense_account_code, "depreciation_expense"),
        ],
        note=note,
    )
    ledger_object.acquired_date = acquired_date
    ledger_object.in_service_date = in_service_date
    ledger_object.useful_life_months = useful_life_months
    ledger_object.residual_minor = residual_minor
    session.add(AssetCard(object_id=ledger_object.id, category=category))
    session.flush()
    _revision(session, ledger_object, reason="创建资产卡", after=_snapshot(ledger_object))
    return ledger_object


def create_loan(
    session: Session,
    ledger_id: int,
    *,
    code: str,
    name: str,
    principal_account_code: str,
    interest_account_code: str,
    principal_minor: int,
    annual_rate_bp: int,
    term_months: int,
    counterparty: str | None = None,
    contract_no: str | None = None,
    repayment_mode: str = "manual",
    monthly_payment_minor: int | None = None,
    start_date: date | None = None,
    next_due_date: date | None = None,
    interest_payable_account_code: str | None = None,
    note: str | None = None,
) -> LedgerObject:
    if principal_minor <= 0:
        raise ValidationError("本金必须大于零")
    if annual_rate_bp < 0 or annual_rate_bp > 10000:
        raise ValidationError("年利率必须在 0–10000 基点之间")
    if term_months <= 0:
        raise ValidationError("期数必须大于零")
    if repayment_mode not in REPAYMENT_MODES:
        raise ValidationError(f"还款方式不合法：{repayment_mode}")

    accounts = [
        (principal_account_code, "principal"),
        (interest_account_code, "interest"),
    ]
    if interest_payable_account_code:
        accounts.append((interest_payable_account_code, "interest_payable"))

    ledger_object = _new_object(
        session,
        ledger_id,
        code=code,
        name=name,
        object_type="loan",
        accounts=accounts,
        note=note,
    )
    session.add(
        LoanCard(
            object_id=ledger_object.id,
            counterparty=counterparty,
            contract_no=contract_no,
            principal_minor=principal_minor,
            annual_rate_bp=annual_rate_bp,
            term_months=term_months,
            repayment_mode=repayment_mode,
            monthly_payment_minor=monthly_payment_minor,
            start_date=start_date,
            next_due_date=next_due_date,
        )
    )
    session.flush()
    _revision(session, ledger_object, reason="创建债务卡", after=_snapshot(ledger_object))
    return ledger_object


def create_prepaid(
    session: Session,
    ledger_id: int,
    *,
    code: str,
    name: str,
    prepaid_account_code: str,
    expense_account_code: str,
    total_minor: int,
    benefit_start: date,
    benefit_months: int,
    category: str | None = None,
    note: str | None = None,
) -> LedgerObject:
    if total_minor <= 0:
        raise ValidationError("预付总额必须大于零")
    if benefit_months <= 0:
        raise ValidationError("受益月数必须大于零")

    ledger_object = _new_object(
        session,
        ledger_id,
        code=code,
        name=name,
        object_type="asset",
        accounts=[
            (prepaid_account_code, "prepaid"),
            (expense_account_code, "amortization_expense"),
        ],
        note=note,
    )
    session.add(
        PrepaidCard(
            object_id=ledger_object.id,
            total_minor=total_minor,
            benefit_start=benefit_start,
            benefit_months=benefit_months,
            category=category,
        )
    )
    session.flush()
    _revision(session, ledger_object, reason="创建预付卡", after=_snapshot(ledger_object))
    return ledger_object


def create_receivable(
    session: Session,
    ledger_id: int,
    *,
    code: str,
    name: str,
    account_code: str,
    settlement_account_code: str,
    direction: str,
    counterparty: str | None,
    amount_minor: int,
    occurred_date: date,
    due_date: date | None = None,
    note: str | None = None,
) -> LedgerObject:
    if direction not in DIRECTIONS:
        raise ValidationError(f"应收应付方向不合法：{direction}")
    if amount_minor <= 0:
        raise ValidationError("发生金额必须大于零")

    object_type = "asset" if direction == "receivable" else "loan"
    ledger_object = _new_object(
        session,
        ledger_id,
        code=code,
        name=name,
        object_type=object_type,
        accounts=[
            (account_code, "receivable" if direction == "receivable" else "payable"),
            (settlement_account_code, "settlement"),
        ],
        note=note,
    )
    session.add(
        ReceivableCard(
            object_id=ledger_object.id,
            direction=direction,
            counterparty=counterparty,
            amount_minor=amount_minor,
            occurred_date=occurred_date,
            due_date=due_date,
        )
    )
    session.flush()
    _revision(session, ledger_object, reason="创建往来卡", after=_snapshot(ledger_object))
    return ledger_object


def set_account_profile(
    session: Session,
    ledger_id: int,
    *,
    account_code: str,
    institution: str | None = None,
    bill_day: int | None = None,
    due_day: int | None = None,
    statement_months: int = 1,
    note: str | None = None,
) -> AccountProfile:
    account = _require_account(session, ledger_id, account_code)
    if bill_day is not None and not 1 <= bill_day <= 31:
        raise ValidationError("账单日必须在 1–31 之间")
    if due_day is not None and not 1 <= due_day <= 31:
        raise ValidationError("还款日必须在 1–31 之间")

    profile = session.get(AccountProfile, account.id)
    if profile is None:
        profile = AccountProfile(account_id=account.id)
        session.add(profile)
    profile.institution = institution
    profile.bill_day = bill_day
    profile.due_day = due_day
    profile.statement_months = statement_months
    profile.note = note
    session.flush()
    return profile


def ledger_kind(session: Session, object_id: int) -> str | None:
    """按子表判定台账类型：asset / loan / prepaid / receivable。"""
    if session.get(AssetCard, object_id) is not None:
        return "asset"
    if session.get(LoanCard, object_id) is not None:
        return "loan"
    if session.get(PrepaidCard, object_id) is not None:
        return "prepaid"
    if session.get(ReceivableCard, object_id) is not None:
        return "receivable"
    return None


def _snapshot(ledger_object: LedgerObject) -> dict:
    return {
        "code": ledger_object.code,
        "name": ledger_object.name,
        "object_type": ledger_object.object_type,
        "is_active": ledger_object.is_active,
        "acquired_date": _iso(ledger_object.acquired_date),
        "in_service_date": _iso(ledger_object.in_service_date),
        "useful_life_months": ledger_object.useful_life_months,
        "residual_minor": ledger_object.residual_minor,
    }


def _iso(value: date | None) -> str | None:
    return value.isoformat() if value else None


def _revision(
    session: Session,
    ledger_object: LedgerObject,
    *,
    reason: str | None,
    after: dict | None,
    before: dict | None = None,
    actor: str = "human",
    effective_date: date | None = None,
) -> LedgerObjectRevision:
    revision = LedgerObjectRevision(
        object_id=ledger_object.id,
        actor=actor,
        reason=reason,
        effective_date=effective_date,
        before_json=json.dumps(before, ensure_ascii=False) if before else None,
        after_json=json.dumps(after, ensure_ascii=False) if after else None,
    )
    session.add(revision)
    session.flush()
    return revision
