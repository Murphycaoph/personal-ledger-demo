"""月度结转与关账（方案 A）。

月末先把收入、费用结转到 3101 本年利润，再锁定期间。
结转凭证标记 ``is_closing``，利润表/下钻的业务取数排除它。
"""

from __future__ import annotations

from datetime import date

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..models import Account, Ledger, Voucher, VoucherEntry
from .drafts import create_draft, post_draft
from .errors import NotFoundError, ValidationError
from .periods import close_period, get_period, month_bounds
from .posting import EntryDraft
from .auxiliary import assert_auxiliary_reconciled
from .bank import assert_bank_close_ready
from .card_reconciliation import assert_card_reconciled

PROFIT_ACCOUNT = "3101"
ACTIVITY_KINDS = ("normal", "reversal")


def _profit_account_id(session: Session, ledger_id: int) -> int:
    account = session.scalar(
        select(Account).where(
            Account.ledger_id == ledger_id, Account.code == PROFIT_ACCOUNT
        )
    )
    if account is None:
        raise ValidationError("账套缺少 3101 本年利润科目，请先完成迁移/种子")
    return account.id


def find_closing_voucher(
    session: Session, ledger_id: int, year: int, month: int
) -> Voucher | None:
    start, end = month_bounds(year, month)
    return session.scalar(
        select(Voucher).where(
            Voucher.ledger_id == ledger_id,
            Voucher.is_closing.is_(True),
            Voucher.status == "posted",
            Voucher.posting_date >= start,
            Voucher.posting_date <= end,
        )
    )


def create_closing_voucher(
    session: Session, ledger_id: int, year: int, month: int
) -> Voucher | None:
    if session.get(Ledger, ledger_id) is None:
        raise NotFoundError("账套不存在")
    period = get_period(session, ledger_id, year, month)
    if period is None:
        raise NotFoundError(f"{year} 年 {month} 月没有账务记录，无法结转")
    if period.status == "closed":
        raise ValidationError(f"{year} 年 {month} 月已经锁定")
    existing = find_closing_voucher(session, ledger_id, year, month)
    if existing is not None:
        return existing

    start, end = month_bounds(year, month)
    rows = session.execute(
        select(
            VoucherEntry.account_id,
            func.sum(VoucherEntry.debit_minor),
            func.sum(VoucherEntry.credit_minor),
        )
        .join(Voucher, Voucher.id == VoucherEntry.voucher_id)
        .join(Account, Account.id == VoucherEntry.account_id)
        .where(
            Voucher.ledger_id == ledger_id,
            Voucher.status == "posted",
            Voucher.is_closing.is_(False),
            Voucher.kind.in_(ACTIVITY_KINDS),
            Voucher.posting_date >= start,
            Voucher.posting_date <= end,
            Account.type.in_(("income", "expense")),
        )
        .group_by(VoucherEntry.account_id)
    )
    accounts = {
        account.id: account
        for account in session.scalars(
            select(Account).where(Account.ledger_id == ledger_id)
        )
    }
    entries: list[EntryDraft] = []
    income_total = 0
    expense_total = 0
    for account_id, debit_total, credit_total in rows:
        account = accounts.get(account_id)
        if account is None:
            continue
        debit = int(debit_total or 0)
        credit = int(credit_total or 0)
        if account.type == "income":
            amount = credit - debit
            if amount > 0:
                entries.append(
                    EntryDraft(
                        account_id=account.id,
                        debit_minor=amount,
                        memo=f"结转 {year}-{month:02d} 收入",
                    )
                )
            elif amount < 0:
                entries.append(
                    EntryDraft(
                        account_id=account.id,
                        credit_minor=-amount,
                        memo=f"结转 {year}-{month:02d} 收入反向余额",
                    )
                )
            income_total += amount
        elif account.type == "expense":
            amount = debit - credit
            if amount > 0:
                entries.append(
                    EntryDraft(
                        account_id=account.id,
                        credit_minor=amount,
                        memo=f"结转 {year}-{month:02d} 费用",
                    )
                )
            elif amount < 0:
                entries.append(
                    EntryDraft(
                        account_id=account.id,
                        debit_minor=-amount,
                        memo=f"结转 {year}-{month:02d} 费用反向余额",
                    )
                )
            expense_total += amount

    if not entries:
        return None

    profit_id = _profit_account_id(session, ledger_id)
    net = income_total - expense_total
    if net > 0:
        entries.append(
            EntryDraft(
                account_id=profit_id,
                credit_minor=net,
                memo="结转本期净收益",
            )
        )
    elif net < 0:
        entries.append(
            EntryDraft(
                account_id=profit_id,
                debit_minor=-net,
                memo="结转本期净亏损",
            )
        )

    draft = create_draft(
        session,
        ledger_id,
        kind="normal",
        posting_date=end,
        entries=entries,
        description=f"{year}-{month:02d} 结转损益",
        request_key=f"close:{year:04d}-{month:02d}",
    )
    draft.is_closing = True
    session.flush()
    post_draft(session, draft.id)
    return draft


def close_month(
    session: Session,
    ledger_id: int,
    year: int,
    month: int,
    *,
    enforce_cashflow: bool = True,
) -> tuple[object, Voucher | None]:
    """先结转再关账；期间已关则直接返回，保证幂等。"""
    period = get_period(session, ledger_id, year, month)
    if period is None:
        raise NotFoundError(f"{year} 年 {month} 月没有账务记录，无法关账")
    if period.status == "closed":
        return period, find_closing_voucher(session, ledger_id, year, month)
    end = month_bounds(year, month)[1]
    assert_auxiliary_reconciled(session, ledger_id, end)
    # 信用卡门禁必须排在创建结转凭证与锁期之前：失败时整笔回滚，
    # 不留下结转凭证或半锁期。
    assert_card_reconciled(session, ledger_id, end)
    # A01/A02：流水未落账、纳管账户对账未覆盖或已过期时，同样在创建
    # 结转凭证之前阻断；close_period 内部还有同一门禁，直接锁期也不能绕过。
    assert_bank_close_ready(session, ledger_id, end)
    # 结转凭证 + 锁期放进同一保存点：锁期阶段的后置门禁（现金流分类等）
    # 失败时把结转凭证和期间状态一起回滚，调用方无需再手工 rollback，
    # 也不会在会话里留下"已结转但未锁期"的半成品。
    with session.begin_nested():
        voucher = create_closing_voucher(session, ledger_id, year, month)
        period = close_period(
            session,
            ledger_id,
            year,
            month,
            enforce_cashflow=enforce_cashflow,
        )
    return period, voucher
