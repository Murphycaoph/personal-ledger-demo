"""信用卡流水账服务：只记明细，不生成凭证。"""

from __future__ import annotations

from datetime import date

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..models import Account, CardTransaction, InstallmentPlan
from .errors import ValidationError


def create_card_transaction(
    session: Session,
    ledger_id: int,
    *,
    card_account_id: int,
    transaction_date: date,
    merchant: str,
    signed_minor: int,
    currency: str = "CNY",
    original_amount_minor: int | None = None,
    category: str | None = None,
    statement_status: str = "unbilled",
    statement_period: str | None = None,
    source_note: str | None = None,
    installment_plan_id: int | None = None,
    description: str | None = None,
) -> CardTransaction:
    account = session.get(Account, card_account_id)
    if account is None or account.ledger_id != ledger_id:
        raise ValidationError("信用卡账户不存在")
    if not account.code.startswith("2001"):
        raise ValidationError("流水必须挂在信用卡科目")
    if signed_minor == 0:
        raise ValidationError("金额不能为零")
    if statement_status not in ("unbilled", "billed", "expected", "void"):
        raise ValidationError("账单状态不合法")
    if installment_plan_id is not None:
        plan = session.get(InstallmentPlan, installment_plan_id)
        if plan is None or plan.ledger_id != ledger_id:
            raise ValidationError("分期计划不存在")
    item = CardTransaction(
        ledger_id=ledger_id,
        card_account_id=card_account_id,
        transaction_date=transaction_date,
        merchant=merchant.strip(),
        description=description,
        signed_minor=signed_minor,
        currency=currency.upper(),
        original_amount_minor=original_amount_minor,
        category=category,
        statement_status=statement_status,
        statement_period=statement_period,
        source_note=source_note,
        installment_plan_id=installment_plan_id,
    )
    session.add(item)
    session.flush()
    return item


def list_card_transactions(
    session: Session, ledger_id: int, status: str | None = None
) -> list[CardTransaction]:
    statement = select(CardTransaction).where(
        CardTransaction.ledger_id == ledger_id
    )
    if status:
        statement = statement.where(CardTransaction.statement_status == status)
    statement = statement.order_by(
        CardTransaction.transaction_date.desc(), CardTransaction.id.desc()
    )
    return list(session.scalars(statement))


def card_transaction_summary(session: Session, ledger_id: int) -> dict:
    rows = session.execute(
        select(
            CardTransaction.currency,
            CardTransaction.statement_status,
            func.count(CardTransaction.id),
            func.sum(CardTransaction.signed_minor),
        )
        .where(CardTransaction.ledger_id == ledger_id)
        .group_by(CardTransaction.currency, CardTransaction.statement_status)
    )
    result: dict[str, dict] = {}
    for currency, status, count, total in rows:
        result.setdefault(currency, {})[status] = {
            "count": int(count),
            "total_minor": int(total or 0),
        }
    return result
