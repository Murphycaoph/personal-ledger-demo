"""科目。"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    ForeignKey,
    Index,
    String,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from ..db import Base
from .ledger import utcnow

ACCOUNT_TYPES = ("asset", "liability", "equity", "income", "expense")
NORMAL_SIDES = ("debit", "credit")


class Account(Base):
    """账套内的科目节点。

    - 编码按字符串保存（种子里的 1002010101 这类四级编码不能被当成整数）。
    - 汇总科目由子树计算，``is_leaf`` 是模板属性；只有末级且启用的科目能记账。
    - 示例金融账户（``is_placeholder``）初始化时停用，确认实际账户后再启用。
    - 种子重跑不得覆盖用户改过的 ``name`` 与 ``is_active``。
    """

    __tablename__ = "accounts"
    __table_args__ = (
        UniqueConstraint("ledger_id", "code", name="uq_accounts_ledger_code"),
        Index("ix_accounts_ledger_parent", "ledger_id", "parent_id"),
        CheckConstraint(
            "type IN ('asset','liability','equity','income','expense')",
            name="ck_accounts_type",
        ),
        CheckConstraint(
            "normal_side IN ('debit','credit')", name="ck_accounts_normal_side"
        ),
        CheckConstraint("level BETWEEN 1 AND 4", name="ck_accounts_level"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    ledger_id: Mapped[int] = mapped_column(
        ForeignKey("ledgers.id", ondelete="CASCADE"), index=True
    )
    parent_id: Mapped[int | None] = mapped_column(
        ForeignKey("accounts.id", ondelete="RESTRICT"), nullable=True
    )
    code: Mapped[str] = mapped_column(String(16))
    level: Mapped[int] = mapped_column()
    name: Mapped[str] = mapped_column(String(100))
    type: Mapped[str] = mapped_column(String(10))
    normal_side: Mapped[str] = mapped_column(String(6))
    is_cash: Mapped[bool] = mapped_column(Boolean, default=False)
    is_leaf: Mapped[bool] = mapped_column(Boolean, default=True)
    is_placeholder: Mapped[bool] = mapped_column(Boolean, default=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    #: 对账账户的脱敏标识（如 ****1234），确认启用时填写
    masked_ref: Mapped[str | None] = mapped_column(String(40), nullable=True)
    #: 月结银行对账范围：NULL=自动（有外部流水即纳管），True=必须对账，False=排除。
    #: 合成账套可用它显式声明适用账户；真实账套不设即按自动口径纳管。
    reconcile_required: Mapped[bool | None] = mapped_column(
        Boolean, nullable=True, default=None
    )
    created_at: Mapped[datetime] = mapped_column(default=utcnow)

    parent: Mapped[Account | None] = relationship(
        back_populates="children", remote_side="Account.id"
    )
    children: Mapped[list[Account]] = relationship(
        back_populates="parent", order_by="Account.code"
    )

    @property
    def can_post(self) -> bool:
        return self.is_leaf and self.is_active
