"""待证据线索服务：只进收件箱，不进账簿。"""

from __future__ import annotations

from datetime import date, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import EconomicEvent, Ledger, PendingLead, RawTransaction
from .errors import ValidationError


def create_pending_lead(
    session: Session,
    ledger_id: int,
    *,
    business_date: date,
    signed_minor: int,
    description: str,
    expected_domain: str | None = None,
    expected_event_type: str | None = None,
    counterparty: str | None = None,
    note: str | None = None,
) -> PendingLead:
    if session.get(Ledger, ledger_id) is None:
        raise ValidationError("账套不存在")
    if not description.strip():
        raise ValidationError("线索描述不能为空")
    lead = PendingLead(
        ledger_id=ledger_id,
        business_date=business_date,
        signed_minor=signed_minor,
        description=description.strip(),
        expected_domain=expected_domain,
        expected_event_type=expected_event_type,
        counterparty=counterparty,
        note=note,
        status="pending",
    )
    session.add(lead)
    session.flush()
    return lead


def list_pending_leads(
    session: Session, ledger_id: int, status: str = "pending"
) -> list[PendingLead]:
    statement = select(PendingLead).where(PendingLead.ledger_id == ledger_id)
    if status != "all":
        statement = statement.where(PendingLead.status == status)
    return list(
        session.scalars(
            statement.order_by(PendingLead.business_date.desc(), PendingLead.id.desc())
        )
    )


def match_pending_lead(
    session: Session,
    lead_id: int,
    *,
    raw_transaction_id: int | None = None,
    event_id: int | None = None,
) -> PendingLead:
    lead = session.get(PendingLead, lead_id)
    if lead is None:
        raise ValidationError("线索不存在")
    if lead.status != "pending":
        raise ValidationError("线索不是待处理状态")
    if raw_transaction_id is None and event_id is None:
        raise ValidationError("匹配线索必须指定流水或事项")
    if raw_transaction_id is not None:
        raw = session.get(RawTransaction, raw_transaction_id)
        if raw is None or raw.ledger_id != lead.ledger_id:
            raise ValidationError("流水不存在或不属于本账套")
        if raw.status in ("ignored", "duplicate", "error"):
            raise ValidationError("该流水已忽略/重复/异常，不能匹配线索")
        if lead.signed_minor and raw.signed_minor and (
            (lead.signed_minor > 0) != (raw.signed_minor > 0)
        ):
            raise ValidationError("线索方向与流水方向不一致")
        if lead.signed_minor and raw.signed_minor and abs(
            lead.signed_minor
        ) != abs(raw.signed_minor):
            raise ValidationError("线索金额与流水金额不一致")
        existing = session.scalar(
            select(PendingLead.id).where(
                PendingLead.id != lead.id,
                PendingLead.matched_raw_id == raw.id,
                PendingLead.status == "matched",
            )
        )
        if existing is not None:
            raise ValidationError("该流水已经匹配其他线索")
        lead.matched_raw_id = raw.id
    if event_id is not None:
        event = session.get(EconomicEvent, event_id)
        if event is None or event.ledger_id != lead.ledger_id:
            raise ValidationError("事项不存在或不属于本账套")
        if lead.expected_domain and event.domain != lead.expected_domain:
            raise ValidationError("线索预期业务域与事项不一致")
        if (
            lead.expected_event_type
            and event.event_type != lead.expected_event_type
        ):
            raise ValidationError("线索预期类型与事项不一致")
        lead.matched_event_id = event.id
    lead.status = "matched"
    session.flush()
    return lead


def suggest_lead_matches(
    session: Session, raw_id: int, *, days: int = 7
) -> list[PendingLead]:
    """按方向、精确金额、日期窗口给出待匹配线索。"""
    raw = session.get(RawTransaction, raw_id)
    if raw is None:
        raise ValidationError("流水不存在")
    start = raw.transaction_date - timedelta(days=days)
    end = raw.transaction_date + timedelta(days=days)
    return list(
        session.scalars(
            select(PendingLead)
            .where(
                PendingLead.ledger_id == raw.ledger_id,
                PendingLead.status == "pending",
                PendingLead.signed_minor == raw.signed_minor,
                PendingLead.business_date >= start,
                PendingLead.business_date <= end,
            )
            .order_by(PendingLead.business_date, PendingLead.id)
        )
    )


def void_pending_lead(session: Session, lead_id: int, reason: str) -> PendingLead:
    lead = session.get(PendingLead, lead_id)
    if lead is None:
        raise ValidationError("线索不存在")
    if lead.status != "pending":
        raise ValidationError("线索不是待处理状态")
    lead.status = "void"
    lead.note = reason
    session.flush()
    return lead
