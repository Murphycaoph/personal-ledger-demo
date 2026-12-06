"""voucher confirmation active unique index

Revision ID: c0f7a2d91b44
Revises: 98d1877feadc
Create Date: 2026-12-03
"""
from typing import Sequence, Union

from alembic import op


revision: str = "c0f7a2d91b44"
down_revision: Union[str, Sequence[str], None] = "98d1877feadc"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "CREATE UNIQUE INDEX uq_voucher_confirmations_active "
        "ON voucher_confirmations(voucher_id, draft_hash) "
        "WHERE status = 'confirmed'"
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS uq_voucher_confirmations_active")
