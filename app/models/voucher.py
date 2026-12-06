"""凭证与分录。

字段名与 docs/DATABASE_SCHEMA.md 对齐：``number``、``kind``、``posting_date``、
``debit_minor``/``credit_minor``。金额一律整数分，借贷仅一方大于零。
"""

from __future__ import annotations

from datetime import date, datetime

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    String,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from ..db import Base
from .ledger import utcnow

VOUCHER_KINDS = ("opening", "opening_correction", "normal", "reversal")
VOUCHER_STATUSES = ("draft", "posted")


class Voucher(Base):
    __tablename__ = "vouchers"
    __table_args__ = (
        UniqueConstraint(
            "ledger_id",
            "period_id",
            "number",
            name="uq_vouchers_ledger_period_number",
        ),
        UniqueConstraint(
            "ledger_id", "request_key", name="uq_vouchers_ledger_request_key"
        ),
        # 同一原凭证最多一张已记账冲销凭证
        Index(
            "ux_vouchers_reversal_of_posted",
            "reversal_of_id",
            unique=True,
            sqlite_where=text("status = 'posted' AND reversal_of_id IS NOT NULL"),
        ),
        # 初始期初凭证每个账套最多一张已记账（期初更正走 opening_correction）
        Index(
            "ux_vouchers_one_opening_posted",
            "ledger_id",
            unique=True,
            sqlite_where=text("kind = 'opening' AND status = 'posted'"),
        ),
        CheckConstraint(
            "kind IN ('opening','opening_correction','normal','reversal')",
            name="ck_vouchers_kind",
        ),
        CheckConstraint(
            "status IN ('draft','posted')", name="ck_vouchers_status"
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    ledger_id: Mapped[int] = mapped_column(
        ForeignKey("ledgers.id", ondelete="CASCADE"), index=True
    )
    period_id: Mapped[int] = mapped_column(
        ForeignKey("accounting_periods.id", ondelete="RESTRICT"), index=True
    )
    #: 已记账凭证号，按账套及期间唯一；草稿为空
    number: Mapped[str | None] = mapped_column(String(24), nullable=True)
    kind: Mapped[str] = mapped_column(String(20))
    posting_date: Mapped[date] = mapped_column(Date)
    transaction_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    status: Mapped[str] = mapped_column(String(8), default="posted")
    description: Mapped[str | None] = mapped_column(String(255), nullable=True)
    reversal_of_id: Mapped[int | None] = mapped_column(
        ForeignKey("vouchers.id", ondelete="RESTRICT"), nullable=True
    )
    #: 幂等键：同一账套内重复提交返回已有凭证
    request_key: Mapped[str | None] = mapped_column(String(64), nullable=True)
    #: 月度结转损益凭证；报表活动取数一律排除
    is_closing: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="0"
    )
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    posted_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    entries: Mapped[list[VoucherEntry]] = relationship(
        back_populates="voucher",
        cascade="all, delete-orphan",
        order_by="VoucherEntry.line_no",
    )


class VoucherEntry(Base):
    __tablename__ = "voucher_entries"
    __table_args__ = (
        UniqueConstraint("voucher_id", "line_no", name="uq_entries_voucher_line"),
        CheckConstraint(
            "(debit_minor > 0 AND credit_minor = 0)"
            " OR (credit_minor > 0 AND debit_minor = 0)",
            name="ck_entries_one_side_positive",
        ),
        CheckConstraint("debit_minor >= 0", name="ck_entries_debit_non_negative"),
        CheckConstraint("credit_minor >= 0", name="ck_entries_credit_non_negative"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    voucher_id: Mapped[int] = mapped_column(
        ForeignKey("vouchers.id", ondelete="CASCADE"), index=True
    )
    line_no: Mapped[int] = mapped_column()
    account_id: Mapped[int] = mapped_column(
        ForeignKey("accounts.id", ondelete="RESTRICT"), index=True
    )
    debit_minor: Mapped[int] = mapped_column(default=0)
    credit_minor: Mapped[int] = mapped_column(default=0)
    memo: Mapped[str | None] = mapped_column(String(200), nullable=True)

    voucher: Mapped[Voucher] = relationship(back_populates="entries")
