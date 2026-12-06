"""消费分期台账服务：付款分录分配是核销的唯一真源。

口径
====
- 一笔付款凭证冲减分期债权人负债（信用卡 2001/消费信贷 2002/长期借款 2301–2303）的**借记分录**
  （``payment_entry_id``）可按实际本金核销一期或多期；分配金额只含本金，
  不含利息，一律正整数分。
- 硬约束：
  1. 同一付款分录的累计**有效**分配 ≤ 该分录 ``debit_minor``（实付本金）；
  2. 同一期次的累计**有效**分配 ≤ 该期 ``principal_minor``；
  3. 同一付款分录对同一期次最多一条分配：库内唯一约束
     ``uq_installment_allocation`` + 服务层中文报错。
- 分配有效性由付款分录所属凭证推出，与往来结算
  ``counterparty._settlement_is_effective`` 同口径：凭证必须 ``posted``；
  ``as_of`` 不为空时，凭证记账日不得晚于 ``as_of``；若存在已记账冲销凭证，
  冲销日 ≤ ``as_of`` 时失效（``as_of`` 为空时任何已记账冲销都视为失效）。
  冲销付款不物理删除分配行，只让分配失效，未还本金在查询时自动恢复。
- **期初已还兼容**：迁移前创建的计划用 ``paid_periods`` 把前 N 期直接标为
  ``paid``，但没有付款分录（真实账套就是这样）。对这类期次，
  ``effective_allocated`` 取 ``principal_minor`` 作为 legacy 基数，条件是
  该期 ``status == 'paid'`` 且**没有任何分配行**；一旦写入分配行，就不再
  叠加 legacy 基数（避免双计）。legacy 基数不随 ``as_of`` 变化，因为没有
  凭证日期可解释；它只沿用期初状态，不是新的记账路径。
  ``list_legacy_paid_periods`` 供只读复核这些期次。
- 期次/计划状态由有效分配推导：``sync_plan_status`` 写回
  ``InstallmentPeriod.status`` 与 ``InstallmentPlan.paid_periods/status``。
  展示与预测一律按分配实时推导，不依赖可能过期的 status。

公开 API（payment_forecast 与 AI 入口依赖这些签名）
==================================================
- ``allocate_payment(session, plan_id, period_no, payment_entry_id, *,
  amount_minor=None, note=None) -> InstallmentAllocation``
- ``effective_allocated(session, period_id, as_of=None) -> int``
- ``outstanding_minor(session, period_id, as_of=None) -> int``
- ``remaining_principal(session, plan_id, as_of=None) -> int``
- ``remaining_interest(session, plan_id, as_of=None) -> int``
- ``outstanding_schedule(session, ledger_id, as_of=None) -> list[dict]``：
  每期 ``{plan, period, outstanding_minor}``，只含 outstanding>0，
  按 (due_year, due_month, period_no) 排序。
- ``mark_period_paid(session, plan_id, period_no, voucher_id)``：保留的兼容入口，
  按凭证定位冲减债权人负债的借记分录后调用 ``allocate_payment``。
- ``sync_plan_status(session, plan_id, as_of=None) -> InstallmentPlan``
- ``list_legacy_paid_periods(session, ledger_id) -> list[dict]``
"""

from __future__ import annotations

from datetime import date, datetime

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..models import (
    Account,
    InstallmentAllocation,
    InstallmentPeriod,
    InstallmentPlan,
    LedgerObject,
    Voucher,
    VoucherEntry,
)
from ..money import MAX_CENTS
from .errors import ValidationError


def _add_month(year: int, month: int, offset: int) -> tuple[int, int]:
    index = year * 12 + (month - 1) + offset
    return index // 12, index % 12 + 1


def _check_as_of(as_of: date | None) -> None:
    if as_of is None:
        return
    if not isinstance(as_of, date) or isinstance(as_of, datetime):
        raise ValidationError("截止日必须是日期")


def create_installment_plan(
    session: Session,
    ledger_id: int,
    *,
    creditor_account_id: int,
    name: str,
    total_principal_minor: int,
    periods: int,
    monthly_principal_minor: int,
    monthly_interest_minor: int = 0,
    start_year: int,
    start_month: int,
    paid_periods: int = 0,
    asset_object_id: int | None = None,
    note: str | None = None,
) -> InstallmentPlan:
    """建分期计划。``paid_periods`` 表示期初已还期数（无付款分录的 legacy 状态）。"""
    account = session.get(Account, creditor_account_id)
    if account is None or account.ledger_id != ledger_id:
        raise ValidationError("分期债权人账户不存在")
    if not account.code.startswith(("2001", "2002", "2301", "2302", "2303")):
        raise ValidationError("分期必须挂在信用卡、消费信贷或长期借款负债科目")
    if not name.strip():
        raise ValidationError("分期名称不能为空")
    if total_principal_minor <= 0 or periods <= 0 or monthly_principal_minor <= 0:
        raise ValidationError("分期金额、期数、月供必须大于零")
    if not 1 <= start_month <= 12:
        raise ValidationError("起始月份不合法")
    if not 0 <= paid_periods <= periods:
        raise ValidationError("已还期数不合法")
    last_principal = total_principal_minor - monthly_principal_minor * (periods - 1)
    if last_principal <= 0 or last_principal > monthly_principal_minor:
        raise ValidationError("总本金与月供/期数不匹配（末期必须为正且不超过月供）")
    if asset_object_id is not None:
        asset = session.get(LedgerObject, asset_object_id)
        if asset is None or asset.ledger_id != ledger_id:
            raise ValidationError("关联资产不存在")
    plan = InstallmentPlan(
        ledger_id=ledger_id,
        creditor_account_id=creditor_account_id,
        asset_object_id=asset_object_id,
        name=name.strip(),
        total_principal_minor=total_principal_minor,
        periods=periods,
        monthly_principal_minor=monthly_principal_minor,
        monthly_interest_minor=monthly_interest_minor,
        start_year=start_year,
        start_month=start_month,
        paid_periods=paid_periods,
        status="paid_off" if paid_periods >= periods else "active",
        note=note,
    )
    session.add(plan)
    session.flush()
    for index in range(periods):
        year, month = _add_month(start_year, start_month, index)
        principal = (
            monthly_principal_minor if index < periods - 1 else last_principal
        )
        session.add(
            InstallmentPeriod(
                plan_id=plan.id,
                period_no=index + 1,
                due_year=year,
                due_month=month,
                principal_minor=principal,
                interest_minor=monthly_interest_minor,
                status="paid" if index < paid_periods else "unpaid",
            )
        )
    session.flush()
    return plan


# ---------------------------------------------------------------------------
# 分配有效性
# ---------------------------------------------------------------------------


def _entry_is_effective(
    session: Session, entry: VoucherEntry, as_of: date | None
) -> bool:
    """付款分录在截止日是否有效（对齐 counterparty._settlement_is_effective）。"""
    voucher = session.get(Voucher, entry.voucher_id)
    if voucher is None or voucher.status != "posted":
        return False
    if as_of is not None and voucher.posting_date > as_of:
        return False
    reversal_posting = session.scalar(
        select(Voucher.posting_date).where(
            Voucher.reversal_of_id == voucher.id,
            Voucher.status == "posted",
        )
    )
    if reversal_posting is not None and (
        as_of is None or reversal_posting <= as_of
    ):
        return False
    return True


def _allocation_is_effective(
    session: Session, allocation: InstallmentAllocation, as_of: date | None
) -> bool:
    entry = session.get(VoucherEntry, allocation.payment_entry_id)
    if entry is None:
        return False
    return _entry_is_effective(session, entry, as_of)


def _effective_allocated_map(
    session: Session,
    periods: list[InstallmentPeriod],
    as_of: date | None,
) -> dict[int, int]:
    """批量计算每期有效分配（含 legacy 期初已还基数）。"""
    result = {period.id: 0 for period in periods}
    period_ids = list(result)
    if not period_ids:
        return result
    rows = list(
        session.scalars(
            select(InstallmentAllocation).where(
                InstallmentAllocation.period_id.in_(period_ids)
            )
        )
    )
    has_allocations: set[int] = set()
    effective_entry: dict[int, bool] = {}
    for allocation in rows:
        has_allocations.add(allocation.period_id)
        entry_id = allocation.payment_entry_id
        if entry_id not in effective_entry:
            entry = session.get(VoucherEntry, entry_id)
            effective_entry[entry_id] = entry is not None and _entry_is_effective(
                session, entry, as_of
            )
        if effective_entry[entry_id]:
            result[allocation.period_id] += allocation.amount_minor
    for period in periods:
        if period.status == "paid" and period.id not in has_allocations:
            result[period.id] += period.principal_minor
    return result


def _effective_allocated_by_entry(
    session: Session, entry_id: int, as_of: date | None = None
) -> int:
    rows = session.scalars(
        select(InstallmentAllocation).where(
            InstallmentAllocation.payment_entry_id == entry_id
        )
    )
    return sum(
        allocation.amount_minor
        for allocation in rows
        if _allocation_is_effective(session, allocation, as_of)
    )


def effective_allocated(
    session: Session, period_id: int, as_of: date | None = None
) -> int:
    """某期在截止日仍有效的累计核销金额（含 legacy 期初已还基数）。"""
    _check_as_of(as_of)
    period = session.get(InstallmentPeriod, period_id)
    if period is None:
        raise ValidationError("分期期次不存在")
    return _effective_allocated_map(session, [period], as_of)[period.id]


def outstanding_minor(
    session: Session, period_id: int, as_of: date | None = None
) -> int:
    """某期在截止日尚未归还的本金。"""
    _check_as_of(as_of)
    period = session.get(InstallmentPeriod, period_id)
    if period is None:
        raise ValidationError("分期期次不存在")
    allocated = _effective_allocated_map(session, [period], as_of)[period.id]
    return max(0, period.principal_minor - allocated)


# ---------------------------------------------------------------------------
# 计划级汇总（按分配实时推导，不依赖 status）
# ---------------------------------------------------------------------------


def _non_void_periods(
    session: Session, plan_id: int
) -> list[InstallmentPeriod]:
    return list(
        session.scalars(
            select(InstallmentPeriod)
            .where(
                InstallmentPeriod.plan_id == plan_id,
                InstallmentPeriod.status != "void",
            )
            .order_by(InstallmentPeriod.period_no)
        )
    )


def remaining_principal(
    session: Session, plan_id: int, as_of: date | None = None
) -> int:
    """计划剩余本金：按每期有效分配重算，不按 paid 期次简单汇总。"""
    _check_as_of(as_of)
    plan = session.get(InstallmentPlan, plan_id)
    if plan is None:
        raise ValidationError("分期计划不存在")
    periods = _non_void_periods(session, plan_id)
    allocated = _effective_allocated_map(session, periods, as_of)
    return sum(
        max(0, period.principal_minor - allocated[period.id])
        for period in periods
    )


def remaining_interest(
    session: Session, plan_id: int, as_of: date | None = None
) -> int:
    """尚未结清期次的利息合计（利息不参与核销分配）。"""
    _check_as_of(as_of)
    plan = session.get(InstallmentPlan, plan_id)
    if plan is None:
        raise ValidationError("分期计划不存在")
    periods = _non_void_periods(session, plan_id)
    allocated = _effective_allocated_map(session, periods, as_of)
    return sum(
        period.interest_minor
        for period in periods
        if period.principal_minor - allocated[period.id] > 0
    )


def next_period(
    session: Session, plan_id: int, as_of: date | None = None
) -> InstallmentPeriod | None:
    """下一期未结清期次（按 period_no）。"""
    _check_as_of(as_of)
    periods = _non_void_periods(session, plan_id)
    allocated = _effective_allocated_map(session, periods, as_of)
    for period in periods:
        if period.principal_minor - allocated[period.id] > 0:
            return period
    return None


def outstanding_schedule(
    session: Session, ledger_id: int, as_of: date | None = None
) -> list[dict]:
    """账套内所有未结清期次，按到期年月排序，只含 outstanding>0。"""
    _check_as_of(as_of)
    periods = list(
        session.scalars(
            select(InstallmentPeriod)
            .join(InstallmentPlan, InstallmentPlan.id == InstallmentPeriod.plan_id)
            .where(
                InstallmentPlan.ledger_id == ledger_id,
                InstallmentPlan.status != "void",
                InstallmentPeriod.status != "void",
            )
            .order_by(
                InstallmentPeriod.due_year,
                InstallmentPeriod.due_month,
                InstallmentPeriod.period_no,
                InstallmentPeriod.id,
            )
        )
    )
    allocated = _effective_allocated_map(session, periods, as_of)
    rows = []
    for period in periods:
        outstanding = max(0, period.principal_minor - allocated[period.id])
        if outstanding <= 0:
            continue
        rows.append(
            {
                "plan": period.plan,
                "period": period,
                "outstanding_minor": outstanding,
            }
        )
    return rows


def list_legacy_paid_periods(session: Session, ledger_id: int) -> list[dict]:
    """只读列出沿用期初已还口径的期次（status=paid 且没有任何分配行）。

    这些期次没有付款分录，是迁移前 ``paid_periods`` 期初状态的兼容口径，
    不是新的记账路径；一旦补写分配行，就不再按 legacy 基数计算。
    """
    rows = session.execute(
        select(InstallmentPeriod, InstallmentPlan)
        .join(InstallmentPlan, InstallmentPlan.id == InstallmentPeriod.plan_id)
        .outerjoin(
            InstallmentAllocation,
            InstallmentAllocation.period_id == InstallmentPeriod.id,
        )
        .where(
            InstallmentPlan.ledger_id == ledger_id,
            InstallmentPeriod.status == "paid",
            InstallmentAllocation.id.is_(None),
        )
        .order_by(InstallmentPlan.id, InstallmentPeriod.period_no)
    )
    return [
        {
            "plan_id": plan.id,
            "period_no": period.period_no,
            "principal_minor": period.principal_minor,
            "paid_voucher_id": period.paid_voucher_id,
        }
        for period, plan in rows
    ]


# ---------------------------------------------------------------------------
# 写入：分配、状态同步、兼容入口
# ---------------------------------------------------------------------------


def sync_plan_status(
    session: Session, plan_id: int, as_of: date | None = None
) -> InstallmentPlan:
    """按有效分配回写期次状态与计划 paid_periods/status。"""
    _check_as_of(as_of)
    plan = session.get(InstallmentPlan, plan_id)
    if plan is None:
        raise ValidationError("分期计划不存在")
    periods = list(
        session.scalars(
            select(InstallmentPeriod)
            .where(InstallmentPeriod.plan_id == plan_id)
            .order_by(InstallmentPeriod.period_no)
        )
    )
    allocated = _effective_allocated_map(session, periods, as_of)
    paid_count = 0
    active_count = 0
    has_outstanding = False
    for period in periods:
        if period.status == "void":
            continue
        active_count += 1
        target = (
            "paid"
            if period.principal_minor - allocated[period.id] <= 0
            else "unpaid"
        )
        if period.status != target:
            period.status = target
        if target == "paid":
            paid_count += 1
        else:
            has_outstanding = True
    if plan.status != "void":
        plan.paid_periods = min(paid_count, plan.periods)
        plan.status = (
            "paid_off"
            if active_count > 0 and not has_outstanding
            else "active"
        )
    session.flush()
    return plan


def allocate_payment(
    session: Session,
    plan_id: int,
    period_no: int,
    payment_entry_id: int,
    *,
    amount_minor: int | None = None,
    note: str | None = None,
) -> InstallmentAllocation:
    """把一条付款分录按实付本金核销到指定期次。

    默认金额为该期当前未还本金；同一付款分录累计有效分配不得超过其
    ``debit_minor``，同一期累计有效分配不得超过 ``principal_minor``。
    """
    plan = session.get(InstallmentPlan, plan_id)
    if plan is None:
        raise ValidationError("分期计划不存在")
    if plan.status == "void":
        raise ValidationError("分期计划已作废，不能核销")
    period = session.scalar(
        select(InstallmentPeriod).where(
            InstallmentPeriod.plan_id == plan_id,
            InstallmentPeriod.period_no == period_no,
        )
    )
    if period is None:
        raise ValidationError("分期期次不存在")
    if period.status == "void":
        raise ValidationError("该期次已作废")

    entry = session.get(VoucherEntry, payment_entry_id)
    if entry is None:
        raise ValidationError("付款分录不存在")
    voucher = session.get(Voucher, entry.voucher_id)
    if voucher is None or voucher.ledger_id != plan.ledger_id:
        raise ValidationError("付款分录不属于本账套")
    if voucher.status != "posted":
        raise ValidationError("付款凭证必须已过账")
    if voucher.is_closing:
        raise ValidationError("结转凭证不能用于分期核销")
    if voucher.kind == "reversal":
        raise ValidationError("冲销凭证不能用于分期核销")
    if not _entry_is_effective(session, entry, None):
        raise ValidationError("付款凭证已冲销，不能用于分期核销")
    if entry.account_id != plan.creditor_account_id:
        raise ValidationError("付款分录未冲减该分期的债权人负债科目")
    if entry.debit_minor <= 0 or entry.credit_minor != 0:
        raise ValidationError("付款分录必须是冲减债权人负债的借方分录")

    duplicate = session.scalar(
        select(InstallmentAllocation.id).where(
            InstallmentAllocation.period_id == period.id,
            InstallmentAllocation.payment_entry_id == entry.id,
        )
    )
    if duplicate is not None:
        raise ValidationError("该付款分录已分配本期次，不能重复占用")

    outstanding = max(
        0, period.principal_minor - effective_allocated(session, period.id)
    )
    if outstanding <= 0:
        raise ValidationError("该期次已结清，不能重复分配")
    if amount_minor is None:
        amount = outstanding
    else:
        if isinstance(amount_minor, bool) or not isinstance(amount_minor, int):
            raise ValidationError("分配金额必须是整数分")
        if amount_minor <= 0:
            raise ValidationError("分配金额必须大于零")
        if amount_minor > MAX_CENTS:
            raise ValidationError("分配金额超出允许范围")
        amount = amount_minor
    if amount > outstanding:
        raise ValidationError(
            f"分配金额 {amount} 分超过该期未还本金 {outstanding} 分"
        )

    used_by_entry = _effective_allocated_by_entry(session, entry.id)
    if used_by_entry + amount > entry.debit_minor:
        raise ValidationError(
            "付款分录累计分配 "
            f"{used_by_entry + amount} 分超过该分录实付本金 "
            f"{entry.debit_minor} 分"
        )

    allocation = InstallmentAllocation(
        ledger_id=plan.ledger_id,
        plan_id=plan.id,
        period_id=period.id,
        payment_entry_id=entry.id,
        amount_minor=amount,
        note=note,
    )
    try:
        with session.begin_nested():
            session.add(allocation)
            session.flush()
    except IntegrityError as exc:
        raise ValidationError("该付款分录已分配本期次，不能重复占用") from exc
    sync_plan_status(session, plan.id)
    # 兼容旧证据链：仅当本期由本次分配结清时记录付款凭证。
    if period.status == "paid":
        period.paid_voucher_id = voucher.id
    session.flush()
    return allocation


def mark_period_paid(
    session: Session, plan_id: int, period_no: int, voucher_id: int
) -> InstallmentPeriod:
    """兼容入口：用一张付款凭证结清某期，内部写分配行。

    同一付款分录已占用本期时会被拒绝；重复凭证、非本账套、未过账或
    未足额冲减债权人负债的凭证不予核销。
    """
    plan = session.get(InstallmentPlan, plan_id)
    if plan is None:
        raise ValidationError("分期计划不存在")
    voucher = session.get(Voucher, voucher_id)
    if voucher is None or voucher.ledger_id != plan.ledger_id:
        raise ValidationError("结算凭证不存在或不属于本账套")
    if voucher.status != "posted" or voucher.is_closing:
        raise ValidationError("结算凭证必须已过账且不是结转凭证")
    period = session.scalar(
        select(InstallmentPeriod).where(
            InstallmentPeriod.plan_id == plan_id,
            InstallmentPeriod.period_no == period_no,
        )
    )
    if period is None:
        raise ValidationError("分期期次不存在")
    if period.status == "void":
        raise ValidationError("该期次已作废")
    entries = [
        entry
        for entry in voucher.entries
        if entry.account_id == plan.creditor_account_id
        and entry.debit_minor > 0
    ]
    if not entries:
        raise ValidationError("结算凭证未冲减该分期债权人负债")
    if len(entries) > 1:
        raise ValidationError(
            "结算凭证有多条冲减债权人负债的分录，请使用 allocate_payment 指定付款分录"
        )
    entry = entries[0]
    outstanding = outstanding_minor(session, period.id)
    if outstanding <= 0:
        raise ValidationError("该期次已结清，不能重复占用")
    used_by_entry = _effective_allocated_by_entry(session, entry.id)
    if entry.debit_minor - used_by_entry < outstanding:
        raise ValidationError("结算凭证未足额冲减该分期债权人负债")
    allocate_payment(
        session, plan_id, period_no, entry.id, amount_minor=outstanding
    )
    return period


def list_installment_plans(
    session: Session, ledger_id: int, as_of: date | None = None
) -> list[dict]:
    """计划列表行：已还/剩余期次、剩余本息、下一期都按有效分配推导。"""
    _check_as_of(as_of)
    plans = list(
        session.scalars(
            select(InstallmentPlan)
            .where(InstallmentPlan.ledger_id == ledger_id)
            .order_by(InstallmentPlan.status, InstallmentPlan.id)
        )
    )
    rows = []
    for plan in plans:
        account = session.get(Account, plan.creditor_account_id)
        periods = list(
            session.scalars(
                select(InstallmentPeriod)
                .where(InstallmentPeriod.plan_id == plan.id)
                .order_by(InstallmentPeriod.period_no)
            )
        )
        allocated = _effective_allocated_map(session, periods, as_of)
        remaining = 0
        remaining_interest_minor = 0
        paid_periods = 0
        remaining_periods = 0
        nxt = None
        active_count = 0
        for period in periods:
            if period.status == "void":
                continue
            active_count += 1
            outstanding = max(
                0, period.principal_minor - allocated[period.id]
            )
            remaining += outstanding
            if outstanding <= 0:
                paid_periods += 1
                continue
            remaining_periods += 1
            remaining_interest_minor += period.interest_minor
            if nxt is None:
                nxt = period
        if plan.status == "void":
            status = "void"
        elif active_count > 0 and remaining_periods == 0:
            status = "paid_off"
        else:
            status = "active"
        rows.append(
            {
                "plan": plan,
                "account": account,
                "paid_periods": paid_periods,
                "remaining_principal": remaining,
                "remaining_interest": remaining_interest_minor,
                "remaining_periods": remaining_periods,
                "next": nxt,
                "status": status,
            }
        )
    return rows
