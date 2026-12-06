"""维度主数据服务：类型初始化、发号、维度项维护与旧台账对象映射。

约定（对应方案 2.2/2.4/2.5）：

- 每个账套、每个维度类型独立发号；4 位起（PRJ-0001），超过 9999 自然扩位。
- 发号在写事务内完成；``UNIQUE(ledger_id, code)`` 兜底，唯一键冲突重试一次，
  仍冲突抛 ConflictError，不静默跳号或复用。
- 编码一经发放不可修改；名称可改；停用只置 ``active=False``，不删除主数据。
- 旧 ``LedgerObject`` 映射为 project 维度项时保留对象原编号（FA-0001、LN-0001），
  并通过 ``ledger_object_id`` 回指对象；同步可重复执行。
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass

from sqlalchemy import and_, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..models import (
    Account,
    DimensionItem,
    DimensionType,
    EntryDimension,
    EntryLedgerObject,
    Ledger,
    LedgerObject,
    Voucher,
    VoucherEntry,
)
from .errors import ConflictError, NotFoundError, ValidationError

#: 初始维度类型：(code, prefix, name)
DIMENSION_DEFINITIONS: tuple[tuple[str, str, str], ...] = (
    ("project", "PRJ", "项目"),
    ("customer", "CUS", "客户"),
    ("supplier", "SUP", "供应商"),
)

#: 往来辅助核算：一级科目编码 -> 维度类型 code
COUNTERPARTY_ACCOUNT_TYPES: dict[str, str] = {
    "1201": "customer",  # 应收账款
    "2204": "customer",  # 预收账款
    "1202": "supplier",  # 预付账款
    "2201": "supplier",  # 应付账款
}

#: 默认归集对象：(metadata group, 维度类型 code, 名称)
DEFAULT_COUNTERPARTIES: tuple[tuple[str, str, str], ...] = (
    ("daily_micro_purchase", "supplier", "日常小额采购"),
    ("other_supplier", "supplier", "其他供应商"),
)

#: 新维度项编码的最大长度（与 ``dimension_items.code`` 列一致）
MAX_ITEM_CODE_LENGTH = 24
_TYPE_CODE_PATTERN = re.compile(r"[a-z][a-z0-9_]*")
_PREFIX_PATTERN = re.compile(r"[A-Z][A-Z0-9]*")


@dataclass(frozen=True)
class DimensionSyncResult:
    """旧台账对象映射同步统计；重复执行时 created/updated 应为 0。"""

    created: int
    updated: int
    unchanged: int
    total: int


@dataclass(frozen=True)
class EntryDimensionBackfillResult:
    """旧对象关联回填统计：created + skipped 应等于 verified。"""

    created: int
    skipped: int
    verified: int


@dataclass(frozen=True)
class DimensionRef:
    """读取回退 helper 返回的一条分录维度值。"""

    type_code: str
    type_id: int
    item_id: int
    item_code: str
    item_name: str
    ledger_object_id: int | None
    active: bool


# ---------------------------------------------------------------------------
# 校验辅助
# ---------------------------------------------------------------------------


def _require_ledger(session: Session, ledger_id: int) -> Ledger:
    ledger = session.get(Ledger, ledger_id)
    if ledger is None:
        raise NotFoundError("账套不存在")
    return ledger


def _clean_text(value: object, field: str, max_length: int) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValidationError(f"{field}不能为空")
    text = value.strip()
    if len(text) > max_length:
        raise ValidationError(f"{field}不能超过 {max_length} 个字符")
    return text


def _clean_type_code(code: object) -> str:
    text = _clean_text(code, "维度类型编码", 32)
    if not _TYPE_CODE_PATTERN.fullmatch(text):
        raise ValidationError(
            f"维度类型编码只能由小写字母、数字和下划线组成，且以字母开头：{text}"
        )
    return text


def _clean_prefix(prefix: object) -> str:
    text = _clean_text(prefix, "维度类型前缀", 8).upper()
    if not _PREFIX_PATTERN.fullmatch(text):
        raise ValidationError(
            f"维度类型前缀只能由大写字母和数字组成，且以字母开头：{prefix!r}"
        )
    return text


def _clean_item_code(code: object) -> str:
    text = _clean_text(code, "维度编码", MAX_ITEM_CODE_LENGTH)
    if any(character.isspace() for character in text):
        raise ValidationError("维度编码不能包含空白字符")
    return text


def _clean_metadata_json(metadata_json: object) -> str | None:
    if metadata_json is None:
        return None
    if not isinstance(metadata_json, str):
        raise ValidationError("维度扩展字段必须是 JSON 文本")
    try:
        json.loads(metadata_json)
    except (TypeError, ValueError) as exc:
        raise ValidationError("维度扩展字段不是合法 JSON") from exc
    return metadata_json


def _resolve_type(
    session: Session,
    ledger_id: int,
    *,
    type_code: str | None = None,
    type_id: int | None = None,
) -> DimensionType:
    """按 code 或 id 定位维度类型，并校验属于同一账套。"""
    if (type_code is None) == (type_id is None):
        raise ValidationError("必须且只能指定维度类型 code 或 id")
    if type_code is not None:
        dimension_type = session.scalar(
            select(DimensionType).where(
                DimensionType.ledger_id == ledger_id,
                DimensionType.code == type_code,
            )
        )
    else:
        dimension_type = session.get(DimensionType, type_id)
        if dimension_type is not None and dimension_type.ledger_id != ledger_id:
            raise ValidationError(
                f"维度类型 {dimension_type.code} 不属于本账套"
            )
    if dimension_type is None:
        raise NotFoundError(f"维度类型不存在：{type_code or type_id}")
    return dimension_type


def resolve_entry_dimension(
    session: Session,
    ledger_id: int,
    type_code: str,
    item_code: str,
    *,
    allow_inactive: bool = False,
) -> tuple[DimensionType, DimensionItem]:
    """解析分录级维度选择并校验类型/维度项/账套。

    新分录默认只允许 active 类型与维度项；草稿过账、冲销等历史路径
    （``allow_inactive=True``）允许读取已停用主数据，停用只限制新选择。
    """
    if not isinstance(type_code, str) or not type_code.strip():
        raise ValidationError("维度类型编码不能为空")
    if not isinstance(item_code, str) or not item_code.strip():
        raise ValidationError("维度项编码不能为空")
    type_value = type_code.strip()
    item_value = item_code.strip()

    dimension_type = session.scalar(
        select(DimensionType).where(
            DimensionType.ledger_id == ledger_id,
            DimensionType.code == type_value,
        )
    )
    if dimension_type is None:
        raise ValidationError(f"维度类型不存在：{type_value}")
    if not dimension_type.active and not allow_inactive:
        raise ValidationError(f"维度类型已停用：{type_value}")

    item = session.scalar(
        select(DimensionItem).where(
            DimensionItem.ledger_id == ledger_id,
            DimensionItem.code == item_value,
        )
    )
    if item is None:
        raise ValidationError(f"维度项不存在：{item_value}")
    if not item.active and not allow_inactive:
        raise ValidationError(f"维度项已停用：{item_value}")
    if item.type_id != dimension_type.id:
        raise ValidationError(
            f"维度项 {item_value} 与维度类型 {type_value} 不匹配"
        )
    return dimension_type, item


def _validate_ledger_object(
    session: Session, ledger_id: int, ledger_object_id: int
) -> LedgerObject:
    ledger_object = session.get(LedgerObject, ledger_object_id)
    if ledger_object is None:
        raise ValidationError(f"台账对象不存在：{ledger_object_id}")
    if ledger_object.ledger_id != ledger_id:
        raise ValidationError("台账对象不属于本账套")
    return ledger_object


def _validate_related_item(
    session: Session,
    ledger_id: int,
    related_item_id: int,
    *,
    item_id: int | None = None,
) -> DimensionItem:
    related = session.get(DimensionItem, related_item_id)
    if related is None:
        raise ValidationError(f"关联维度项不存在：{related_item_id}")
    if related.ledger_id != ledger_id:
        raise ValidationError("关联维度项不属于本账套")
    if item_id is not None and related.id == item_id:
        raise ValidationError("维度项不能关联自身")
    return related


# ---------------------------------------------------------------------------
# 维度类型
# ---------------------------------------------------------------------------


def create_dimension_type(
    session: Session,
    ledger_id: int,
    *,
    code: str,
    prefix: str,
    name: str,
    active: bool = True,
    next_seq: int = 1,
) -> DimensionType:
    """新建维度类型（一般内部使用；初始三类走 ensure_dimension_types）。"""
    _require_ledger(session, ledger_id)
    code_value = _clean_type_code(code)
    prefix_value = _clean_prefix(prefix)
    name_value = _clean_text(name, "维度类型名称", 100)
    if isinstance(next_seq, bool) or not isinstance(next_seq, int) or next_seq < 1:
        raise ValidationError("维度类型下一个编号必须是大于零的整数")

    existing_code = session.scalar(
        select(DimensionType.id).where(
            DimensionType.ledger_id == ledger_id,
            DimensionType.code == code_value,
        )
    )
    if existing_code is not None:
        raise ConflictError(f"维度类型编码已存在：{code_value}")
    existing_prefix = session.scalar(
        select(DimensionType.id).where(
            DimensionType.ledger_id == ledger_id,
            DimensionType.prefix == prefix_value,
        )
    )
    if existing_prefix is not None:
        raise ConflictError(f"维度类型前缀已存在：{prefix_value}")

    try:
        with session.begin_nested():
            dimension_type = DimensionType(
                ledger_id=ledger_id,
                code=code_value,
                prefix=prefix_value,
                name=name_value,
                active=bool(active),
                next_seq=next_seq,
            )
            session.add(dimension_type)
            session.flush()
        return dimension_type
    except IntegrityError as exc:
        session.expire_all()
        raise ConflictError(f"维度类型写入冲突：{code_value}") from exc


def ensure_dimension_types(
    session: Session, ledger_id: int
) -> dict[str, DimensionType]:
    """幂等创建 project/customer/supplier，返回本账套全部类型（code -> 类型）。

    已有类型保持原样（含自定义前缀、启用状态与发号游标），不覆盖用户改动。
    """
    _require_ledger(session, ledger_id)
    existing = {
        dimension_type.code: dimension_type
        for dimension_type in list_dimension_types(session, ledger_id)
    }
    for code, prefix, name in DIMENSION_DEFINITIONS:
        if code in existing:
            continue
        try:
            existing[code] = create_dimension_type(
                session, ledger_id, code=code, prefix=prefix, name=name
            )
        except ConflictError:
            # 并发初始化：另一个事务已建好同名类型时重新读取，保持幂等。
            session.expire_all()
            dimension_type = session.scalar(
                select(DimensionType).where(
                    DimensionType.ledger_id == ledger_id,
                    DimensionType.code == code,
                )
            )
            if dimension_type is None:
                raise
            existing[code] = dimension_type
    return existing


def list_dimension_types(
    session: Session, ledger_id: int, *, active_only: bool = False
) -> list[DimensionType]:
    _require_ledger(session, ledger_id)
    statement = (
        select(DimensionType)
        .where(DimensionType.ledger_id == ledger_id)
        .order_by(DimensionType.id)
    )
    if active_only:
        statement = statement.where(DimensionType.active.is_(True))
    return list(session.scalars(statement))


def next_dimension_code(
    session: Session, ledger_id: int, type_code: str
) -> str:
    """分配下一个编号并把该类型 ``next_seq`` 加一。

    这是发号游标的底层入口：业务建项应直接调用不传 code 的
    ``create_dimension_item``，由其在内部一次完成分配与建项，避免重复
    消耗编号。把返回编号显式回填只用于旧台账对象映射等内部路径
    （``legacy_mapping=True``）。
    """
    dimension_type = _resolve_type(session, ledger_id, type_code=type_code)
    if not dimension_type.active:
        raise ValidationError(f"维度类型已停用：{dimension_type.code}")
    return _allocate_code(session, dimension_type)


def _allocate_code(session: Session, dimension_type: DimensionType) -> str:
    seq = dimension_type.next_seq
    if isinstance(seq, bool) or not isinstance(seq, int) or seq < 1:
        raise ValidationError(
            f"维度类型 {dimension_type.code} 的编号游标不合法：{seq!r}"
        )
    code = f"{dimension_type.prefix}-{seq:04d}"
    dimension_type.next_seq = seq + 1
    session.flush()
    return code


# ---------------------------------------------------------------------------
# 维度项
# ---------------------------------------------------------------------------


def create_dimension_item(
    session: Session,
    ledger_id: int,
    *,
    name: str,
    type_code: str | None = None,
    type_id: int | None = None,
    code: str | None = None,
    legacy_mapping: bool = False,
    active: bool = True,
    ledger_object_id: int | None = None,
    related_item_id: int | None = None,
    metadata_json: str | None = None,
) -> DimensionItem:
    """新建维度项。

    - 不传 ``code`` 时在写事务内分配 ``{prefix}-{seq:04d}`` 编号；
    - ``code`` 仅供内部旧台账对象映射使用（保留 FA-0001 等原编号），
      调用方必须同时传入 ``legacy_mapping=True``，否则拒绝；
    - 唯一键冲突重试一次，仍冲突抛 ConflictError；不静默跳号或复用。
    """
    if code is not None and not legacy_mapping:
        raise ValidationError(
            "显式维度编码仅供内部旧台账对象映射使用；新建维度项请使用自动发号"
        )
    _require_ledger(session, ledger_id)
    dimension_type = _resolve_type(
        session, ledger_id, type_code=type_code, type_id=type_id
    )
    if not dimension_type.active:
        raise ValidationError(f"维度类型已停用：{dimension_type.code}")
    name_value = _clean_text(name, "维度项名称", 100)

    if ledger_object_id is not None:
        if dimension_type.code != "project":
            raise ValidationError("只有项目维度可以关联台账对象")
        ledger_object = _validate_ledger_object(
            session, ledger_id, ledger_object_id
        )
        bound = session.scalar(
            select(DimensionItem.id).where(
                DimensionItem.ledger_id == ledger_id,
                DimensionItem.ledger_object_id == ledger_object_id,
            )
        )
        if bound is not None:
            raise ConflictError(
                f"台账对象 {ledger_object.code} 已关联维度项，不能重复映射"
            )
    if related_item_id is not None:
        _validate_related_item(session, ledger_id, related_item_id)

    metadata_value = _clean_metadata_json(metadata_json)
    explicit_code = _clean_item_code(code) if code is not None else None
    if explicit_code is not None:
        existing_code = session.scalar(
            select(DimensionItem.id).where(
                DimensionItem.ledger_id == ledger_id,
                DimensionItem.code == explicit_code,
            )
        )
        if existing_code is not None:
            raise ConflictError(f"维度编码已存在：{explicit_code}")

    last_error: IntegrityError | None = None
    for _attempt in range(2):
        try:
            with session.begin_nested():
                item_code = explicit_code
                if item_code is None:
                    item_code = _allocate_code(session, dimension_type)
                item = _insert_item(
                    session,
                    ledger_id=ledger_id,
                    type_id=dimension_type.id,
                    code=item_code,
                    name=name_value,
                    active=bool(active),
                    ledger_object_id=ledger_object_id,
                    related_item_id=related_item_id,
                    metadata_json=metadata_value,
                )
            return item
        except IntegrityError as exc:
            # 唯一键冲突（并发同号）：回滚本段保存点后重读发号游标再试一次。
            last_error = exc
            session.expire_all()

    code_label = explicit_code or f"{dimension_type.prefix}-*"
    raise ConflictError(
        f"维度编码 {code_label} 写入冲突：并发提交或编码重复，请重试"
    ) from last_error


def _insert_item(
    session: Session,
    *,
    ledger_id: int,
    type_id: int,
    code: str,
    name: str,
    active: bool,
    ledger_object_id: int | None,
    related_item_id: int | None,
    metadata_json: str | None,
) -> DimensionItem:
    item = DimensionItem(
        ledger_id=ledger_id,
        type_id=type_id,
        code=code,
        name=name,
        active=active,
        ledger_object_id=ledger_object_id,
        related_item_id=related_item_id,
        metadata_json=metadata_json,
    )
    session.add(item)
    session.flush()
    return item


def list_dimension_items(
    session: Session,
    ledger_id: int,
    *,
    type_code: str | None = None,
    type_id: int | None = None,
    active_only: bool = False,
) -> list[DimensionItem]:
    _require_ledger(session, ledger_id)
    statement = (
        select(DimensionItem)
        .where(DimensionItem.ledger_id == ledger_id)
        .order_by(DimensionItem.id)
    )
    if type_code is not None or type_id is not None:
        dimension_type = _resolve_type(
            session, ledger_id, type_code=type_code, type_id=type_id
        )
        statement = statement.where(DimensionItem.type_id == dimension_type.id)
    if active_only:
        statement = statement.where(DimensionItem.active.is_(True))
    return list(session.scalars(statement))


def get_dimension_item_by_code(
    session: Session, ledger_id: int, code: str
) -> DimensionItem:
    _require_ledger(session, ledger_id)
    code_value = _clean_item_code(code)
    item = session.scalar(
        select(DimensionItem).where(
            DimensionItem.ledger_id == ledger_id,
            DimensionItem.code == code_value,
        )
    )
    if item is None:
        raise NotFoundError(f"维度项不存在：{code_value}")
    return item


def set_item_active(
    session: Session, ledger_id: int, code: str, active: bool
) -> DimensionItem:
    """停用/启用维度项。停用只置 active=False，不删除历史主数据。"""
    item = get_dimension_item_by_code(session, ledger_id, code)
    item.active = bool(active)
    session.flush()
    return item


def update_item_name(
    session: Session, ledger_id: int, code: str, name: str
) -> DimensionItem:
    """修改名称；code 不在服务入口中暴露，发放后保持不可变。"""
    item = get_dimension_item_by_code(session, ledger_id, code)
    item.name = _clean_text(name, "维度项名称", 100)
    session.flush()
    return item


def set_item_related(
    session: Session, ledger_id: int, code: str, related_code: str | None
) -> DimensionItem:
    """建立/解除自愿关联（如客户↔供应商）；同账套且不能自引用。"""
    item = get_dimension_item_by_code(session, ledger_id, code)
    if related_code is None:
        item.related_item_id = None
    else:
        related = get_dimension_item_by_code(session, ledger_id, related_code)
        if related.id == item.id:
            raise ValidationError("维度项不能关联自身")
        item.related_item_id = related.id
    session.flush()
    return item


# ---------------------------------------------------------------------------
# 往来辅助属性与默认归集对象
# ---------------------------------------------------------------------------


def counterparty_aux_type(account: Account) -> str | None:
    """返回科目对应的往来辅助核算维度类型（customer / supplier）。

    模式 B 的四类往来科目按一级科目（``account.code`` 前 4 位）判断：

    - 1201 应收账款、2204 预收账款 -> ``customer``（客户）；
    - 1202 预付账款、2201 应付账款 -> ``supplier``（供应商）；
    - 其他科目（含非往来明细）-> ``None``。

    只读科目编码，不新增数据库列，也不改科目表结构。
    """
    code = (account.code or "").strip()
    if len(code) < 4:
        return None
    return COUNTERPARTY_ACCOUNT_TYPES.get(code[:4])


def _metadata_group(metadata_json: str | None) -> str | None:
    """从维度项 ``metadata_json`` 读取 group；缺失或非法 JSON 返回 None。"""
    if not metadata_json:
        return None
    try:
        payload = json.loads(metadata_json)
    except (TypeError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    group = payload.get("group")
    return group if isinstance(group, str) and group else None


def ensure_default_counterparties(
    session: Session, ledger_id: int
) -> dict[str, DimensionItem]:
    """确保账套存在默认供应商归集对象，按 metadata group 幂等。

    默认对象（均挂在 supplier 类型下，使用自动发号）：

    - ``daily_micro_purchase``：日常小额采购；
    - ``other_supplier``：其他供应商。

    幂等口径是 ``metadata_json`` 中的 group，不是名称：已存在同 group 的
    维度项直接返回，不覆盖名称、启用状态或其他用户改动；重复调用不会
    重复创建。返回 ``group -> DimensionItem``，便于调用方取得自动编码。
    """
    types = ensure_dimension_types(session, ledger_id)
    supplier_type = types.get("supplier")
    if supplier_type is None:
        raise ValidationError("供应商维度类型不存在，无法创建默认归集对象")

    existing = list(
        session.scalars(
            select(DimensionItem)
            .where(
                DimensionItem.ledger_id == ledger_id,
                DimensionItem.type_id == supplier_type.id,
            )
            .order_by(DimensionItem.id)
        )
    )
    by_group: dict[str, DimensionItem] = {}
    for item in existing:
        group = _metadata_group(item.metadata_json)
        if group is not None and group not in by_group:
            by_group[group] = item

    result: dict[str, DimensionItem] = {}
    for group, type_code, name in DEFAULT_COUNTERPARTIES:
        item = by_group.get(group)
        if item is None:
            item = create_dimension_item(
                session,
                ledger_id,
                type_code=type_code,
                name=name,
                metadata_json=json.dumps({"group": group}, ensure_ascii=False),
            )
            by_group[group] = item
        result[group] = item
    return result


# ---------------------------------------------------------------------------
# 旧台账对象映射
# ---------------------------------------------------------------------------


def sync_ledger_objects(
    session: Session, ledger_id: int
) -> DimensionSyncResult:
    """为每个 LedgerObject 建/同步 project 维度项，可重复执行。

    - 旧对象编号（FA-0001、LN-0001）原样作为维度项 code，不回写新编号；
    - 已存在同 ledger_object_id 的项只同步名称与启用状态，不新增；
    - 返回 created/updated/unchanged/total 统计。
    """
    types = ensure_dimension_types(session, ledger_id)
    project_type = types.get("project")
    if project_type is None:
        raise ValidationError("项目维度类型不存在，无法同步旧台账对象")

    ledger_objects = list(
        session.scalars(
            select(LedgerObject)
            .where(LedgerObject.ledger_id == ledger_id)
            .order_by(LedgerObject.id)
        )
    )
    linked_items = list(
        session.scalars(
            select(DimensionItem).where(
                DimensionItem.ledger_id == ledger_id,
                DimensionItem.ledger_object_id.is_not(None),
            )
        )
    )
    by_object_id: dict[int, DimensionItem] = {}
    for item in linked_items:
        object_id = item.ledger_object_id
        if object_id is None:  # 查询条件已排除 NULL，这里只做防御性跳过
            continue
        if object_id in by_object_id:
            raise ConflictError(
                f"台账对象 {object_id} 对应多个维度项，请先清理重复映射"
            )
        by_object_id[object_id] = item

    created = updated = unchanged = 0
    for ledger_object in ledger_objects:
        item = by_object_id.get(ledger_object.id)
        if item is None:
            ensure_item_for_ledger_object(
                session, ledger_id, ledger_object, sync_state=True
            )
            created += 1
            continue

        before = (item.name, item.active)
        ensure_item_for_ledger_object(
            session, ledger_id, ledger_object, sync_state=True
        )
        if (item.name, item.active) == before:
            unchanged += 1
        else:
            updated += 1

    return DimensionSyncResult(
        created=created,
        updated=updated,
        unchanged=unchanged,
        total=len(ledger_objects),
    )


def ensure_item_for_ledger_object(
    session: Session,
    ledger_id: int,
    ledger_object: LedgerObject,
    *,
    sync_state: bool = False,
) -> DimensionItem:
    """取/建旧台账对象对应的 project 维度项，幂等。

    - 已存在映射时校验类型与编码不变；``sync_state=True`` 才用对象名称和
      启用状态覆盖维度项（仅供 sync_ledger_objects 显式同步）；
      ``sync_state=False`` 绝不修改 name/active，停用项保持停用，由调用方
      按业务或历史路径决定是否拒绝；
    - 不存在时按 Phase 1 规则补建：code=对象编号、ledger_object_id=对象 id；
    - 编码被其他维度项占用时抛 ConflictError，绝不静默换号。
    """
    if ledger_object is None:
        raise ValidationError("台账对象不存在")
    if ledger_object.ledger_id != ledger_id:
        raise ValidationError("台账对象不属于本账套")
    project_type = _resolve_type(session, ledger_id, type_code="project")

    item = session.scalar(
        select(DimensionItem).where(
            DimensionItem.ledger_id == ledger_id,
            DimensionItem.ledger_object_id == ledger_object.id,
        )
    )
    if item is not None:
        if item.type_id != project_type.id:
            raise ConflictError(
                f"台账对象 {ledger_object.code} 关联的维度项不是项目类型"
            )
        if item.code != ledger_object.code:
            raise ConflictError(
                f"台账对象 {ledger_object.code} 已关联编码 {item.code} 的维度项；"
                "维度编码不可修改"
            )
        if sync_state:
            changed = False
            if item.name != ledger_object.name:
                item.name = ledger_object.name
                changed = True
            if item.active != ledger_object.is_active:
                item.active = ledger_object.is_active
                changed = True
            if changed:
                session.flush()
        return item

    return create_dimension_item(
        session,
        ledger_id,
        type_code="project",
        code=ledger_object.code,
        legacy_mapping=True,
        name=ledger_object.name,
        active=ledger_object.is_active,
        ledger_object_id=ledger_object.id,
    )


def entry_dimension_pairs(
    session: Session,
    ledger_id: int,
    entry_ids: list[int] | tuple[int, ...] | set[int],
    *,
    allow_inactive: bool = False,
) -> dict[int, tuple[tuple[str, str], ...]]:
    """读取分录现有维度并校验主数据完整，返回 (type_code, item_code)。

    草稿过账/冲销用 allow_inactive=True 保留历史归属；缺失主数据行
    （例如绕过外键删除）直接报错，不静默丢弃。
    """
    ids = sorted({int(entry_id) for entry_id in entry_ids})
    if not ids:
        return {}
    counts = dict(
        session.execute(
            select(EntryDimension.entry_id, func.count())
            .where(EntryDimension.entry_id.in_(ids))
            .group_by(EntryDimension.entry_id)
        ).all()
    )
    rows = session.execute(
        select(
            EntryDimension.entry_id,
            EntryDimension.type_id,
            DimensionType.code,
            DimensionType.ledger_id,
            DimensionType.active,
            DimensionItem.code,
            DimensionItem.type_id,
            DimensionItem.ledger_id,
            DimensionItem.active,
        )
        .join(DimensionType, DimensionType.id == EntryDimension.type_id)
        .join(DimensionItem, DimensionItem.id == EntryDimension.item_id)
        .where(EntryDimension.entry_id.in_(ids))
        .order_by(EntryDimension.entry_id, DimensionType.code)
    ).all()

    grouped: dict[int, list[tuple[str, str]]] = {}
    seen: dict[int, int] = {}
    for (
        entry_id,
        row_type_id,
        type_code,
        type_ledger_id,
        type_active,
        item_code,
        item_type_id,
        item_ledger_id,
        item_active,
    ) in rows:
        seen[entry_id] = seen.get(entry_id, 0) + 1
        if type_ledger_id != ledger_id or item_ledger_id != ledger_id:
            raise ValidationError("分录维度不属于本账套")
        if item_type_id != row_type_id:
            raise ValidationError(f"维度类型与维度项不匹配：{item_code}")
        if not allow_inactive and (not type_active or not item_active):
            raise ValidationError(f"维度项已停用：{item_code}")
        grouped.setdefault(entry_id, []).append((type_code, item_code))

    for entry_id, count in counts.items():
        if seen.get(entry_id, 0) != count:
            raise ValidationError("分录维度主数据不完整，请先修复后重试")
    return {
        entry_id: tuple(pairs) for entry_id, pairs in grouped.items()
    }


def effective_entry_dimensions(
    session: Session, ledger_id: int, entry_ids: list[int] | tuple[int, ...]
) -> dict[int, tuple[DimensionRef, ...]]:
    """读取分录生效维度：新表优先，无任何维度行时回退旧对象关联。

    - 有 entry_dimensions 行的分录只读新表；没有任何维度行的分录回退
      entry_ledger_objects 映射为 project 维度（Phase 3 兼容）；
    - 不存在的分录不出现在结果中，调用方用 .get(entry_id, ())；
    - 已停用项照常返回，历史归属不因停用丢失。
    """
    ids = sorted({int(entry_id) for entry_id in entry_ids})
    if not ids:
        return {}
    valid_ids = set(
        session.scalars(
            select(VoucherEntry.id)
            .join(Voucher, Voucher.id == VoucherEntry.voucher_id)
            .where(
                Voucher.ledger_id == ledger_id,
                VoucherEntry.id.in_(ids),
            )
        )
    )
    if not valid_ids:
        return {}

    refs_by_entry: dict[int, list[DimensionRef]] = {
        entry_id: [] for entry_id in valid_ids
    }
    rows = session.execute(
        select(
            EntryDimension.entry_id,
            DimensionType.code,
            DimensionType.id,
            DimensionItem.id,
            DimensionItem.code,
            DimensionItem.name,
            DimensionItem.ledger_object_id,
            DimensionItem.active,
        )
        .join(DimensionType, DimensionType.id == EntryDimension.type_id)
        .join(DimensionItem, DimensionItem.id == EntryDimension.item_id)
        .where(EntryDimension.entry_id.in_(valid_ids))
    ).all()
    with_rows: set[int] = set()
    for (
        entry_id,
        type_code,
        type_id,
        item_id,
        item_code,
        item_name,
        ledger_object_id,
        active,
    ) in rows:
        with_rows.add(entry_id)
        refs_by_entry[entry_id].append(
            DimensionRef(
                type_code=type_code,
                type_id=type_id,
                item_id=item_id,
                item_code=item_code,
                item_name=item_name,
                ledger_object_id=ledger_object_id,
                active=bool(active),
            )
        )

    fallback_ids = valid_ids - with_rows
    if fallback_ids:
        fallback_rows = session.execute(
            select(
                EntryLedgerObject.entry_id,
                DimensionType.code,
                DimensionType.id,
                DimensionItem.id,
                DimensionItem.code,
                DimensionItem.name,
                DimensionItem.ledger_object_id,
                DimensionItem.active,
            )
            .join(
                DimensionItem,
                DimensionItem.ledger_object_id == EntryLedgerObject.object_id,
            )
            .join(DimensionType, DimensionType.id == DimensionItem.type_id)
            .where(
                EntryLedgerObject.entry_id.in_(fallback_ids),
                DimensionItem.ledger_id == ledger_id,
            )
            .order_by(EntryLedgerObject.entry_id, DimensionType.code)
        ).all()
        for (
            entry_id,
            type_code,
            type_id,
            item_id,
            item_code,
            item_name,
            ledger_object_id,
            active,
        ) in fallback_rows:
            refs_by_entry[entry_id].append(
                DimensionRef(
                    type_code=type_code,
                    type_id=type_id,
                    item_id=item_id,
                    item_code=item_code,
                    item_name=item_name,
                    ledger_object_id=ledger_object_id,
                    active=bool(active),
                )
            )

    return {
        entry_id: tuple(
            sorted(refs, key=lambda ref: (ref.type_code, ref.item_id))
        )
        for entry_id, refs in refs_by_entry.items()
    }


def backfill_entry_dimensions(
    session: Session, ledger_id: int
) -> EntryDimensionBackfillResult:
    """把旧 entry_ledger_objects 回填为 project entry_dimensions。

    - 可重复执行：已存在且指向同一对象的维度行计入 skipped；
    - 旧对象缺映射时按 Phase 1 规则幂等补建维度项；
    - 逐笔校验，并在保存点内完成；任何不一致都抛错并回滚本次回填，
      不会静默跳过或只写一半（迁移复用本函数，异常会回滚整笔迁移）。
    """
    _require_ledger(session, ledger_id)
    created = skipped = verified = 0
    with session.begin_nested():
        types = ensure_dimension_types(session, ledger_id)
        project_type = types.get("project")
        if project_type is None:
            raise ValidationError("项目维度类型不存在，无法回填分录维度")

        links = session.execute(
            select(EntryLedgerObject.entry_id, EntryLedgerObject.object_id)
            .join(
                VoucherEntry,
                VoucherEntry.id == EntryLedgerObject.entry_id,
            )
            .join(Voucher, Voucher.id == VoucherEntry.voucher_id)
            .where(Voucher.ledger_id == ledger_id)
            .order_by(EntryLedgerObject.entry_id)
        ).all()
        for entry_id, object_id in links:
            ledger_object = session.get(LedgerObject, object_id)
            if ledger_object is None:
                raise ValidationError(f"台账对象不存在：{object_id}")
            if ledger_object.ledger_id != ledger_id:
                raise ValidationError("台账对象不属于本账套")
            item = ensure_item_for_ledger_object(
                session, ledger_id, ledger_object
            )
            existing = session.scalar(
                select(EntryDimension).where(
                    EntryDimension.entry_id == entry_id,
                    EntryDimension.type_id == project_type.id,
                )
            )
            if existing is not None:
                if existing.item_id != item.id:
                    raise ValidationError(
                        f"分录 {entry_id} 的项目维度与台账对象 "
                        f"{ledger_object.code} 不一致"
                    )
                skipped += 1
            else:
                session.add(
                    EntryDimension(
                        entry_id=entry_id,
                        type_id=project_type.id,
                        item_id=item.id,
                    )
                )
                created += 1
            verified += 1
        session.flush()

        missing_count = session.scalar(
            select(func.count())
            .select_from(EntryLedgerObject)
            .join(
                VoucherEntry,
                VoucherEntry.id == EntryLedgerObject.entry_id,
            )
            .join(Voucher, Voucher.id == VoucherEntry.voucher_id)
            .outerjoin(
                EntryDimension,
                and_(
                    EntryDimension.entry_id == EntryLedgerObject.entry_id,
                    EntryDimension.type_id == project_type.id,
                ),
            )
            .outerjoin(
                DimensionItem,
                and_(
                    DimensionItem.id == EntryDimension.item_id,
                    DimensionItem.ledger_object_id
                    == EntryLedgerObject.object_id,
                ),
            )
            .where(
                Voucher.ledger_id == ledger_id,
                DimensionItem.id.is_(None),
            )
        )
        if int(missing_count or 0):
            raise ValidationError(
                f"维度回填校验失败：{int(missing_count or 0)} 条旧对象关联"
                "缺少对应项目维度"
            )

        link_count = int(
            session.scalar(
                select(func.count())
                .select_from(EntryLedgerObject)
                .join(
                    VoucherEntry,
                    VoucherEntry.id == EntryLedgerObject.entry_id,
                )
                .join(Voucher, Voucher.id == VoucherEntry.voucher_id)
                .where(Voucher.ledger_id == ledger_id)
            )
            or 0
        )
        dimension_count = int(
            session.scalar(
                select(func.count())
                .select_from(EntryDimension)
                .join(
                    DimensionItem,
                    DimensionItem.id == EntryDimension.item_id,
                )
                .join(
                    EntryLedgerObject,
                    EntryLedgerObject.entry_id == EntryDimension.entry_id,
                )
                .join(
                    VoucherEntry,
                    VoucherEntry.id == EntryDimension.entry_id,
                )
                .join(Voucher, Voucher.id == VoucherEntry.voucher_id)
                .where(
                    Voucher.ledger_id == ledger_id,
                    EntryDimension.type_id == project_type.id,
                    DimensionItem.ledger_object_id
                    == EntryLedgerObject.object_id,
                )
            )
            or 0
        )
        if link_count != dimension_count:
            raise ValidationError(
                "维度回填校验失败：旧对象关联 "
                f"{link_count} 条，对应项目维度 {dimension_count} 条"
            )
        verified = len(links)

    return EntryDimensionBackfillResult(
        created=created, skipped=skipped, verified=verified
    )
