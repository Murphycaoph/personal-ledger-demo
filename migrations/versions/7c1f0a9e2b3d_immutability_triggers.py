"""不可变硬约束：已记账凭证/分录、锁定期间、锁定期现金流分类。

服务层已经有校验；这里补数据库触发器，防止绕过服务的直接 SQL 改写历史。
合法路径不受影响：草稿分录可改、草稿过账只改状态、凭证冲销是新增凭证。
"""

from __future__ import annotations

from alembic import op

revision = "7c1f0a9e2b3d"
down_revision = "80d520f8b918"
branch_labels = None
depends_on = None

TRIGGERS = (
    "trg_entries_no_update_posted",
    "trg_entries_no_delete_posted",
    "trg_vouchers_no_update_posted",
    "trg_vouchers_no_reopen_posted",
    "trg_vouchers_no_delete_posted",
    "trg_periods_no_reopen",
    "trg_cf_alloc_no_insert_closed",
    "trg_cf_alloc_no_update_closed",
    "trg_cf_alloc_no_delete_closed",
)


def upgrade() -> None:
    op.execute(
        """
        CREATE TRIGGER IF NOT EXISTS trg_entries_no_update_posted
        BEFORE UPDATE ON voucher_entries
        FOR EACH ROW
        WHEN (SELECT status FROM vouchers WHERE id = OLD.voucher_id) = 'posted'
        BEGIN SELECT RAISE(ABORT, '已记账凭证的分录不可修改'); END
        """
    )
    op.execute(
        """
        CREATE TRIGGER IF NOT EXISTS trg_entries_no_delete_posted
        BEFORE DELETE ON voucher_entries
        FOR EACH ROW
        WHEN (SELECT status FROM vouchers WHERE id = OLD.voucher_id) = 'posted'
        BEGIN SELECT RAISE(ABORT, '已记账凭证的分录不可删除'); END
        """
    )
    op.execute(
        """
        CREATE TRIGGER IF NOT EXISTS trg_vouchers_no_update_posted
        BEFORE UPDATE OF ledger_id, period_id, posting_date, transaction_date,
                         kind, description, reversal_of_id ON vouchers
        FOR EACH ROW
        WHEN OLD.status = 'posted'
        BEGIN SELECT RAISE(ABORT, '已记账凭证不可修改'); END
        """
    )
    op.execute(
        """
        CREATE TRIGGER IF NOT EXISTS trg_vouchers_no_reopen_posted
        BEFORE UPDATE OF status ON vouchers
        FOR EACH ROW
        WHEN OLD.status = 'posted' AND NEW.status <> 'posted'
        BEGIN SELECT RAISE(ABORT, '已记账凭证不可退回草稿'); END
        """
    )
    op.execute(
        """
        CREATE TRIGGER IF NOT EXISTS trg_vouchers_no_delete_posted
        BEFORE DELETE ON vouchers
        FOR EACH ROW
        WHEN OLD.status = 'posted'
        BEGIN SELECT RAISE(ABORT, '已记账凭证不可删除'); END
        """
    )
    op.execute(
        """
        CREATE TRIGGER IF NOT EXISTS trg_periods_no_reopen
        BEFORE UPDATE OF status ON accounting_periods
        FOR EACH ROW
        WHEN OLD.status = 'closed' AND NEW.status = 'open'
        BEGIN SELECT RAISE(ABORT, '已锁定期间不可直接解锁'); END
        """
    )
    op.execute(
        """
        CREATE TRIGGER IF NOT EXISTS trg_cf_alloc_no_insert_closed
        BEFORE INSERT ON cashflow_allocations
        FOR EACH ROW
        WHEN (
            SELECT p.status FROM accounting_periods p
            JOIN vouchers v ON v.period_id = p.id
            JOIN voucher_entries e ON e.voucher_id = v.id
            WHERE e.id = NEW.entry_id
        ) = 'closed'
        BEGIN SELECT RAISE(ABORT, '锁定期间的现金流分类不可新增'); END
        """
    )
    op.execute(
        """
        CREATE TRIGGER IF NOT EXISTS trg_cf_alloc_no_update_closed
        BEFORE UPDATE ON cashflow_allocations
        FOR EACH ROW
        WHEN (
            SELECT p.status FROM accounting_periods p
            JOIN vouchers v ON v.period_id = p.id
            JOIN voucher_entries e ON e.voucher_id = v.id
            WHERE e.id = OLD.entry_id
        ) = 'closed'
        BEGIN SELECT RAISE(ABORT, '锁定期间的现金流分类不可修改'); END
        """
    )
    op.execute(
        """
        CREATE TRIGGER IF NOT EXISTS trg_cf_alloc_no_delete_closed
        BEFORE DELETE ON cashflow_allocations
        FOR EACH ROW
        WHEN (
            SELECT p.status FROM accounting_periods p
            JOIN vouchers v ON v.period_id = p.id
            JOIN voucher_entries e ON e.voucher_id = v.id
            WHERE e.id = OLD.entry_id
        ) = 'closed'
        BEGIN SELECT RAISE(ABORT, '锁定期间的现金流分类不可删除'); END
        """
    )


def downgrade() -> None:
    for name in TRIGGERS:
        op.execute(f"DROP TRIGGER IF EXISTS {name}")
