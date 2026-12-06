"""台账对象：资产卡片与债务合同。

科目负责分类汇总，对象承载单项资产/合同明细；两者通过分录关联。
``ledger_object_accounts`` 限定某对象可关联的科目与用途，
``entry_ledger_objects`` 保证一条分录最多挂一个对象。
"""

from __future__ import annotations

from datetime import date, datetime

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    ForeignKey,
    String,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from ..db import Base
from .ledger import utcnow

OBJECT_TYPES = ("asset", "loan")
OBJECT_ACCOUNT_PURPOSES = (
    "cost",
    "accum_depreciation",
    "depreciation_expense",
    "principal",
    "interest",
)


class LedgerObject(Base):
    __tablename__ = "ledger_objects"
    __table_args__ = (
        UniqueConstraint("ledger_id", "code", name="uq_objects_ledger_code"),
        CheckConstraint("object_type IN ('asset','loan')", name="ck_objects_type"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    ledger_id: Mapped[int] = mapped_column(
        ForeignKey("ledgers.id", ondelete="CASCADE"), index=True
    )
    #: 稳定台账编号，如 FA-0001
    code: Mapped[str] = mapped_column(String(20))
    object_type: Mapped[str] = mapped_column(String(8))
    name: Mapped[str] = mapped_column(String(100))
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    # 资产卡片
    acquired_date: Mapped[date | None] = mapped_column(nullable=True)
    in_service_date: Mapped[date | None] = mapped_column(nullable=True)
    useful_life_months: Mapped[int | None] = mapped_column(nullable=True)
    residual_minor: Mapped[int] = mapped_column(default=0)
    note: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)


class LedgerObjectAccount(Base):
    """对象允许关联的科目及其用途（成本、累计折旧、折旧费用、本金、利息）。"""

    __tablename__ = "ledger_object_accounts"
    __table_args__ = (
        UniqueConstraint(
            "object_id", "account_id", "purpose", name="uq_object_accounts_triple"
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    object_id: Mapped[int] = mapped_column(
        ForeignKey("ledger_objects.id", ondelete="CASCADE"), index=True
    )
    account_id: Mapped[int] = mapped_column(
        ForeignKey("accounts.id", ondelete="CASCADE"), index=True
    )
    purpose: Mapped[str] = mapped_column(String(24))


class EntryLedgerObject(Base):
    """分录与对象的关联；主键即分录，保证一条分录最多挂一个对象。"""

    __tablename__ = "entry_ledger_objects"

    entry_id: Mapped[int] = mapped_column(
        ForeignKey("voucher_entries.id", ondelete="CASCADE"), primary_key=True
    )
    object_id: Mapped[int] = mapped_column(
        ForeignKey("ledger_objects.id", ondelete="RESTRICT"), index=True
    )
