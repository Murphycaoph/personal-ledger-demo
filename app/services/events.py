"""事项服务：创建、确认、来源与义务计划关联。

事项是业务事实，不写凭证；凭证由后续草稿服务生成。
"""

from __future__ import annotations

from datetime import date
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..models import (
    Attachment,
    Contract,
    EconomicEvent,
    EventSchedule,
    EventSource,
    EventVoucher,
    Ledger,
    ObligationSchedule,
    RawTransaction,
    Voucher,
)
from ..models.ledger import utcnow
from .errors import NotFoundError, ValidationError

DIRECTIONS = ("in", "out", "none")
SOURCE_ROLES = ("settlement", "evidence", "reference")
VOUCHER_ROLES = ("accrual", "settlement", "adjustment", "reversal")
#: 双边业务：一笔凭证同时对应转出与转入两条流水
TWO_SIDED_TYPES = ("transfer", "card_repayment")


def _require_event(session: Session, event_id: int) -> EconomicEvent:
    event = session.get(EconomicEvent, event_id)
    if event is None:
        raise NotFoundError("事项不存在")
    return event


def create_event(
    session: Session,
    ledger_id: int,
    *,
    domain: str,
    event_type: str,
    business_date: date,
    amount_minor: int,
    direction: str = "out",
    recognized_on: date | None = None,
    settled_on: date | None = None,
    counterparty: str | None = None,
    description: str | None = None,
    contract_id: int | None = None,
    origin: str = "manual",
    idempotency_key: str | None = None,
    proposal_json: str | None = None,
) -> EconomicEvent:
    if session.get(Ledger, ledger_id) is None:
        raise NotFoundError("账套不存在")
    if not domain.strip() or not event_type.strip():
        raise ValidationError("事项必须指定业务域和类型")
    if amount_minor < 0:
        raise ValidationError("事项金额不能为负")
    if direction not in DIRECTIONS:
        raise ValidationError(f"不支持的事项方向：{direction}")
    if contract_id is not None:
        contract = session.get(Contract, contract_id)
        if contract is None or contract.ledger_id != ledger_id:
            raise ValidationError("合约不存在或不属于本账套")

    if idempotency_key:
        existing = session.scalar(
            select(EconomicEvent).where(
                EconomicEvent.ledger_id == ledger_id,
                EconomicEvent.idempotency_key == idempotency_key,
            )
        )
        if existing is not None:
            return existing

    event = EconomicEvent(
        ledger_id=ledger_id,
        domain=domain.strip(),
        event_type=event_type.strip(),
        contract_id=contract_id,
        business_date=business_date,
        recognized_on=recognized_on,
        settled_on=settled_on,
        amount_minor=amount_minor,
        direction=direction,
        counterparty=counterparty,
        description=description,
        status="proposed",
        origin=origin,
        idempotency_key=idempotency_key,
        proposal_json=proposal_json,
    )
    session.add(event)
    session.flush()
    return event


def confirm_event(
    session: Session,
    event_id: int,
    *,
    recognized_on: date | None = None,
    amount_minor: int | None = None,
    description: str | None = None,
) -> EconomicEvent:
    event = _require_event(session, event_id)
    if event.status == "confirmed":
        return event
    if event.status != "proposed":
        raise ValidationError("只有待确认事项可以确认")
    if amount_minor is not None:
        if amount_minor < 0:
            raise ValidationError("事项金额不能为负")
        event.amount_minor = amount_minor
    if recognized_on is not None:
        event.recognized_on = recognized_on
    if description is not None:
        event.description = description

    if event.amount_minor > 0 and event.direction != "none":
        settlement_count = session.scalar(
            select(func.count())
            .select_from(EventSource)
            .where(
                EventSource.event_id == event.id,
                EventSource.role == "settlement",
            )
        )
        if not settlement_count and event.contract_id is None:
            raise ValidationError("财务事项确认前必须绑定结算来源或合约")
    event.status = "confirmed"
    event.confirmed_at = utcnow()
    session.flush()
    return event


def add_source(
    session: Session,
    event_id: int,
    *,
    raw_transaction_id: int | None = None,
    attachment_id: int | None = None,
    role: str = "settlement",
    allocated_minor: int | None = None,
    note: str | None = None,
) -> EventSource:
    event = _require_event(session, event_id)
    if event.status in ("posted", "void"):
        raise ValidationError("已过账或已作废事项不能新增来源")
    if role not in SOURCE_ROLES:
        raise ValidationError(f"不支持的来源角色：{role}")
    if (raw_transaction_id is None) == (attachment_id is None):
        raise ValidationError("来源必须且只能选择原始流水或附件之一")

    if raw_transaction_id is not None:
        raw = session.get(RawTransaction, raw_transaction_id)
        if raw is None or raw.ledger_id != event.ledger_id:
            raise ValidationError("原始流水不存在或不属于本账套")
        if raw.status in ("error", "duplicate"):
            raise ValidationError("该流水状态异常，不能绑定事项")
        duplicate = session.scalar(
            select(EventSource.id).where(
                EventSource.event_id == event.id,
                EventSource.raw_transaction_id == raw.id,
            )
        )
        if duplicate is not None:
            raise ValidationError("该流水已绑定到此事项")

        if role == "settlement":
            if event.event_type not in TWO_SIDED_TYPES:
                if event.direction == "out" and raw.signed_minor >= 0:
                    raise ValidationError("事项方向为支出，但流水不是流出")
                if event.direction == "in" and raw.signed_minor <= 0:
                    raise ValidationError("事项方向为收入，但流水不是流入")
                if event.direction == "none":
                    raise ValidationError("无收付事项不能绑定结算流水；请用证据")

        amount = (
            allocated_minor
            if allocated_minor is not None
            else abs(raw.signed_minor)
        )
        if amount <= 0:
            raise ValidationError("来源分摊金额必须大于零")
        if amount > abs(raw.signed_minor):
            raise ValidationError("来源分摊金额超过流水金额")
        if role == "settlement":
            used = session.scalar(
                select(func.coalesce(func.sum(EventSource.allocated_minor), 0))
                .where(
                    EventSource.raw_transaction_id == raw.id,
                    EventSource.role == "settlement",
                    EventSource.event_id != event.id,
                )
            )
            if int(used or 0) + amount > abs(raw.signed_minor):
                raise ValidationError("该流水已被其他事项占用，合计超过流水金额")
            event_used = session.scalar(
                select(func.coalesce(func.sum(EventSource.allocated_minor), 0))
                .where(
                    EventSource.event_id == event.id,
                    EventSource.role == "settlement",
                )
            )
            if (
                event.event_type not in TWO_SIDED_TYPES
                and event.amount_minor
                and int(event_used or 0) + amount > event.amount_minor
            ):
                raise ValidationError("来源分摊金额超过事项金额")

        source = EventSource(
            event_id=event.id,
            raw_transaction_id=raw.id,
            role=role,
            allocated_minor=amount,
            note=note,
        )
        if raw.status in ("new", "review"):
            raw.status = "matched"
    else:
        attachment = session.get(Attachment, attachment_id)
        if attachment is None or attachment.ledger_id != event.ledger_id:
            raise ValidationError("附件不存在或不属于本账套")
        duplicate = session.scalar(
            select(EventSource.id).where(
                EventSource.event_id == event.id,
                EventSource.attachment_id == attachment.id,
            )
        )
        if duplicate is not None:
            raise ValidationError("该附件已绑定到此事项")
        source = EventSource(
            event_id=event.id,
            attachment_id=attachment.id,
            role=role,
            note=note,
        )
    session.add(source)
    session.flush()
    return source


def link_schedule(
    session: Session,
    event_id: int,
    schedule_id: int,
    *,
    amount_minor: int | None = None,
    role: str = "settlement",
) -> EventSchedule:
    event = _require_event(session, event_id)
    if role not in ("accrual", "settlement", "adjustment"):
        raise ValidationError(f"不支持的计划关联角色：{role}")
    schedule = session.get(ObligationSchedule, schedule_id)
    if schedule is None:
        raise NotFoundError("义务计划不存在")
    if event.contract_id is not None and schedule.contract_id != event.contract_id:
        raise ValidationError("义务计划不属于该事项的合约")
    if event.contract_id is None:
        event.contract_id = schedule.contract_id

    amount = amount_minor if amount_minor is not None else schedule.amount_minor
    if amount <= 0 or amount > schedule.amount_minor:
        raise ValidationError("义务计划分摊金额不合法")
    used = session.scalar(
        select(func.coalesce(func.sum(EventSchedule.amount_minor), 0)).where(
            EventSchedule.schedule_id == schedule.id,
            EventSchedule.role == role,
        )
    )
    if int(used or 0) + amount > schedule.amount_minor:
        raise ValidationError("该义务计划已按此角色分摊完")
    duplicate = session.scalar(
        select(EventSchedule.id).where(
            EventSchedule.event_id == event.id,
            EventSchedule.schedule_id == schedule.id,
        )
    )
    if duplicate is not None:
        raise ValidationError("该义务计划已关联到此事项")

    link = EventSchedule(
        event_id=event.id,
        schedule_id=schedule.id,
        role=role,
        amount_minor=amount,
    )
    session.add(link)
    session.flush()
    return link


def link_voucher(
    session: Session,
    event_id: int,
    voucher_id: int,
    *,
    role: str = "settlement",
    amount_minor: int | None = None,
) -> EventVoucher:
    event = _require_event(session, event_id)
    if role not in VOUCHER_ROLES:
        raise ValidationError(f"不支持的凭证角色：{role}")
    voucher = session.get(Voucher, voucher_id)
    if voucher is None or voucher.ledger_id != event.ledger_id:
        raise ValidationError("凭证不存在或不属于本账套")
    if amount_minor is not None:
        if amount_minor < 0:
            raise ValidationError("凭证归属金额不能为负")
        if event.amount_minor and amount_minor > event.amount_minor:
            raise ValidationError("凭证归属金额超过事项金额")
    duplicate = session.scalar(
        select(EventVoucher.id).where(
            EventVoucher.event_id == event.id,
            EventVoucher.voucher_id == voucher.id,
        )
    )
    if duplicate is not None:
        raise ValidationError("该凭证已关联到此事项")
    link = EventVoucher(
        event_id=event.id,
        voucher_id=voucher.id,
        role=role,
        amount_minor=amount_minor,
    )
    session.add(link)
    session.flush()
    return link
