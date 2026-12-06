"""查询层（契约先定，实现在此文件内填充）。

所有查询都只读已记账凭证（``status == 'posted'``），金额为整数分，
返回 ``app.services.types`` 里的不可变 dataclass。

口径（来自 docs/REPORT_RULES.md「共同口径」）：

- 日期区间为闭区间，且不得早于账套建账日。
- 期初余额 = 起始日之前的累计「借 - 贷」；当起始日等于建账日时，
  再并入建账日当天的期初类凭证（kind 为 opening / opening_correction）。
- 本期发生额只统计普通与冲销凭证，**排除全部期初类凭证**。
- 期末余额 = 期初 + 借发生 - 贷发生。
- 已锁定期间用同样的口径复算，不做特殊处理（锁定期只是禁止写入）。
"""

from __future__ import annotations

from datetime import date

from sqlalchemy import and_, func, select
from sqlalchemy.orm import Session

from ..errors import NotFoundError, ValidationError
from ..types import (
    AccountLedger,
    AccountLedgerRow,
    JournalLine,
    ObjectBalance,
    ObjectCoverageRow,
    TrialBalanceRow,
)
from ...models import (
    Account,
    EntryLedgerObject,
    Ledger,
    LedgerObject,
    LedgerObjectAccount,
    Voucher,
    VoucherEntry,
)

#: 期初类凭证：只按"期初"口径参与取数，绝不计入本期发生额。
OPENING_KINDS = ("opening", "opening_correction")
#: 本期发生额（普通发生额）允许的凭证类型。
ACTIVITY_KINDS = ("normal", "reversal")


def descendant_account_ids(
    session: Session, ledger_id: int, account_id: int
) -> list[int]:
    """返回该科目及其全部后代科目的 id（含自身）。

    科目树只有 1~4 级，直接在内存里广度优先展开即可，不要递归查库。
    """
    accounts = list(
        session.scalars(
            select(Account).where(Account.ledger_id == ledger_id)
        )
    )
    children: dict[int, list[int]] = {}
    for account in accounts:
        if account.parent_id is not None:
            children.setdefault(account.parent_id, []).append(account.id)
    result: list[int] = []
    stack = [account_id]
    while stack:
        current = stack.pop()
        result.append(current)
        stack.extend(children.get(current, []))
    return sorted(result)


def trial_balance(
    session: Session,
    ledger_id: int,
    start_date: date,
    end_date: date,
    *,
    rollup: bool = False,
) -> list[TrialBalanceRow]:
    """科目余额表。

    - 默认返回科目自身金额，不含子树汇总；``rollup=True`` 时每行包含其整棵子树。
    - 期初、发生额、期末三项全为零的科目不返回。
    - 按科目编码升序。
    """
    ledger = _require_ledger(session, ledger_id)
    _validate_period(ledger, start_date, end_date)

    accounts = list(
        session.scalars(
            select(Account)
            .where(Account.ledger_id == ledger_id)
            .order_by(Account.code)
        )
    )
    opening = _opening_balances(session, ledger, start_date)
    activity = _period_activity(session, ledger_id, start_date, end_date)

    children: dict[int, list[int]] = {}
    for account in accounts:
        if account.parent_id is not None:
            children.setdefault(account.parent_id, []).append(account.id)

    def subtree(root_id: int) -> list[int]:
        result: list[int] = []
        stack = [root_id]
        while stack:
            current = stack.pop()
            result.append(current)
            stack.extend(children.get(current, []))
        return result

    rows: list[TrialBalanceRow] = []
    for account in accounts:
        if rollup:
            ids = subtree(account.id)
            opening_signed = sum(opening.get(item, 0) for item in ids)
            period_debit = sum(activity.get(item, (0, 0))[0] for item in ids)
            period_credit = sum(activity.get(item, (0, 0))[1] for item in ids)
        else:
            opening_signed = opening.get(account.id, 0)
            period_debit, period_credit = activity.get(account.id, (0, 0))
        closing_signed = opening_signed + period_debit - period_credit
        if (
            opening_signed == 0
            and period_debit == 0
            and period_credit == 0
            and closing_signed == 0
        ):
            continue
        rows.append(
            TrialBalanceRow(
                account_id=account.id,
                code=account.code,
                name=account.name,
                type=account.type,
                normal_side=account.normal_side,
                level=account.level,
                is_leaf=account.is_leaf,
                opening_signed=opening_signed,
                period_debit=period_debit,
                period_credit=period_credit,
                closing_signed=closing_signed,
            )
        )
    return rows


def journal(
    session: Session,
    ledger_id: int,
    start_date: date,
    end_date: date,
    *,
    account_id: int | None = None,
) -> list[JournalLine]:
    """序时账。

    按 (posting_date, voucher_id, line_no) 升序。
    ``account_id`` 给定时按该科目子树过滤（含自身）。
    object_code 为分录关联的台账对象编号，未关联时为 None。
    """
    ledger = _require_ledger(session, ledger_id)
    _validate_period(ledger, start_date, end_date)

    account_ids: list[int] | None = None
    if account_id is not None:
        _require_account(session, ledger_id, account_id)
        account_ids = descendant_account_ids(session, ledger_id, account_id)
    return _posted_entry_lines(
        session, ledger_id, start_date, end_date, account_ids=account_ids
    )


def account_ledger(
    session: Session,
    ledger_id: int,
    account_id: int,
    start_date: date,
    end_date: date,
) -> AccountLedger:
    """科目明细账：期初、逐行发生与移动余额、期末。

    ``account_id`` 可以是汇总科目，此时包含其子树的全部分录。
    running_signed 从 opening_signed 开始逐笔累加（借正贷负）。
    """
    ledger = _require_ledger(session, ledger_id)
    _validate_period(ledger, start_date, end_date)
    account = _require_account(session, ledger_id, account_id)

    account_ids = descendant_account_ids(session, ledger_id, account_id)
    opening = _opening_balances(session, ledger, start_date)
    opening_signed = sum(opening.get(item, 0) for item in account_ids)

    # 期初类凭证已经并入 opening_signed，不能再作为本期逐行发生额重复出现。
    lines = _posted_entry_lines(
        session,
        ledger_id,
        start_date,
        end_date,
        account_ids=account_ids,
        kinds=ACTIVITY_KINDS,
    )

    running = opening_signed
    period_debit = 0
    period_credit = 0
    rows: list[AccountLedgerRow] = []
    for line in lines:
        running += line.debit_minor - line.credit_minor
        period_debit += line.debit_minor
        period_credit += line.credit_minor
        rows.append(
            AccountLedgerRow(
                entry_id=line.entry_id,
                voucher_id=line.voucher_id,
                number=line.number,
                kind=line.kind,
                posting_date=line.posting_date,
                description=line.description,
                line_no=line.line_no,
                debit_minor=line.debit_minor,
                credit_minor=line.credit_minor,
                memo=line.memo,
                running_signed=running,
            )
        )

    return AccountLedger(
        account_id=account.id,
        code=account.code,
        name=account.name,
        opening_signed=opening_signed,
        rows=tuple(rows),
        period_debit=period_debit,
        period_credit=period_credit,
        closing_signed=opening_signed + period_debit - period_credit,
    )


def object_balances(
    session: Session,
    ledger_id: int,
    as_of: date,
    *,
    include_inactive: bool = False,
) -> list[ObjectBalance]:
    """截至 as_of（含）的台账对象汇总，按对象编号升序。

    按 ledger_object_accounts.purpose 分桶累计已记账分录：
    cost=借-贷，accum_depreciation=贷-借，depreciation_expense=借-贷，
    principal=贷-借，interest=贷-借。
    未关联对象的分录不进入任何卡片；资产净值=原值-累计折旧。
    """
    stmt = select(LedgerObject).where(LedgerObject.ledger_id == ledger_id)
    if not include_inactive:
        stmt = stmt.where(LedgerObject.is_active.is_(True))
    objects = list(session.scalars(stmt.order_by(LedgerObject.code)))

    sums = _object_sums(session, ledger_id, as_of)
    return [
        _object_balance_from_sums(item, sums.get(item.id, {}))
        for item in objects
    ]


def object_balance(
    session: Session,
    ledger_id: int,
    object_code: str,
    as_of: date,
) -> ObjectBalance:
    """按台账编号取单个对象汇总；不存在时抛 NotFoundError。"""
    item = session.scalar(
        select(LedgerObject).where(
            LedgerObject.ledger_id == ledger_id,
            LedgerObject.code == object_code,
        )
    )
    if item is None:
        raise NotFoundError(f"台账对象不存在：{object_code}")
    sums = _object_sums(session, ledger_id, as_of, object_id=item.id)
    return _object_balance_from_sums(item, sums.get(item.id, {}))


def _require_ledger(session: Session, ledger_id: int) -> Ledger:
    ledger = session.get(Ledger, ledger_id)
    if ledger is None:
        raise NotFoundError("账套不存在")
    return ledger


def _require_account(session: Session, ledger_id: int, account_id: int) -> Account:
    account = session.get(Account, account_id)
    if account is None or account.ledger_id != ledger_id:
        raise NotFoundError(f"科目不存在：{account_id}")
    return account


def _validate_period(ledger: Ledger, start_date: date, end_date: date) -> None:
    if start_date > end_date:
        raise ValidationError("报表起始日不能晚于结束日")
    if start_date < ledger.opening_date:
        raise ValidationError("报表区间不能早于建账日")


def _opening_balances(
    session: Session, ledger: Ledger, start_date: date
) -> dict[int, int]:
    """起始日之前的累计借-贷；起始日等于建账日时并入当天的期初类凭证。"""
    sums = _signed_sums_by_account(
        session,
        ledger.id,
        Voucher.posting_date < start_date,
    )
    if start_date == ledger.opening_date:
        # 期初凭证记在起始日当天，不属于"起始日之前"，必须单独并入期初。
        extra = _signed_sums_by_account(
            session,
            ledger.id,
            Voucher.posting_date == start_date,
            Voucher.kind.in_(OPENING_KINDS),
        )
        for account_id, amount in extra.items():
            sums[account_id] = sums.get(account_id, 0) + amount
    return sums


def _signed_sums_by_account(
    session: Session, ledger_id: int, *conditions
) -> dict[int, int]:
    stmt = (
        select(
            VoucherEntry.account_id,
            func.sum(VoucherEntry.debit_minor - VoucherEntry.credit_minor),
        )
        .join(Voucher, Voucher.id == VoucherEntry.voucher_id)
        .where(
            Voucher.ledger_id == ledger_id,
            Voucher.status == "posted",
            *conditions,
        )
        .group_by(VoucherEntry.account_id)
    )
    return {
        account_id: int(total or 0)
        for account_id, total in session.execute(stmt)
    }


def _period_activity(
    session: Session,
    ledger_id: int,
    start_date: date,
    end_date: date,
) -> dict[int, tuple[int, int]]:
    stmt = (
        select(
            VoucherEntry.account_id,
            func.sum(VoucherEntry.debit_minor),
            func.sum(VoucherEntry.credit_minor),
        )
        .join(Voucher, Voucher.id == VoucherEntry.voucher_id)
        .where(
            Voucher.ledger_id == ledger_id,
            Voucher.status == "posted",
            Voucher.kind.in_(ACTIVITY_KINDS),
            Voucher.posting_date >= start_date,
            Voucher.posting_date <= end_date,
        )
        .group_by(VoucherEntry.account_id)
    )
    return {
        account_id: (int(debit or 0), int(credit or 0))
        for account_id, debit, credit in session.execute(stmt)
    }


def _posted_entry_lines(
    session: Session,
    ledger_id: int,
    start_date: date,
    end_date: date,
    *,
    account_ids: list[int] | None = None,
    kinds: tuple[str, ...] | None = None,
) -> list[JournalLine]:
    stmt = (
        select(
            VoucherEntry.id,
            Voucher.id,
            Voucher.number,
            Voucher.kind,
            Voucher.posting_date,
            Voucher.description,
            VoucherEntry.line_no,
            VoucherEntry.account_id,
            Account.code,
            Account.name,
            VoucherEntry.debit_minor,
            VoucherEntry.credit_minor,
            VoucherEntry.memo,
            LedgerObject.code,
        )
        .join(Voucher, Voucher.id == VoucherEntry.voucher_id)
        .join(Account, Account.id == VoucherEntry.account_id)
        .outerjoin(
            EntryLedgerObject, EntryLedgerObject.entry_id == VoucherEntry.id
        )
        .outerjoin(
            LedgerObject, LedgerObject.id == EntryLedgerObject.object_id
        )
        .where(
            Voucher.ledger_id == ledger_id,
            Voucher.status == "posted",
            Voucher.posting_date >= start_date,
            Voucher.posting_date <= end_date,
        )
        .order_by(Voucher.posting_date, Voucher.id, VoucherEntry.line_no)
    )
    if account_ids is not None:
        stmt = stmt.where(VoucherEntry.account_id.in_(account_ids))
    if kinds is not None:
        stmt = stmt.where(Voucher.kind.in_(kinds))

    return [
        JournalLine(
            entry_id=entry_id,
            voucher_id=voucher_id,
            number=number,
            kind=kind,
            posting_date=posting_date,
            description=description,
            line_no=line_no,
            account_id=account_row_id,
            account_code=account_code,
            account_name=account_name,
            debit_minor=int(debit_minor),
            credit_minor=int(credit_minor),
            memo=memo,
            object_code=object_code,
        )
        for (
            entry_id,
            voucher_id,
            number,
            kind,
            posting_date,
            description,
            line_no,
            account_row_id,
            account_code,
            account_name,
            debit_minor,
            credit_minor,
            memo,
            object_code,
        ) in session.execute(stmt)
    ]


def _object_sums(
    session: Session,
    ledger_id: int,
    as_of: date,
    *,
    object_id: int | None = None,
) -> dict[int, dict[str, int]]:
    """按对象 + 用途累计已记账分录，返回 {object_id: {purpose: 有符号金额}}。"""
    stmt = (
        select(
            EntryLedgerObject.object_id,
            LedgerObjectAccount.purpose,
            func.sum(VoucherEntry.debit_minor),
            func.sum(VoucherEntry.credit_minor),
        )
        .join(VoucherEntry, VoucherEntry.id == EntryLedgerObject.entry_id)
        .join(Voucher, Voucher.id == VoucherEntry.voucher_id)
        .join(LedgerObject, LedgerObject.id == EntryLedgerObject.object_id)
        .join(
            LedgerObjectAccount,
            and_(
                LedgerObjectAccount.object_id == EntryLedgerObject.object_id,
                LedgerObjectAccount.account_id == VoucherEntry.account_id,
            ),
        )
        .where(
            LedgerObject.ledger_id == ledger_id,
            Voucher.ledger_id == ledger_id,
            Voucher.status == "posted",
            Voucher.posting_date <= as_of,
        )
        .group_by(EntryLedgerObject.object_id, LedgerObjectAccount.purpose)
    )
    if object_id is not None:
        stmt = stmt.where(EntryLedgerObject.object_id == object_id)

    sums: dict[int, dict[str, int]] = {}
    for obj_id, purpose, debit, credit in session.execute(stmt):
        debit_minor = int(debit or 0)
        credit_minor = int(credit or 0)
        if purpose in ("cost", "depreciation_expense"):
            amount = debit_minor - credit_minor
        else:
            # accum_depreciation / principal / interest：贷方为正。
            amount = credit_minor - debit_minor
        sums.setdefault(obj_id, {})[purpose] = amount
    return sums


def _object_balance_from_sums(
    item: LedgerObject, sums: dict[str, int]
) -> ObjectBalance:
    return ObjectBalance(
        object_id=item.id,
        code=item.code,
        name=item.name,
        object_type=item.object_type,
        original_cost_minor=sums.get("cost", 0),
        accum_depreciation_minor=sums.get("accum_depreciation", 0),
        depreciation_expense_minor=sums.get("depreciation_expense", 0),
        principal_minor=sums.get("principal", 0),
        interest_minor=sums.get("interest", 0),
    )


def object_coverage(
    session: Session, ledger_id: int, as_of: date
) -> list[ObjectCoverageRow]:
    """纳入台账管理的科目：总账余额、已关联对象金额、未分配金额。

    对象合计 + 未分配 = 同口径总账余额；未分配金额必须显式单列。
    """
    accounts = {
        account.id: account
        for account in session.scalars(
            select(Account).where(Account.ledger_id == ledger_id)
        )
    }
    managed_ids = {
        account_id
        for account_id in session.scalars(
            select(LedgerObjectAccount.account_id)
            .join(LedgerObject, LedgerObject.id == LedgerObjectAccount.object_id)
            .where(LedgerObject.ledger_id == ledger_id)
        )
    }
    if not managed_ids:
        return []

    def totals(statement):
        return {
            account_id: (int(debit or 0), int(credit or 0))
            for account_id, debit, credit in session.execute(statement)
        }

    total_stmt = (
        select(
            VoucherEntry.account_id,
            func.sum(VoucherEntry.debit_minor),
            func.sum(VoucherEntry.credit_minor),
        )
        .join(Voucher, Voucher.id == VoucherEntry.voucher_id)
        .where(
            Voucher.ledger_id == ledger_id,
            Voucher.status == "posted",
            Voucher.posting_date <= as_of,
            VoucherEntry.account_id.in_(managed_ids),
        )
        .group_by(VoucherEntry.account_id)
    )
    assigned_stmt = (
        select(
            VoucherEntry.account_id,
            func.sum(VoucherEntry.debit_minor),
            func.sum(VoucherEntry.credit_minor),
        )
        .join(Voucher, Voucher.id == VoucherEntry.voucher_id)
        .join(EntryLedgerObject, EntryLedgerObject.entry_id == VoucherEntry.id)
        .join(LedgerObject, LedgerObject.id == EntryLedgerObject.object_id)
        .where(
            Voucher.ledger_id == ledger_id,
            Voucher.status == "posted",
            Voucher.posting_date <= as_of,
            VoucherEntry.account_id.in_(managed_ids),
            LedgerObject.ledger_id == ledger_id,
        )
        .group_by(VoucherEntry.account_id)
    )
    totals_map = totals(total_stmt)
    assigned_map = totals(assigned_stmt)

    rows: list[ObjectCoverageRow] = []
    for account_id in managed_ids:
        account = accounts.get(account_id)
        if account is None:
            continue
        debit, credit = totals_map.get(account_id, (0, 0))
        if account.normal_side == "debit":
            total_signed = debit - credit
        else:
            total_signed = credit - debit
        debit, credit = assigned_map.get(account_id, (0, 0))
        if account.normal_side == "debit":
            assigned_signed = debit - credit
        else:
            assigned_signed = credit - debit
        rows.append(
            ObjectCoverageRow(
                account_id=account.id,
                code=account.code,
                name=account.name,
                total_signed=total_signed,
                assigned_signed=assigned_signed,
                unassigned_signed=total_signed - assigned_signed,
            )
        )
    rows.sort(key=lambda row: row.code)
    return rows
