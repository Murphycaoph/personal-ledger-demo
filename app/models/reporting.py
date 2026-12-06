"""报表映射版本、现金流项目与现金流分配。

- ``report_mapping_versions``：按生效月份版本化的科目→报表行映射。
- ``report_mappings``：版本内的单科目映射；只能指向基础行。
- ``cashflow_items``：现金流项目树（一级汇总 + 二级性质子行）。
- ``cashflow_allocations``：附着在现金分录上的分类金额。
"""

from __future__ import annotations

from datetime import date, datetime

from sqlalchemy import (
    CheckConstraint,
    Date,
    ForeignKey,
    Index,
    String,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from ..db import Base
from .ledger import utcnow

MAPPING_REPORTS = ("balance_sheet", "income_statement")
MAPPING_STATUSES = ("draft", "active", "archived")
CASHFLOW_ACTIVITIES = ("daily", "investing", "financing", "internal", "unclassified")


class ReportMappingVersion(Base):
    __tablename__ = "report_mapping_versions"
    __table_args__ = (
        UniqueConstraint(
            "ledger_id", "effective_from", name="uq_mapping_versions_ledger_effective"
        ),
        UniqueConstraint(
            "ledger_id", "version", name="uq_mapping_versions_ledger_version"
        ),
        CheckConstraint(
            "status IN ('draft','active','archived')",
            name="ck_mapping_versions_status",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    ledger_id: Mapped[int] = mapped_column(
        ForeignKey("ledgers.id", ondelete="CASCADE"), index=True
    )
    version: Mapped[int] = mapped_column()
    #: 生效月份的第一天
    effective_from: Mapped[date] = mapped_column(Date)
    status: Mapped[str] = mapped_column(String(8), default="draft")
    note: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)


class ReportMapping(Base):
    __tablename__ = "report_mappings"
    __table_args__ = (
        UniqueConstraint(
            "version_id", "account_id", "report", name="uq_report_mappings_triple"
        ),
        CheckConstraint(
            "report IN ('balance_sheet','income_statement')",
            name="ck_report_mappings_report",
        ),
        CheckConstraint("sign IN (1,-1)", name="ck_report_mappings_sign"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    version_id: Mapped[int] = mapped_column(
        ForeignKey("report_mapping_versions.id", ondelete="CASCADE"), index=True
    )
    account_id: Mapped[int] = mapped_column(
        ForeignKey("accounts.id", ondelete="RESTRICT"), index=True
    )
    report: Mapped[str] = mapped_column(String(20))
    row_code: Mapped[str] = mapped_column(String(8))
    #: +1 正常并入；-1 抵减项（累计折旧、估值调整的反向）
    sign: Mapped[int] = mapped_column(default=1)


class CashflowItem(Base):
    __tablename__ = "cashflow_items"
    __table_args__ = (
        UniqueConstraint("ledger_id", "code", name="uq_cashflow_items_ledger_code"),
        CheckConstraint(
            "activity IN ('daily','investing','financing','internal','unclassified')",
            name="ck_cashflow_items_activity",
        ),
        CheckConstraint("level BETWEEN 1 AND 2", name="ck_cashflow_items_level"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    ledger_id: Mapped[int] = mapped_column(
        ForeignKey("ledgers.id", ondelete="CASCADE"), index=True
    )
    code: Mapped[str] = mapped_column(String(16))
    parent_code: Mapped[str | None] = mapped_column(String(16), nullable=True)
    level: Mapped[int] = mapped_column(default=1)
    activity: Mapped[str] = mapped_column(String(12))
    label: Mapped[str] = mapped_column(String(100))
    sort_order: Mapped[int] = mapped_column(default=0)


class CashflowAllocation(Base):
    __tablename__ = "cashflow_allocations"
    __table_args__ = (
        UniqueConstraint(
            "entry_id", "item_id", name="uq_cashflow_allocations_entry_item"
        ),
        CheckConstraint("signed_minor != 0", name="ck_cashflow_allocations_nonzero"),
        Index("ix_cashflow_allocations_entry", "entry_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    entry_id: Mapped[int] = mapped_column(
        ForeignKey("voucher_entries.id", ondelete="CASCADE")
    )
    item_id: Mapped[int] = mapped_column(
        ForeignKey("cashflow_items.id", ondelete="RESTRICT"), index=True
    )
    signed_minor: Mapped[int] = mapped_column()
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
