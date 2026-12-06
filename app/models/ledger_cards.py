"""台账子表：资产/债务/预付/应收应付卡片、账户对账属性、变更留痕与生成记录。

设计约定（docs/LEDGER_AUTOMATION_DESIGN.md）：
- `ledger_objects` 保留通用身份；原 `object_type` 仍只区分资产/负债两方，
  「预付/待摊、应收/应付」由子表判定，避免改动已被凭证引用的枚举。
- 资产的时点字段暂时保留在基表（已有测试与样例在用），`asset_cards` 存新增字段；
  后续若统一迁移再单独做数据搬迁。
- 台账卡只存参数与计划，金额余额永远从已记账分录汇总。
"""

from __future__ import annotations

from datetime import date, datetime

from sqlalchemy import (
    CheckConstraint,
    Date,
    ForeignKey,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from ..db import Base
from .ledger import utcnow

REPAYMENT_MODES = (
    "equal_installment",
    "equal_principal",
    "interest_only",
    "manual",
)
RECEIVABLE_DIRECTIONS = ("receivable", "payable")
GENERATION_RULES = ("depreciation", "amortization", "loan_interest", "installment")
GENERATION_STATUSES = ("draft", "posted", "skipped", "failed", "reversed")


class AssetCard(Base):
    __tablename__ = "asset_cards"
    __table_args__ = (
        CheckConstraint(
            "depreciation_method IN ('straight_line')",
            name="ck_asset_cards_method",
        ),
    )

    object_id: Mapped[int] = mapped_column(
        ForeignKey("ledger_objects.id", ondelete="CASCADE"), primary_key=True
    )
    category: Mapped[str | None] = mapped_column(String(20), nullable=True)
    depreciation_method: Mapped[str] = mapped_column(
        String(20), default="straight_line"
    )
    disposed_date: Mapped[date | None] = mapped_column(Date, nullable=True)


class LoanCard(Base):
    __tablename__ = "loan_cards"
    __table_args__ = (
        CheckConstraint(
            "repayment_mode IN ('equal_installment','equal_principal','interest_only','manual')",
            name="ck_loan_cards_mode",
        ),
        CheckConstraint(
            "status IN ('active','settled','paused')", name="ck_loan_cards_status"
        ),
        CheckConstraint("annual_rate_bp >= 0", name="ck_loan_cards_rate"),
        CheckConstraint("term_months > 0", name="ck_loan_cards_term"),
    )

    object_id: Mapped[int] = mapped_column(
        ForeignKey("ledger_objects.id", ondelete="CASCADE"), primary_key=True
    )
    counterparty: Mapped[str | None] = mapped_column(String(100), nullable=True)
    contract_no: Mapped[str | None] = mapped_column(String(60), nullable=True)
    principal_minor: Mapped[int] = mapped_column()
    #: 年利率，单位基点（600 = 6.00%）
    annual_rate_bp: Mapped[int] = mapped_column(default=0)
    term_months: Mapped[int] = mapped_column(default=1)
    repayment_mode: Mapped[str] = mapped_column(String(20), default="manual")
    monthly_payment_minor: Mapped[int | None] = mapped_column(nullable=True)
    start_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    next_due_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    status: Mapped[str] = mapped_column(String(10), default="active")


class PrepaidCard(Base):
    __tablename__ = "prepaid_cards"
    __table_args__ = (
        CheckConstraint("benefit_months > 0", name="ck_prepaid_cards_months"),
    )

    object_id: Mapped[int] = mapped_column(
        ForeignKey("ledger_objects.id", ondelete="CASCADE"), primary_key=True
    )
    total_minor: Mapped[int] = mapped_column()
    benefit_start: Mapped[date] = mapped_column(Date)
    benefit_months: Mapped[int] = mapped_column()
    category: Mapped[str | None] = mapped_column(String(20), nullable=True)


class ReceivableCard(Base):
    __tablename__ = "receivable_cards"
    __table_args__ = (
        CheckConstraint(
            "direction IN ('receivable','payable')",
            name="ck_receivable_cards_direction",
        ),
        CheckConstraint(
            "status IN ('open','partial','settled','written_off')",
            name="ck_receivable_cards_status",
        ),
    )

    object_id: Mapped[int] = mapped_column(
        ForeignKey("ledger_objects.id", ondelete="CASCADE"), primary_key=True
    )
    direction: Mapped[str] = mapped_column(String(10))
    counterparty: Mapped[str | None] = mapped_column(String(100), nullable=True)
    amount_minor: Mapped[int] = mapped_column()
    occurred_date: Mapped[date] = mapped_column(Date)
    due_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    status: Mapped[str] = mapped_column(String(12), default="open")


class AccountProfile(Base):
    __tablename__ = "account_profiles"

    account_id: Mapped[int] = mapped_column(
        ForeignKey("accounts.id", ondelete="CASCADE"), primary_key=True
    )
    institution: Mapped[str | None] = mapped_column(String(60), nullable=True)
    bill_day: Mapped[int | None] = mapped_column(nullable=True)
    due_day: Mapped[int | None] = mapped_column(nullable=True)
    statement_months: Mapped[int] = mapped_column(default=1)
    note: Mapped[str | None] = mapped_column(String(255), nullable=True)


class LedgerObjectRevision(Base):
    __tablename__ = "ledger_object_revisions"
    __table_args__ = (
        CheckConstraint(
            "actor IN ('human','ai','system')", name="ck_object_revisions_actor"
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    object_id: Mapped[int] = mapped_column(
        ForeignKey("ledger_objects.id", ondelete="CASCADE"), index=True
    )
    changed_at: Mapped[datetime] = mapped_column(default=utcnow)
    actor: Mapped[str] = mapped_column(String(10), default="human")
    reason: Mapped[str | None] = mapped_column(String(255), nullable=True)
    effective_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    before_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    after_json: Mapped[str | None] = mapped_column(Text, nullable=True)


class GenerationRun(Base):
    __tablename__ = "generation_runs"
    __table_args__ = (
        UniqueConstraint(
            "ledger_id", "request_key", name="uq_generation_runs_request_key"
        ),
        CheckConstraint(
            "rule IN ('depreciation','amortization','loan_interest','installment')",
            name="ck_generation_runs_rule",
        ),
        CheckConstraint(
            "status IN ('draft','posted','skipped','failed','reversed')",
            name="ck_generation_runs_status",
        ),
        CheckConstraint("period_month BETWEEN 1 AND 12", name="ck_generation_runs_month"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    ledger_id: Mapped[int] = mapped_column(
        ForeignKey("ledgers.id", ondelete="CASCADE"), index=True
    )
    object_id: Mapped[int] = mapped_column(
        ForeignKey("ledger_objects.id", ondelete="RESTRICT"), index=True
    )
    rule: Mapped[str] = mapped_column(String(20))
    period_year: Mapped[int] = mapped_column()
    period_month: Mapped[int] = mapped_column()
    request_key: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(10), default="draft")
    voucher_id: Mapped[int | None] = mapped_column(
        ForeignKey("vouchers.id", ondelete="SET NULL"), nullable=True
    )
    message: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
