"""统一附件挂链：合同、事项、台账对象、凭证、原始流水。

``target_type`` 与 ``target_id`` 必须成对使用；附件只能挂到同一账套的
对象上。挂链解析（继承流水/批次/合同/事项/台账对象）在
``app.services.evidence_policy.resolve_evidence`` 中统一实现。
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import CheckConstraint, ForeignKey, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from ..db import Base
from .ledger import utcnow

#: 允许的多态挂链目标；与 migration 的 CHECK 约束保持一致。
TARGET_TYPES = (
    "contract",
    "event",
    "ledger_object",
    "voucher",
    "raw_transaction",
    "import_batch",
    "pending_lead",
    "installment_plan",
)
#: 附件在业务中的用途，不表示文件格式。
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


class AttachmentLink(Base):
    __tablename__ = "attachment_links"
    __table_args__ = (
        UniqueConstraint(
            "attachment_id",
            "target_type",
            "target_id",
            "role",
            name="uq_attachment_links_target",
        ),
        CheckConstraint(
            "target_type IN ("
            "'contract','event','ledger_object','voucher','raw_transaction',"
            "'import_batch','pending_lead','installment_plan'"
            ")",
            name="ck_attachment_links_target_type",
        ),
        CheckConstraint(
            "role IN ("
            "'contract','invoice','payment','receipt','statement','screenshot',"
            "'deposit_receipt','certificate','other'"
            ")",
            name="ck_attachment_links_role",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    attachment_id: Mapped[int] = mapped_column(
        ForeignKey("attachments.id", ondelete="CASCADE"), index=True
    )
    target_type: Mapped[str] = mapped_column(String(24), index=True)
    target_id: Mapped[int] = mapped_column(index=True)
    role: Mapped[str] = mapped_column(String(24), default="other")
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
