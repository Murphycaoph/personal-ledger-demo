"""dimension identity immutability and ledger reference guards

Revision ID: b1c2d3e4f5a6
Revises: a3c8e1f4b2d6
Create Date: 2026-12-04 19:30:00.000000

复核第 1、3 项：维度身份一旦落库不可改，停用代替删除。

- dimension_items：code / type_id / ledger_id 一经写入不可更新；
- dimension_types：code / prefix / ledger_id 一经写入不可更新；
- dimension_items 的 ledger_object_id 与 related_item_id 在 INSERT/UPDATE 时
  必须指向同一账套，否则拒绝；
- 服务层不提供改身份或删除入口；已被 entry_dimensions 引用的维度项由
  ``ON DELETE RESTRICT` 外键拒绝直接删除；
- 触发器 DROP IF EXISTS + CREATE，可重放。未加整表 DELETE 触发器，
  以免破坏 ledgers 级联删除。
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "b1c2d3e4f5a6"
down_revision: Union[str, Sequence[str], None] = "a3c8e1f4b2d6"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


TRIGGERS = (
    "trg_dimension_items_identity_immutable",
    "trg_dimension_types_identity_immutable",
    "trg_dimension_items_ledger_object_insert",
    "trg_dimension_items_ledger_object_update",
    "trg_dimension_items_related_item_insert",
    "trg_dimension_items_related_item_update",
)


_TRIGGER_DDL = (
    (
        "trg_dimension_items_identity_immutable",
        """
        CREATE TRIGGER trg_dimension_items_identity_immutable
        BEFORE UPDATE OF code, type_id, ledger_id ON dimension_items
        FOR EACH ROW
        BEGIN
            SELECT RAISE(ABORT, 'dimension_item_identity_immutable');
        END
        """,
    ),
    (
        "trg_dimension_types_identity_immutable",
        """
        CREATE TRIGGER trg_dimension_types_identity_immutable
        BEFORE UPDATE OF code, prefix, ledger_id ON dimension_types
        FOR EACH ROW
        BEGIN
            SELECT RAISE(ABORT, 'dimension_type_identity_immutable');
        END
        """,
    ),
    (
        "trg_dimension_items_ledger_object_insert",
        """
        CREATE TRIGGER trg_dimension_items_ledger_object_insert
        BEFORE INSERT ON dimension_items
        FOR EACH ROW
        WHEN NEW.ledger_object_id IS NOT NULL
         AND (
             SELECT ledger_id FROM ledger_objects
             WHERE id = NEW.ledger_object_id
         ) IS NOT NEW.ledger_id
        BEGIN
            SELECT RAISE(ABORT, 'dimension_item_ledger_object_cross_ledger');
        END
        """,
    ),
    (
        "trg_dimension_items_ledger_object_update",
        """
        CREATE TRIGGER trg_dimension_items_ledger_object_update
        BEFORE UPDATE OF ledger_object_id ON dimension_items
        FOR EACH ROW
        WHEN NEW.ledger_object_id IS NOT NULL
         AND (
             SELECT ledger_id FROM ledger_objects
             WHERE id = NEW.ledger_object_id
         ) IS NOT NEW.ledger_id
        BEGIN
            SELECT RAISE(ABORT, 'dimension_item_ledger_object_cross_ledger');
        END
        """,
    ),
    (
        "trg_dimension_items_related_item_insert",
        """
        CREATE TRIGGER trg_dimension_items_related_item_insert
        BEFORE INSERT ON dimension_items
        FOR EACH ROW
        WHEN NEW.related_item_id IS NOT NULL
         AND (
             SELECT ledger_id FROM dimension_items
             WHERE id = NEW.related_item_id
         ) IS NOT NEW.ledger_id
        BEGIN
            SELECT RAISE(ABORT, 'dimension_item_related_cross_ledger');
        END
        """,
    ),
    (
        "trg_dimension_items_related_item_update",
        """
        CREATE TRIGGER trg_dimension_items_related_item_update
        BEFORE UPDATE OF related_item_id ON dimension_items
        FOR EACH ROW
        WHEN NEW.related_item_id IS NOT NULL
         AND (
             SELECT ledger_id FROM dimension_items
             WHERE id = NEW.related_item_id
         ) IS NOT NEW.ledger_id
        BEGIN
            SELECT RAISE(ABORT, 'dimension_item_related_cross_ledger');
        END
        """,
    ),
)


def upgrade() -> None:
    for name, ddl in _TRIGGER_DDL:
        op.execute(sa.text(f"DROP TRIGGER IF EXISTS {name}"))
        op.execute(sa.text(ddl))


def downgrade() -> None:
    for name in TRIGGERS:
        op.execute(f"DROP TRIGGER IF EXISTS {name}")
