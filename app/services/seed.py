"""科目种子加载。

种子文件是完整默认科目表（seeds/accounts.csv，448 行，二至四级）。
加载规则（对应 CHART_OF_ACCOUNTS 与验收「默认模板重复加载」）：

- 账套内编码唯一；父子关系、层级、叶子属性必须自洽，否则整批拒绝。
- 可重跑：已存在的科目只同步结构性字段，**保留用户改过的名称与启用状态**。
- 示例金融账户（is_placeholder）初始化为停用，确认实际账户后再启用。
"""

from __future__ import annotations

import csv
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import BASE_DIR, DEFAULT_LEDGER_NAME, DEFAULT_OPENING_DATE
from ..models import Account, Ledger
from .cashflow import ensure_cashflow_items
from .dimensions import (
    ensure_default_counterparties,
    ensure_dimension_types,
    sync_ledger_objects,
)
from .errors import ValidationError
from .mapping import ensure_initial_version

SEED_PATH = BASE_DIR / "seeds" / "accounts.csv"
CSV_FIELDS = (
    "code",
    "parent_code",
    "level",
    "name",
    "type",
    "normal_side",
    "is_leaf",
    "is_cash",
    "is_placeholder",
)
VALID_TYPES = {"asset", "liability", "equity", "income", "expense"}
VALID_SIDES = {"debit", "credit"}


@dataclass(frozen=True)
class SeedRow:
    code: str
    parent_code: str | None
    level: int
    name: str
    type: str
    normal_side: str
    is_leaf: bool
    is_cash: bool
    is_placeholder: bool


@dataclass(frozen=True)
class SeedResult:
    ledger: Ledger
    created: int
    updated: int
    unchanged: int


@dataclass(frozen=True)
class CounterpartyChartResult:
    """旧库升级补齐往来科目的统计；重复执行时两项均应为 0。"""

    created: int
    renamed: int


#: 模式 B 新增的往来细分科目（旧库升级/新库重建共用）
COUNTERPARTY_CHART_CODES: tuple[str, ...] = (
    "120105",
    "12010501",
    "12010502",
    "12010503",
    "12010504",
    "120205",
    "12020501",
    "12020502",
    "22010103",
    "220103",
    "22010301",
    "22010302",
    "22010303",
    "22010304",
    "2204",
    "220401",
    "22040101",
    "22040102",
    "22040103",
)

#: 旧库一级科目旧名 -> 新名；只在名称仍等于旧名时迁移
COUNTERPARTY_RENAMES: dict[str, tuple[str, str]] = {
    "1201": ("应收款", "应收账款"),
    "1202": ("预付费用", "预付账款"),
    "2201": ("应付款", "应付账款"),
}


def _flag(raw: str, field: str, code: str) -> bool:
    value = (raw or "").strip()
    if value not in {"0", "1"}:
        raise ValidationError(f"科目 {code} 的 {field} 只能是 0 或 1：{raw!r}")
    return value == "1"


def load_seed_rows(path: Path = SEED_PATH) -> list[SeedRow]:
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        missing = set(CSV_FIELDS) - set(reader.fieldnames or [])
        if missing:
            raise ValidationError(f"科目种子缺少字段：{sorted(missing)}")
        rows: list[SeedRow] = []
        for raw in reader:
            code = (raw["code"] or "").strip()
            if not code:
                raise ValidationError("科目种子存在空编码")
            rows.append(
                SeedRow(
                    code=code,
                    parent_code=(raw["parent_code"] or "").strip() or None,
                    level=int((raw["level"] or "").strip()),
                    name=(raw["name"] or "").strip(),
                    type=(raw["type"] or "").strip(),
                    normal_side=(raw["normal_side"] or "").strip(),
                    is_leaf=_flag(raw["is_leaf"], "is_leaf", code),
                    is_cash=_flag(raw["is_cash"], "is_cash", code),
                    is_placeholder=_flag(raw["is_placeholder"], "is_placeholder", code),
                )
            )
    _validate_rows(rows)
    return rows


def _validate_rows(rows: list[SeedRow]) -> None:
    by_code: dict[str, SeedRow] = {}
    children: set[str] = set()
    for row in rows:
        if row.code in by_code:
            raise ValidationError(f"科目编码重复：{row.code}")
        if row.type not in VALID_TYPES:
            raise ValidationError(f"科目 {row.code} 的类型不合法：{row.type}")
        if row.normal_side not in VALID_SIDES:
            raise ValidationError(f"科目 {row.code} 的余额方向不合法：{row.normal_side}")
        expected_length = 4 + 2 * (row.level - 1)
        if len(row.code) != expected_length:
            raise ValidationError(
                f"科目 {row.code} 编码长度与层级 {row.level} 不符"
            )
        if row.level == 1 and row.parent_code is not None:
            raise ValidationError(f"一级科目 {row.code} 不应有父科目")
        if row.level > 1 and row.parent_code is None:
            raise ValidationError(f"科目 {row.code} 缺少父科目")
        if row.is_cash and not row.is_leaf:
            raise ValidationError(f"现金标记只能落在末级科目：{row.code}")
        if row.is_placeholder and not row.is_leaf:
            raise ValidationError(f"示例账户必须是末级科目：{row.code}")
        if not row.name:
            raise ValidationError(f"科目 {row.code} 缺少名称")
        by_code[row.code] = row
        if row.parent_code:
            children.add(row.parent_code)

    for row in rows:
        if row.parent_code is None:
            continue
        parent = by_code.get(row.parent_code)
        if parent is None:
            raise ValidationError(f"科目 {row.code} 的父科目不存在：{row.parent_code}")
        if parent.level + 1 != row.level:
            raise ValidationError(f"科目 {row.code} 与父科目的层级不连续")
        if parent.type != row.type:
            raise ValidationError(f"科目 {row.code} 与父科目的类型不一致")

    for row in rows:
        if row.is_leaf == (row.code in children):
            raise ValidationError(f"科目 {row.code} 的末级标记与子科目录入不一致")


def seed_ledger(
    session: Session,
    *,
    name: str | None = None,
    opening_date: date | None = None,
    path: Path = SEED_PATH,
) -> SeedResult:
    """初始化或更新账套科目；重复执行不会重复建账套、不会覆盖用户改动。"""
    ledger_name = name or DEFAULT_LEDGER_NAME
    start = opening_date or DEFAULT_OPENING_DATE
    ledger = session.scalar(select(Ledger).where(Ledger.name == ledger_name))
    if ledger is None:
        ledger = Ledger(name=ledger_name, opening_date=start)
        session.add(ledger)
        session.flush()
    elif ledger.opening_date != start:
        raise ValidationError(
            f"账套 {ledger_name!r} 已存在且建账日为 {ledger.opening_date}，"
            f"与本次 {start} 不一致"
        )

    rows = load_seed_rows(path)
    existing = {
        account.code: account
        for account in session.scalars(
            select(Account).where(Account.ledger_id == ledger.id)
        )
    }
    by_code: dict[str, Account] = {}
    created = updated = unchanged = 0
    for row in rows:
        account = existing.get(row.code)
        if account is None:
            account = Account(
                ledger_id=ledger.id,
                code=row.code,
                level=row.level,
                name=row.name,
                type=row.type,
                normal_side=row.normal_side,
                is_cash=row.is_cash,
                is_leaf=row.is_leaf,
                is_placeholder=row.is_placeholder,
                is_active=not row.is_placeholder,
            )
            session.add(account)
            created += 1
        else:
            changed = False
            for field, value in (
                ("level", row.level),
                ("type", row.type),
                ("normal_side", row.normal_side),
                ("is_cash", row.is_cash),
                ("is_leaf", row.is_leaf),
                ("is_placeholder", row.is_placeholder),
            ):
                if getattr(account, field) != value:
                    setattr(account, field, value)
                    changed = True
            if changed:
                updated += 1
            else:
                unchanged += 1
        by_code[row.code] = account
    session.flush()

    for row in rows:
        account = by_code[row.code]
        parent = by_code[row.parent_code] if row.parent_code else None
        parent_id = parent.id if parent is not None else None
        if account.parent_id != parent_id:
            account.parent_id = parent_id
    session.flush()

    # 科目齐了之后生成报表映射 v1（幂等：已有 active 版本直接返回）
    ensure_initial_version(session, ledger.id)
    # 现金流项目（含 D06 子行与内部转移）同样幂等初始化
    ensure_cashflow_items(session, ledger.id)
    # 维度主数据（项目/客户/供应商）与现有台账对象映射；两者均可重复执行。
    # 种子阶段对象可能尚未创建，之后新建的对象需显式调用 sync_ledger_objects()
    # 或由迁移回填补齐，不会在对象创建时自动同步。
    ensure_dimension_types(session, ledger.id)
    sync_ledger_objects(session, ledger.id)
    # 默认供应商归集对象（日常小额采购/其他供应商）同样幂等：
    # 新建账套自动具备，重复 seed 不会重复创建。
    ensure_default_counterparties(session, ledger.id)

    return SeedResult(ledger=ledger, created=created, updated=updated, unchanged=unchanged)


def ensure_counterparty_chart(
    session: Session, ledger_id: int
) -> CounterpartyChartResult:
    """为已有账套幂等补齐模式 B 往来科目，并迁移一级科目名称。

    用于 v6 新库重建或旧库升级：

    - 只补 COUNTERPARTY_CHART_CODES 中缺失的科目，不覆盖已有科目的
      名称、启用状态或其他用户改动；
    - 1201/1202/2201 仅在名称仍等于旧名时改名，用户自定义名称保留；
    - 新科目按父科目优先顺序创建；父科目不存在时抛 ValidationError，
      不静默建出孤儿科目；
    - 可重复执行：第二次调用 created=0、renamed=0。
    """
    ledger = session.get(Ledger, ledger_id)
    if ledger is None:
        raise ValidationError("账套不存在")
    rows = {row.code: row for row in load_seed_rows()}
    missing = [code for code in COUNTERPARTY_CHART_CODES if code not in rows]
    if missing:
        raise ValidationError(f"科目种子缺少往来科目：{sorted(missing)}")

    accounts = {
        account.code: account
        for account in session.scalars(
            select(Account).where(Account.ledger_id == ledger_id)
        )
    }

    renamed = 0
    for code, (old_name, new_name) in COUNTERPARTY_RENAMES.items():
        account = accounts.get(code)
        if account is not None and account.name == old_name:
            account.name = new_name
            renamed += 1

    created = 0
    for code in sorted(COUNTERPARTY_CHART_CODES, key=lambda value: (len(value), value)):
        if code in accounts:
            continue
        row = rows[code]
        parent = accounts.get(row.parent_code) if row.parent_code else None
        if row.parent_code is not None and parent is None:
            raise ValidationError(f"科目 {code} 的父科目不存在：{row.parent_code}")
        if parent is not None and (
            parent.level + 1 != row.level or parent.type != row.type
        ):
            raise ValidationError(
                f"科目 {code} 与父科目 {parent.code} 的层级或类型不一致"
            )
        account = Account(
            ledger_id=ledger_id,
            parent_id=parent.id if parent is not None else None,
            code=row.code,
            level=row.level,
            name=row.name,
            type=row.type,
            normal_side=row.normal_side,
            is_cash=row.is_cash,
            is_leaf=row.is_leaf,
            is_placeholder=row.is_placeholder,
            is_active=True,
        )
        session.add(account)
        session.flush()
        accounts[code] = account
        created += 1

    session.flush()
    return CounterpartyChartResult(created=created, renamed=renamed)
