"""会计期间。"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import CheckConstraint, ForeignKey, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from ..db import Base

PERIOD_STATUSES = ("open", "closed")


class AccountingPeriod(Base):
    __tablename__ = "accounting_periods"
    __table_args__ = (
        UniqueConstraint("ledger_id", "year", "month", name="uq_periods_ledger_month"),
        CheckConstraint("month BETWEEN 1 AND 12", name="ck_periods_month"),
        CheckConstraint("status IN ('open','closed')", name="ck_periods_status"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    ledger_id: Mapped[int] = mapped_column(
        ForeignKey("ledgers.id", ondelete="CASCADE"), index=True
    )
    year: Mapped[int] = mapped_column()
    month: Mapped[int] = mapped_column()
    status: Mapped[str] = mapped_column(String(6), default="open")
    closed_at: Mapped[datetime | None] = mapped_column(nullable=True)
    #: 关账时解析到的报表映射版本，锁定期复算沿用该版本
    mapping_version_id: Mapped[int | None] = mapped_column(
        ForeignKey(
            "report_mapping_versions.id",
            ondelete="RESTRICT",
            name="fk_periods_mapping_version",
        ),
        nullable=True,
    )
