"""模式 B 往来结算：确认分录与后续结算分录的核销关系。

一张确认凭证（如赊购）在应付/应收行上确认往来发生额，后续可能分多次
结算；每结算一次记一张结算凭证，并在这里登记“确认分录 ↔ 结算分录”的
金额。台账不存余额：未结金额由确认金额减已结算金额实时汇总（见
``app.services.counterparty.open_amount``）。

- direction=payable：供应商往来（应付账款 2201 等）；
- direction=receivable：客户往来（应收账款 1201 等）；
- ``amount_minor`` 为整数分且必须大于零；
- ``UNIQUE(confirmation_entry_id, settlement_entry_id)`` 防止同一对分录重复核销。

TODO(模式 B 后续): 结算凭证被冲销时，结算行不删除，改记状态或按冲销
凭证反转已结算金额；本版先保持只增不改的核销记录。
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Integer,
    String,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from ..db import Base
from .ledger import utcnow

SETTLEMENT_DIRECTIONS = ("receivable", "payable")


class CounterpartySettlement(Base):
    """往来确认分录与结算分录的核销记录（金额整数分）。"""

    __tablename__ = "counterparty_settlements"
    __table_args__ = (
        UniqueConstraint(
            "confirmation_entry_id",
            "settlement_entry_id",
            name="uq_counterparty_settlements_entries",
        ),
        # 一条结算分录只能核销一条确认分录，防止同一笔付款被多张确认单复用。
        UniqueConstraint(
            "settlement_entry_id",
            name="uq_counterparty_settlements_settlement_entry",
        ),
        CheckConstraint("amount_minor > 0", name="ck_counterparty_settlements_amount"),
        CheckConstraint(
            "direction IN ('receivable','payable')",
            name="ck_counterparty_settlements_direction",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    ledger_id: Mapped[int] = mapped_column(
        ForeignKey("ledgers.id", ondelete="CASCADE"), index=True
    )
    counterparty_item_id: Mapped[int] = mapped_column(
        ForeignKey("dimension_items.id", ondelete="RESTRICT"), index=True
    )
    #: receivable / payable：与确认分录所在的往来科目方向一致
    direction: Mapped[str] = mapped_column(String(10))
    confirmation_voucher_id: Mapped[int] = mapped_column(
        ForeignKey("vouchers.id", ondelete="RESTRICT"), index=True
    )
    confirmation_entry_id: Mapped[int] = mapped_column(
        ForeignKey("voucher_entries.id", ondelete="RESTRICT"), index=True
    )
    settlement_voucher_id: Mapped[int] = mapped_column(
        ForeignKey("vouchers.id", ondelete="RESTRICT"), index=True
    )
    settlement_entry_id: Mapped[int] = mapped_column(
        ForeignKey("voucher_entries.id", ondelete="RESTRICT"), index=True
    )
    #: 本次核销金额（整数分，必须大于零）
    amount_minor: Mapped[int] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
