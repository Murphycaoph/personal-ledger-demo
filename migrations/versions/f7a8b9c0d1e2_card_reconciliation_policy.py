"""card reconciliation policy start date

Revision ID: f7a8b9c0d1e2
Revises: e6f7a8b9c0d1
Create Date: 2026-12-04
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "f7a8b9c0d1e2"
down_revision: Union[str, Sequence[str], None] = "e6f7a8b9c0d1"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "ledgers",
        sa.Column(
            "card_reconciliation_start_date", sa.Date(), nullable=True
        ),
    )


def downgrade() -> None:
    with op.batch_alter_table("ledgers", schema=None) as batch_op:
        batch_op.drop_column("card_reconciliation_start_date")
