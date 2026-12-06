"""counterparty settlements for mode B

Revision ID: e6f7a8b9c0d1
Revises: d5e6f7a8b9c0
Create Date: 2026-12-04 22:55:00.000000

模式 B：往来确认分录与结算分录的核销表。

- 确认凭证（赊购/赊销）在 2201/1201 行上确认往来发生额；
- 后续结算（现购/现销或分次结算）生成结算凭证，逐笔登记核销金额；
- amount_minor 为整数分且大于零；direction 只允许 receivable/payable；
- UNIQUE(confirmation_entry_id, settlement_entry_id) 防止同一对分录重复核销；
- 外键：账套 CASCADE，维度项/凭证/分录 RESTRICT（有核销记录时不得删除）。
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "e6f7a8b9c0d1"
down_revision: Union[str, Sequence[str], None] = "d5e6f7a8b9c0"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table("counterparty_settlements",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("ledger_id", sa.Integer(), nullable=False),
        sa.Column("counterparty_item_id", sa.Integer(), nullable=False),
        sa.Column("direction", sa.String(length=10), nullable=False),
        sa.Column("confirmation_voucher_id", sa.Integer(), nullable=False),
        sa.Column("confirmation_entry_id", sa.Integer(), nullable=False),
        sa.Column("settlement_voucher_id", sa.Integer(), nullable=False),
        sa.Column("settlement_entry_id", sa.Integer(), nullable=False),
        sa.Column("amount_minor", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.CheckConstraint(
            "amount_minor > 0",
            name="ck_counterparty_settlements_amount",
        ),
        sa.CheckConstraint(
            "direction IN ('receivable','payable')",
            name="ck_counterparty_settlements_direction",
        ),
        sa.ForeignKeyConstraint(
            ["counterparty_item_id"], ["dimension_items.id"], ondelete="RESTRICT"
        ),
        sa.ForeignKeyConstraint(
            ["confirmation_entry_id"], ["voucher_entries.id"], ondelete="RESTRICT"
        ),
        sa.ForeignKeyConstraint(
            ["confirmation_voucher_id"], ["vouchers.id"], ondelete="RESTRICT"
        ),
        sa.ForeignKeyConstraint(
            ["ledger_id"], ["ledgers.id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["settlement_entry_id"], ["voucher_entries.id"], ondelete="RESTRICT"
        ),
        sa.ForeignKeyConstraint(
            ["settlement_voucher_id"], ["vouchers.id"], ondelete="RESTRICT"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "confirmation_entry_id",
            "settlement_entry_id",
            name="uq_counterparty_settlements_entries",
        ),
    )
    for column in (
        "ledger_id",
        "counterparty_item_id",
        "confirmation_voucher_id",
        "confirmation_entry_id",
        "settlement_voucher_id",
        "settlement_entry_id",
    ):
        op.create_index(f"ix_counterparty_settlements_{column}", "counterparty_settlements", [column])


def downgrade() -> None:
    for column in (
        "settlement_entry_id",
        "settlement_voucher_id",
        "confirmation_entry_id",
        "confirmation_voucher_id",
        "counterparty_item_id",
        "ledger_id",
    ):
        op.drop_index(f"ix_counterparty_settlements_{column}", table_name="counterparty_settlements")
    op.drop_table("counterparty_settlements")
