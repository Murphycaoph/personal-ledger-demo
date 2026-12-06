"""entry dimensions and legacy object backfill

Revision ID: e2a4c6d8f0b1
Revises: b7a3c9d5e2f1
Create Date: 2026-12-04 14:10:00.000000

回填迁移必须可重放、可重试：

- 建表/索引/触发器先探测或 IF NOT EXISTS 兜底；失败重试时不会因残留半迁移
  而再次失败；
- 回填后以所有旧 entry_ledger_objects 为左侧，LEFT JOIN 映射项与分录维度，
  统计缺映射项、缺项目维度、维度指向错误对象、同一分录多个项目维度；
  任一大于零即抛 RuntimeError，让 alembic_version 停在 b7a3c9d5e2f1，
  修正数据后可在原库直接重试；
- migrations/env.py 为 SQLite 打开真实事务（transactional_ddl），失败时
  新建的表/索引/触发器随事务回滚。
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "e2a4c6d8f0b1"
down_revision: Union[str, Sequence[str], None] = "b7a3c9d5e2f1"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


TRIGGERS = (
    "trg_entry_dimensions_type_match_insert",
    "trg_entry_dimensions_type_match_update",
    "trg_entry_dimensions_ledger_match_insert",
    "trg_entry_dimensions_ledger_match_update",
)

INDEXES = (
    ("ix_entry_dimensions_entry_id", "entry_id"),
    ("ix_entry_dimensions_type_id", "type_id"),
    ("ix_entry_dimensions_item_id", "item_id"),
)

_TRIGGER_DDL = (
    (
        "trg_entry_dimensions_type_match_insert",
        """
        CREATE TRIGGER trg_entry_dimensions_type_match_insert
        BEFORE INSERT ON entry_dimensions
        FOR EACH ROW
        WHEN (
            SELECT type_id FROM dimension_items WHERE id = NEW.item_id
        ) IS NOT NEW.type_id
        BEGIN
            SELECT RAISE(ABORT, 'entry_dimension_item_type_mismatch');
        END
        """,
    ),
    (
        "trg_entry_dimensions_type_match_update",
        """
        CREATE TRIGGER trg_entry_dimensions_type_match_update
        BEFORE UPDATE ON entry_dimensions
        FOR EACH ROW
        WHEN (
            SELECT type_id FROM dimension_items WHERE id = NEW.item_id
        ) IS NOT NEW.type_id
        BEGIN
            SELECT RAISE(ABORT, 'entry_dimension_item_type_mismatch');
        END
        """,
    ),
    (
        "trg_entry_dimensions_ledger_match_insert",
        """
        CREATE TRIGGER trg_entry_dimensions_ledger_match_insert
        BEFORE INSERT ON entry_dimensions
        FOR EACH ROW
        WHEN (
            (SELECT ledger_id FROM dimension_items WHERE id = NEW.item_id)
            IS NOT (SELECT ledger_id FROM dimension_types WHERE id = NEW.type_id)
            OR
            (SELECT ledger_id FROM dimension_items WHERE id = NEW.item_id)
            IS NOT (
                SELECT v.ledger_id
                FROM voucher_entries e
                JOIN vouchers v ON v.id = e.voucher_id
                WHERE e.id = NEW.entry_id
            )
        )
        BEGIN
            SELECT RAISE(ABORT, 'entry_dimension_ledger_mismatch');
        END
        """,
    ),
    (
        "trg_entry_dimensions_ledger_match_update",
        """
        CREATE TRIGGER trg_entry_dimensions_ledger_match_update
        BEFORE UPDATE ON entry_dimensions
        FOR EACH ROW
        WHEN (
            (SELECT ledger_id FROM dimension_items WHERE id = NEW.item_id)
            IS NOT (SELECT ledger_id FROM dimension_types WHERE id = NEW.type_id)
            OR
            (SELECT ledger_id FROM dimension_items WHERE id = NEW.item_id)
            IS NOT (
                SELECT v.ledger_id
                FROM voucher_entries e
                JOIN vouchers v ON v.id = e.voucher_id
                WHERE e.id = NEW.entry_id
            )
        )
        BEGIN
            SELECT RAISE(ABORT, 'entry_dimension_ledger_mismatch');
        END
        """,
    ),
)

#: 回填覆盖校验：每条旧 entry_ledger_objects 都必须有同对象项目维度。
_VALIDATION_SQL = """
    SELECT
        SUM(CASE WHEN di.id IS NULL THEN 1 ELSE 0 END) AS missing_items,
        SUM(
            CASE WHEN di.id IS NOT NULL AND ed.id IS NULL THEN 1 ELSE 0 END
        ) AS missing_dimensions,
        SUM(
            CASE
                WHEN di.id IS NOT NULL AND ed.id IS NOT NULL
                     AND ed.item_id != di.id
                THEN 1 ELSE 0
            END
        ) AS wrong_objects,
        COUNT(
            DISTINCT CASE
                WHEN (
                    SELECT COUNT(*)
                    FROM entry_dimensions ed2
                    WHERE ed2.entry_id = elo.entry_id
                      AND ed2.type_id = dt.id
                ) > 1
                THEN elo.entry_id
            END
        ) AS multiple_dimensions
    FROM entry_ledger_objects elo
    JOIN voucher_entries ve ON ve.id = elo.entry_id
    JOIN vouchers v ON v.id = ve.voucher_id
    JOIN dimension_types dt
      ON dt.ledger_id = v.ledger_id AND dt.code = 'project'
    LEFT JOIN dimension_items di
      ON di.ledger_id = v.ledger_id
     AND di.ledger_object_id = elo.object_id
     AND di.type_id = dt.id
    LEFT JOIN entry_dimensions ed
      ON ed.entry_id = elo.entry_id
     AND ed.type_id = dt.id
"""


def upgrade() -> None:
    bind = op.get_bind()
    if not sa.inspect(bind).has_table("entry_dimensions"):
        op.create_table(
            "entry_dimensions",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("entry_id", sa.Integer(), nullable=False),
            sa.Column("type_id", sa.Integer(), nullable=False),
            sa.Column("item_id", sa.Integer(), nullable=False),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.ForeignKeyConstraint(
                ["entry_id"], ["voucher_entries.id"], ondelete="CASCADE"
            ),
            sa.ForeignKeyConstraint(
                ["type_id"], ["dimension_types.id"], ondelete="RESTRICT"
            ),
            sa.ForeignKeyConstraint(
                ["item_id"], ["dimension_items.id"], ondelete="RESTRICT"
            ),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint(
                "entry_id", "type_id", name="uq_entry_dimensions_entry_type"
            ),
        )

    # 失败重试时表可能已存在但索引未建齐；IF NOT EXISTS 保证可重放。
    for name, column in INDEXES:
        op.execute(
            sa.text(
                f"CREATE INDEX IF NOT EXISTS {name} "
                f"ON entry_dimensions ({column})"
            )
        )

    # 触发器先删后建，避免重试时因已存在而失败。
    for name, ddl in _TRIGGER_DDL:
        op.execute(sa.text(f"DROP TRIGGER IF EXISTS {name}"))
        op.execute(sa.text(ddl))

    _backfill_entry_dimensions()


def _backfill_entry_dimensions() -> None:
    """自包含 SQL 回填旧对象关联；不 import 应用服务，历史迁移保持可重放。

    - 先兜底补齐 Phase 1 之后新建、尚未映射的 ledger_objects；
    - 再把 entry_ledger_objects 写成 project entry_dimensions；
    - 最后逐条校验旧关联与项目维度指向同一对象，任一异常即抛错回滚。
    """
    bind = op.get_bind()
    # 类型兜底（Phase 1 已建；这里覆盖 Phase 1 之后新建的账套）。
    bind.execute(
        sa.text(
            """
            INSERT INTO dimension_types (
                ledger_id, code, prefix, name, active, next_seq, created_at
            )
            SELECT l.id, 'project', 'PRJ', '项目', 1, 1, CURRENT_TIMESTAMP
            FROM ledgers l
            WHERE NOT EXISTS (
                SELECT 1 FROM dimension_types t
                WHERE t.ledger_id = l.id AND t.code = 'project'
            )
            """
        )
    )
    # 旧对象兜底映射（与 Phase 1 回填同口径：保留对象原编号）。
    bind.execute(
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
    # 旧对象关联 -> project 维度；已存在同类型维度时跳过（由下方校验兜底）。
    bind.execute(
        sa.text(
            """
            INSERT INTO entry_dimensions (
                entry_id, type_id, item_id, created_at
            )
            SELECT elo.entry_id, dt.id, di.id, CURRENT_TIMESTAMP
            FROM entry_ledger_objects elo
            JOIN voucher_entries ve ON ve.id = elo.entry_id
            JOIN vouchers v ON v.id = ve.voucher_id
            JOIN dimension_items di
              ON di.ledger_id = v.ledger_id
             AND di.ledger_object_id = elo.object_id
            JOIN dimension_types dt
              ON dt.id = di.type_id AND dt.code = 'project'
            WHERE NOT EXISTS (
                SELECT 1 FROM entry_dimensions ed
                WHERE ed.entry_id = elo.entry_id AND ed.type_id = dt.id
            )
            """
        )
    )

    row = bind.execute(sa.text(_VALIDATION_SQL)).one()
    missing_items, missing_dimensions, wrong_objects, multiple_dimensions = (
        int(value or 0) for value in row
    )
    if (
        missing_items
        or missing_dimensions
        or wrong_objects
        or multiple_dimensions
    ):
        raise RuntimeError(
            "entry_dimensions 回填校验失败："
            f"缺旧对象映射 {missing_items} 条、"
            f"缺项目维度 {missing_dimensions} 条、"
            f"项目维度指向错误对象 {wrong_objects} 条、"
            f"同一分录多个项目维度 {multiple_dimensions} 条"
        )


def downgrade() -> None:
    for name in TRIGGERS:
        op.execute(f"DROP TRIGGER IF EXISTS {name}")
    op.drop_table("entry_dimensions")
