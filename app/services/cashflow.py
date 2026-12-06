"""现金流分类与现金流量表。

规则（docs/MILESTONE2_REPORTS_DESIGN.md 第 3 节）：

- 只有现金类科目的分录需要分类；期初类凭证不产生现金流。
- 现金互转用 ``INTERNAL`` 项目标记，不进三类活动小计。
- 分类金额之和必须等于分录的有符号金额；未分类的分录计入"待分类"。
- 待分类笔数 > 0 时该期间不能关账。
- 冲销凭证的分配由过账服务按原方向反向复制。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from ..models import (
    Account,
    CashflowAllocation,
    CashflowItem,
    Ledger,
    Voucher,
    VoucherEntry,
)
from .errors import NotFoundError, ValidationError
from .periods import get_period, month_bounds
from .report_layout import BASIC, rows_for
from .reports import CashFlowResult, ReportRowResult

OPENING_KINDS = ("opening", "opening_correction")
INTERNAL_CODE = "INTERNAL"
ACTIVITY_CODES = ("daily", "investing", "financing")


@dataclass(frozen=True)
class AllocationPart:
    item_code: str
    signed_minor: int


def item_definitions() -> list[tuple[str, str | None, int, str, str]]:
    """从报表骨架生成现金流项目定义（含内部转移）。"""
    definitions: list[tuple[str, str | None, int, str, str]] = []
    for row in rows_for("cash_flow"):
        if row.activity in ACTIVITY_CODES and row.code not in (
            "DAILY",
            "INVEST",
            "FINANCE",
        ):
            definitions.append(
                (row.code, row.parent, row.level, row.activity, row.label)
            )
    definitions.append((INTERNAL_CODE, None, 1, "internal", "内部转移"))
    return definitions


def ensure_cashflow_items(session: Session, ledger_id: int) -> int:
    """幂等初始化现金流项目；返回项目总数。"""
    existing = {
        item.code: item
        for item in session.scalars(
            select(CashflowItem).where(CashflowItem.ledger_id == ledger_id)
        )
    }
    for order, (code, parent, level, activity, label) in enumerate(
        item_definitions()
    ):
        item = existing.get(code)
        if item is None:
            session.add(
                CashflowItem(
                    ledger_id=ledger_id,
                    code=code,
                    parent_code=parent,
                    level=level,
                    activity=activity,
                    label=label,
                    sort_order=order,
                )
            )
        else:
            item.parent_code = parent
            item.level = level
            item.activity = activity
            item.label = label
            item.sort_order = order
    session.flush()
    return len(item_definitions())


def item_by_code(
    session: Session, ledger_id: int, code: str
) -> CashflowItem:
    item = session.scalar(
        select(CashflowItem).where(
            CashflowItem.ledger_id == ledger_id, CashflowItem.code == code
        )
    )
    if item is None:
        raise NotFoundError(f"现金流项目不存在：{code}")
    return item


def allocate(
    session: Session, entry_id: int, parts: list[AllocationPart]
) -> None:
    """为一条现金分录设置分类；传空列表表示清空分类（退回待分类）。"""
    entry = session.get(VoucherEntry, entry_id)
    if entry is None:
        raise NotFoundError("分录不存在")
    voucher = session.get(Voucher, entry.voucher_id)
    if voucher is None:
        raise NotFoundError("凭证不存在")
    if voucher.status != "posted":
        raise ValidationError("只能为已记账凭证分类")
    if voucher.kind in OPENING_KINDS:
        raise ValidationError("期初类凭证不参与现金流")
    period = get_period(
        session, voucher.ledger_id, voucher.posting_date.year, voucher.posting_date.month
    )
    if period is not None and period.status == "closed":
        raise ValidationError("期间已锁定，不能修改现金流分类")
    account = session.get(Account, entry.account_id)
    if account is None or not account.is_cash:
        raise ValidationError("只有现金科目分录需要现金流分类")

    if not parts:
        session.execute(
            delete(CashflowAllocation).where(
                CashflowAllocation.entry_id == entry.id
            )
        )
        session.flush()
        return

    signed_total = entry.debit_minor - entry.credit_minor
    seen: set[str] = set()
    total = 0
    resolved: list[tuple[CashflowItem, int]] = []
    for part in parts:
        if part.item_code in seen:
            raise ValidationError(f"同一项目不能重复：{part.item_code}")
        seen.add(part.item_code)
        if part.signed_minor == 0:
            raise ValidationError("分类金额不能为零")
        item = item_by_code(session, voucher.ledger_id, part.item_code)
        children = session.scalar(
            select(func.count())
            .select_from(CashflowItem)
            .where(
                CashflowItem.ledger_id == voucher.ledger_id,
                CashflowItem.parent_code == item.code,
            )
        )
        if children:
            raise ValidationError(f"不能分配到汇总项目：{item.code} {item.label}")
        resolved.append((item, part.signed_minor))
        total += part.signed_minor

    if total != signed_total:
        raise ValidationError(
            f"分类金额之和 {total} 分与分录金额 {signed_total} 分不一致"
        )

    session.execute(
        delete(CashflowAllocation).where(CashflowAllocation.entry_id == entry.id)
    )
    for item, amount in resolved:
        session.add(
            CashflowAllocation(
                entry_id=entry.id, item_id=item.id, signed_minor=amount
            )
        )
    session.flush()


def unclassified_entries(
    session: Session, ledger_id: int, start: date, end: date
) -> list[VoucherEntry]:
    cash_ids = [
        account_id
        for account_id in session.scalars(
            select(Account.id).where(
                Account.ledger_id == ledger_id, Account.is_cash.is_(True)
            )
        )
    ]
    if not cash_ids:
        return []
    statement = (
        select(VoucherEntry)
        .join(Voucher, Voucher.id == VoucherEntry.voucher_id)
        .outerjoin(
            CashflowAllocation, CashflowAllocation.entry_id == VoucherEntry.id
        )
        .where(
            Voucher.ledger_id == ledger_id,
            Voucher.status == "posted",
            Voucher.kind.notin_(OPENING_KINDS),
            Voucher.posting_date >= start,
            Voucher.posting_date <= end,
            VoucherEntry.account_id.in_(cash_ids),
            CashflowAllocation.id.is_(None),
        )
        .order_by(Voucher.posting_date, Voucher.id, VoucherEntry.line_no)
    )
    return list(session.scalars(statement))


def assert_period_ready_to_close(
    session: Session, ledger_id: int, year: int, month: int
) -> None:
    start, end = month_bounds(year, month)
    pending = unclassified_entries(session, ledger_id, start, end)
    if pending:
        net = sum(entry.debit_minor - entry.credit_minor for entry in pending)
        raise ValidationError(
            f"{year} 年 {month} 月还有 {len(pending)} 笔现金分录待分类"
            f"（净额 {net} 分），不能关账"
        )


def cash_flow(
    session: Session, ledger_id: int, start: date, end: date
) -> CashFlowResult:
    ledger = session.get(Ledger, ledger_id)
    if ledger is None:
        raise NotFoundError("账套不存在")
    if start > end:
        raise ValidationError("报表起始日不能晚于结束日")
    if start < ledger.opening_date:
        raise ValidationError("报表区间不能早于建账日")

    item_count = session.scalar(
        select(func.count())
        .select_from(CashflowItem)
        .where(CashflowItem.ledger_id == ledger_id)
    )
    if not item_count:
        raise ValidationError("现金流项目尚未初始化，请先运行种子命令")

    allocation_rows = session.execute(
        select(
            CashflowItem.code,
            CashflowItem.activity,
            func.sum(CashflowAllocation.signed_minor),
        )
        .select_from(CashflowAllocation)
        .join(VoucherEntry, VoucherEntry.id == CashflowAllocation.entry_id)
        .join(Voucher, Voucher.id == VoucherEntry.voucher_id)
        .join(CashflowItem, CashflowItem.id == CashflowAllocation.item_id)
        .where(
            Voucher.ledger_id == ledger_id,
            Voucher.status == "posted",
            Voucher.posting_date >= start,
            Voucher.posting_date <= end,
        )
        .group_by(CashflowItem.code, CashflowItem.activity)
    )
    item_amounts: dict[str, int] = {}
    item_activity: dict[str, str] = {}
    for code, activity, amount in allocation_rows:
        item_amounts[code] = int(amount or 0)
        item_activity[code] = activity

    items = {
        item.code: item
        for item in session.scalars(
            select(CashflowItem).where(CashflowItem.ledger_id == ledger_id)
        )
    }

    # 一级汇总项目（D06）由子项求和
    amounts: dict[str, int] = {}
    for code, item in items.items():
        if item.parent_code is None:
            continue
        amounts[item.parent_code] = amounts.get(item.parent_code, 0) + item_amounts.get(
            code, 0
        )

    activity_codes = {"daily": "DAILY", "investing": "INVEST", "financing": "FINANCE"}
    for activity, row_code in activity_codes.items():
        total = 0
        for code, item in items.items():
            if item.parent_code is not None or item.activity != activity:
                continue
            total += amounts.get(code, item_amounts.get(code, 0))
        amounts[row_code] = total

    pending = unclassified_entries(session, ledger_id, start, end)
    unclassified_minor = sum(
        entry.debit_minor - entry.credit_minor for entry in pending
    )
    amounts["UNCLS"] = unclassified_minor

    opening_cash = _cash_signed(session, ledger_id, before=start)
    if start == ledger.opening_date:
        opening_cash += _cash_signed(
            session, ledger_id, on=start, kinds=OPENING_KINDS
        )
    closing_cash = _cash_signed(session, ledger_id, through=end)

    amounts["COPEN"] = opening_cash
    amounts["CNET"] = closing_cash - opening_cash
    amounts["CCLOSE"] = closing_cash

    if amounts["CNET"] != (
        amounts["DAILY"] + amounts["INVEST"] + amounts["FINANCE"] + amounts["UNCLS"]
    ):
        raise ValidationError("现金流量表不平衡：活动净额与现金变动不一致")

    rows = _assemble(amounts, item_amounts)
    return CashFlowResult(
        section="cash_flow",
        start_date=start,
        end_date=end,
        mapping_version_id=0,
        rows=rows,
        unclassified_count=len(pending),
    )


def cash_balance(
    session: Session, ledger_id: int, as_of: date
) -> int:
    """截至 as_of 的现金余额（借−贷，含期初凭证）。"""
    return _cash_signed(session, ledger_id, through=as_of)


def _cash_signed(
    session: Session,
    ledger_id: int,
    *,
    before: date | None = None,
    through: date | None = None,
    on: date | None = None,
    kinds: tuple[str, ...] | None = None,
) -> int:
    statement = (
        select(
            func.coalesce(
                func.sum(VoucherEntry.debit_minor - VoucherEntry.credit_minor), 0
            )
        )
        .select_from(VoucherEntry)
        .join(Voucher, Voucher.id == VoucherEntry.voucher_id)
        .join(Account, Account.id == VoucherEntry.account_id)
        .where(
            Voucher.ledger_id == ledger_id,
            Voucher.status == "posted",
            Account.is_cash.is_(True),
        )
    )
    if before is not None:
        statement = statement.where(Voucher.posting_date < before)
    if through is not None:
        statement = statement.where(Voucher.posting_date <= through)
    if on is not None:
        statement = statement.where(Voucher.posting_date == on)
    if kinds is not None:
        statement = statement.where(Voucher.kind.in_(kinds))
    return int(session.scalar(statement) or 0)


def _assemble(
    amounts: dict[str, int], item_amounts: dict[str, int]
) -> tuple[ReportRowResult, ...]:
    rows: list[ReportRowResult] = []
    for row in rows_for("cash_flow"):
        amount = amounts.get(row.code, 0)
        if row.kind == BASIC:
            amount = item_amounts.get(row.code, 0)
        rows.append(
            ReportRowResult(
                code=row.code,
                label=row.label,
                kind=row.kind,
                level=row.level,
                parent=row.parent,
                amount_minor=amount,
            )
        )
    return tuple(rows)
