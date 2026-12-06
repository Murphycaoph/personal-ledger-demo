"""账户对账：账单余额 vs 账面余额，并核对流水与分录三方勾稽。

- 金额都按账户正常方向（资产借正、负债贷正），与银行/信用卡账单一致。
- 结果字段：账单期末/期初、原始流水净额、已过账流水净额、在途金额、账面余额、差异。
- 匹配条件：账单期末 = 账面余额；给了期初时还要求「期初 + 流水净额 = 期末」；
  已过账流水净额必须与关联分录净额一致。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..models import (
    Account,
    EntrySource,
    RawTransaction,
    Reconciliation,
    Voucher,
    VoucherEntry,
)
from .errors import NotFoundError, ValidationError
from .periods import month_bounds

POSTED_RAW_STATUSES = ("posted",)


def _raw_date():
    """对账日期口径：优先入账日；银行流水没有入账日时退回交易日。"""
    return func.coalesce(
        RawTransaction.posting_date, RawTransaction.transaction_date
    )


def account_balance(
    session: Session, ledger_id: int, account_id: int, as_of: date
) -> int:
    """截至 as_of（含）的账户余额，按正常方向计算。"""
    account = session.get(Account, account_id)
    if account is None or account.ledger_id != ledger_id:
        raise NotFoundError("账户不存在或不属于本账套")
    debit_total, credit_total = session.execute(
        select(
            func.coalesce(func.sum(VoucherEntry.debit_minor), 0),
            func.coalesce(func.sum(VoucherEntry.credit_minor), 0),
        )
        .select_from(VoucherEntry)
        .join(Voucher, Voucher.id == VoucherEntry.voucher_id)
        .where(
            Voucher.ledger_id == ledger_id,
            Voucher.status == "posted",
            VoucherEntry.account_id == account_id,
            Voucher.posting_date <= as_of,
        )
    ).one()
    debit = int(debit_total or 0)
    credit = int(credit_total or 0)
    if account.normal_side == "debit":
        return debit - credit
    return credit - debit


def _raw_net(
    session: Session,
    ledger_id: int,
    account_id: int,
    start: date,
    end: date,
    *,
    posted_only: bool = False,
) -> int:
    statement = (
        select(func.coalesce(func.sum(RawTransaction.signed_minor), 0))
        .where(
            RawTransaction.ledger_id == ledger_id,
            RawTransaction.account_id == account_id,
            _raw_date() >= start,
            _raw_date() <= end,
            RawTransaction.status != "error",
            # 重导 occurrence 行（duplicate/review）不代表新增交易，不能计入
            # 外部流水净额，否则同一笔真实流水会被重复加总。
            RawTransaction.match_status.notin_(("duplicate", "review")),
        )
    )
    if posted_only:
        statement = statement.where(RawTransaction.status == "posted")
    return int(session.scalar(statement) or 0)


def _posted_entry_net(
    session: Session,
    ledger_id: int,
    account_id: int,
    start: date,
    end: date,
) -> int:
    """已过账且关联了本期原始流水的分录净额（借−贷）。"""
    return int(
        session.scalar(
            select(
                func.coalesce(
                    func.sum(VoucherEntry.debit_minor - VoucherEntry.credit_minor),
                    0,
                )
            )
            .select_from(VoucherEntry)
            .join(Voucher, Voucher.id == VoucherEntry.voucher_id)
            .join(EntrySource, EntrySource.entry_id == VoucherEntry.id)
            .join(RawTransaction, RawTransaction.id == EntrySource.raw_transaction_id)
            .where(
                Voucher.ledger_id == ledger_id,
                Voucher.status == "posted",
                VoucherEntry.account_id == account_id,
                RawTransaction.account_id == account_id,
                _raw_date() >= start,
                _raw_date() <= end,
            )
        )
        or 0
    )


def _account_or_raise(
    session: Session, ledger_id: int, account_id: int
) -> Account:
    account = session.get(Account, account_id)
    if account is None or account.ledger_id != ledger_id:
        raise NotFoundError("账户不存在或不属于本账套")
    return account


def _reconciliation_components(
    session: Session,
    ledger_id: int,
    account_id: int,
    start: date,
    end: date,
) -> tuple[Account, int, int, int, int]:
    """按账户正常方向计算账面余额与三组流水/分录净额。

    对账记录、关账门禁重算和页面摘要共用这一份口径，避免同一区间出现
    「保存时 matched、门禁重算却按另一套字段」的分叉。
    """
    account = _account_or_raise(session, ledger_id, account_id)
    book = account_balance(session, ledger_id, account_id, end)
    raw_net = _raw_net(session, ledger_id, account_id, start, end)
    posted_net = _raw_net(
        session, ledger_id, account_id, start, end, posted_only=True
    )
    entry_net = _posted_entry_net(session, ledger_id, account_id, start, end)
    if account.normal_side == "credit":
        # 负债类账户的流水方向与账面方向相反，这里统一换算成正常方向
        raw_net = -raw_net
        posted_net = -posted_net
        entry_net = -entry_net
    return account, book, raw_net, posted_net, entry_net


def _statement_problems(
    *,
    statement_balance_minor: int,
    statement_opening_minor: int | None,
    book_balance_minor: int,
    raw_net_minor: int,
    posted_net_minor: int,
    entry_net_minor: int,
    unexplained_in_transit_minor: int = 0,
) -> list[str]:
    """对账匹配条件；与 reconcile_period 保存口径保持完全一致。"""
    problems: list[str] = []
    if statement_balance_minor != book_balance_minor:
        problems.append("账单期末与账面余额不一致")
    if statement_opening_minor is not None:
        if statement_opening_minor + raw_net_minor != statement_balance_minor:
            problems.append("期初加流水净额不等于期末")
    if posted_net_minor != entry_net_minor:
        problems.append("已过账流水净额与关联分录净额不一致")
    if unexplained_in_transit_minor:
        problems.append("存在未解释的在途流水")
    return problems


def reconcile_period(
    session: Session,
    ledger_id: int,
    account_id: int,
    start: date,
    end: date,
    statement_balance_minor: int,
    *,
    statement_opening_minor: int | None = None,
    note: str | None = None,
) -> Reconciliation:
    """按实际账单区间（闭区间）记录或更新三方对账结果。"""
    if start > end:
        raise ValidationError("账单起始日不能晚于结束日")
    account, book, raw_net, posted_net, entry_net = _reconciliation_components(
        session, ledger_id, account_id, start, end
    )
    in_transit = raw_net - posted_net
    problems = _statement_problems(
        statement_balance_minor=statement_balance_minor,
        statement_opening_minor=statement_opening_minor,
        book_balance_minor=book,
        raw_net_minor=raw_net,
        posted_net_minor=posted_net,
        entry_net_minor=entry_net,
    )

    reconciliation = session.scalar(
        select(Reconciliation).where(
            Reconciliation.account_id == account_id,
            Reconciliation.start_date == start,
            Reconciliation.end_date == end,
        )
    )
    if reconciliation is None:
        reconciliation = Reconciliation(
            ledger_id=ledger_id,
            account_id=account_id,
            year=end.year,
            month=end.month,
            start_date=start,
            end_date=end,
        )
        session.add(reconciliation)
    reconciliation.year = end.year
    reconciliation.month = end.month
    reconciliation.start_date = start
    reconciliation.end_date = end
    reconciliation.statement_balance_minor = statement_balance_minor
    reconciliation.statement_opening_minor = statement_opening_minor
    reconciliation.raw_net_minor = raw_net
    reconciliation.posted_net_minor = posted_net
    reconciliation.in_transit_minor = in_transit
    reconciliation.book_balance_minor = book
    reconciliation.difference_minor = statement_balance_minor - book
    reconciliation.status = "variance" if problems else "matched"
    reconciliation.note = "；".join(problems) if problems else note
    session.flush()
    return reconciliation


def reconcile_account(
    session: Session,
    ledger_id: int,
    account_id: int,
    year: int,
    month: int,
    statement_balance_minor: int,
    *,
    statement_opening_minor: int | None = None,
    note: str | None = None,
) -> Reconciliation:
    """自然月快捷入口：内部换算成闭区间后走 reconcile_period。"""
    if not 1 <= month <= 12:
        raise ValidationError("月份必须在 1–12 之间")
    start, end = month_bounds(year, month)
    return reconcile_period(
        session,
        ledger_id,
        account_id,
        start,
        end,
        statement_balance_minor,
        statement_opening_minor=statement_opening_minor,
        note=note,
    )


def list_reconciliations(
    session: Session, ledger_id: int, year: int, month: int
) -> list[Reconciliation]:
    return list(
        session.scalars(
            select(Reconciliation)
            .where(
                Reconciliation.ledger_id == ledger_id,
                Reconciliation.year == year,
                Reconciliation.month == month,
            )
            .order_by(Reconciliation.account_id)
        )
    )



# ---------------------------------------------------------------------------
# 关账门禁：对账覆盖与新鲜度（A02）
# ---------------------------------------------------------------------------
#
# 关账不能只看“本月最后一条对账状态是 matched”。必须：
# - 该账户在关账月内被对账区间集合完整覆盖（允许机构账单跨月/多段）；
# - 覆盖用的记录按保存的外部证据（账单期末/期初）和当前账簿重算后仍 matched；
# - 重算使用当前流水的 raw_net / posted_net / entry_net，不信任历史差异字段；
# - 未解释的在途流水为零（ignored/duplicate 视为已解释）。
# 重算只读，不更新对账记录；过期记录由用户重新对账（同一区间 upsert）。


def reconciliation_bounds(reconciliation: Reconciliation) -> tuple[date, date]:
    """实际账单区间（闭区间）；旧记录缺起止日时按 year/month 自然月解释。"""
    fallback_start, fallback_end = month_bounds(
        reconciliation.year, reconciliation.month
    )
    start = reconciliation.start_date or fallback_start
    end = reconciliation.end_date or fallback_end
    if start > end:
        raise ValidationError(
            f"对账记录 {reconciliation.id} 的账单区间不合法：起始日不能晚于结束日"
        )
    return start, end


def _explained_in_transit_net(
    session: Session,
    ledger_id: int,
    account: Account,
    start: date,
    end: date,
) -> int:
    """已解释的在途流水净额：ignored/duplicate 且不是重导 occurrence。"""
    value = session.scalar(
        select(func.coalesce(func.sum(RawTransaction.signed_minor), 0)).where(
            RawTransaction.ledger_id == ledger_id,
            RawTransaction.account_id == account.id,
            _raw_date() >= start,
            _raw_date() <= end,
            RawTransaction.status.in_(("ignored", "duplicate")),
            RawTransaction.match_status.notin_(("duplicate", "review")),
        )
    )
    net = int(value or 0)
    if account.normal_side == "credit":
        return -net
    return net


@dataclass(frozen=True)
class ReconciliationRecompute:
    """按保存的外部证据 + 当前账簿重算的一条对账记录。"""

    reconciliation_id: int
    account_id: int
    start_date: date
    end_date: date
    stored_status: str
    statement_balance_minor: int
    statement_opening_minor: int | None
    book_balance_minor: int
    raw_net_minor: int
    posted_net_minor: int
    entry_net_minor: int
    in_transit_minor: int
    unexplained_in_transit_minor: int
    difference_minor: int
    problems: tuple[str, ...]

    @property
    def matched(self) -> bool:
        return not self.problems

    @property
    def fresh(self) -> bool:
        """保存状态与重算结论都 matched，才可用于关账覆盖。"""
        return self.stored_status == "matched" and self.matched


def recompute_reconciliation(
    session: Session,
    ledger_id: int,
    reconciliation: Reconciliation,
    *,
    require_in_transit_explained: bool = True,
) -> ReconciliationRecompute:
    """只读重算：账单期末/期初固定，账簿与流水取当前值。"""
    if reconciliation.ledger_id != ledger_id:
        raise NotFoundError("对账记录不属于本账套")
    start, end = reconciliation_bounds(reconciliation)
    account, book, raw_net, posted_net, entry_net = _reconciliation_components(
        session, ledger_id, reconciliation.account_id, start, end
    )
    in_transit = raw_net - posted_net
    explained = (
        _explained_in_transit_net(session, ledger_id, account, start, end)
        if require_in_transit_explained
        else 0
    )
    unexplained = in_transit - explained
    problems = _statement_problems(
        statement_balance_minor=reconciliation.statement_balance_minor,
        statement_opening_minor=reconciliation.statement_opening_minor,
        book_balance_minor=book,
        raw_net_minor=raw_net,
        posted_net_minor=posted_net,
        entry_net_minor=entry_net,
        unexplained_in_transit_minor=(
            unexplained if require_in_transit_explained else 0
        ),
    )
    return ReconciliationRecompute(
        reconciliation_id=reconciliation.id,
        account_id=reconciliation.account_id,
        start_date=start,
        end_date=end,
        stored_status=reconciliation.status,
        statement_balance_minor=reconciliation.statement_balance_minor,
        statement_opening_minor=reconciliation.statement_opening_minor,
        book_balance_minor=book,
        raw_net_minor=raw_net,
        posted_net_minor=posted_net,
        entry_net_minor=entry_net,
        in_transit_minor=in_transit,
        unexplained_in_transit_minor=unexplained,
        difference_minor=reconciliation.statement_balance_minor - book,
        problems=tuple(problems),
    )


def _merge_ranges(
    ranges: list[tuple[date, date]], start: date, end: date
) -> list[tuple[date, date]]:
    clipped: list[tuple[date, date]] = []
    for range_start, range_end in ranges:
        left = max(range_start, start)
        right = min(range_end, end)
        if left <= right:
            clipped.append((left, right))
    clipped.sort()
    merged: list[tuple[date, date]] = []
    for left, right in clipped:
        if merged and left <= merged[-1][1] + timedelta(days=1):
            merged[-1] = (merged[-1][0], max(merged[-1][1], right))
        else:
            merged.append((left, right))
    return merged


def _range_gaps(
    merged: list[tuple[date, date]], start: date, end: date
) -> list[tuple[date, date]]:
    gaps: list[tuple[date, date]] = []
    cursor = start
    for left, right in merged:
        if left > cursor:
            gaps.append((cursor, left - timedelta(days=1)))
        cursor = max(cursor, right + timedelta(days=1))
    if cursor <= end:
        gaps.append((cursor, end))
    return gaps


def _format_ranges(ranges: tuple[tuple[date, date], ...]) -> str:
    parts: list[str] = []
    for start, end in ranges:
        if start == end:
            parts.append(start.isoformat())
        else:
            parts.append(f"{start.isoformat()} 至 {end.isoformat()}")
    return "、".join(parts)


@dataclass(frozen=True)
class ReconciliationCoverage:
    """某账户在关账月内的对账覆盖与新鲜度结果（只读）。"""

    account_id: int
    period_start: date
    period_end: date
    records: tuple[ReconciliationRecompute, ...]
    valid_records: tuple[ReconciliationRecompute, ...]
    stale_records: tuple[ReconciliationRecompute, ...]
    valid_ranges: tuple[tuple[date, date], ...]
    missing_ranges: tuple[tuple[date, date], ...]
    uncovered_ranges: tuple[tuple[date, date], ...]
    problems: tuple[str, ...]

    @property
    def covered(self) -> bool:
        """当前账簿重算后仍 matched 的记录是否覆盖整个关账月。"""
        return not self.missing_ranges


def build_reconciliation_coverage(
    session: Session,
    ledger_id: int,
    account_id: int,
    start: date,
    end: date,
) -> ReconciliationCoverage:
    """汇总账户在 [start, end] 的对账覆盖并逐条重算。

    - missing_ranges：用“重算后仍 matched”的记录覆盖时缺的日期；
    - uncovered_ranges：即使把 variance/过期记录也算进来仍缺的日期；
    - stale_records：区间相交、但不能用于覆盖的记录及重算原因。
    """
    if start > end:
        raise ValidationError("对账覆盖起始日不能晚于结束日")
    _account_or_raise(session, ledger_id, account_id)
    reconciliations = list(
        session.scalars(
            select(Reconciliation)
            .where(
                Reconciliation.ledger_id == ledger_id,
                Reconciliation.account_id == account_id,
            )
            .order_by(Reconciliation.start_date, Reconciliation.id)
        )
    )
    intersecting: list[tuple[Reconciliation, date, date]] = []
    for reconciliation in reconciliations:
        record_start, record_end = reconciliation_bounds(reconciliation)
        if record_start <= end and record_end >= start:
            intersecting.append((reconciliation, record_start, record_end))

    recomputes: list[ReconciliationRecompute] = []
    valid: list[ReconciliationRecompute] = []
    stale: list[ReconciliationRecompute] = []
    for reconciliation, _record_start, _record_end in intersecting:
        result = recompute_reconciliation(
            session, ledger_id, reconciliation, require_in_transit_explained=True
        )
        recomputes.append(result)
        if result.fresh:
            valid.append(result)
        else:
            stale.append(result)

    valid_ranges = tuple(
        _merge_ranges(
            [(item.start_date, item.end_date) for item in valid], start, end
        )
    )
    all_ranges = tuple(
        _merge_ranges(
            [
                (record_start, record_end)
                for _reconciliation, record_start, record_end in intersecting
            ],
            start,
            end,
        )
    )
    missing_ranges = tuple(_range_gaps(list(valid_ranges), start, end))
    uncovered_ranges = tuple(_range_gaps(list(all_ranges), start, end))

    problems: list[str] = []
    if missing_ranges:
        if uncovered_ranges:
            problems.append(f"对账未覆盖：{_format_ranges(uncovered_ranges)}")
        for item in stale:
            reason = "；".join(item.problems)
            if not reason:
                reason = f"历史状态为 {item.stored_status}"
            problems.append(
                f"对账记录 {item.start_date.isoformat()} 至 "
                f"{item.end_date.isoformat()} 不能用于覆盖：{reason}；请重新对账"
            )

    return ReconciliationCoverage(
        account_id=account_id,
        period_start=start,
        period_end=end,
        records=tuple(recomputes),
        valid_records=tuple(valid),
        stale_records=tuple(stale),
        valid_ranges=valid_ranges,
        missing_ranges=missing_ranges,
        uncovered_ranges=uncovered_ranges,
        problems=tuple(problems),
    )
