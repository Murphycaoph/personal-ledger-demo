"""账套。"""

from __future__ import annotations

from datetime import UTC, date, datetime

from sqlalchemy import Date, DateTime, String
from sqlalchemy.orm import Mapped, mapped_column

from ..db import Base


def utcnow() -> datetime:
    return datetime.now(UTC)


class Ledger(Base):
    """账套。建账后本位币与建账日冻结（目前由服务层保证，不提供修改入口）。"""

    __tablename__ = "ledgers"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100), unique=True)
    base_currency: Mapped[str] = mapped_column(String(3), default="CNY")
    opening_date: Mapped[date] = mapped_column(Date)
    evidence_policy_start_date: Mapped[date | None] = mapped_column(
        Date, nullable=True
    )
    #: 新折旧政策生效日（含当月）；为空表示沿用旧政策（可使用当月起提）。
    depreciation_policy_start_date: Mapped[date | None] = mapped_column(
        Date, nullable=True
    )
    #: 信用卡账单对账门禁生效日；为空表示不设起点、按现有账户口径检查。
    card_reconciliation_start_date: Mapped[date | None] = mapped_column(
        Date, nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
