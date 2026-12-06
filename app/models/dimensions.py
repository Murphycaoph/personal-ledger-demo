"""维度主数据：类型注册与维度项。

维度类型（project/customer/supplier/未来类型）按账套独立定义前缀与发号游标；
维度项保存固定主键与不可复用的编码（如 PRJ-0001、CUS-0001、SUP-0001）。
项目维度可回映旧台账对象：``dimension_items.ledger_object_id`` 指向
``ledger_objects``，编码保留对象原编号（如 FA-0001、LN-0001），
不复制资产卡片数据。
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from ..db import Base
from .ledger import utcnow


class DimensionType(Base):
    """维度类型：每个账套可定义 project/customer/supplier 等类型。

    ``next_seq`` 是该账套、该类型独立的发号游标，只增不减；
    编码（如 PRJ-0001）发放后不可复用。
    """

    __tablename__ = "dimension_types"
    __table_args__ = (
        UniqueConstraint(
            "ledger_id", "code", name="uq_dimension_types_ledger_code"
        ),
        UniqueConstraint(
            "ledger_id", "prefix", name="uq_dimension_types_ledger_prefix"
        ),
        CheckConstraint("next_seq >= 1", name="ck_dimension_types_next_seq"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    ledger_id: Mapped[int] = mapped_column(
        ForeignKey("ledgers.id", ondelete="CASCADE"), index=True
    )
    #: 类型编码：project / customer / supplier
    code: Mapped[str] = mapped_column(String(32))
    #: 编号前缀：PRJ / CUS / SUP
    prefix: Mapped[str] = mapped_column(String(8))
    name: Mapped[str] = mapped_column(String(100))
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    #: 下一个可用序号；发放后只增不减，回滚不消耗已提交编号
    next_seq: Mapped[int] = mapped_column(Integer, default=1)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)


class EntryDimension(Base):
    """分录维度值：每个分录同一维度类型最多一个值。

    ``UNIQUE(entry_id, type_id)`` 保证单值；SQLite 触发器（见迁移
    ``entry_dimensions``）另行校验维度项类型与分录/类型/维度项账套一致。
    项目维度若绑定旧 ``LedgerObject``，由服务层在过渡期同时维护
    ``entry_ledger_objects`` 兼容关联。
    """

    __tablename__ = "entry_dimensions"
    __table_args__ = (
        UniqueConstraint(
            "entry_id", "type_id", name="uq_entry_dimensions_entry_type"
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    entry_id: Mapped[int] = mapped_column(
        ForeignKey("voucher_entries.id", ondelete="CASCADE"), index=True
    )
    type_id: Mapped[int] = mapped_column(
        ForeignKey("dimension_types.id", ondelete="RESTRICT"), index=True
    )
    item_id: Mapped[int] = mapped_column(
        ForeignKey("dimension_items.id", ondelete="RESTRICT"), index=True
    )
    created_at: Mapped[datetime] = mapped_column(default=utcnow)


class DimensionItem(Base):
    """维度项：固定 ID + 不可复用编码；停用不删除，历史引用仍可读取。"""

    __tablename__ = "dimension_items"
    __table_args__ = (
        UniqueConstraint(
            "ledger_id", "code", name="uq_dimension_items_ledger_code"
        ),
        Index(
            "ix_dimension_items_ledger_type_active",
            "ledger_id",
            "type_id",
            "active",
        ),
        Index("ix_dimension_items_ledger_name", "ledger_id", "name"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    ledger_id: Mapped[int] = mapped_column(
        ForeignKey("ledgers.id", ondelete="CASCADE"), index=True
    )
    type_id: Mapped[int] = mapped_column(
        ForeignKey("dimension_types.id", ondelete="RESTRICT"), index=True
    )
    #: 稳定编码，如 PRJ-0001；旧对象映射保留原编号 FA-0001
    code: Mapped[str] = mapped_column(String(24))
    name: Mapped[str] = mapped_column(String(100))
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    #: 项目专用：回映旧台账对象，不复制卡片
    ledger_object_id: Mapped[int | None] = mapped_column(
        ForeignKey("ledger_objects.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    #: 自愿关联（如客户↔供应商），不自动合并
    related_item_id: Mapped[int | None] = mapped_column(
        ForeignKey("dimension_items.id", ondelete="SET NULL"), nullable=True
    )
    #: 后续维度扩展字段，JSON 文本
    metadata_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
