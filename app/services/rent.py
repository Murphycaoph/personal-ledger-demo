"""房租台账服务：按月计提/摊销（方案 A 的权责发生制部分）。

- 合同与义务计划由 contracts 服务生成；
- 计提只生成草稿，用户确认后过账；
- 同一义务计划同一月用幂等键，重跑不重复。
"""

from __future__ import annotations

from datetime import date, timedelta
from itertools import combinations

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..models import (
    Account,
    Contract,
    EconomicEvent,
    EntrySource,
    EventSchedule,
    EventSource,
    EventVoucher,
    Ledger,
    ObligationSchedule,
    RawTransaction,
    Voucher,
)
from ..models.ledger import utcnow
from .bank import create_draft_for_event
from .drafts import create_draft, link_source
from .errors import ConflictError, NotFoundError, ValidationError
from .events import add_source, create_event, link_schedule, link_voucher
from .periods import month_bounds
from .posting import EntryDraft

RENT_EXPENSE = "61020101"  # 住宅租金
RENT_PREPAID = "12020301"  # 预付房租（资产）
RENT_PAYABLE = "22010102"  # 应付租金（负债）
RENT_DEPOSIT = "12030101"  # 租赁押金（资产）


def _account_id(session: Session, ledger_id: int, code: str) -> int:
    account = session.scalar(
        select(Account).where(Account.ledger_id == ledger_id, Account.code == code)
    )
    if account is None:
        raise ValidationError(f"房租台账缺少科目：{code}")
    return account.id


def _has_prepaid_payment(
    session: Session, contract: Contract, period_start: date
) -> bool:
    """已有租期开始前的付款事件则走预付摊销，否则走应付。"""
    return (
        session.scalar(
            select(EconomicEvent.id)
            .join(EventSource, EventSource.event_id == EconomicEvent.id)
            .where(
                EconomicEvent.ledger_id == contract.ledger_id,
                EconomicEvent.contract_id == contract.id,
                EconomicEvent.event_type == "rent_payment",
                EconomicEvent.status == "posted",
                EconomicEvent.business_date <= period_start,
                EventSource.raw_transaction_id.is_not(None),
            )
            .limit(1)
        )
        is not None
    )


def accrue_month(
    session: Session,
    ledger_id: int,
    year: int,
    month: int,
    *,
    contract_id: int | None = None,
) -> list[dict]:
    if session.get(Ledger, ledger_id) is None:
        raise NotFoundError("账套不存在")
    if not 1 <= month <= 12:
        raise ValidationError("月份必须在 1–12 之间")
    start, end = month_bounds(year, month)

    statement = select(Contract).where(
        Contract.ledger_id == ledger_id,
        Contract.domain == "rent",
        Contract.status == "active",
    )
    if contract_id is not None:
        statement = statement.where(Contract.id == contract_id)
    contracts = list(session.scalars(statement))

    expense_id = _account_id(session, ledger_id, RENT_EXPENSE)
    prepaid_id = _account_id(session, ledger_id, RENT_PREPAID)
    payable_id = _account_id(session, ledger_id, RENT_PAYABLE)

    results: list[dict] = []
    for contract in contracts:
        schedules = list(
            session.scalars(
                select(ObligationSchedule).where(
                    ObligationSchedule.contract_id == contract.id,
                    ObligationSchedule.kind == "rent",
                    ObligationSchedule.period_start <= end,
                    ObligationSchedule.period_end >= start,
                )
            )
        )
        for schedule in schedules:
            key = f"rent-accrual:{schedule.id}:{year:04d}-{month:02d}"
            existing = session.scalar(
                select(EconomicEvent).where(
                    EconomicEvent.ledger_id == ledger_id,
                    EconomicEvent.idempotency_key == key,
                )
            )
            if existing is not None:
                results.append(
                    {
                        "schedule": schedule,
                        "event": existing,
                        "voucher": _event_voucher(session, existing.id),
                        "skipped": True,
                    }
                )
                continue

            overlap_start = max(schedule.period_start, start)
            overlap_end = min(schedule.period_end, end)
            total_days = (schedule.period_end - schedule.period_start).days + 1
            overlap_days = (overlap_end - overlap_start).days + 1
            if overlap_days <= 0 or total_days <= 0:
                continue
            already = session.scalar(
                select(func.coalesce(func.sum(EventSchedule.amount_minor), 0))
                .join(EconomicEvent, EconomicEvent.id == EventSchedule.event_id)
                .where(
                    EventSchedule.schedule_id == schedule.id,
                    EventSchedule.role == "accrual",
                    EconomicEvent.status != "void",
                )
            )
            remaining = schedule.amount_minor - int(already or 0)
            if overlap_end == schedule.period_end:
                amount = remaining
            else:
                amount = schedule.amount_minor * overlap_days // total_days
                amount = min(amount, remaining)
            if amount <= 0:
                continue

            prepaid = _has_prepaid_payment(session, contract, schedule.period_start)
            credit_id = prepaid_id if prepaid else payable_id
            event = create_event(
                session,
                ledger_id,
                domain="rent",
                event_type="rent_accrual",
                business_date=overlap_end,
                amount_minor=amount,
                direction="none",
                contract_id=contract.id,
                description=(
                    f"{contract.title} {year}-{month:02d} 房租"
                    + ("（预付摊销）" if prepaid else "（应付计提）")
                ),
                origin="manual",
                idempotency_key=key,
                proposal_json=(
                    '{"entries": ['
                    f'{{"account_code": "{RENT_EXPENSE}", "debit_minor": {amount}}}, '
                    f'{{"account_code": "{RENT_PREPAID if prepaid else RENT_PAYABLE}", '
                    f'"credit_minor": {amount}}}'
                    "]}"
                ),
            )
            event.status = "confirmed"
            event.confirmed_at = utcnow()
            link_schedule(
                session,
                event.id,
                schedule.id,
                amount_minor=amount,
                role="accrual",
            )
            session.flush()
            draft = create_draft_for_event(session, event.id)
            results.append(
                {
                    "schedule": schedule,
                    "event": event,
                    "voucher": draft,
                    "skipped": False,
                }
            )
    session.flush()
    return results


def _event_voucher(session: Session, event_id: int) -> Voucher | None:
    link = session.scalar(
        select(EventVoucher).where(EventVoucher.event_id == event_id)
    )
    return session.get(Voucher, link.voucher_id) if link else None


def contract_events(session: Session, contract_id: int) -> list[EconomicEvent]:
    return list(
        session.scalars(
            select(EconomicEvent)
            .where(EconomicEvent.contract_id == contract_id)
            .order_by(EconomicEvent.business_date, EconomicEvent.id)
        )
    )


def schedule_progress(
    session: Session, contract_id: int, *, end=None
) -> list[dict]:
    """义务计划的实际进度：已提（已过账计提）与已付（已过账付款）。"""
    schedules = list(
        session.scalars(
            select(ObligationSchedule)
            .where(ObligationSchedule.contract_id == contract_id)
            .order_by(ObligationSchedule.kind, ObligationSchedule.period_start)
        )
    )
    result = []
    for schedule in schedules:
        accrued_query = (
            select(func.coalesce(func.sum(EventSchedule.amount_minor), 0))
            .join(EconomicEvent, EconomicEvent.id == EventSchedule.event_id)
            .where(
                EventSchedule.schedule_id == schedule.id,
                EventSchedule.role == "accrual",
                EconomicEvent.status == "posted",
            )
        )
        if end is not None:
            accrued_query = accrued_query.where(
                EconomicEvent.business_date <= end
            )
        accrued = session.scalar(accrued_query)
        paid_query = (
            select(func.coalesce(func.sum(EventSchedule.amount_minor), 0))
            .join(EconomicEvent, EconomicEvent.id == EventSchedule.event_id)
            .where(
                EventSchedule.schedule_id == schedule.id,
                EventSchedule.role == "settlement",
                EconomicEvent.status == "posted",
            )
        )
        if end is not None:
            paid_query = paid_query.where(
                EconomicEvent.business_date <= end
            )
        paid = session.scalar(paid_query)
        result.append(
            {
                "schedule": schedule,
                "accrued_minor": int(accrued or 0),
                "paid_minor": int(paid or 0),
                "remaining_minor": schedule.amount_minor
                - int(accrued or 0),
            }
        )
    return result


def _available_schedules(
    session: Session, contract: Contract, raw_date: date, window_days: int
) -> list[ObligationSchedule]:
    start = raw_date - timedelta(days=window_days)
    end = raw_date + timedelta(days=window_days)
    schedules = list(
        session.scalars(
            select(ObligationSchedule).where(
                ObligationSchedule.contract_id == contract.id,
                ObligationSchedule.kind.in_(("rent", "deposit", "property_fee")),
                ObligationSchedule.status.in_(("planned", "accrued")),
                ObligationSchedule.due_date >= start,
                ObligationSchedule.due_date <= end,
            )
        )
    )
    result = []
    for schedule in schedules:
        used = session.scalar(
            select(func.coalesce(func.sum(EventSchedule.amount_minor), 0)).where(
                EventSchedule.schedule_id == schedule.id
            )
        )
        if int(used or 0) < schedule.amount_minor:
            result.append(schedule)
    return result


def suggest_rent_matches(
    session: Session,
    raw_id: int,
    *,
    window_days: int = 20,
    limit: int = 5,
) -> list[dict]:
    """按金额、应付日和合约给出付款候选（租金单期/多期/租金+押金）。"""
    raw = session.get(RawTransaction, raw_id)
    if raw is None:
        raise NotFoundError("原始流水不存在")
    if raw.signed_minor >= 0:
        return []
    amount = abs(raw.signed_minor)
    contracts = list(
        session.scalars(
            select(Contract).where(
                Contract.ledger_id == raw.ledger_id,
                Contract.domain == "rent",
                Contract.status == "active",
            )
        )
    )
    candidates: list[dict] = []
    for contract in contracts:
        schedules = _available_schedules(
            session, contract, raw.transaction_date, window_days
        )
        if not schedules:
            continue
        for size in range(1, min(5, len(schedules)) + 1):
            for combo in combinations(schedules, size):
                total = sum(item.amount_minor for item in combo)
                if total != amount:
                    continue
                if all(item.kind == "property_fee" for item in combo):
                    continue
                distance = max(
                    abs((item.due_date - raw.transaction_date).days)
                    for item in combo
                )
                candidates.append(
                    {
                        "contract": contract,
                        "schedules": list(combo),
                        "total": total,
                        "distance": distance,
                    }
                )
    candidates.sort(key=lambda item: (item["distance"], len(item["schedules"])))
    return candidates[:limit]


def _rent_debit_account(
    session: Session, schedule: ObligationSchedule
) -> int:
    if schedule.kind == "deposit":
        code = RENT_DEPOSIT
    elif schedule.kind == "property_fee":
        code = RENT_EXPENSE
    else:
        period_start = schedule.period_start or schedule.due_date
        period_end = schedule.period_end or schedule.due_date
        accrued = session.scalar(
            select(EconomicEvent.id)
            .where(
                EconomicEvent.contract_id == schedule.contract_id,
                EconomicEvent.event_type == "rent_accrual",
                EconomicEvent.status == "posted",
                EconomicEvent.business_date >= period_start,
                EconomicEvent.business_date <= period_end,
            )
            .limit(1)
        )
        code = RENT_PAYABLE if accrued is not None else RENT_PREPAID
    contract = session.get(Contract, schedule.contract_id)
    if contract is None:
        raise ValidationError("义务计划关联的合约不存在")
    account = session.scalar(
        select(Account).where(
            Account.ledger_id == contract.ledger_id,
            Account.code == code,
        )
    )
    if account is None:
        raise ValidationError(f"房租台账缺少科目：{code}")
    return account.id


def match_rent_payment(
    session: Session,
    raw_id: int,
    contract_id: int,
    schedule_ids: list[int],
) -> Voucher:
    raw = session.get(RawTransaction, raw_id)
    if raw is None:
        raise NotFoundError("原始流水不存在")
    if raw.signed_minor >= 0:
        raise ValidationError("房租付款需要一条银行转出流水")
    contract = session.get(Contract, contract_id)
    if contract is None or contract.ledger_id != raw.ledger_id:
        raise ValidationError("合约不存在或不属于本账套")
    if not schedule_ids:
        raise ValidationError("请选择要匹配的义务计划")
    schedules = list(
        session.scalars(
            select(ObligationSchedule).where(
                ObligationSchedule.id.in_(schedule_ids),
                ObligationSchedule.contract_id == contract.id,
            )
        )
    )
    if len(schedules) != len(set(schedule_ids)):
        raise ValidationError("义务计划不完整或不属于该合约")
    total = sum(item.amount_minor for item in schedules)
    if total != abs(raw.signed_minor):
        raise ValidationError("所选义务计划金额与流水不一致")
    if session.scalar(
        select(EventSource.id).where(
            EventSource.raw_transaction_id == raw.id,
            EventSource.role == "settlement",
        )
    ):
        raise ConflictError("该流水已绑定事项")
    if session.scalar(
        select(EntrySource.id).where(EntrySource.raw_transaction_id == raw.id)
    ):
        raise ConflictError("该流水已关联分录")

    event = create_event(
        session,
        raw.ledger_id,
        domain="rent",
        event_type="rent_payment",
        business_date=raw.transaction_date,
        amount_minor=total,
        direction="out",
        contract_id=contract.id,
        description=f"{contract.title} 房租付款",
        origin="manual",
        idempotency_key=f"rent-pay:{raw.id}",
    )
    add_source(
        session,
        event.id,
        raw_transaction_id=raw.id,
        role="settlement",
        allocated_minor=total,
    )
    debit_by_account: dict[int, int] = {}
    for schedule in schedules:
        debit_by_account[_rent_debit_account(session, schedule)] = (
            debit_by_account.get(_rent_debit_account(session, schedule), 0)
            + schedule.amount_minor
        )
        session.add(
            EventSchedule(
                event_id=event.id,
                schedule_id=schedule.id,
                amount_minor=schedule.amount_minor,
            )
        )
    entries = [
        EntryDraft(account_id=account_id, debit_minor=amount)
        for account_id, amount in debit_by_account.items()
    ]
    entries.append(
        EntryDraft(account_id=raw.account_id, credit_minor=total)
    )
    draft = create_draft(
        session,
        raw.ledger_id,
        kind="normal",
        posting_date=raw.transaction_date,
        transaction_date=raw.transaction_date,
        entries=entries,
        description=f"{contract.title} 房租付款",
    )
    link_voucher(
        session, event.id, draft.id, role="settlement", amount_minor=total
    )
    bank_entry = next(
        entry for entry in draft.entries if entry.account_id == raw.account_id
    )
    link_source(session, bank_entry.id, raw.id)
    event.status = "confirmed"
    event.confirmed_at = utcnow()
    session.flush()
    return draft

