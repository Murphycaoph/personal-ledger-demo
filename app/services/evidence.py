"""统一附件挂链：合同、事项、台账对象、凭证、原始流水。"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import (
    Attachment,
    AttachmentLink,
    Contract,
    EconomicEvent,
    ImportBatch,
    InstallmentPlan,
    LedgerObject,
    PendingLead,
    RawTransaction,
    Voucher,
)
from .errors import NotFoundError, ValidationError

TARGET_MODELS = {
    "contract": Contract,
    "event": EconomicEvent,
    "ledger_object": LedgerObject,
    "voucher": Voucher,
    "raw_transaction": RawTransaction,
    "import_batch": ImportBatch,
    "pending_lead": PendingLead,
    "installment_plan": InstallmentPlan,
}
LINK_ROLES = (
    "contract",
    "invoice",
    "payment",
    "receipt",
    "statement",
    "screenshot",
    "deposit_receipt",
    "certificate",
    "other",
)


def link_attachment(
    session: Session,
    attachment_id: int,
    target_type: str,
    target_id: int,
    *,
    role: str = "other",
) -> AttachmentLink:
    attachment = session.get(Attachment, attachment_id)
    if attachment is None:
        raise NotFoundError("附件不存在")
    model = TARGET_MODELS.get(target_type)
    if model is None:
        raise ValidationError(f"不支持的挂链对象：{target_type}")
    if role not in LINK_ROLES:
        raise ValidationError(f"不支持的附件用途：{role}")
    target = session.get(model, target_id)
    if target is None:
        raise NotFoundError("挂链对象不存在")
    if target.ledger_id != attachment.ledger_id:
        raise ValidationError("附件与挂链对象不属于同一账套")

    duplicate = session.scalar(
        select(AttachmentLink.id).where(
            AttachmentLink.attachment_id == attachment.id,
            AttachmentLink.target_type == target_type,
            AttachmentLink.target_id == target.id,
            AttachmentLink.role == role,
        )
    )
    if duplicate is not None:
        return session.get(AttachmentLink, duplicate)

    link = AttachmentLink(
        attachment_id=attachment.id,
        target_type=target_type,
        target_id=target.id,
        role=role,
    )
    session.add(link)
    session.flush()
    return link


def orphan_attachment_links(
    session: Session, ledger_id: int
) -> list[dict]:
    """列出本账套中目标行已不存在的多态挂链。

    ``attachment_links`` 没有数据库外键指向多态目标，删除事项/合同/流水等
    对象后可能留下孤儿挂链。门禁在正式过账前调用本函数，避免“孤儿附件”
    被误认为有效证据。
    """
    rows = list(
        session.execute(
            select(AttachmentLink, Attachment)
            .join(Attachment, Attachment.id == AttachmentLink.attachment_id)
            .where(Attachment.ledger_id == ledger_id)
            .order_by(AttachmentLink.target_type, AttachmentLink.target_id)
        )
    )
    by_type: dict[str, list[tuple[AttachmentLink, Attachment]]] = {}
    for link, attachment in rows:
        by_type.setdefault(link.target_type, []).append((link, attachment))

    orphans: list[dict] = []
    for target_type, items in by_type.items():
        model = TARGET_MODELS.get(target_type)
        if model is None:
            for link, attachment in items:
                orphans.append(
                    {
                        "link": link,
                        "attachment": attachment,
                        "target_type": target_type,
                        "target_id": link.target_id,
                        "reason": "unknown_target_type",
                    }
                )
            continue
        target_ids = {link.target_id for link, _ in items}
        existing = set(
            session.scalars(
                select(model.id).where(
                    model.id.in_(target_ids),
                    model.ledger_id == ledger_id,
                )
            )
        )
        for link, attachment in items:
            if link.target_id in existing:
                continue
            orphans.append(
                {
                    "link": link,
                    "attachment": attachment,
                    "target_type": target_type,
                    "target_id": link.target_id,
                    "reason": "missing_target",
                }
            )
    return orphans


def assert_no_orphan_attachment_links(
    session: Session, ledger_id: int
) -> None:
    """存在孤儿挂链时拒绝正式过账，要求先清理。"""
    orphans = orphan_attachment_links(session, ledger_id)
    if not orphans:
        return
    first = orphans[0]
    raise ValidationError(
        "存在孤儿附件挂链，不能正式过账："
        f"{first['target_type']} #{first['target_id']}"
        f"（附件 {first['attachment'].file_name}）"
        + (f" 等 {len(orphans)} 条" if len(orphans) > 1 else "")
    )


def linked_attachments(
    session: Session, target_type: str, target_id: int
) -> list[dict]:
    rows = session.execute(
        select(AttachmentLink, Attachment)
        .join(Attachment, Attachment.id == AttachmentLink.attachment_id)
        .where(
            AttachmentLink.target_type == target_type,
            AttachmentLink.target_id == target_id,
        )
        .order_by(AttachmentLink.id)
    )
    return [
        {"link": link, "attachment": attachment}
        for link, attachment in rows
    ]
