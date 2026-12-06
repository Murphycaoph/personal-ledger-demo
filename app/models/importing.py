"""月末导入：批次、原始流水、附件与来源占用。

对应 docs/DATABASE_SCHEMA.md 的 import_batches、raw_transactions、
attachments、transaction_evidence、entry_sources。

- 文件哈希识别原样重传（同账套同一份文件只建一个批次）。
- 原始流水以「账户 + 来源交易号」去重；无交易号时用多字段指纹，
  同账户同日同额但备注不同的真实重复消费会保留。
- 原始流水本身不是账；确认后生成凭证并把分录占用写进 entry_sources。
"""

from __future__ import annotations

from datetime import date, datetime

from sqlalchemy import (
    CheckConstraint,
    Date,
    ForeignKey,
    Index,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from ..db import Base
from .ledger import utcnow

IMPORT_SOURCE_KINDS = ("bank", "credit")
IMPORT_STATUSES = ("parsed", "pending_review", "posted", "failed", "duplicate")
RAW_STATUSES = (
    "new",
    "review",
    "matched",
    "posted",
    "ignored",
    "duplicate",
    "error",
)


class ImportBatch(Base):
    __tablename__ = "import_batches"
    __table_args__ = (
        UniqueConstraint(
            "ledger_id", "file_sha256", name="uq_import_batches_ledger_file"
        ),
        CheckConstraint(
            "source_kind IN ('bank','credit')", name="ck_import_batches_kind"
        ),
        CheckConstraint(
            "status IN ('parsed','pending_review','posted','failed','duplicate')",
            name="ck_import_batches_status",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    ledger_id: Mapped[int] = mapped_column(
        ForeignKey("ledgers.id", ondelete="CASCADE"), index=True
    )
    account_id: Mapped[int] = mapped_column(
        ForeignKey("accounts.id", ondelete="RESTRICT"), index=True
    )
    source_kind: Mapped[str] = mapped_column(String(10))
    file_name: Mapped[str] = mapped_column(String(255))
    file_sha256: Mapped[str] = mapped_column(String(64))
    parser_version: Mapped[str] = mapped_column(String(20), default="v1")
    status: Mapped[str] = mapped_column(String(16), default="parsed")
    row_count: Mapped[int] = mapped_column(default=0)
    new_count: Mapped[int] = mapped_column(default=0)
    duplicate_count: Mapped[int] = mapped_column(default=0)
    #: 待人工复核行数（外部交易号冲突、指纹多候选/字段变化）
    review_count: Mapped[int] = mapped_column(default=0)
    error: Mapped[str | None] = mapped_column(String(500), nullable=True)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)


class RawTransaction(Base):
    __tablename__ = "raw_transactions"
    __table_args__ = (
        # dedupe_key 只是候选指纹，不再唯一：两笔真实同额交易可以并存，
        # 重复导出另存 occurrence 行（match_status='duplicate'）。
        Index(
            "ix_raw_transactions_dedupe",
            "ledger_id",
            "account_id",
            "dedupe_key",
            unique=False,
        ),
        CheckConstraint("signed_minor != 0", name="ck_raw_transactions_nonzero"),
        CheckConstraint(
            "status IN ('new','review','matched','posted','ignored','duplicate','error')",
            name="ck_raw_transactions_status",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    batch_id: Mapped[int] = mapped_column(
        ForeignKey("import_batches.id", ondelete="CASCADE"), index=True
    )
    ledger_id: Mapped[int] = mapped_column(
        ForeignKey("ledgers.id", ondelete="CASCADE"), index=True
    )
    account_id: Mapped[int] = mapped_column(
        ForeignKey("accounts.id", ondelete="RESTRICT"), index=True
    )
    row_no: Mapped[int] = mapped_column(default=0)
    external_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    transaction_date: Mapped[date] = mapped_column(Date)
    posting_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    #: 对账户余额的影响：流入为正、流出为负（银行视角）；信用卡消费为负、还款为正
    signed_minor: Mapped[int] = mapped_column()
    counterparty: Mapped[str | None] = mapped_column(String(100), nullable=True)
    memo: Mapped[str | None] = mapped_column(String(200), nullable=True)
    raw_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    dedupe_key: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(12), default="new")
    #: 本次出现与既有流水的匹配结论：new / duplicate / review
    match_status: Mapped[str] = mapped_column(String(12), default="new")
    #: 匹配依据：external_id / external_id_conflict / fingerprint /
    #: fingerprint_changed / fingerprint_ambiguous
    match_basis: Mapped[str | None] = mapped_column(String(32), nullable=True)
    #: 被匹配到的原始流水（原行引用，不修改原行金额/日期）
    matched_raw_id: Mapped[int | None] = mapped_column(
        ForeignKey("raw_transactions.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    error: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)


class Attachment(Base):
    __tablename__ = "attachments"
    __table_args__ = (
        UniqueConstraint("ledger_id", "sha256", name="uq_attachments_ledger_sha"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    ledger_id: Mapped[int] = mapped_column(
        ForeignKey("ledgers.id", ondelete="CASCADE"), index=True
    )
    file_name: Mapped[str] = mapped_column(String(255))
    relative_path: Mapped[str] = mapped_column(String(500))
    sha256: Mapped[str] = mapped_column(String(64))
    mime: Mapped[str | None] = mapped_column(String(80), nullable=True)
    size_bytes: Mapped[int] = mapped_column(default=0)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)


class TransactionEvidence(Base):
    __tablename__ = "transaction_evidence"
    __table_args__ = (
        UniqueConstraint(
            "raw_transaction_id", "attachment_id", name="uq_evidence_transaction_file"
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    raw_transaction_id: Mapped[int] = mapped_column(
        ForeignKey("raw_transactions.id", ondelete="CASCADE"), index=True
    )
    attachment_id: Mapped[int] = mapped_column(
        ForeignKey("attachments.id", ondelete="RESTRICT"), index=True
    )
    note: Mapped[str | None] = mapped_column(String(200), nullable=True)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)


class EntrySource(Base):
    """凭证分录与原始流水的关联；同一原始流水只能被占用一次。"""

    __tablename__ = "entry_sources"
    __table_args__ = (
        UniqueConstraint("raw_transaction_id", name="uq_entry_sources_transaction"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    entry_id: Mapped[int] = mapped_column(
        ForeignKey("voucher_entries.id", ondelete="CASCADE"), index=True
    )
    raw_transaction_id: Mapped[int] = mapped_column(
        ForeignKey("raw_transactions.id", ondelete="RESTRICT")
    )
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
