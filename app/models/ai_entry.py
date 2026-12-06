"""AI 自然语言记账提案（A10+A11 统一生命周期）。

一条提案记录一次「原文/图片/指定银行流水 → 结构化提案」的产物，
并保存用户的确认/拒绝记录。提案本身不写凭证；只有用户确认后才由
服务调用统一过账入口，并把结果凭证号回写到本表。

- `payload_json` 是规范化后的结构化提案（日期、金额、对方、业务类型、
  科目、往来对象、证据、置信度、缺失字段），由服务层定义 schema；
- `request_key` 在同一账套唯一，重复提交同一业务返回原提案，不会重复过账；
- `status` 生命周期：proposed → confirmed → posted；proposed → rejected；
  posted 前的失败落 failed 并保留错误信息，便于重试。
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
)
from sqlalchemy.orm import Mapped, mapped_column

from ..db import Base
from .ledger import utcnow

PROPOSAL_STATUSES = ("proposed", "confirmed", "posted", "rejected", "failed")
PROPOSAL_SOURCE_KINDS = ("text", "image", "raw_transaction")


class AiEntryProposal(Base):
    __tablename__ = "ai_entry_proposals"
    __table_args__ = (
        Index(
            "uq_ai_entry_proposals_request",
            "ledger_id",
            "request_key",
            unique=True,
        ),
        CheckConstraint(
            "status IN ('proposed','confirmed','posted','rejected','failed')",
            name="ck_ai_entry_proposals_status",
        ),
        CheckConstraint(
            "source_kind IN ('text','image','raw_transaction')",
            name="ck_ai_entry_proposals_source",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    ledger_id: Mapped[int] = mapped_column(
        ForeignKey("ledgers.id", ondelete="CASCADE"), index=True
    )
    request_key: Mapped[str] = mapped_column(String(80))
    source_kind: Mapped[str] = mapped_column(String(16))
    #: 用户原话（或图片/流水的说明文字），原样保存供复核
    source_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    attachment_id: Mapped[int | None] = mapped_column(
        ForeignKey("attachments.id", ondelete="SET NULL"), nullable=True
    )
    raw_transaction_id: Mapped[int | None] = mapped_column(
        ForeignKey("raw_transactions.id", ondelete="SET NULL"), nullable=True
    )
    #: 结构化提案（规范化 JSON：日期/金额/对方/业务类型/科目/对象/证据/置信度/缺失字段）
    payload_json: Mapped[str] = mapped_column(Text)
    #: 业务类型：expense / purchase / sale / prepaid / advance / installment / life_record
    business_kind: Mapped[str] = mapped_column(String(24))
    #: 0-100 的模型自评置信度，仅作提示，不参与过账判断
    confidence: Mapped[int | None] = mapped_column(Integer, nullable=True)
    status: Mapped[str] = mapped_column(String(12), default="proposed")
    #: 用户确认记录（确认人、确认时间、确认时的原文与最终载荷摘要）
    confirmation_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    rejected_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    rejection_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    #: 过账结果凭证 ID 列表（模式 B 为确认+结算两张）
    voucher_ids_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
