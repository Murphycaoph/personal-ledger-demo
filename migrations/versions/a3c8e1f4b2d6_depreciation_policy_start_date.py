"""depreciation policy start date

Revision ID: a3c8e1f4b2d6
Revises: c9d4e2f7a8b1
Create Date: 2026-12-04 16:30:00.000000

Phase 7（docs/DIMENSION_PIVOT_AND_CLOSEOUT_PLAN.md 第 8.2 节）：

- ledgers 增加 depreciation_policy_start_date；已有账套默认 NULL，仍按旧政策
  （可使用当月起提、处置当月停），历史样账不追溯。
- 新政策自该日期所在月份起生效：次月起提、残值率 0、2,000 元以下费用化、
  处置当月仍计提、次月停止。

SQLite 不支持直接 ALTER，统一走 batch_alter_table。
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "a3c8e1f4b2d6"
down_revision: Union[str, Sequence[str], None] = "c9d4e2f7a8b1"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("ledgers", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column(
                "depreciation_policy_start_date", sa.Date(), nullable=True
            )
        )


def downgrade() -> None:
    with op.batch_alter_table("ledgers", schema=None) as batch_op:
        batch_op.drop_column("depreciation_policy_start_date")
