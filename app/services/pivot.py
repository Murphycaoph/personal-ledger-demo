"""多维透视辅助余额表（只读）。

把资产负债表科目按勾选的分录维度（默认 ``project``，可追加 ``customer`` /
``supplier`` 及未来自定义类型）展开，回答"这个科目在某个维度组合上还有多少、
本期动了多少"。口径与 :mod:``app.services.project_balance`` 保持一致：

- 只取资产、负债、净资产科目，损益科目不进入本表。
- 只取已记账（posted）凭证；草稿一律不进入。
- 期初 = ``start_date`` 之前累计；``start_date`` 等于建账日时，并入建账日当天
  的期初类凭证（``opening`` / ``opening_correction``）。本期发生额只含普通与
  冲销凭证（``normal`` / ``reversal``），期初类凭证绝不计入本期发生额。
- 金额按科目正常余额方向展示：资产类默认借方，负债/权益类默认贷方；
  累计折旧等贷方余额的资产抵减科目同样是贷方增加、借方减少。
  四列勾稽：``期初 + 本期增加 - 本期减少 = 期末``。
- 每条分录按所选维度的组合分组；某维度没有值的分录落入该维度的"未归"行。
  一条分录即使同时挂多个维度，金额也只算一次（分组键是完整组合，不是逐维度
  重复累加）。
- 维度取值通过 :func:``app.services.dimensions.effective_entry_dimensions``
  读取：新表 ``entry_dimensions`` 优先，没有任何新维度行时回退旧
  ``entry_ledger_objects`` 的项目关联。
- 每个科目所有维度组合行（含未归行）的期初/增加/减少/期末四个合计，必须
  分别等于该科目未展开的报表口径四列；任一处不等时通过
  ``PivotResult.is_balanced`` / 各列 ``*_difference_minor`` 显式暴露，
  正式出表前可调用 ``PivotResult.assert_balanced()`` 硬拦截。只比较期末净额
  会漏掉“一借一贷同时丢失、净额不变”的故障。

服务只读，不负责期间可用性判断（由 :mod:``app.services.periods`` 提供）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date

from sqlalchemy import and_, func, or_, select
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
from .dimensions import (
    DimensionRef,
    effective_entry_dimensions,
    list_dimension_types,
)
from .errors import NotFoundError, ValidationError
from .project_balance import (
    ACTIVITY_KINDS,
    BALANCE_SHEET_TYPES,
    OPENING_KINDS,
    ProjectVoucherRef,
)

#: 固定维度列顺序：项目、客户、供应商；其余自定义类型按 ``dimension_types.id``
#: 追加。调用方传入顺序不影响输出顺序。
PIVOT_DIMENSION_ORDER: tuple[str, ...] = ("project", "customer", "supplier")

#: 固定维度的未归行标签；自定义类型回退为 ``未归{类型名称}``。
UNASSIGNED_LABELS: dict[str, str] = {
    "project": "未归项目",
    "customer": "未归客户",
    "supplier": "未归供应商",
}

#: 透视凭证引用沿用项目辅助余额表的同结构；对外也可用 ``PivotVoucherRef``。
PivotVoucherRef = ProjectVoucherRef


@dataclass(frozen=True)
class PivotDimensionColumn:
    """透视表的一个维度列（固定顺序由 :func:``resolve_dimension_columns`` 决定）。"""

    type_id: int
    type_code: str
    type_name: str
    unassigned_label: str


@dataclass(frozen=True)
class PivotDimensionValue:
    """行内某一维度上的取值；``item_id is None`` 表示该维度未归。"""

    type_code: str
    item_id: int | None
    item_code: str | None
    item_name: str | None
    unassigned_label: str

    @property
    def is_unassigned(self) -> bool:
        return self.item_id is None

    @property
    def label(self) -> str:
        """页面直接显示的维度值文本，未归时显示对应未归标签。"""
        if self.is_unassigned:
            return self.unassigned_label
        if self.item_code and self.item_name:
            return f"{self.item_code} {self.item_name}"
        return self.item_name or self.item_code or ""


@dataclass(frozen=True)
class PivotRow:
    """科目 × 维度组合一行；金额均为该科目正常余额方向的整数分。

    ``dimension_values`` 与 ``PivotResult.dimension_columns`` 一一对应且同序。
    ``vouchers`` 只含本期发生额对应的已过账凭证，期初历史凭证通过期初/明细
    查询下钻。
    """

    account_id: int
    account_code: str
    account_name: str
    account_type: str
    normal_side: str
    dimension_values: tuple[PivotDimensionValue, ...]
    opening_minor: int
    increase_minor: int
    decrease_minor: int
    closing_minor: int
    vouchers: tuple[PivotVoucherRef, ...] = ()

    @property
    def code(self) -> str:
        """科目编码别名（与 ``PivotAccountSection.code`` 保持一致）。"""
        return self.account_code

    @property
    def name(self) -> str:
        """科目名称别名。"""
        return self.account_name

    @property
    def type(self) -> str:
        """科目类型别名。"""
        return self.account_type

    @property
    def dimensions(self) -> tuple[PivotDimensionValue, ...]:
        """``dimension_values`` 的别名，便于按"各维度值"读取。"""
        return self.dimension_values

    @property
    def is_unassigned(self) -> bool:
        """所有勾选维度都未归时才为真（单维度时等价旧项目表的未归行）。"""
        return all(value.is_unassigned for value in self.dimension_values)

    @property
    def is_balanced(self) -> bool:
        return (
            self.opening_minor + self.increase_minor - self.decrease_minor
            == self.closing_minor
        )

    @property
    def voucher_count(self) -> int:
        return len(self.vouchers)

    @property
    def voucher_numbers(self) -> tuple[str, ...]:
        return tuple(item.number for item in self.vouchers if item.number)

    def dimension_value(self, type_code: str) -> PivotDimensionValue:
        """按维度类型编码取本行的维度值；不存在的列抛 ``KeyError``。"""
        for value in self.dimension_values:
            if value.type_code == type_code:
                return value
        raise KeyError(type_code)


@dataclass(frozen=True)
class PivotAccountSection:
    """单个资产负债表科目的维度展开与小计/报表勾稽。

    小计字段（opening/increase/decrease/closing）是该科目所有组合行之和，
    包含各维度的未归行。四个 ``*_difference_minor`` 都是“报表口径 − 维度
    组合小计”（正数表示组合合计少计）；正常为 0，非 0 时由页面显式展示，
    正式出表前调用 :meth:``PivotResult.assert_balanced`` 拦截。

    期初、增加、减少、期末四列分别比较：只比较期末净额时，同一科目一借一贷
    同时丢失 321 分这类故障的净额不变，旧自检会误判通过。
    """

    account_id: int
    code: str
    name: str
    type: str
    normal_side: str
    opening_minor: int
    increase_minor: int
    decrease_minor: int
    closing_minor: int
    report_opening_minor: int
    report_increase_minor: int
    report_decrease_minor: int
    report_closing_minor: int
    rows: tuple[PivotRow, ...] = ()

    @property
    def opening_difference_minor(self) -> int:
        return self.report_opening_minor - self.opening_minor

    @property
    def increase_difference_minor(self) -> int:
        return self.report_increase_minor - self.increase_minor

    @property
    def decrease_difference_minor(self) -> int:
        return self.report_decrease_minor - self.decrease_minor

    @property
    def closing_difference_minor(self) -> int:
        return self.report_closing_minor - self.closing_minor

    @property
    def difference_minor(self) -> int:
        """期末差异别名（沿用旧调用方；等同 ``closing_difference_minor``）。"""
        return self.closing_difference_minor

    @property
    def is_balanced(self) -> bool:
        return (
            self.opening_difference_minor == 0
            and self.increase_difference_minor == 0
            and self.decrease_difference_minor == 0
            and self.closing_difference_minor == 0
            and all(row.is_balanced for row in self.rows)
        )

    @property
    def unassigned_rows(self) -> tuple[PivotRow, ...]:
        """所有勾选维度都未归的行。"""
        return tuple(row for row in self.rows if row.is_unassigned)


@dataclass(frozen=True)
class PivotResult:
    """多维透视结果；``accounts`` 按科目编码升序，列顺序见 ``dimension_columns``。"""

    ledger_id: int
    start_date: date
    end_date: date
    dimension_columns: tuple[PivotDimensionColumn, ...]
    accounts: tuple[PivotAccountSection, ...] = ()

    @property
    def dimensions(self) -> tuple[str, ...]:
        """本次实际使用的维度类型编码（固定顺序）。"""
        return tuple(column.type_code for column in self.dimension_columns)

    @property
    def sections(self) -> tuple[PivotAccountSection, ...]:
        """``accounts`` 的别名，便于按“科目 sections”遍历。"""
        return self.accounts

    @property
    def rows(self) -> tuple[PivotRow, ...]:
        return tuple(row for section in self.accounts for row in section.rows)

    @property
    def unassigned_rows(self) -> tuple[PivotRow, ...]:
        return tuple(row for row in self.rows if row.is_unassigned)

    @property
    def unbalanced_accounts(self) -> tuple[PivotAccountSection, ...]:
        return tuple(section for section in self.accounts if not section.is_balanced)

    @property
    def is_balanced(self) -> bool:
        return all(section.is_balanced for section in self.accounts)

    @property
    def difference_minor(self) -> int:
        """所有科目的期末勾稽差异之和（正常为 0）。"""
        return sum(section.difference_minor for section in self.accounts)

    def account(self, account_id: int) -> PivotAccountSection:
        for section in self.accounts:
            if section.account_id == account_id:
                return section
        raise KeyError(account_id)

    def column(self, type_code: str) -> PivotDimensionColumn:
        for column in self.dimension_columns:
            if column.type_code == type_code:
                return column
        raise KeyError(type_code)

    def assert_balanced(self) -> None:
        """维度组合合计与报表科目余额不勾稽时抛 ``ValidationError``。

        页面可以展示差异供排查；出表、导出、关账等门禁应调用本方法，遵守
        「不勾稽就不出表」的硬约束。
        """
        bad = self.unbalanced_accounts
        if not bad:
            return
        detail = "；".join(
            f"{section.code} {section.name} 期初 报表 "
            f"{section.report_opening_minor} 分 / 维度 {section.opening_minor} 分"
            f" / 差异 {section.opening_difference_minor} 分，本期增加 报表 "
            f"{section.report_increase_minor} 分 / 维度 {section.increase_minor} 分"
            f" / 差异 {section.increase_difference_minor} 分，本期减少 报表 "
            f"{section.report_decrease_minor} 分 / 维度 {section.decrease_minor} 分"
            f" / 差异 {section.decrease_difference_minor} 分，期末 报表 "
            f"{section.report_closing_minor} 分 / 维度 {section.closing_minor} 分"
            f" / 差异 {section.closing_difference_minor} 分"
            for section in bad
        )
        raise ValidationError(
            f"多维透视表与报表科目余额不勾稽：{detail}"
        )


# ---------------------------------------------------------------------------
# 维度参数解析
# ---------------------------------------------------------------------------


def resolve_dimension_columns(
    session: Session,
    ledger_id: int,
    dimensions: tuple[str, ...] | list[str],
) -> tuple[PivotDimensionColumn, ...]:
    """校验勾选维度并返回固定顺序的列定义。

    - 空集合、空白编码、非文本编码 -> ``ValidationError``；
    - 重复编码去重；
    - 不属于本账套的维度类型视为未知类型 -> ``ValidationError``；
    - 列顺序固定：project、customer、supplier，其余自定义类型按
      ``dimension_types.id`` 追加；调用方顺序不影响结果。
    """
    ledger = session.get(Ledger, ledger_id)
    if ledger is None:
        raise NotFoundError("账套不存在")
    if dimensions is None:
        raise ValidationError("至少选择一个维度")
    if isinstance(dimensions, (str, bytes)):
        raise ValidationError(
            "维度参数必须是维度类型编码的元组或列表，不能是单个字符串"
        )
    try:
        raw_codes = list(dimensions)
    except TypeError as exc:
        raise ValidationError("维度参数必须是维度类型编码的元组或列表") from exc

    requested: list[str] = []
    seen: set[str] = set()
    for code in raw_codes:
        if not isinstance(code, str):
            raise ValidationError(f"维度类型编码必须是文本：{code!r}")
        value = code.strip()
        if not value:
            raise ValidationError("维度类型编码不能为空")
        if value in seen:
            continue
        seen.add(value)
        requested.append(value)
    if not requested:
        raise ValidationError("至少选择一个维度")

    types_by_code = {
        dimension_type.code: dimension_type
        for dimension_type in list_dimension_types(session, ledger_id)
    }
    unknown = [code for code in requested if code not in types_by_code]
    if unknown:
        raise ValidationError(
            "未知维度类型：" + "、".join(unknown)
        )

    def sort_key(dimension_type: DimensionType) -> tuple[int, int]:
        if dimension_type.code in PIVOT_DIMENSION_ORDER:
            return (0, PIVOT_DIMENSION_ORDER.index(dimension_type.code))
        return (1, dimension_type.id)

    ordered = sorted(
        (types_by_code[code] for code in requested), key=sort_key
    )
    return tuple(
        PivotDimensionColumn(
            type_id=dimension_type.id,
            type_code=dimension_type.code,
            type_name=dimension_type.name,
            unassigned_label=UNASSIGNED_LABELS.get(
                dimension_type.code, f"未归{dimension_type.name}"
            ),
        )
        for dimension_type in ordered
    )


# ---------------------------------------------------------------------------
# 主入口
# ---------------------------------------------------------------------------


def pivot_balance(
    session: Session,
    ledger_id: int,
    start_date: date,
    end_date: date,
    dimensions: tuple[str, ...] | list[str] = ("project",),
) -> PivotResult:
    """取 ``[start_date, end_date]`` 的多维透视辅助余额表。

    口径详见模块 docstring。返回的每一行都按所选维度的完整组合分组，
    未归值单独成行；不修改任何数据，也不判断期间是否关账。
    """
    ledger = session.get(Ledger, ledger_id)
    if ledger is None:
        raise NotFoundError("账套不存在")
    if start_date > end_date:
        raise ValidationError("报表起始日不能晚于结束日")
    if start_date < ledger.opening_date:
        raise ValidationError("报表区间不能早于建账日")

    columns = resolve_dimension_columns(session, ledger_id, dimensions)
    accounts = list(
        session.scalars(
            select(Account)
            .where(
                Account.ledger_id == ledger_id,
                Account.type.in_(BALANCE_SHEET_TYPES),
            )
            .order_by(Account.code)
        )
    )
    if not accounts:
        return PivotResult(
            ledger_id=ledger_id,
            start_date=start_date,
            end_date=end_date,
            dimension_columns=columns,
        )

    account_ids = [account.id for account in accounts]
    items_by_id = {
        item.id: item
        for item in session.scalars(
            select(DimensionItem).where(DimensionItem.ledger_id == ledger_id)
        )
    }
    # 旧对象映射只影响 project 维度的回退；这里保留完整台账对象集合用于校验。
    valid_object_ids = set(
        session.scalars(
            select(LedgerObject.id).where(LedgerObject.ledger_id == ledger_id)
        )
    )
    item_by_object_id = {
        item.ledger_object_id: item
        for item in items_by_id.values()
        if item.ledger_object_id is not None
    }

    opening_facts = _fetch_facts(
        session, ledger, account_ids, start_date, end_date, opening=True
    )
    activity_facts = _fetch_facts(
        session, ledger, account_ids, start_date, end_date, opening=False
    )
    all_entry_ids = sorted(
        {fact.entry_id for fact in opening_facts}
        | {fact.entry_id for fact in activity_facts}
    )
    refs_by_entry = effective_entry_dimensions(
        session, ledger_id, all_entry_ids
    )
    types_by_code = {
        dimension_type.code: dimension_type
        for dimension_type in list_dimension_types(session, ledger_id)
    }
    invalid_entries = _invalid_entries(
        session,
        ledger,
        all_entry_ids,
        refs_by_entry,
        columns,
        types_by_code,
        items_by_id,
        item_by_object_id,
        valid_object_ids,
    )

    cells: dict[tuple[int, tuple[int | None, ...]], _Cell] = {}
    _accumulate(
        cells, opening_facts, columns, refs_by_entry, invalid_entries, opening=True
    )
    _accumulate(
        cells, activity_facts, columns, refs_by_entry, invalid_entries, opening=False
    )

    report_opening = _report_opening_sums(
        session, ledger, account_ids, start_date
    )
    report_activity = _report_activity_sums(
        session, ledger_id, account_ids, start_date, end_date
    )

    sections: list[PivotAccountSection] = []
    for account in accounts:
        section = _build_section(
            account,
            columns,
            items_by_id,
            cells,
            report_opening.get(account.id, (0, 0)),
            report_activity.get(account.id, (0, 0)),
        )
        if section is not None:
            sections.append(section)

    return PivotResult(
        ledger_id=ledger_id,
        start_date=start_date,
        end_date=end_date,
        dimension_columns=columns,
        accounts=tuple(sections),
    )


# ---------------------------------------------------------------------------
# 取数与分组
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Fact:
    """一条参与透视的已过账分录事实。"""

    entry_id: int
    account_id: int
    debit_minor: int
    credit_minor: int
    voucher_id: int
    voucher_number: str | None
    posting_date: date
    description: str | None


@dataclass
class _Cell:
    """科目 × 维度组合的累计容器（仅构建期使用）。"""

    opening_debit: int = 0
    opening_credit: int = 0
    activity_debit: int = 0
    activity_credit: int = 0
    vouchers: list[PivotVoucherRef] = field(default_factory=list)
    voucher_ids: set[int] = field(default_factory=set)


def _opening_window(ledger: Ledger, start_date: date):
    """期初取数窗口：start 之前累计；start 等于建账日时并入当天期初凭证。"""
    if start_date == ledger.opening_date:
        return or_(
            Voucher.posting_date < start_date,
            and_(
                Voucher.posting_date == start_date,
                Voucher.kind.in_(OPENING_KINDS),
            ),
        )
    return Voucher.posting_date < start_date


def _fetch_facts(
    session: Session,
    ledger: Ledger,
    account_ids: list[int],
    start_date: date,
    end_date: date,
    *,
    opening: bool,
) -> list[_Fact]:
    """按期初或本期窗口取已过账分录；排序保证凭证引用稳定。"""
    statement = (
        select(
            VoucherEntry.id,
            VoucherEntry.account_id,
            VoucherEntry.debit_minor,
            VoucherEntry.credit_minor,
            Voucher.id,
            Voucher.number,
            Voucher.posting_date,
            Voucher.description,
        )
        .join(Voucher, Voucher.id == VoucherEntry.voucher_id)
        .where(
            Voucher.ledger_id == ledger.id,
            Voucher.status == "posted",
            VoucherEntry.account_id.in_(account_ids),
        )
        .order_by(Voucher.posting_date, Voucher.id, VoucherEntry.line_no)
    )
    if opening:
        statement = statement.where(_opening_window(ledger, start_date))
    else:
        statement = statement.where(
            Voucher.kind.in_(ACTIVITY_KINDS),
            Voucher.posting_date >= start_date,
            Voucher.posting_date <= end_date,
        )
    return [
        _Fact(
            entry_id=int(entry_id),
            account_id=int(account_id),
            debit_minor=int(debit_minor),
            credit_minor=int(credit_minor),
            voucher_id=int(voucher_id),
            voucher_number=number,
            posting_date=posting_date,
            description=description,
        )
        for (
            entry_id,
            account_id,
            debit_minor,
            credit_minor,
            voucher_id,
            number,
            posting_date,
            description,
        ) in session.execute(statement)
    ]


def _invalid_entries(
    session: Session,
    ledger: Ledger,
    entry_ids: list[int],
    refs_by_entry: dict[int, tuple[DimensionRef, ...]],
    columns: tuple[PivotDimensionColumn, ...],
    types_by_code: dict[str, DimensionType],
    items_by_id: dict[int, DimensionItem],
    item_by_object_id: dict[int, DimensionItem],
    valid_object_ids: set[int],
) -> set[int]:
    """找出维度归属不可信的异常分录，让其金额以勾稽差异暴露而不静默归行。

    正常 posted 数据不会触发；以下异常会返回：
    - 生效维度引用了其他账套的类型/维度项，或类型与维度项不匹配；
    - 同一分录在同一勾选维度出现多个值（DB 唯一约束之外的手工数据）；
    - 新表优先路径下，维度项回指的台账对象不属于本账套；
    - 回退旧对象且勾选了 project：旧关联跨账套/对象缺失/缺少维度项映射。
    """
    if not entry_ids:
        return set()
    selected_codes = {column.type_code for column in columns}
    new_row_entries = set(
        session.scalars(
            select(EntryDimension.entry_id)
            .where(EntryDimension.entry_id.in_(entry_ids))
            .distinct()
        )
    )
    legacy_links: dict[int, tuple[int | None, int | None]] = {}
    fallback_ids = [
        entry_id for entry_id in entry_ids if entry_id not in new_row_entries
    ]
    if "project" in selected_codes and fallback_ids:
        for entry_id, object_id, object_ledger_id in session.execute(
            select(
                EntryLedgerObject.entry_id,
                LedgerObject.id,
                LedgerObject.ledger_id,
            )
            .outerjoin(
                LedgerObject, LedgerObject.id == EntryLedgerObject.object_id
            )
            .where(EntryLedgerObject.entry_id.in_(fallback_ids))
        ):
            legacy_links[int(entry_id)] = (object_id, object_ledger_id)

    invalid: set[int] = set()
    for entry_id in entry_ids:
        refs = refs_by_entry.get(entry_id, ())
        selected_refs = [
            ref for ref in refs if ref.type_code in selected_codes
        ]
        seen_types: set[str] = set()
        bad = False
        for ref in selected_refs:
            if ref.type_code in seen_types:
                bad = True
                break
            seen_types.add(ref.type_code)
            dimension_type = types_by_code.get(ref.type_code)
            item = items_by_id.get(ref.item_id)
            if (
                dimension_type is None
                or dimension_type.id != ref.type_id
                or item is None
                or item.type_id != ref.type_id
            ):
                bad = True
                break
            if (
                ref.ledger_object_id is not None
                and ref.ledger_object_id not in valid_object_ids
            ):
                bad = True
                break
        if bad:
            invalid.add(entry_id)
            continue

        if entry_id in new_row_entries:
            continue
        # 新表没有维度行时，旧对象关联只对 project 维度有归属意义。
        if "project" not in selected_codes:
            continue
        link = legacy_links.get(entry_id)
        if link is None:
            continue
        object_id, object_ledger_id = link
        if object_id is None or object_ledger_id != ledger.id:
            invalid.add(entry_id)
            continue
        mapping = item_by_object_id.get(object_id)
        if mapping is None:
            invalid.add(entry_id)
            continue
        project_ref = next(
            (ref for ref in refs if ref.type_code == "project"), None
        )
        if project_ref is None or project_ref.item_id != mapping.id:
            invalid.add(entry_id)
    return invalid


def _combo_key(
    entry_id: int,
    columns: tuple[PivotDimensionColumn, ...],
    refs_by_entry: dict[int, tuple[DimensionRef, ...]],
    invalid_entries: set[int],
) -> tuple[int | None, ...] | None:
    """把一条分录的生效维度折算成按列顺序的维度项 id 组合。"""
    if entry_id in invalid_entries:
        return None
    refs_by_type = {
        ref.type_code: ref for ref in refs_by_entry.get(entry_id, ())
    }
    return tuple(
        (
            refs_by_type[column.type_code].item_id
            if column.type_code in refs_by_type
            else None
        )
        for column in columns
    )


def _accumulate(
    cells: dict[tuple[int, tuple[int | None, ...]], _Cell],
    facts: list[_Fact],
    columns: tuple[PivotDimensionColumn, ...],
    refs_by_entry: dict[int, tuple[DimensionRef, ...]],
    invalid_entries: set[int],
    *,
    opening: bool,
) -> None:
    """把分录事实累加到 (科目, 维度组合) 单元格；凭证按单元格去重。"""
    for fact in facts:
        combo = _combo_key(
            fact.entry_id, columns, refs_by_entry, invalid_entries
        )
        if combo is None:
            continue
        cell = cells.setdefault((fact.account_id, combo), _Cell())
        if opening:
            cell.opening_debit += fact.debit_minor
            cell.opening_credit += fact.credit_minor
            continue
        cell.activity_debit += fact.debit_minor
        cell.activity_credit += fact.credit_minor
        if fact.voucher_id not in cell.voucher_ids:
            cell.voucher_ids.add(fact.voucher_id)
            cell.vouchers.append(
                PivotVoucherRef(
                    voucher_id=fact.voucher_id,
                    number=fact.voucher_number,
                    posting_date=fact.posting_date,
                    description=fact.description,
                )
            )


# ---------------------------------------------------------------------------
# 报表口径复算
# ---------------------------------------------------------------------------


def _normal_balance(account: Account, debit_minor: int, credit_minor: int) -> int:
    """按科目正常余额方向折算有符号金额：正常方向为正。"""
    if account.normal_side == "debit":
        return debit_minor - credit_minor
    return credit_minor - debit_minor


def _split_direction(
    account: Account, debit_minor: int, credit_minor: int
) -> tuple[int, int]:
    """按正常余额方向拆分本期增加、本期减少。"""
    if account.normal_side == "debit":
        return debit_minor, credit_minor
    return credit_minor, debit_minor


def _report_opening_sums(
    session: Session,
    ledger: Ledger,
    account_ids: list[int],
    start_date: date,
) -> dict[int, tuple[int, int]]:
    """报表口径期初：不做维度展开的 (科目, 借, 贷) 汇总。"""
    statement = (
        select(
            VoucherEntry.account_id,
            func.sum(VoucherEntry.debit_minor),
            func.sum(VoucherEntry.credit_minor),
        )
        .join(Voucher, Voucher.id == VoucherEntry.voucher_id)
        .where(
            Voucher.ledger_id == ledger.id,
            Voucher.status == "posted",
            VoucherEntry.account_id.in_(account_ids),
            _opening_window(ledger, start_date),
        )
        .group_by(VoucherEntry.account_id)
    )
    return {
        int(account_id): (int(debit or 0), int(credit or 0))
        for account_id, debit, credit in session.execute(statement)
    }


def _report_activity_sums(
    session: Session,
    ledger_id: int,
    account_ids: list[int],
    start_date: date,
    end_date: date,
) -> dict[int, tuple[int, int]]:
    """报表口径本期发生额：不做维度展开的 (科目, 借, 贷) 汇总。"""
    statement = (
        select(
            VoucherEntry.account_id,
            func.sum(VoucherEntry.debit_minor),
            func.sum(VoucherEntry.credit_minor),
        )
        .join(Voucher, Voucher.id == VoucherEntry.voucher_id)
        .where(
            Voucher.ledger_id == ledger_id,
            Voucher.status == "posted",
            Voucher.kind.in_(ACTIVITY_KINDS),
            Voucher.posting_date >= start_date,
            Voucher.posting_date <= end_date,
            VoucherEntry.account_id.in_(account_ids),
        )
        .group_by(VoucherEntry.account_id)
    )
    return {
        int(account_id): (int(debit or 0), int(credit or 0))
        for account_id, debit, credit in session.execute(statement)
    }


# ---------------------------------------------------------------------------
# 行/科目构造
# ---------------------------------------------------------------------------


def _dimension_value(
    column: PivotDimensionColumn,
    item_id: int | None,
    items_by_id: dict[int, DimensionItem],
) -> PivotDimensionValue:
    if item_id is None:
        return PivotDimensionValue(
            type_code=column.type_code,
            item_id=None,
            item_code=None,
            item_name=None,
            unassigned_label=column.unassigned_label,
        )
    item = items_by_id[item_id]
    return PivotDimensionValue(
        type_code=column.type_code,
        item_id=item.id,
        item_code=item.code,
        item_name=item.name,
        unassigned_label=column.unassigned_label,
    )


def _row_sort_key(row: PivotRow) -> tuple[tuple[bool, str, int], ...]:
    """未归行排最后；其余按各维度编码、id 升序，保证输出稳定。"""
    return tuple(
        (
            value.is_unassigned,
            value.item_code or "",
            value.item_id or 0,
        )
        for value in row.dimension_values
    )


def _build_section(
    account: Account,
    columns: tuple[PivotDimensionColumn, ...],
    items_by_id: dict[int, DimensionItem],
    cells: dict[tuple[int, tuple[int | None, ...]], _Cell],
    report_opening_cell: tuple[int, int],
    report_activity_cell: tuple[int, int],
) -> PivotAccountSection | None:
    rows: list[PivotRow] = []
    for key, cell in cells.items():
        if key[0] != account.id:
            continue
        opening = _normal_balance(
            account, cell.opening_debit, cell.opening_credit
        )
        increase, decrease = _split_direction(
            account, cell.activity_debit, cell.activity_credit
        )
        closing = opening + increase - decrease
        if not any((opening, increase, decrease, closing)):
            continue
        values = tuple(
            _dimension_value(column, item_id, items_by_id)
            for column, item_id in zip(columns, key[1])
        )
        rows.append(
            PivotRow(
                account_id=account.id,
                account_code=account.code,
                account_name=account.name,
                account_type=account.type,
                normal_side=account.normal_side,
                dimension_values=values,
                opening_minor=opening,
                increase_minor=increase,
                decrease_minor=decrease,
                closing_minor=closing,
                vouchers=tuple(cell.vouchers),
            )
        )

    rows.sort(key=_row_sort_key)
    opening_total = sum(row.opening_minor for row in rows)
    increase_total = sum(row.increase_minor for row in rows)
    decrease_total = sum(row.decrease_minor for row in rows)
    closing_total = sum(row.closing_minor for row in rows)
    report_opening = _normal_balance(account, *report_opening_cell)
    report_increase, report_decrease = _split_direction(
        account, *report_activity_cell
    )
    # 报表期末仍按“期初 + 正常方向净发生额”复算，与四列中的增减同源。
    report_closing = report_opening + report_increase - report_decrease

    if (
        not rows
        and report_opening == 0
        and report_closing == 0
        and report_activity_cell == (0, 0)
    ):
        return None

    return PivotAccountSection(
        account_id=account.id,
        code=account.code,
        name=account.name,
        type=account.type,
        normal_side=account.normal_side,
        opening_minor=opening_total,
        increase_minor=increase_total,
        decrease_minor=decrease_total,
        closing_minor=closing_total,
        report_opening_minor=report_opening,
        report_increase_minor=report_increase,
        report_decrease_minor=report_decrease,
        report_closing_minor=report_closing,
        rows=tuple(rows),
    )
