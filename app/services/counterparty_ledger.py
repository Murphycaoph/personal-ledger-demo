"""往来辅助账（模式 B）：按客户/供应商对象展开四类往来控制科目。

对应控制科目（一级科目编码，按科目表固定）：

- 1201 应收账款（客户）、2204 预收账款（客户）；
- 1202 预付账款（供应商）、2201 应付账款（供应商）。

口径（与 :mod:``app.services.pivot`` / ``project_balance`` 一致）：

- 只取已记账（``posted``）凭证；草稿一律不进入。
- 期初 = ``start_date`` 之前累计；``start_date`` 等于建账日时并入建账日当天
  的期初类凭证（``opening`` / ``opening_correction``）。本期发生额只含区间内
  普通与冲销凭证（``normal`` / ``reversal``），期初类凭证绝不计入本期发生额。
- 金额按科目正常余额方向展示：资产类（1201/1202）借方为正，负债类
  （2201/2204）贷方为正。四列勾稽：
  借方科目 ``期初 + 本期借方 - 本期贷方 = 期末``；
  贷方科目 ``期初 - 本期借方 + 本期贷方 = 期末``。
- 每条往来科目分录按 ``dimension_items`` 的客户/供应商维度归集到对象；
  没有对应维度（或维度项不属于本账套、类型不符、同类型出现多个值）的分录
  落入「未归对象」独立行，金额照常计入小计，不静默丢弃。
- 每个控制科目所有对象行（含未归对象）的期初/借方/贷方/期末四列合计，
  必须分别等于该控制科目同一区间的总账口径；任一处不等时通过
  ``CounterpartySection`` 的四个 ``*_difference_minor`` 显式暴露，正式出表
  前可调用 ``CounterpartyLedgerResult.assert_balanced()`` 硬拦截。
- ``open_minor`` 只统计确认分录（正常方向、非冲销凭证、且不是结算分录，
  已被区间末之前冲销的确认凭证不计未结），逐笔调用
  :func:``app.services.counterparty.open_amount`` 汇总未结金额：
  确认金额减已结算金额，按对象归集，不把不同对象的未结金额混在一起。
  为支持已关账期间回看，``open_amount`` 的当前未结金额会把 ``end_date`` 之后
  发生的结算金额加回，得到“截至区间末”的历史未结；期初历史确认分录的未结
  余额同样计入。没有对象维度的确认分录，其未结金额只能落在未归对象行的
  未结列（无法按对象核销，仅作提示，不参与总账勾稽）。
- 本模块只读，不存余额、不写任何表，也不判断期间是否关账（由
  :mod:``app.services.periods`` 提供）。

已知边界：冲销确认/结算凭证时 ``counterparty_settlements`` 只增不改（见模型
TODO），因此 ``open_minor`` 不自动抵减被冲销的确认金额；发生此类业务时以
总账四列勾稽和后续核销记录为准，后续版本再补状态化核销。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date

from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session

from ..models import (
    Account,
    CounterpartySettlement,
    DimensionItem,
    DimensionType,
    Ledger,
    Voucher,
    VoucherEntry,
)
from .counterparty import open_amount
from .dimensions import effective_entry_dimensions
from .errors import NotFoundError, ValidationError
from .project_balance import ACTIVITY_KINDS, OPENING_KINDS
from .summary import EMPTY, business_type_label, parse_summary

#: 四类往来控制科目：(一级编码, 默认名称, 往来维度类型)；顺序即页面输出顺序。
CONTROL_ACCOUNTS: tuple[tuple[str, str, str], ...] = (
    ("1201", "应收账款", "customer"),
    ("1202", "预付账款", "supplier"),
    ("2201", "应付账款", "supplier"),
    ("2204", "预收账款", "customer"),
)

#: 控制科目编码的固定顺序。
CONTROL_ACCOUNT_ORDER: tuple[str, ...] = tuple(
    code for code, _, _ in CONTROL_ACCOUNTS
)

_CONTROL_META: dict[str, tuple[str, str]] = {
    code: (name, direction) for code, name, direction in CONTROL_ACCOUNTS
}

#: 科目表缺失一级科目时的正常余额方向兜底。
_FALLBACK_NORMAL_SIDES: dict[str, str] = {
    "1201": "debit",
    "1202": "debit",
    "2201": "credit",
    "2204": "credit",
}

#: 往来维度类型的中文标签。
DIRECTION_LABELS: dict[str, str] = {"customer": "客户", "supplier": "供应商"}

#: 没有对象维度的往来分录汇总行标签；页面单独一行，不隐藏。
UNASSIGNED_LABEL = "未归对象"


# ---------------------------------------------------------------------------
# 数据模型
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CounterpartyVoucherRef:
    """往来行关联的一张已过账凭证（期初与本期贡献都保留）。

    ``in_period`` 为真表示该凭证属于本期发生额（普通/冲销凭证且日期在区间内）；
    否则是形成期初余额的历史凭证。摘要按 ``summary`` 六段解析，模板可直接
    逐段显示，避免页面重新拆分字符串。
    """

    voucher_id: int
    number: str | None
    posting_date: date
    description: str | None
    business_type: str
    counterparty: str
    item: str
    period: str
    source: str
    note: str
    debit_minor: int = 0
    credit_minor: int = 0
    in_period: bool = False

    @property
    def business_type_label(self) -> str:
        return business_type_label(self.business_type)

    @property
    def summary_segments(self) -> tuple[tuple[str, str], ...]:
        """摘要六段（业务类型、往来对象、业务事项、期间/日期、来源单号、备注）。"""
        business = self.business_type
        if business and business != EMPTY:
            business = f"{business} {business_type_label(business)}"
        return (
            ("业务类型", business),
            ("往来对象", self.counterparty),
            ("业务事项", self.item),
            ("期间/日期", self.period),
            ("来源单号", self.source),
            ("备注", self.note),
        )


@dataclass(frozen=True)
class CounterpartyRow:
    """单个往来对象（或未归对象）在某控制科目下的一行。

    金额均为整数分，按控制科目正常余额方向取值：资产借方为正、负债贷方为正。
    ``item_id is None`` 表示「未归对象」行，其金额照常参与小计与总账勾稽。
    """

    item_id: int | None
    code: str | None
    name: str | None
    type_code: str | None
    normal_side: str
    opening_minor: int
    debit_minor: int
    credit_minor: int
    closing_minor: int
    open_minor: int
    vouchers: tuple[CounterpartyVoucherRef, ...] = ()

    @property
    def is_unassigned(self) -> bool:
        return self.item_id is None

    @property
    def label(self) -> str:
        if self.is_unassigned:
            return UNASSIGNED_LABEL
        if self.code and self.name:
            return f"{self.code} {self.name}"
        return self.name or self.code or ""

    @property
    def is_balanced(self) -> bool:
        """四列自检：借方科目 期初+借−贷，贷方科目 期初−借+贷。"""
        if self.normal_side == "debit":
            return (
                self.opening_minor + self.debit_minor - self.credit_minor
                == self.closing_minor
            )
        return (
            self.opening_minor - self.debit_minor + self.credit_minor
            == self.closing_minor
        )

    @property
    def voucher_count(self) -> int:
        return len(self.vouchers)

    @property
    def voucher_numbers(self) -> tuple[str, ...]:
        return tuple(
            voucher.number
            for voucher in self.vouchers
            if voucher.number is not None
        )


@dataclass(frozen=True)
class CounterpartySection:
    """一个往来控制科目的对象展开与总账勾稽。

    ``gl_*`` 是控制科目（含其全部末级明细）在同一区间的总账口径四列；
    ``subledger_*`` 是全部对象行（含未归对象）四列合计；四个
    ``*_difference_minor`` = 总账 − 辅助合计，正常为 0。只比较期末净额会漏掉
    “一借一贷同时丢失、净额不变”的故障，所以四列分别比较。
    """

    code: str
    name: str
    direction: str
    normal_side: str
    gl_opening_minor: int
    gl_debit_minor: int
    gl_credit_minor: int
    gl_closing_minor: int
    subledger_opening_minor: int
    subledger_debit_minor: int
    subledger_credit_minor: int
    subledger_closing_minor: int
    rows: tuple[CounterpartyRow, ...] = ()
    unassigned_row: CounterpartyRow | None = None

    @property
    def direction_label(self) -> str:
        return DIRECTION_LABELS.get(self.direction, self.direction)

    @property
    def control_label(self) -> str:
        return f"{self.code} {self.name}"

    @property
    def all_rows(self) -> tuple[CounterpartyRow, ...]:
        """对象行 + 未归对象行（存在时）。"""
        if self.unassigned_row is None:
            return self.rows
        return self.rows + (self.unassigned_row,)

    @property
    def has_unassigned(self) -> bool:
        return self.unassigned_row is not None

    @property
    def gl_opening(self) -> int:
        """``gl_opening_minor`` 的短别名。"""
        return self.gl_opening_minor

    @property
    def gl_closing(self) -> int:
        """``gl_closing_minor`` 的短别名。"""
        return self.gl_closing_minor

    @property
    def opening_difference_minor(self) -> int:
        return self.gl_opening_minor - self.subledger_opening_minor

    @property
    def debit_difference_minor(self) -> int:
        return self.gl_debit_minor - self.subledger_debit_minor

    @property
    def credit_difference_minor(self) -> int:
        return self.gl_credit_minor - self.subledger_credit_minor

    @property
    def closing_difference_minor(self) -> int:
        return self.gl_closing_minor - self.subledger_closing_minor

    @property
    def difference_minor(self) -> int:
        """期末勾稽差异别名（总账 − 辅助合计）。"""
        return self.closing_difference_minor

    @property
    def open_total_minor(self) -> int:
        """全部对象未结金额合计；仅备忘，不参与总账勾稽。"""
        return sum(row.open_minor for row in self.all_rows)

    @property
    def is_balanced(self) -> bool:
        return (
            self.opening_difference_minor == 0
            and self.debit_difference_minor == 0
            and self.credit_difference_minor == 0
            and self.closing_difference_minor == 0
            and all(row.is_balanced for row in self.all_rows)
            and self.subledger_closing_minor
            == sum(row.closing_minor for row in self.all_rows)
        )

    def row(self, item_id: int) -> CounterpartyRow:
        for row in self.rows:
            if row.item_id == item_id:
                return row
        raise KeyError(item_id)


@dataclass(frozen=True)
class CounterpartyLedgerResult:
    """往来辅助账结果；``sections`` 按 1201/1202/2201/2204 固定顺序。"""

    ledger_id: int
    start_date: date
    end_date: date
    sections: tuple[CounterpartySection, ...] = ()

    @property
    def rows(self) -> tuple[CounterpartyRow, ...]:
        return tuple(row for section in self.sections for row in section.all_rows)

    @property
    def unassigned_rows(self) -> tuple[CounterpartyRow, ...]:
        return tuple(
            section.unassigned_row
            for section in self.sections
            if section.unassigned_row is not None
        )

    @property
    def unbalanced_sections(self) -> tuple[CounterpartySection, ...]:
        return tuple(
            section for section in self.sections if not section.is_balanced
        )

    @property
    def is_balanced(self) -> bool:
        return all(section.is_balanced for section in self.sections)

    @property
    def difference_minor(self) -> int:
        """全部控制科目期末勾稽差异合计（正常为 0）。"""
        return sum(section.difference_minor for section in self.sections)

    @property
    def open_total_minor(self) -> int:
        return sum(section.open_total_minor for section in self.sections)

    def section(self, code: str) -> CounterpartySection:
        for section in self.sections:
            if section.code == code:
                return section
        raise KeyError(code)

    def assert_balanced(self) -> None:
        """辅助合计与控制科目总账余额不勾稽时抛 ``ValidationError``。

        页面可以展示差异供排查；出表、导出、关账等门禁应调用本方法，遵守
        「不勾稽就不出表」的硬约束。
        """
        bad = self.unbalanced_sections
        if not bad:
            return
        detail = "；".join(
            f"{section.control_label}（{section.direction_label}）"
            f"期初 总账 {section.gl_opening_minor} 分 / 辅助 "
            f"{section.subledger_opening_minor} 分 / 差异 "
            f"{section.opening_difference_minor} 分，"
            f"本期借方 总账 {section.gl_debit_minor} 分 / 辅助 "
            f"{section.subledger_debit_minor} 分 / 差异 "
            f"{section.debit_difference_minor} 分，"
            f"本期贷方 总账 {section.gl_credit_minor} 分 / 辅助 "
            f"{section.subledger_credit_minor} 分 / 差异 "
            f"{section.credit_difference_minor} 分，"
            f"期末 总账 {section.gl_closing_minor} 分 / 辅助 "
            f"{section.subledger_closing_minor} 分 / 差异 "
            f"{section.closing_difference_minor} 分"
            for section in bad
        )
        raise ValidationError(f"往来辅助账与控制科目总账余额不勾稽：{detail}")


# ---------------------------------------------------------------------------
# 取数辅助
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Fact:
    """一条参与往来辅助账的已过账分录事实。"""

    entry_id: int
    account_id: int
    debit_minor: int
    credit_minor: int
    voucher_id: int
    voucher_number: str | None
    posting_date: date
    description: str | None
    kind: str
    in_period: bool


@dataclass
class _Cell:
    """控制科目 × 对象的累计容器（仅构建期使用）。"""

    opening_debit: int = 0
    opening_credit: int = 0
    debit: int = 0
    credit: int = 0
    open_minor: int = 0
    vouchers: dict[int, "_VoucherAcc"] = field(default_factory=dict)

    def add(self, fact: "_Fact") -> None:
        if fact.in_period:
            self.debit += fact.debit_minor
            self.credit += fact.credit_minor
        else:
            self.opening_debit += fact.debit_minor
            self.opening_credit += fact.credit_minor
        accumulator = self.vouchers.get(fact.voucher_id)
        if accumulator is None:
            accumulator = _VoucherAcc(
                voucher_id=fact.voucher_id,
                number=fact.voucher_number,
                posting_date=fact.posting_date,
                description=fact.description,
            )
            self.vouchers[fact.voucher_id] = accumulator
        accumulator.debit_minor += fact.debit_minor
        accumulator.credit_minor += fact.credit_minor
        accumulator.in_period = accumulator.in_period or fact.in_period


@dataclass
class _VoucherAcc:
    """同一对象行内一张凭证的累计金额（一行凭证可能拆多条分录）。"""

    voucher_id: int
    number: str | None
    posting_date: date
    description: str | None
    debit_minor: int = 0
    credit_minor: int = 0
    in_period: bool = False


def _require_ledger(session: Session, ledger_id: int) -> Ledger:
    ledger = session.get(Ledger, ledger_id)
    if ledger is None:
        raise NotFoundError("账套不存在")
    return ledger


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
) -> list[_Fact]:
    """取期初 + 本期窗口内的已过账分录；排序保证凭证引用稳定。"""
    activity_window = and_(
        Voucher.kind.in_(ACTIVITY_KINDS),
        Voucher.posting_date >= start_date,
        Voucher.posting_date <= end_date,
    )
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
            Voucher.kind,
        )
        .join(Voucher, Voucher.id == VoucherEntry.voucher_id)
        .where(
            Voucher.ledger_id == ledger.id,
            Voucher.status == "posted",
            VoucherEntry.account_id.in_(account_ids),
            or_(_opening_window(ledger, start_date), activity_window),
        )
        .order_by(Voucher.posting_date, Voucher.id, VoucherEntry.line_no)
    )
    facts: list[_Fact] = []
    for (
        entry_id,
        account_id,
        debit_minor,
        credit_minor,
        voucher_id,
        number,
        posting_date,
        description,
        kind,
    ) in session.execute(statement):
        in_period = (
            kind in ACTIVITY_KINDS and start_date <= posting_date <= end_date
        )
        facts.append(
            _Fact(
                entry_id=int(entry_id),
                account_id=int(account_id),
                debit_minor=int(debit_minor),
                credit_minor=int(credit_minor),
                voucher_id=int(voucher_id),
                voucher_number=number,
                posting_date=posting_date,
                description=description,
                kind=kind,
                in_period=in_period,
            )
        )
    return facts


def _gl_cells(
    session: Session,
    ledger: Ledger,
    account_ids: list[int],
    prefix_by_account: dict[int, str],
    start_date: date,
    end_date: date,
) -> dict[str, _Cell]:
    """控制科目的独立总账四列，不经过对象维度事实查询。

    与辅助账行使用同一取数窗口，但只按科目聚合；任何维度侧漏行都会让
    辅助合计小于这里，由 assert_balanced 暴露，避免两边同源导致“假平”。
    """
    activity_window = and_(
        Voucher.kind.in_(ACTIVITY_KINDS),
        Voucher.posting_date >= start_date,
        Voucher.posting_date <= end_date,
    )
    statement = (
        select(
            VoucherEntry.account_id,
            VoucherEntry.debit_minor,
            VoucherEntry.credit_minor,
            Voucher.kind,
            Voucher.posting_date,
        )
        .join(Voucher, Voucher.id == VoucherEntry.voucher_id)
        .where(
            Voucher.ledger_id == ledger.id,
            Voucher.status == "posted",
            VoucherEntry.account_id.in_(account_ids),
            or_(_opening_window(ledger, start_date), activity_window),
        )
    )
    cells: dict[str, _Cell] = {}
    for account_id, debit_minor, credit_minor, kind, posting_date in session.execute(
        statement
    ):
        prefix = prefix_by_account[account_id]
        cell = cells.setdefault(prefix, _Cell())
        is_opening = posting_date < start_date or (
            posting_date == start_date
            and kind in OPENING_KINDS
            and start_date == ledger.opening_date
        )
        if is_opening:
            cell.opening_debit += debit_minor
            cell.opening_credit += credit_minor
        elif kind in ACTIVITY_KINDS:
            cell.debit += debit_minor
            cell.credit += credit_minor
    return cells


def _normal_amount(normal_side: str, debit_minor: int, credit_minor: int) -> int:
    """按科目正常余额方向折算有符号金额：正常方向为正。"""
    if normal_side == "debit":
        return debit_minor - credit_minor
    return credit_minor - debit_minor


def _counterparty_key(
    entry_id: int,
    refs_by_entry,
    expected_type: str,
    items: dict[int, DimensionItem],
    type_codes: dict[int, str],
) -> int | None:
    """把一条分录折算到对象维度项 id；无法唯一归属时返回 None（未归对象）。"""
    candidates: set[int] = set()
    for ref in refs_by_entry.get(entry_id, ()):
        if ref.type_code != expected_type:
            continue
        item = items.get(ref.item_id)
        if item is None:
            continue
        if type_codes.get(item.type_id) != expected_type:
            continue
        candidates.add(item.id)
    if len(candidates) == 1:
        return next(iter(candidates))
    return None


def _is_confirmation_entry(
    fact: _Fact, normal_side: str, reversed_vouchers: set[int]
) -> bool:
    """确认分录：正常方向、非冲销凭证、且未被区间末之前冲销。

    结算分录通常在往来科目的相反方向，天然排除；冲销凭证本身也不当确认分录，
    避免把“冲销一张结算”误算成新的未结。
    """
    if fact.kind == "reversal":
        return False
    if fact.voucher_id in reversed_vouchers:
        return False
    if normal_side == "debit":
        return fact.debit_minor > 0 and fact.credit_minor == 0
    return fact.credit_minor > 0 and fact.debit_minor == 0


def _reversed_vouchers(
    session: Session, ledger_id: int, end_date: date
) -> set[int]:
    """区间末之前已冲销的原凭证 id 集合；之后的冲销不影响历史未结。"""
    values = session.scalars(
        select(Voucher.reversal_of_id).where(
            Voucher.ledger_id == ledger_id,
            Voucher.status == "posted",
            Voucher.kind == "reversal",
            Voucher.reversal_of_id.is_not(None),
            Voucher.posting_date <= end_date,
        )
    )
    return {int(value) for value in values if value is not None}


def _future_settled_amounts(
    session: Session, ledger_id: int, end_date: date
) -> dict[int, int]:
    """区间末之后才发生的结算金额，按确认分录汇总。

    ``counterparty.open_amount`` 返回的是“当前”未结（减去全部核销行）；
    回看已关账期间时，把区间末之后的结算金额加回，得到截至 ``end_date``
    的历史未结。结算日期取结算凭证的记账日，与核销行的业务日期一致。
    """
    rows = session.execute(
        select(
            CounterpartySettlement.confirmation_entry_id,
            func.sum(CounterpartySettlement.amount_minor),
        )
        .join(
            Voucher,
            Voucher.id == CounterpartySettlement.settlement_voucher_id,
        )
        .where(
            CounterpartySettlement.ledger_id == ledger_id,
            Voucher.posting_date > end_date,
        )
        .group_by(CounterpartySettlement.confirmation_entry_id)
    )
    return {
        int(confirmation_entry_id): int(total or 0)
        for confirmation_entry_id, total in rows
    }


def _voucher_refs(cell: _Cell) -> tuple[CounterpartyVoucherRef, ...]:
    refs: list[CounterpartyVoucherRef] = []
    accumulators = sorted(
        cell.vouchers.values(),
        key=lambda acc: (acc.posting_date, acc.voucher_id),
    )
    for accumulator in accumulators:
        parts = parse_summary(accumulator.description or "")
        refs.append(
            CounterpartyVoucherRef(
                voucher_id=accumulator.voucher_id,
                number=accumulator.number,
                posting_date=accumulator.posting_date,
                description=accumulator.description,
                business_type=parts.business_type,
                counterparty=parts.counterparty,
                item=parts.item,
                period=parts.period,
                source=parts.source,
                note=parts.note,
                debit_minor=accumulator.debit_minor,
                credit_minor=accumulator.credit_minor,
                in_period=accumulator.in_period,
            )
        )
    return tuple(refs)


def _build_row(
    cell: _Cell,
    *,
    item: DimensionItem | None,
    expected_type: str,
    normal_side: str,
) -> CounterpartyRow:
    opening = _normal_amount(
        normal_side, cell.opening_debit, cell.opening_credit
    )
    closing = _normal_amount(
        normal_side,
        cell.opening_debit + cell.debit,
        cell.opening_credit + cell.credit,
    )
    return CounterpartyRow(
        item_id=item.id if item is not None else None,
        code=item.code if item is not None else None,
        name=item.name if item is not None else None,
        type_code=expected_type,
        normal_side=normal_side,
        opening_minor=opening,
        debit_minor=cell.debit,
        credit_minor=cell.credit,
        closing_minor=closing,
        open_minor=cell.open_minor,
        vouchers=_voucher_refs(cell),
    )


# ---------------------------------------------------------------------------
# 主入口
# ---------------------------------------------------------------------------


def counterparty_ledger(
    session: Session,
    ledger_id: int,
    start_date: date,
    end_date: date,
) -> CounterpartyLedgerResult:
    """取 ``[start_date, end_date]`` 的往来辅助账。

    返回四类控制科目的对象明细、未归对象行、总账四列与勾稽差异；
    口径详见模块 docstring。只读，不写数据库。
    """
    ledger = _require_ledger(session, ledger_id)
    if start_date > end_date:
        raise ValidationError("报表起始日不能晚于结束日")
    if start_date < ledger.opening_date:
        raise ValidationError("报表区间不能早于建账日")

    accounts = list(
        session.scalars(
            select(Account)
            .where(Account.ledger_id == ledger_id)
            .order_by(Account.code)
        )
    )
    prefix_by_account: dict[int, str] = {}
    accounts_by_prefix: dict[str, list[Account]] = {}
    for account in accounts:
        prefix = (account.code or "")[:4]
        if prefix not in _CONTROL_META:
            continue
        prefix_by_account[account.id] = prefix
        accounts_by_prefix.setdefault(prefix, []).append(account)

    if not prefix_by_account:
        return CounterpartyLedgerResult(
            ledger_id=ledger_id,
            start_date=start_date,
            end_date=end_date,
        )

    normal_side_by_prefix: dict[str, str] = {}
    name_by_prefix: dict[str, str] = {}
    for code, fallback_name, _direction in CONTROL_ACCOUNTS:
        level_one = next(
            (
                account
                for account in accounts_by_prefix.get(code, ())
                if account.code == code
            ),
            None,
        )
        normal_side_by_prefix[code] = (
            level_one.normal_side
            if level_one is not None
            else _FALLBACK_NORMAL_SIDES[code]
        )
        name_by_prefix[code] = (
            level_one.name if level_one is not None else fallback_name
        )

    account_ids = sorted(prefix_by_account)
    facts = _fetch_facts(session, ledger, account_ids, start_date, end_date)
    # 总账侧独立取数：即使事实查询漏行，也能与小计对比出差异。
    gl_cells = _gl_cells(
        session,
        ledger,
        account_ids,
        prefix_by_account,
        start_date,
        end_date,
    )

    items = {
        item.id: item
        for item in session.scalars(
            select(DimensionItem).where(DimensionItem.ledger_id == ledger_id)
        )
    }
    type_codes = {
        dimension_type.id: dimension_type.code
        for dimension_type in session.scalars(
            select(DimensionType).where(DimensionType.ledger_id == ledger_id)
        )
    }
    refs_by_entry = effective_entry_dimensions(
        session, ledger_id, [fact.entry_id for fact in facts]
    )
    reversed_vouchers = _reversed_vouchers(session, ledger_id, end_date)

    cells: dict[str, dict[int | None, _Cell]] = {}
    for fact in facts:
        prefix = prefix_by_account[fact.account_id]
        normal_side = normal_side_by_prefix[prefix]
        direction = _CONTROL_META[prefix][1]
        key = _counterparty_key(
            fact.entry_id, refs_by_entry, direction, items, type_codes
        )
        cell = cells.setdefault(prefix, {}).setdefault(key, _Cell())
        cell.add(fact)
        if _is_confirmation_entry(fact, normal_side, reversed_vouchers):
            # 未结金额按区间末计算：区间末之后的结算加回，区间末前已冲销
            # 的结算排除，保证历史口径与重结算一致。
            cell.open_minor += open_amount(
                session, fact.entry_id, as_of=end_date
            )

    sections: list[CounterpartySection] = []
    for code, _fallback_name, direction in CONTROL_ACCOUNTS:
        section_cells = cells.get(code) or {}
        gl_cell = gl_cells.get(code, _Cell())
        if not section_cells and not any(
            (
                gl_cell.opening_debit,
                gl_cell.opening_credit,
                gl_cell.debit,
                gl_cell.credit,
            )
        ):
            continue
        normal_side = normal_side_by_prefix[code]
        rows: list[CounterpartyRow] = []
        unassigned_row: CounterpartyRow | None = None
        for key, cell in section_cells.items():
            item = items.get(key) if key is not None else None
            row = _build_row(
                cell,
                item=item,
                expected_type=direction,
                normal_side=normal_side,
            )
            if key is None:
                unassigned_row = row
            else:
                rows.append(row)
        rows.sort(key=lambda row: (row.code or "", row.item_id or 0))

        all_rows = tuple(rows) + (
            (unassigned_row,) if unassigned_row is not None else ()
        )
        sections.append(
            CounterpartySection(
                code=code,
                name=name_by_prefix[code],
                direction=direction,
                normal_side=normal_side,
                gl_opening_minor=_normal_amount(
                    normal_side, gl_cell.opening_debit, gl_cell.opening_credit
                ),
                gl_debit_minor=gl_cell.debit,
                gl_credit_minor=gl_cell.credit,
                gl_closing_minor=_normal_amount(
                    normal_side,
                    gl_cell.opening_debit + gl_cell.debit,
                    gl_cell.opening_credit + gl_cell.credit,
                ),
                subledger_opening_minor=sum(
                    row.opening_minor for row in all_rows
                ),
                subledger_debit_minor=sum(row.debit_minor for row in all_rows),
                subledger_credit_minor=sum(
                    row.credit_minor for row in all_rows
                ),
                subledger_closing_minor=sum(
                    row.closing_minor for row in all_rows
                ),
                rows=tuple(rows),
                unassigned_row=unassigned_row,
            )
        )

    return CounterpartyLedgerResult(
        ledger_id=ledger_id,
        start_date=start_date,
        end_date=end_date,
        sections=tuple(sections),
    )
