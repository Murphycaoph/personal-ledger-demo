"""草稿确认记录：绑定具体草稿版本/分录/证据。"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from ..db import Base
from .ledger import utcnow


class VoucherConfirmation(Base):
    __tablename__ = "voucher_confirmations"
    __table_args__ = (
        CheckConstraint(
            "status IN ('confirmed','consumed','revoked')",
            name="ck_voucher_confirmation_status",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    ledger_id: Mapped[int] = mapped_column(
        ForeignKey("ledgers.id", ondelete="CASCADE"), index=True
    )
    voucher_id: Mapped[int] = mapped_column(
        ForeignKey("vouchers.id", ondelete="CASCADE"), index=True
    )
    draft_hash: Mapped[str] = mapped_column(String(64))
    actor: Mapped[str] = mapped_column(String(100), default="agent")
    session_ref: Mapped[str | None] = mapped_column(String(200), nullable=True)
    confirmation_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(String(16), default="confirmed")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
