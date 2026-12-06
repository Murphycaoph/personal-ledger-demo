"""one repayment voucher settles at most one statement

Revision ID: d5e6f7a8b9c0
Revises: b1c2d3e4f5a6
Create Date: 2026-12-04 20:10:00.000000

复核第 14 项：同一张还款凭证不得核销第二张账单。

- 服务层 settle_statement 先查同一 repayment_voucher_id 的其他 confirmed
  核销并抛 ConflictError；
- 数据库增加部分唯一索引
  ux_card_settlements_repayment_voucher ON card_settlements(repayment_voucher_id)
  WHERE status = 'confirmed'，作为并发/绕过服务层时的最后一道防线；
- 升级前若历史脏数据已让同一凭证确认核销多张账单，保留最早一条
  confirmed，其余降为 variance 并写 resolved_note，避免索引创建失败。
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "d5e6f7a8b9c0"
down_revision: Union[str, Sequence[str], None] = "b1c2d3e4f5a6"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


INDEX_NAME = "ux_card_settlements_repayment_voucher"


def upgrade() -> None:
    # 先修复历史脏数据：同一还款凭证只保留最早一条 confirmed 核销。
    op.execute(
        sa.text(
            """
            UPDATE card_settlements
            SET status = 'variance',
                resolved_note = COALESCE(
                    resolved_note,
                    '同一还款凭证重复核销，已标记差异（迁移 d5e6f7a8b9c0）'
                )
            WHERE status = 'confirmed'
              AND id NOT IN (
                  SELECT MIN(id)
                  FROM card_settlements
                  WHERE status = 'confirmed'
                  GROUP BY repayment_voucher_id
              )
            """
        )
    )
    op.create_index(
        INDEX_NAME,
        "card_settlements",
        ["repayment_voucher_id"],
        unique=True,
        sqlite_where=sa.text("status = 'confirmed'"),
    )


def downgrade() -> None:
    op.drop_index(INDEX_NAME, table_name="card_settlements")
