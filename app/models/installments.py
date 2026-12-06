"""消费分期台账：计划与期次。

计划只存合同事实；已还期数/剩余本金从期次状态汇总，不存余额。
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from ..db import Base
from .ledger import utcnow

PLAN_STATUSES = ("active", "paid_off", "void")
PERIOD_STATUSES = ("unpaid", "paid", "void")


class InstallmentPlan(Base):
    __tablename__ = "installment_plans"
    __table_args__ = (
        CheckConstraint("total_principal_minor > 0", name="ck_installment_total"),
        CheckConstraint("periods > 0", name="ck_installment_periods"),
        CheckConstraint(
            "paid_periods >= 0 AND paid_periods <= periods",
            name="ck_installment_paid_periods",
        ),
        CheckConstraint(
            "status IN ('active','paid_off','void')",
            name="ck_installment_status",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    ledger_id: Mapped[int] = mapped_column(
        ForeignKey("ledgers.id", ondelete="CASCADE"), index=True
    )
    creditor_account_id: Mapped[int] = mapped_column(
        ForeignKey("accounts.id", ondelete="RESTRICT"), index=True
    )
    asset_object_id: Mapped[int | None] = mapped_column(
        ForeignKey("ledger_objects.id", ondelete="SET NULL"), nullable=True
    )
    name: Mapped[str] = mapped_column(String(200))
    total_principal_minor: Mapped[int] = mapped_column(Integer)
    periods: Mapped[int] = mapped_column(Integer)
    monthly_principal_minor: Mapped[int] = mapped_column(Integer)
    monthly_interest_minor: Mapped[int] = mapped_column(Integer, default=0)
    start_year: Mapped[int] = mapped_column(Integer)
    start_month: Mapped[int] = mapped_column(Integer)
    paid_periods: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(String(16), default="active")
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    periods_rows: Mapped[list["InstallmentPeriod"]] = relationship(
        back_populates="plan",
        cascade="all, delete-orphan",
        order_by="InstallmentPeriod.period_no",
    )
    creditor = relationship("Account")


class InstallmentPeriod(Base):
    __tablename__ = "installment_periods"
    __table_args__ = (
        UniqueConstraint("plan_id", "period_no", name="uq_installment_period"),
        CheckConstraint("period_no > 0", name="ck_installment_period_no"),
        CheckConstraint("principal_minor >= 0", name="ck_installment_principal"),
        CheckConstraint("interest_minor >= 0", name="ck_installment_interest"),
        CheckConstraint(
            "status IN ('unpaid','paid','void')",
            name="ck_installment_period_status",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    plan_id: Mapped[int] = mapped_column(
        ForeignKey("installment_plans.id", ondelete="CASCADE"), index=True
    )
    period_no: Mapped[int] = mapped_column(Integer)
    due_year: Mapped[int] = mapped_column(Integer)
    due_month: Mapped[int] = mapped_column(Integer)
    principal_minor: Mapped[int] = mapped_column(Integer)
    interest_minor: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(String(16), default="unpaid")
    paid_voucher_id: Mapped[int | None] = mapped_column(
        ForeignKey("vouchers.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    plan: Mapped[InstallmentPlan] = relationship(back_populates="periods_rows")

class InstallmentAllocation(Base):
    """分期付款的核销分配：一条付款分录按实际核销到某一期次。

    - 金额只记本金部分；利息不占用分期本金。
    - 有效性由付款分录所属凭证推出（已记账且未被已记账冲销），
      冲销付款即释放分配，不物理删除历史行。
    - 同一付款分录对同一期次只能有一条分配（唯一约束），
      避免同一凭证重复占用同一期。
    """

    __tablename__ = "installment_allocations"
    __table_args__ = (
        UniqueConstraint(
            "period_id", "payment_entry_id", name="uq_installment_allocation"
        ),
        CheckConstraint(
            "amount_minor > 0", name="ck_installment_allocation_amount"
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    ledger_id: Mapped[int] = mapped_column(
        ForeignKey("ledgers.id", ondelete="CASCADE"), index=True
    )
    plan_id: Mapped[int] = mapped_column(
        ForeignKey("installment_plans.id", ondelete="CASCADE"), index=True
    )
    period_id: Mapped[int] = mapped_column(
        ForeignKey("installment_periods.id", ondelete="CASCADE"), index=True
    )
    #: 付款分录：冲减分期债权人负债的那条借记分录
    payment_entry_id: Mapped[int] = mapped_column(
        ForeignKey("voucher_entries.id", ondelete="RESTRICT"), index=True
    )
    amount_minor: Mapped[int] = mapped_column(Integer)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
