"""项目核算辅助余额表（只读）。

把资产负债表科目按台账对象（``LedgerObject``）展开，回答"这个项目现在还有
多少、本期动了多少"。口径与 ``app.services.queries`` 保持一致：

- 只取已记账（posted）凭证；草稿凭证一律不进入。
- 期初 = start 之前累计；start 等于建账日时，并入建账日当天的期初类凭证
  （``opening`` / ``opening_correction``）。本期发生额只含普通与冲销凭证
  （``normal`` / ``reversal``），不含期初类凭证。
- 金额按科目正常余额方向展示：资产类默认借方，负债/权益类默认贷方；
  累计折旧等贷方余额的资产抵减科目同样是贷方增加、借方减少。
  四列勾稽：``期初 + 本期增加 - 本期减少 = 期末``。
- 只列资产、负债、权益科目；损益科目不出现在本表。
- 分录与项目的关联以 ``entry_ledger_objects`` 为准。没有关联对象的分录按
  科目落入"未归项目"行，不静默丢弃；关联到其他账套对象的异常数据不冒充
  未归项目，而是通过"项目合计 ≠ 报表科目余额"的勾稽差异显式暴露。
- ``report_opening_minor`` / ``report_closing_minor`` 是同一科目按正常方向的
  报表口径余额（与资产负债表映射取数同源）。正常数据下差异为 0；
  出表或关账前可调用 ``ProjectBalanceResult.assert_balanced()`` 硬拦截。

本模块只读，不写入任何表，也不负责期间可用性判断（由 ``periods`` 提供）。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date

from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session

from ..models import (
    Account,
    EntryLedgerObject,
    Ledger,
    LedgerObject,
    Voucher,
    VoucherEntry,
)
from .errors import NotFoundError, ValidationError

#: 本表只展开资产负债表科目。
BALANCE_SHEET_TYPES = ("asset", "liability", "equity")
#: 期初类凭证：只并入期初余额，绝不计入本期发生额。
OPENING_KINDS = ("opening", "opening_correction")
#: 本期发生额允许的凭证类型。
ACTIVITY_KINDS = ("normal", "reversal")
#: 未关联台账对象的分录汇总行标签。
UNASSIGNED_LABEL = "未归项目"


@dataclass(frozen=True)
class ProjectVoucherRef:
    """项目余额行关联的一张已过账凭证。"""

    voucher_id: int
    number: str | None
    posting_date: date
    description: str | None = None


@dataclass(frozen=True)
class ProjectBalanceRow:
    """科目 × 项目一行；``object_id is None`` 表示未归项目。

    金额均为该科目正常余额方向的整数分（正数 = 正常方向余额）。
    ``vouchers`` 只含本期发生额对应的已过账凭证，期初余额的历史凭证
    请通过期初/明细查询下钻。
    """

    account_id: int
    account_code: str
    account_name: str
    account_type: str
    normal_side: str
    object_id: int | None
    object_code: str | None
    object_name: str | None
    object_type: str | None
    opening_minor: int
    increase_minor: int
    decrease_minor: int
    closing_minor: int
    vouchers: tuple[ProjectVoucherRef, ...] = ()

    @property
    def is_unassigned(self) -> bool:
        return self.object_id is None

    @property
    def project_label(self) -> str:
        """页面直接显示的项目名称；未归项目落在单独一行。"""
        if self.is_unassigned:
            return UNASSIGNED_LABEL
        if self.object_code and self.object_name:
            return f"{self.object_code} {self.object_name}"
        return self.object_name or self.object_code or ""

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


@dataclass(frozen=True)
class ProjectAccountBalance:
    """单个资产负债表科目的项目展开与小计/报表勾稽。

    小计字段（opening/increase/decrease/closing）是该科目所有项目行之和，
    包含未归项目。``difference_minor`` = 报表口径期末 − 项目小计期末
    （与 ``auxiliary.AuxCheck`` 一样“总账 − 辅助”，正数表示项目合计少计）；
    正常为 0，非 0 时由页面/智能收件箱显式展示，而不是静默丢数。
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
    report_closing_minor: int
    rows: tuple[ProjectBalanceRow, ...] = ()

    @property
    def opening_difference_minor(self) -> int:
        return self.report_opening_minor - self.opening_minor

    @property
    def difference_minor(self) -> int:
        return self.report_closing_minor - self.closing_minor

    @property
    def is_balanced(self) -> bool:
        return (
            self.opening_difference_minor == 0
            and self.difference_minor == 0
            and all(row.is_balanced for row in self.rows)
        )

    @property
    def unassigned_row(self) -> ProjectBalanceRow | None:
        for row in self.rows:
            if row.is_unassigned:
                return row
        return None

    @property
    def unassigned_closing_minor(self) -> int:
        row = self.unassigned_row
        return row.closing_minor if row is not None else 0


@dataclass(frozen=True)
class ProjectBalanceResult:
    """项目核算辅助余额表结果；``accounts`` 按科目编码升序。"""

    ledger_id: int
    start_date: date
    end_date: date
    accounts: tuple[ProjectAccountBalance, ...] = ()

    @property
    def rows(self) -> tuple[ProjectBalanceRow, ...]:
        return tuple(row for section in self.accounts for row in section.rows)

    @property
    def unassigned_rows(self) -> tuple[ProjectBalanceRow, ...]:
        return tuple(row for row in self.rows if row.is_unassigned)

    @property
    def unbalanced_accounts(self) -> tuple[ProjectAccountBalance, ...]:
        return tuple(section for section in self.accounts if not section.is_balanced)

    @property
    def is_balanced(self) -> bool:
        return all(section.is_balanced for section in self.accounts)

    @property
    def difference_minor(self) -> int:
        """所有科目的期末勾稽差异之和（正常为 0）。"""
        return sum(section.difference_minor for section in self.accounts)

    def account(self, account_id: int) -> ProjectAccountBalance:
        for section in self.accounts:
            if section.account_id == account_id:
                return section
        raise KeyError(account_id)

    def assert_balanced(self) -> None:
        """项目合计与报表科目余额不勾稽时抛 ``ValidationError``。

        页面可以展示差异供排查；出表、关账等门禁应调用本方法，遵守
        「不勾稽就不出表」的硬约束。
        """
        bad = self.unbalanced_accounts
        if not bad:
            return
        detail = "；".join(
            f"{section.code} {section.name} 报表 {section.report_closing_minor} 分 / "
            f"项目合计 {section.closing_minor} 分 / "
            f"期末差异 {section.difference_minor} 分 / "
            f"期初差异 {section.opening_difference_minor} 分"
            for section in bad
        )
        raise ValidationError(f"项目核算辅助余额表与报表科目余额不勾稽：{detail}")


def project_balance(
    session: Session,
    ledger_id: int,
    start_date: date,
    end_date: date,
) -> ProjectBalanceResult:
    """取 ``[start_date, end_date]`` 的项目核算辅助余额表。

    期初取起始日之前累计（起始日等于建账日时并入当天期初类凭证），
    本期取区间内普通与冲销凭证；期末 = 期初 + 增加 − 减少。
    只返回资产/负债/权益科目，且只返回四个金额任一非零的科目/项目行。
    """
    ledger = session.get(Ledger, ledger_id)
    if ledger is None:
        raise NotFoundError("账套不存在")
    if start_date > end_date:
        raise ValidationError("报表起始日不能晚于结束日")
    if start_date < ledger.opening_date:
        raise ValidationError("报表区间不能早于建账日")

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
        return ProjectBalanceResult(
            ledger_id=ledger_id,
            start_date=start_date,
            end_date=end_date,
        )

    account_ids = [account.id for account in accounts]
    objects = {
        item.id: item
        for item in session.scalars(
            select(LedgerObject).where(LedgerObject.ledger_id == ledger_id)
        )
    }

    opening_cells = _opening_object_cells(
        session, ledger, account_ids, start_date
    )
    activity_cells, vouchers = _activity_cells(
        session, ledger_id, account_ids, start_date, end_date
    )
    report_opening = _report_opening_sums(
        session, ledger, account_ids, start_date
    )
    report_activity = _report_activity_sums(
        session, ledger_id, account_ids, start_date, end_date
    )

    sections: list[ProjectAccountBalance] = []
    for account in accounts:
        section = _build_section(
            account,
            objects,
            opening_cells,
            activity_cells,
            vouchers,
            report_opening.get(account.id, (0, 0)),
            report_activity.get(account.id, (0, 0)),
        )
        if section is not None:
            sections.append(section)

    return ProjectBalanceResult(
        ledger_id=ledger_id,
        start_date=start_date,
        end_date=end_date,
        accounts=tuple(sections),
    )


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


def _link_belongs_to_ledger(ledger_id: int):
    """分录-对象关联必须指向本账套对象；未关联分录保留为未归项目。

    跨账套关联属于数据完整性问题：既不冒充未归项目，也不出现在本账套的
    项目行里，最终通过项目合计与报表余额的差异暴露。
    """
    return or_(
        EntryLedgerObject.entry_id.is_(None),
        LedgerObject.ledger_id == ledger_id,
    )


def _opening_window(ledger: Ledger, start_date: date):
    """期初取数窗口：起始日之前累计；起始日等于建账日时并入当天期初凭证。"""
    if start_date == ledger.opening_date:
        return or_(
            Voucher.posting_date < start_date,
            and_(
                Voucher.posting_date == start_date,
                Voucher.kind.in_(OPENING_KINDS),
            ),
        )
    return Voucher.posting_date < start_date


def _opening_object_cells(
    session: Session,
    ledger: Ledger,
    account_ids: list[int],
    start_date: date,
) -> dict[tuple[int, int | None], tuple[int, int]]:
    """期初按 (科目, 项目) 汇总借贷发生额。"""
    statement = (
        select(
            VoucherEntry.account_id,
            EntryLedgerObject.object_id,
            func.sum(VoucherEntry.debit_minor),
            func.sum(VoucherEntry.credit_minor),
        )
        .join(Voucher, Voucher.id == VoucherEntry.voucher_id)
        .outerjoin(
            EntryLedgerObject, EntryLedgerObject.entry_id == VoucherEntry.id
        )
        .outerjoin(LedgerObject, LedgerObject.id == EntryLedgerObject.object_id)
        .where(
            Voucher.ledger_id == ledger.id,
            Voucher.status == "posted",
            VoucherEntry.account_id.in_(account_ids),
            _opening_window(ledger, start_date),
            _link_belongs_to_ledger(ledger.id),
        )
        .group_by(VoucherEntry.account_id, EntryLedgerObject.object_id)
    )
    return {
        (account_id, object_id): (int(debit or 0), int(credit or 0))
        for account_id, object_id, debit, credit in session.execute(statement)
    }


def _activity_cells(
    session: Session,
    ledger_id: int,
    account_ids: list[int],
    start_date: date,
    end_date: date,
) -> tuple[
    dict[tuple[int, int | None], tuple[int, int]],
    dict[tuple[int, int | None], list[ProjectVoucherRef]],
]:
    """本期发生额按 (科目, 项目) 汇总，并收集关联凭证号。"""
    statement = (
        select(
            VoucherEntry.account_id,
            EntryLedgerObject.object_id,
            Voucher.id,
            Voucher.number,
            Voucher.posting_date,
            Voucher.description,
            VoucherEntry.debit_minor,
            VoucherEntry.credit_minor,
        )
        .join(Voucher, Voucher.id == VoucherEntry.voucher_id)
        .outerjoin(
            EntryLedgerObject, EntryLedgerObject.entry_id == VoucherEntry.id
        )
        .outerjoin(LedgerObject, LedgerObject.id == EntryLedgerObject.object_id)
        .where(
            Voucher.ledger_id == ledger_id,
            Voucher.status == "posted",
            Voucher.kind.in_(ACTIVITY_KINDS),
            Voucher.posting_date >= start_date,
            Voucher.posting_date <= end_date,
            VoucherEntry.account_id.in_(account_ids),
            _link_belongs_to_ledger(ledger_id),
        )
        .order_by(
            Voucher.posting_date, Voucher.id, VoucherEntry.line_no
        )
    )

    cells: dict[tuple[int, int | None], list[int]] = {}
    vouchers: dict[tuple[int, int | None], list[ProjectVoucherRef]] = {}
    seen_vouchers: dict[tuple[int, int | None], set[int]] = {}
    for (
        account_id,
        object_id,
        voucher_id,
        number,
        posting_date,
        description,
        debit_minor,
        credit_minor,
    ) in session.execute(statement):
        key = (int(account_id), object_id)
        cell = cells.setdefault(key, [0, 0])
        cell[0] += int(debit_minor)
        cell[1] += int(credit_minor)
        seen = seen_vouchers.setdefault(key, set())
        if voucher_id not in seen:
            seen.add(voucher_id)
            vouchers.setdefault(key, []).append(
                ProjectVoucherRef(
                    voucher_id=voucher_id,
                    number=number,
                    posting_date=posting_date,
                    description=description,
                )
            )
    return {key: (value[0], value[1]) for key, value in cells.items()}, vouchers


def _report_opening_sums(
    session: Session,
    ledger: Ledger,
    account_ids: list[int],
    start_date: date,
) -> dict[int, tuple[int, int]]:
    """报表口径期初：不做对象展开的 (科目, 借, 贷) 汇总。"""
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
        account_id: (int(debit or 0), int(credit or 0))
        for account_id, debit, credit in session.execute(statement)
    }


def _report_activity_sums(
    session: Session,
    ledger_id: int,
    account_ids: list[int],
    start_date: date,
    end_date: date,
) -> dict[int, tuple[int, int]]:
    """报表口径本期发生额：不做对象展开的 (科目, 借, 贷) 汇总。"""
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
        account_id: (int(debit or 0), int(credit or 0))
        for account_id, debit, credit in session.execute(statement)
    }


def _build_section(
    account: Account,
    objects: dict[int, LedgerObject],
    opening_cells: dict[tuple[int, int | None], tuple[int, int]],
    activity_cells: dict[tuple[int, int | None], tuple[int, int]],
    vouchers: dict[tuple[int, int | None], list[ProjectVoucherRef]],
    report_opening_cell: tuple[int, int],
    report_activity_cell: tuple[int, int],
) -> ProjectAccountBalance | None:
    keys = {
        key for key in opening_cells if key[0] == account.id
    } | {key for key in activity_cells if key[0] == account.id}

    rows: list[ProjectBalanceRow] = []
    for key in keys:
        object_id = key[1]
        opening = _normal_balance(account, *opening_cells.get(key, (0, 0)))
        increase, decrease = _split_direction(
            account, *activity_cells.get(key, (0, 0))
        )
        closing = opening + increase - decrease
        if not any((opening, increase, decrease, closing)):
            continue
        if object_id is None:
            object_code = object_name = object_type = None
        else:
            ledger_object = objects.get(object_id)
            if ledger_object is None:
                raise ValidationError(
                    f"分录关联的台账对象不存在或不属于本账套：{object_id}"
                )
            object_code = ledger_object.code
            object_name = ledger_object.name
            object_type = ledger_object.object_type
        rows.append(
            ProjectBalanceRow(
                account_id=account.id,
                account_code=account.code,
                account_name=account.name,
                account_type=account.type,
                normal_side=account.normal_side,
                object_id=object_id,
                object_code=object_code,
                object_name=object_name,
                object_type=object_type,
                opening_minor=opening,
                increase_minor=increase,
                decrease_minor=decrease,
                closing_minor=closing,
                vouchers=tuple(vouchers.get(key, ())),
            )
        )

    rows.sort(
        key=lambda row: (
            row.object_id is None,
            row.object_code or "",
            row.object_id or 0,
        )
    )

    opening_total = sum(row.opening_minor for row in rows)
    increase_total = sum(row.increase_minor for row in rows)
    decrease_total = sum(row.decrease_minor for row in rows)
    closing_total = sum(row.closing_minor for row in rows)
    report_opening = _normal_balance(account, *report_opening_cell)
    report_closing = report_opening + _normal_balance(
        account, *report_activity_cell
    )

    if (
        not rows
        and report_opening == 0
        and report_closing == 0
        and report_activity_cell == (0, 0)
    ):
        return None

    return ProjectAccountBalance(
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
        report_closing_minor=report_closing,
        rows=tuple(rows),
    )
