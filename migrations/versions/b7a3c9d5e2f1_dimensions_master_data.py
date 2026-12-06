"""dimensions master data

Revision ID: b7a3c9d5e2f1
Revises: 04e0e0cc3d30
Create Date: 2026-12-04 13:45:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'b7a3c9d5e2f1'
down_revision: Union[str, Sequence[str], None] = '04e0e0cc3d30'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema and backfill existing ledgers/ledger objects."""
    op.create_table(
        'dimension_types',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('ledger_id', sa.Integer(), nullable=False),
        sa.Column('code', sa.String(length=32), nullable=False),
        sa.Column('prefix', sa.String(length=8), nullable=False),
        sa.Column('name', sa.String(length=100), nullable=False),
        sa.Column('active', sa.Boolean(), nullable=False),
        sa.Column('next_seq', sa.Integer(), nullable=False),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.CheckConstraint('next_seq >= 1', name='ck_dimension_types_next_seq'),
        sa.ForeignKeyConstraint(['ledger_id'], ['ledgers.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint(
            'ledger_id', 'code', name='uq_dimension_types_ledger_code'
        ),
        sa.UniqueConstraint(
            'ledger_id', 'prefix', name='uq_dimension_types_ledger_prefix'
        ),
    )
    with op.batch_alter_table('dimension_types', schema=None) as batch_op:
        batch_op.create_index(
            batch_op.f('ix_dimension_types_ledger_id'),
            ['ledger_id'],
            unique=False,
        )

    op.create_table(
        'dimension_items',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('ledger_id', sa.Integer(), nullable=False),
        sa.Column('type_id', sa.Integer(), nullable=False),
        sa.Column('code', sa.String(length=24), nullable=False),
        sa.Column('name', sa.String(length=100), nullable=False),
        sa.Column('active', sa.Boolean(), nullable=False),
        sa.Column('ledger_object_id', sa.Integer(), nullable=True),
        sa.Column('related_item_id', sa.Integer(), nullable=True),
        sa.Column('metadata_json', sa.Text(), nullable=True),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(['ledger_id'], ['ledgers.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(
            ['type_id'], ['dimension_types.id'], ondelete='RESTRICT'
        ),
        sa.ForeignKeyConstraint(
            ['ledger_object_id'], ['ledger_objects.id'], ondelete='SET NULL'
        ),
        sa.ForeignKeyConstraint(
            ['related_item_id'], ['dimension_items.id'], ondelete='SET NULL'
        ),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint(
            'ledger_id', 'code', name='uq_dimension_items_ledger_code'
        ),
    )
    with op.batch_alter_table('dimension_items', schema=None) as batch_op:
        batch_op.create_index(
            'ix_dimension_items_ledger_type_active',
            ['ledger_id', 'type_id', 'active'],
            unique=False,
        )
        batch_op.create_index(
            'ix_dimension_items_ledger_name',
            ['ledger_id', 'name'],
            unique=False,
        )
        batch_op.create_index(
            batch_op.f('ix_dimension_items_ledger_id'),
            ['ledger_id'],
            unique=False,
        )
        batch_op.create_index(
            batch_op.f('ix_dimension_items_type_id'),
            ['type_id'],
            unique=False,
        )
        batch_op.create_index(
            batch_op.f('ix_dimension_items_ledger_object_id'),
            ['ledger_object_id'],
            unique=False,
        )

    # 已有账套补 project/customer/supplier 三类；幂等：已存在同 code 则跳过。
    for code, prefix, name in (
        ('project', 'PRJ', '项目'),
        ('customer', 'CUS', '客户'),
        ('supplier', 'SUP', '供应商'),
    ):
        op.get_bind().execute(
            sa.text(
                """
                INSERT INTO dimension_types (
                    ledger_id, code, prefix, name, active, next_seq, created_at
                )
                SELECT l.id, :code, :prefix, :name, 1, 1, CURRENT_TIMESTAMP
                FROM ledgers l
                WHERE NOT EXISTS (
                    SELECT 1 FROM dimension_types t
                    WHERE t.ledger_id = l.id AND t.code = :code
                )
                """
            ),
            {'code': code, 'prefix': prefix, 'name': name},
        )

    # 旧台账对象回填为 project 维度项：保留对象原编号（FA-0001/LN-0001）。
    # 幂等：同 ledger_object_id 已有映射或同账套已有同 code 项时跳过；
    # 空库与全新账套由 seed_ledger() 的 ensure/sync 负责。
    op.get_bind().execute(
        sa.text(
            """
            INSERT INTO dimension_items (
                ledger_id, type_id, code, name, active,
                ledger_object_id, related_item_id, metadata_json, created_at
            )
            SELECT lo.ledger_id, dt.id, lo.code, lo.name, lo.is_active,
                   lo.id, NULL, NULL, CURRENT_TIMESTAMP
            FROM ledger_objects lo
            JOIN dimension_types dt
              ON dt.ledger_id = lo.ledger_id AND dt.code = 'project'
            WHERE NOT EXISTS (
                SELECT 1 FROM dimension_items di
                WHERE di.ledger_id = lo.ledger_id
                  AND (di.ledger_object_id = lo.id OR di.code = lo.code)
            )
            """
        )
    )


def downgrade() -> None:
    """Downgrade schema."""
    with op.batch_alter_table('dimension_items', schema=None) as batch_op:
        batch_op.drop_index(batch_op.f('ix_dimension_items_ledger_object_id'))
        batch_op.drop_index(batch_op.f('ix_dimension_items_type_id'))
        batch_op.drop_index(batch_op.f('ix_dimension_items_ledger_id'))
        batch_op.drop_index('ix_dimension_items_ledger_name')
        batch_op.drop_index('ix_dimension_items_ledger_type_active')

    op.drop_table('dimension_items')
    with op.batch_alter_table('dimension_types', schema=None) as batch_op:
        batch_op.drop_index(batch_op.f('ix_dimension_types_ledger_id'))

    op.drop_table('dimension_types')
