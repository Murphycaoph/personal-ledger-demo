"""credit card statements and settlements

Revision ID: c9d4e2f7a8b1
Revises: f4b7c2d9a1e3
Create Date: 2026-12-04 16:10:00.000000

Phase 6（docs/DIMENSION_PIVOT_AND_CLOSEOUT_PLAN.md 第 7 节）：

- card_statements：12 日账单窗口、应还金额、open/matched/variance 状态；
- card_settlements：还款凭证核销；部分唯一索引保证一张账单最多一条
  confirmed 有效核销；
- card_transactions 增加 statement_id / settled_voucher_id。

SQLite 不支持直接 ALTER，新增外键与列统一走 batch_alter_table。
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "c9d4e2f7a8b1"
down_revision: Union[str, Sequence[str], None] = "f4b7c2d9a1e3"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "card_statements",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("ledger_id", sa.Integer(), nullable=False),
        sa.Column("card_account_id", sa.Integer(), nullable=False),
        sa.Column("period_start", sa.Date(), nullable=False),
        sa.Column("period_end", sa.Date(), nullable=False),
        sa.Column("statement_date", sa.Date(), nullable=False),
        sa.Column("due_date", sa.Date(), nullable=True),
        sa.Column("amount_minor", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(length=10), nullable=False),
        sa.Column("attachment_id", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.CheckConstraint(
            "status IN ('open','matched','variance')",
            name="ck_card_statements_status",
        ),
        sa.CheckConstraint(
            "period_start < period_end", name="ck_card_statements_window"
        ),
        sa.ForeignKeyConstraint(
            ["attachment_id"], ["attachments.id"], ondelete="SET NULL"
        ),
        sa.ForeignKeyConstraint(
            ["card_account_id"], ["accounts.id"], ondelete="RESTRICT"
        ),
        sa.ForeignKeyConstraint(
            ["ledger_id"], ["ledgers.id"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "ledger_id",
            "card_account_id",
            "period_start",
            "period_end",
            name="uq_card_statements_period",
        ),
        sa.UniqueConstraint(
            "ledger_id",
            "card_account_id",
            "statement_date",
            name="uq_card_statements_statement_date",
        ),
    )
    op.create_index(
        "ix_card_statements_ledger_id",
        "card_statements",
        ["ledger_id"],
        unique=False,
    )
    op.create_index(
        "ix_card_statements_card_account_id",
        "card_statements",
        ["card_account_id"],
        unique=False,
    )

    op.create_table(
        "card_settlements",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("statement_id", sa.Integer(), nullable=False),
        sa.Column("repayment_voucher_id", sa.Integer(), nullable=False),
        sa.Column("matched_amount_minor", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(length=10), nullable=False),
        sa.Column("resolved_note", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.CheckConstraint(
            "status IN ('proposed','confirmed','variance')",
            name="ck_card_settlements_status",
        ),
        sa.ForeignKeyConstraint(
            ["repayment_voucher_id"], ["vouchers.id"], ondelete="RESTRICT"
        ),
        sa.ForeignKeyConstraint(
            ["statement_id"], ["card_statements.id"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "statement_id",
            "repayment_voucher_id",
            name="uq_card_settlements_voucher",
        ),
    )
    op.create_index(
        "ix_card_settlements_statement_id",
        "card_settlements",
        ["statement_id"],
        unique=False,
    )
    op.create_index(
        "ix_card_settlements_repayment_voucher_id",
        "card_settlements",
        ["repayment_voucher_id"],
        unique=False,
    )
    # 一张账单同一时间最多一条有效核销
    op.create_index(
        "ux_card_settlements_confirmed",
        "card_settlements",
        ["statement_id"],
        unique=True,
        sqlite_where=sa.text("status = 'confirmed'"),
    )

    with op.batch_alter_table("card_transactions", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column("statement_id", sa.Integer(), nullable=True)
        )
        batch_op.add_column(
            sa.Column("settled_voucher_id", sa.Integer(), nullable=True)
        )
        batch_op.create_foreign_key(
            "fk_card_transactions_statement",
            "card_statements",
            ["statement_id"],
            ["id"],
            ondelete="SET NULL",
        )
        batch_op.create_foreign_key(
            "fk_card_transactions_settled_voucher",
            "vouchers",
            ["settled_voucher_id"],
            ["id"],
            ondelete="SET NULL",
        )
        batch_op.create_index(
            batch_op.f("ix_card_transactions_statement_id"),
            ["statement_id"],
            unique=False,
        )
        batch_op.create_index(
            batch_op.f("ix_card_transactions_settled_voucher_id"),
            ["settled_voucher_id"],
            unique=False,
        )


def downgrade() -> None:
    with op.batch_alter_table("card_transactions", schema=None) as batch_op:
        batch_op.drop_index(
            batch_op.f("ix_card_transactions_settled_voucher_id")
        )
        batch_op.drop_index(batch_op.f("ix_card_transactions_statement_id"))
        batch_op.drop_constraint(
            "fk_card_transactions_settled_voucher", type_="foreignkey"
        )
        batch_op.drop_constraint(
            "fk_card_transactions_statement", type_="foreignkey"
        )
        batch_op.drop_column("settled_voucher_id")
        batch_op.drop_column("statement_id")

    op.drop_index(
        "ux_card_settlements_confirmed", table_name="card_settlements"
    )
    op.drop_index(
        "ix_card_settlements_repayment_voucher_id",
        table_name="card_settlements",
    )
    op.drop_index(
        "ix_card_settlements_statement_id", table_name="card_settlements"
    )
    op.drop_table("card_settlements")

    op.drop_index(
        "ix_card_statements_card_account_id", table_name="card_statements"
    )
    op.drop_index(
        "ix_card_statements_ledger_id", table_name="card_statements"
    )
    op.drop_table("card_statements")
