"""raw transaction match trace and non-unique dedupe fingerprint

Revision ID: f4b7c2d9a1e3
Revises: e2a4c6d8f0b1
Create Date: 2026-12-04 15:40:00.000000

Phase 5（docs/DIMENSION_PIVOT_AND_CLOSEOUT_PLAN.md 第 6 节）：

- raw_transactions 记录每次出现的匹配结论与依据，保留被匹配原行引用；
- dedupe_key 降级为候选指纹（非唯一索引），不再把指纹当唯一去重键；
- import_batches 增加待复核计数。

已有数据按要求把 match_status 回填为 'new'（server_default 覆盖存量行）。
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "f4b7c2d9a1e3"
down_revision: Union[str, Sequence[str], None] = "e2a4c6d8f0b1"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "import_batches",
        sa.Column(
            "review_count", sa.Integer(), nullable=False, server_default="0"
        ),
    )

    # SQLite 不支持直接删除唯一约束，batch 模式整表重建；
    # 新增列、删除唯一约束、建索引与自引用外键一次完成。
    with op.batch_alter_table("raw_transactions", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column(
                "match_status",
                sa.String(length=12),
                nullable=False,
                server_default="new",
            )
        )
        batch_op.add_column(
            sa.Column("match_basis", sa.String(length=32), nullable=True)
        )
        batch_op.add_column(
            sa.Column("matched_raw_id", sa.Integer(), nullable=True)
        )
        batch_op.drop_constraint(
            "uq_raw_transactions_dedupe", type_="unique"
        )
        batch_op.create_foreign_key(
            "fk_raw_transactions_matched_raw",
            "raw_transactions",
            ["matched_raw_id"],
            ["id"],
            ondelete="SET NULL",
        )
        batch_op.create_index(
            "ix_raw_transactions_dedupe",
            ["ledger_id", "account_id", "dedupe_key"],
            unique=False,
        )
        batch_op.create_index(
            "ix_raw_transactions_matched_raw_id",
            ["matched_raw_id"],
            unique=False,
        )


def downgrade() -> None:
    # 旧约束要求 dedupe_key 唯一；重复出现行（occurrence）在旧结构里无法表示，
    # 降级时删除这些 trace 行再恢复唯一约束，存量原行金额/日期不受影响。
    op.execute(
        "DELETE FROM raw_transactions WHERE match_status IN ('duplicate','review')"
        " OR matched_raw_id IS NOT NULL"
    )
    with op.batch_alter_table("raw_transactions", schema=None) as batch_op:
        batch_op.drop_index("ix_raw_transactions_matched_raw_id")
        batch_op.drop_index("ix_raw_transactions_dedupe")
        batch_op.drop_constraint(
            "fk_raw_transactions_matched_raw", type_="foreignkey"
        )
        batch_op.drop_column("matched_raw_id")
        batch_op.drop_column("match_basis")
        batch_op.drop_column("match_status")
        batch_op.create_unique_constraint(
            "uq_raw_transactions_dedupe",
            ["ledger_id", "account_id", "dedupe_key"],
        )
    op.drop_column("import_batches", "review_count")
