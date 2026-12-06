"""one settlement entry settles one confirmation

Revision ID: a8b9c0d1e2f3
Revises: f7a8b9c0d1e2
Create Date: 2026-12-05
"""
from typing import Sequence, Union

from alembic import op


revision: str = "a8b9c0d1e2f3"
down_revision: Union[str, Sequence[str], None] = "f7a8b9c0d1e2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # 同一结算分录只能出现在一条核销记录里；组合唯一不足以防跨确认单复用。
    op.create_index(
        "uq_counterparty_settlements_settlement_entry",
        "counterparty_settlements",
        ["settlement_entry_id"],
        unique=True,
    )


def downgrade() -> None:
    op.drop_index(
        "uq_counterparty_settlements_settlement_entry",
        table_name="counterparty_settlements",
    )
