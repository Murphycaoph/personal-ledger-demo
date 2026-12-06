"""信用卡账单与核销。

账单按每月 12 日切窗：窗口为上一个 12 日（不含）到本月 12 日（含）。
账单金额取窗口内信用卡流水的有符号金额之和的负值：消费为负 -> 应还正数，
退款/贷项为正 -> 冲减应还。账单只有 matched 才能关账；未到期未出账交易
不阻断，但要在对账结果和页面列为“未出账负债”。
"""

from __future__ import annotations

from datetime import date, datetime

from sqlalchemy import (
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from ..db import Base
from .ledger import utcnow

STATEMENT_STATUSES = ("open", "matched", "variance")
SETTLEMENT_STATUSES = ("proposed", "confirmed", "variance")


class CardStatement(Base):
    """一张信用卡账单；账单日期即窗口结束日（每月 12 日）。"""

    __tablename__ = "card_statements"
    __table_args__ = (
        UniqueConstraint(
            "ledger_id",
            "card_account_id",
            "period_start",
            "period_end",
            name="uq_card_statements_period",
        ),
        UniqueConstraint(
            "ledger_id",
            "card_account_id",
            "statement_date",
            name="uq_card_statements_statement_date",
        ),
        CheckConstraint(
            "status IN ('open','matched','variance')",
            name="ck_card_statements_status",
        ),
        CheckConstraint(
            "period_start < period_end", name="ck_card_statements_window"
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    ledger_id: Mapped[int] = mapped_column(
        ForeignKey("ledgers.id", ondelete="CASCADE"), index=True
    )
    card_account_id: Mapped[int] = mapped_column(
        ForeignKey("accounts.id", ondelete="RESTRICT"), index=True
    )
    period_start: Mapped[date] = mapped_column(Date)
    period_end: Mapped[date] = mapped_column(Date)
    statement_date: Mapped[date] = mapped_column(Date)
    due_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    #: 应还金额（整数分）；净退款时可为负
    amount_minor: Mapped[int] = mapped_column(default=0)
    status: Mapped[str] = mapped_column(String(10), default="open")
    attachment_id: Mapped[int | None] = mapped_column(
        ForeignKey("attachments.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    card_account = relationship("Account")
    settlements: Mapped[list["CardSettlement"]] = relationship(
        back_populates="statement",
        cascade="all, delete-orphan",
        order_by="CardSettlement.id",
    )


class CardSettlement(Base):
    """还款凭证对账单的核销。

    同一账单最多一条有效（confirmed 且凭证未冲销）核销；数据库用部分唯一
    索引兜底，服务层再校验。凭证冲销后状态可降为 variance，等待重新核销。
    """

    __tablename__ = "card_settlements"
    __table_args__ = (
        UniqueConstraint(
            "statement_id",
            "repayment_voucher_id",
            name="uq_card_settlements_voucher",
        ),
        Index(
            "ux_card_settlements_confirmed",
            "statement_id",
            unique=True,
            sqlite_where=text("status = 'confirmed'"),
        ),
        # 同一还款凭证同一时间只能核销一张账单；服务层先校验，数据库兜底。
        Index(
            "ux_card_settlements_repayment_voucher",
            "repayment_voucher_id",
            unique=True,
            sqlite_where=text("status = 'confirmed'"),
        ),
        CheckConstraint(
            "status IN ('proposed','confirmed','variance')",
            name="ck_card_settlements_status",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    statement_id: Mapped[int] = mapped_column(
        ForeignKey("card_statements.id", ondelete="CASCADE"), index=True
    )
    repayment_voucher_id: Mapped[int] = mapped_column(
        ForeignKey("vouchers.id", ondelete="RESTRICT"), index=True
    )
    matched_amount_minor: Mapped[int] = mapped_column()
    status: Mapped[str] = mapped_column(String(10), default="proposed")
    resolved_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    statement: Mapped[CardStatement] = relationship(
        back_populates="settlements"
    )
    repayment_voucher = relationship("Voucher")
