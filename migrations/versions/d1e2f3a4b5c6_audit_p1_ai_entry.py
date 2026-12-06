"""audit p1: installment allocations, bank close scope, ai entry proposals

Revision ID: d1e2f3a4b5c6
Revises: a8b9c0d1e2f3
Create Date: 2026-12-05

- accounts.reconcile_required：月结银行对账适用范围（A01/A02）。
  NULL=自动（该账户有外部流水即纳管），1=必须对账，0=显式排除。
- installment_allocations：按付款分录记录分期核销分配（A04）。
- ai_entry_proposals：AI 自然语言记账提案生命周期（A10/A11）。
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "d1e2f3a4b5c6"
down_revision: Union[str, Sequence[str], None] = "a8b9c0d1e2f3"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "accounts",
        sa.Column("reconcile_required", sa.Boolean(), nullable=True),
    )

    op.create_table(
        "installment_allocations",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("ledger_id", sa.Integer(), nullable=False),
        sa.Column("plan_id", sa.Integer(), nullable=False),
        sa.Column("period_id", sa.Integer(), nullable=False),
        sa.Column("payment_entry_id", sa.Integer(), nullable=False),
        sa.Column("amount_minor", sa.Integer(), nullable=False),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.CheckConstraint(
            "amount_minor > 0", name="ck_installment_allocation_amount"
        ),
        sa.ForeignKeyConstraint(
            ["ledger_id"], ["ledgers.id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["plan_id"], ["installment_plans.id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["period_id"], ["installment_periods.id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["payment_entry_id"], ["voucher_entries.id"], ondelete="RESTRICT"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "period_id", "payment_entry_id", name="uq_installment_allocation"
        ),
    )
    with op.batch_alter_table("installment_allocations", schema=None) as batch_op:
        batch_op.create_index(
            batch_op.f("ix_installment_allocations_ledger_id"),
            ["ledger_id"],
            unique=False,
        )
        batch_op.create_index(
            batch_op.f("ix_installment_allocations_plan_id"),
            ["plan_id"],
            unique=False,
        )
        batch_op.create_index(
            batch_op.f("ix_installment_allocations_period_id"),
            ["period_id"],
            unique=False,
        )
        batch_op.create_index(
            batch_op.f("ix_installment_allocations_payment_entry_id"),
            ["payment_entry_id"],
            unique=False,
        )

    op.create_table(
        "ai_entry_proposals",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("ledger_id", sa.Integer(), nullable=False),
        sa.Column("request_key", sa.String(length=80), nullable=False),
        sa.Column("source_kind", sa.String(length=16), nullable=False),
        sa.Column("source_text", sa.Text(), nullable=True),
        sa.Column("attachment_id", sa.Integer(), nullable=True),
        sa.Column("raw_transaction_id", sa.Integer(), nullable=True),
        sa.Column("payload_json", sa.Text(), nullable=False),
        sa.Column("business_kind", sa.String(length=24), nullable=False),
        sa.Column("confidence", sa.Integer(), nullable=True),
        sa.Column("status", sa.String(length=12), nullable=False),
        sa.Column("confirmation_json", sa.Text(), nullable=True),
        sa.Column("confirmed_at", sa.DateTime(), nullable=True),
        sa.Column("rejected_at", sa.DateTime(), nullable=True),
        sa.Column("rejection_reason", sa.Text(), nullable=True),
        sa.Column("voucher_ids_json", sa.Text(), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.CheckConstraint(
            "status IN ('proposed','confirmed','posted','rejected','failed')",
            name="ck_ai_entry_proposals_status",
        ),
        sa.CheckConstraint(
            "source_kind IN ('text','image','raw_transaction')",
            name="ck_ai_entry_proposals_source",
        ),
        sa.ForeignKeyConstraint(
            ["attachment_id"], ["attachments.id"], ondelete="SET NULL"
        ),
        sa.ForeignKeyConstraint(
            ["ledger_id"], ["ledgers.id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["raw_transaction_id"],
            ["raw_transactions.id"],
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    with op.batch_alter_table("ai_entry_proposals", schema=None) as batch_op:
        batch_op.create_index(
            batch_op.f("ix_ai_entry_proposals_ledger_id"),
            ["ledger_id"],
            unique=False,
        )
        batch_op.create_index(
            "uq_ai_entry_proposals_request",
            ["ledger_id", "request_key"],
            unique=True,
        )


def downgrade() -> None:
    with op.batch_alter_table("ai_entry_proposals", schema=None) as batch_op:
        batch_op.drop_index("uq_ai_entry_proposals_request")
        batch_op.drop_index(batch_op.f("ix_ai_entry_proposals_ledger_id"))
    op.drop_table("ai_entry_proposals")

    with op.batch_alter_table("installment_allocations", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_installment_allocations_payment_entry_id"))
        batch_op.drop_index(batch_op.f("ix_installment_allocations_period_id"))
        batch_op.drop_index(batch_op.f("ix_installment_allocations_plan_id"))
        batch_op.drop_index(batch_op.f("ix_installment_allocations_ledger_id"))
    op.drop_table("installment_allocations")

    with op.batch_alter_table("accounts", schema=None) as batch_op:
        batch_op.drop_column("reconcile_required")
