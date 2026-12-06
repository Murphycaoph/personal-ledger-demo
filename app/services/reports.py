"""四张报表的取数服务。

本子批（M2b）：资产负债表、个人利润表。
- 只读已记账凭证；金额整数分。
- 科目金额按"正常方向余额"计算：资产/费用为借−贷，负债/权益/收入为贷−借；
  再乘以映射的 ``sign``（累计折旧等抵减项为 −1）。
- 映射不完整时拒绝出表，不静默丢数。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..models import (
    Account,
    CashflowAllocation,
    CashflowItem,
    EntryLedgerObject,
    Ledger,
    LedgerObject,
    Voucher,
    VoucherEntry,
)
from .errors import NotFoundError, ValidationError
from .mapping import (
    resolve_version_for_report,
    validate_version,
    version_mappings,
)
from .report_layout import BASIC, CALCULATED, row_def, rows_for

OPENING_KINDS = ("opening", "opening_correction")
ACTIVITY_KINDS = ("normal", "reversal")

BS_AGGREGATES: dict[str, tuple[str, ...]] = {
    "A90": tuple(f"A{i:02d}" for i in range(1, 14)),
    "L90": tuple(f"L{i:02d}" for i in range(1, 11)),
    "E90": ("E01", "E02", "E03", "E04", "E05", "E06"),
    "Z99": ("E90", "L90"),
}
PL_AGGREGATES: dict[str, tuple[str, ...]] = {
    "R90": tuple(f"R{i:02d}" for i in range(1, 9)),
    "X90": tuple(f"X{i:02d}" for i in range(1, 25)),
}


@dataclass(frozen=True)
class ReportRowResult:
    code: str
    label: str
    kind: str
    level: int
    parent: str | None
    amount_minor: int
    #: 参与本行的科目，供下钻使用（汇总行/计算行为空）
    account_ids: tuple[int, ...] = ()


@dataclass(frozen=True)
class ReportResult:
    section: str
    start_date: date | None
    end_date: date
    mapping_version_id: int
    rows: tuple[ReportRowResult, ...]

    def row(self, code: str) -> ReportRowResult:
        for item in self.rows:
            if item.code == code:
                return item
        raise KeyError(code)

    def amount(self, code: str) -> int:
        return self.row(code).amount_minor


@dataclass(frozen=True)
class CashFlowResult(ReportResult):
    """现金流量表结果：额外带待分类笔数。"""

    unclassified_count: int = 0


def balance_sheet(session: Session, ledger_id: int, as_of: date) -> ReportResult:
    """截至 ``as_of``（含）的资产负债表。"""
    ledger = _require_ledger(session, ledger_id)
    if as_of < ledger.opening_date:
        raise ValidationError("报表日期不能早于建账日")
    version = _require_version(session, ledger_id, as_of)
    mappings = [
        mapping
        for mapping in version_mappings(session, version)
        if mapping.report == "balance_sheet"
    ]

    balances = _normal_balances(session, ledger_id, end=as_of)
    amounts: dict[str, int] = {}
    account_ids: dict[str, list[int]] = {}
    for mapping in mappings:
        amount = balances.get(mapping.account_id, 0) * mapping.sign
        if amount == 0:
            continue
        amounts[mapping.row_code] = amounts.get(mapping.row_code, 0) + amount
        account_ids.setdefault(mapping.row_code, []).append(mapping.account_id)

    prior_year_income = 0
    if as_of.year > ledger.opening_date.year:
        prior_year_income = cumulative_net_income(
            session, ledger_id, ledger.opening_date, date(as_of.year - 1, 12, 31)
        )
    current_year_start = max(ledger.opening_date, date(as_of.year, 1, 1))
    current_year_income = (
        cumulative_net_income(session, ledger_id, current_year_start, as_of)
        if current_year_start <= as_of
        else 0
    )
    amounts["E04"] = prior_year_income
    # 3101 的账面余额包含历年结转。E06 只列本年，既往净收益已进 E04。
    if as_of.year > ledger.opening_date.year:
        amounts["E06"] = sum(
            line.signed_minor
            for line in _profit_closing_lines(session, ledger_id, current_year_start, as_of)
        )
    amounts["E05"] = current_year_income - amounts.get("E06", 0)

    for code, members in BS_AGGREGATES.items():
        amounts[code] = sum(amounts.get(member, 0) for member in members)

    if amounts["A90"] != amounts["L90"] + amounts["E90"]:
        raise ValidationError(
            "资产负债表不平衡："
            f"资产 {amounts['A90']} 分，负债 {amounts['L90']} 分，"
            f"净资产 {amounts['E90']} 分"
        )

    rows = _assemble("balance_sheet", amounts, account_ids)
    return ReportResult(
        section="balance_sheet",
        start_date=None,
        end_date=as_of,
        mapping_version_id=version.id,
        rows=rows,
    )


def income_statement(
    session: Session,
    ledger_id: int,
    start: date,
    end: date,
    *,
    cumulative: bool = False,
) -> ReportResult:
    """个人利润表。``cumulative=True`` 时为本年累计（起点不早于建账日）。"""
    ledger = _require_ledger(session, ledger_id)
    if start > end:
        raise ValidationError("报表起始日不能晚于结束日")
    if start < ledger.opening_date:
        raise ValidationError("报表区间不能早于建账日")
    if cumulative:
        start = max(ledger.opening_date, date(end.year, 1, 1))

    version = _require_version(session, ledger_id, end)
    mappings = [
        mapping
        for mapping in version_mappings(session, version)
        if mapping.report == "income_statement"
    ]

    balances = _normal_balances(
        session,
        ledger_id,
        start=start,
        end=end,
        kinds=ACTIVITY_KINDS,
        exclude_closing=True,
    )
    amounts: dict[str, int] = {}
    account_ids: dict[str, list[int]] = {}
    for mapping in mappings:
        amount = balances.get(mapping.account_id, 0) * mapping.sign
        if amount == 0:
            continue
        amounts[mapping.row_code] = amounts.get(mapping.row_code, 0) + amount
        account_ids.setdefault(mapping.row_code, []).append(mapping.account_id)

    for code, members in PL_AGGREGATES.items():
        amounts[code] = sum(amounts.get(member, 0) for member in members)
    amounts["N01"] = amounts["R90"] - amounts["X90"]

    rows = _assemble("income_statement", amounts, account_ids)
    return ReportResult(
        section="income_statement",
        start_date=start,
        end_date=end,
        mapping_version_id=version.id,
        rows=rows,
    )


def cumulative_net_income(
    session: Session, ledger_id: int, start: date, end: date
) -> int:
    """区间净收益（收入−费用），用于净资产计算行。"""
    if start > end:
        return 0
    accounts = _accounts(session, ledger_id)
    sums = _raw_sums(
        session,
        ledger_id,
        start=start,
        end=end,
        kinds=ACTIVITY_KINDS,
        exclude_closing=True,
    )
    income = 0
    expense = 0
    for account_id, (debit, credit) in sums.items():
        account = accounts.get(account_id)
        if account is None:
            continue
        if account.type == "income":
            income += credit - debit
        elif account.type == "expense":
            expense += debit - credit
    return income - expense


def _require_ledger(session: Session, ledger_id: int) -> Ledger:
    ledger = session.get(Ledger, ledger_id)
    if ledger is None:
        raise NotFoundError("账套不存在")
    return ledger


def _require_version(session: Session, ledger_id: int, as_of: date):
    version = resolve_version_for_report(session, ledger_id, as_of)
    errors = validate_version(session, version)
    if errors:
        raise ValidationError(
            "报表映射不完整，拒绝出表：" + "；".join(errors[:3])
        )
    return version


def _accounts(session: Session, ledger_id: int) -> dict[int, Account]:
    return {
        account.id: account
        for account in session.scalars(
            select(Account).where(Account.ledger_id == ledger_id)
        )
    }


def _raw_sums(
    session: Session,
    ledger_id: int,
    *,
    start: date | None = None,
    end: date | None = None,
    before: date | None = None,
    on: date | None = None,
    kinds: tuple[str, ...] | None = None,
    exclude_closing: bool = False,
) -> dict[int, tuple[int, int]]:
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
        )
        .group_by(VoucherEntry.account_id)
    )
    if exclude_closing:
        statement = statement.where(Voucher.is_closing.is_(False))
    if start is not None:
        statement = statement.where(Voucher.posting_date >= start)
    if end is not None:
        statement = statement.where(Voucher.posting_date <= end)
    if before is not None:
        statement = statement.where(Voucher.posting_date < before)
    if on is not None:
        statement = statement.where(Voucher.posting_date == on)
    if kinds is not None:
        statement = statement.where(Voucher.kind.in_(kinds))
    return {
        account_id: (int(debit or 0), int(credit or 0))
        for account_id, debit, credit in session.execute(statement)
    }


def _normal_balances(
    session: Session,
    ledger_id: int,
    *,
    start: date | None = None,
    end: date | None = None,
    kinds: tuple[str, ...] | None = None,
    exclude_closing: bool = False,
) -> dict[int, int]:
    """按科目正常方向计算余额：借类借−贷，贷类贷−借。"""
    accounts = _accounts(session, ledger_id)
    result: dict[int, int] = {}
    for account_id, (debit, credit) in _raw_sums(
        session,
        ledger_id,
        start=start,
        end=end,
        kinds=kinds,
        exclude_closing=exclude_closing,
    ).items():
        account = accounts.get(account_id)
        if account is None:
            continue
        if account.normal_side == "debit":
            result[account_id] = debit - credit
        else:
            result[account_id] = credit - debit
    return result


def _assemble(
    section: str,
    amounts: dict[str, int],
    account_ids: dict[str, list[int]],
) -> tuple[ReportRowResult, ...]:
    rows: list[ReportRowResult] = []
    for row in rows_for(section):
        ids = tuple(account_ids.get(row.code, ())) if row.kind != CALCULATED else ()
        rows.append(
            ReportRowResult(
                code=row.code,
                label=row.label,
                kind=row.kind,
                level=row.level,
                parent=row.parent,
                amount_minor=amounts.get(row.code, 0),
                account_ids=ids,
            )
        )
    return tuple(rows)


def net_assets_change(
    session: Session, ledger_id: int, start: date, end: date
) -> ReportResult:
    """净资产变动表：期初 + 净收益 + 估值调整 + 直接调整 = 期末。"""
    ledger = _require_ledger(session, ledger_id)
    if start > end:
        raise ValidationError("报表起始日不能晚于结束日")
    if start < ledger.opening_date:
        raise ValidationError("报表区间不能早于建账日")

    opening = _net_assets(session, ledger_id, before=start)
    if start == ledger.opening_date:
        opening += _net_assets(
            session, ledger_id, on=start, kinds=OPENING_KINDS
        )
    net_income = cumulative_net_income(session, ledger_id, start, end)
    valuation = _equity_movement(session, ledger_id, start, end, "3201")
    direct = _equity_movement(session, ledger_id, start, end, "3901")
    closing = opening + net_income + valuation + direct

    sheet = balance_sheet(session, ledger_id, end)
    if closing != sheet.amount("E90"):
        raise ValidationError(
            "净资产变动表与资产负债表不勾稽："
            f"变动表 {closing} 分，资产负债表 {sheet.amount('E90')} 分"
        )

    amounts = {
        "N01": opening,
        "N02": net_income,
        "N03": valuation,
        "N04": direct,
        "N05": closing,
    }
    return ReportResult(
        section="net_assets",
        start_date=start,
        end_date=end,
        mapping_version_id=sheet.mapping_version_id,
        rows=_assemble("net_assets", amounts, {}),
    )


@dataclass(frozen=True)
class DrilldownLine:
    entry_id: int
    voucher_id: int
    number: str | None
    kind: str
    posting_date: date
    line_no: int
    account_code: str
    account_name: str
    debit_minor: int
    credit_minor: int
    memo: str | None
    object_code: str | None
    #: 报表口径金额（已乘 sign），行合计等于报表行金额
    signed_minor: int


@dataclass(frozen=True)
class DrilldownResult:
    section: str
    row_code: str
    start_date: date | None
    end_date: date
    version_id: int
    lines: tuple[DrilldownLine, ...]
    total_minor: int


def _drill_line(entry, voucher, account, object_code, signed) -> DrilldownLine:
    return DrilldownLine(
        entry_id=entry.id,
        voucher_id=voucher.id,
        number=voucher.number,
        kind=voucher.kind,
        posting_date=voucher.posting_date,
        line_no=entry.line_no,
        account_code=account.code,
        account_name=account.name,
        debit_minor=entry.debit_minor,
        credit_minor=entry.credit_minor,
        memo=entry.memo,
        object_code=object_code,
        signed_minor=signed,
    )


def _query_lines(
    session: Session,
    ledger_id: int,
    account_signs: dict[int, int],
    *,
    start: date | None = None,
    end: date | None = None,
    on: date | None = None,
    kinds: tuple[str, ...] | None = None,
    use_normal: bool = True,
    include_closing: bool = False,
) -> list[DrilldownLine]:
    if not account_signs:
        return []
    statement = (
        select(VoucherEntry, Voucher, Account, LedgerObject.code)
        .join(Voucher, Voucher.id == VoucherEntry.voucher_id)
        .join(Account, Account.id == VoucherEntry.account_id)
        .outerjoin(
            EntryLedgerObject, EntryLedgerObject.entry_id == VoucherEntry.id
        )
        .outerjoin(LedgerObject, LedgerObject.id == EntryLedgerObject.object_id)
        .where(
            Voucher.ledger_id == ledger_id,
            Voucher.status == "posted",
            VoucherEntry.account_id.in_(list(account_signs)),
        )
        .order_by(Voucher.posting_date, Voucher.id, VoucherEntry.line_no)
    )
    if not include_closing:
        statement = statement.where(Voucher.is_closing.is_(False))
    if start is not None:
        statement = statement.where(Voucher.posting_date >= start)
    if end is not None:
        statement = statement.where(Voucher.posting_date <= end)
    if on is not None:
        statement = statement.where(Voucher.posting_date == on)
    if kinds is not None:
        statement = statement.where(Voucher.kind.in_(kinds))

    lines: list[DrilldownLine] = []
    for entry, voucher, account, object_code in session.execute(statement):
        if use_normal:
            direction = (
                entry.debit_minor - entry.credit_minor
                if account.normal_side == "debit"
                else entry.credit_minor - entry.debit_minor
            )
        else:
            direction = entry.debit_minor - entry.credit_minor
        signed = direction * account_signs.get(account.id, 1)
        if signed == 0:
            continue
        lines.append(_drill_line(entry, voucher, account, object_code, signed))
    return lines


def _row_signs(
    session: Session,
    version,
    report: str,
    row_codes: tuple[str, ...],
    *,
    multiplier: int = 1,
) -> dict[int, int]:
    return {
        mapping.account_id: mapping.sign * multiplier
        for mapping in version_mappings(session, version)
        if mapping.report == report and mapping.row_code in row_codes
    }


def _net_income_lines(
    session: Session, ledger_id: int, start: date, end: date
) -> list[DrilldownLine]:
    if start > end:
        return []
    accounts = _accounts(session, ledger_id)
    signs = {
        account.id: (1 if account.type == "income" else -1)
        for account in accounts.values()
        if account.type in ("income", "expense")
    }
    return _query_lines(
        session, ledger_id, signs, start=start, end=end, kinds=ACTIVITY_KINDS
    )


def _profit_closing_lines(
    session: Session,
    ledger_id: int,
    start: date,
    end: date,
    *,
    multiplier: int = 1,
) -> list[DrilldownLine]:
    """3101 结转分录；E05 用 -1，E06 用 +1。"""
    account = session.scalar(
        select(Account).where(
            Account.ledger_id == ledger_id, Account.code == "3101"
        )
    )
    if account is None:
        return []
    return _query_lines(
        session,
        ledger_id,
        {account.id: multiplier},
        start=start,
        end=end,
        include_closing=True,
    )


def _net_asset_lines(
    session: Session,
    ledger_id: int,
    *,
    before: date | None = None,
    through: date | None = None,
    on: date | None = None,
    kinds: tuple[str, ...] | None = None,
) -> list[DrilldownLine]:
    accounts = _accounts(session, ledger_id)
    signs = {
        account.id: 1
        for account in accounts.values()
        if account.type in ("asset", "liability")
    }
    # 净资产 = 资产 − 负债，两者对净资产的贡献都是「借−贷」（累计折旧等抵减项自然为负）
    if before is not None:
        return _query_lines(
            session,
            ledger_id,
            signs,
            end=before - timedelta(days=1),
            kinds=kinds,
            use_normal=False,
        )
    return _query_lines(
        session,
        ledger_id,
        signs,
        end=through,
        on=on,
        kinds=kinds,
        use_normal=False,
    )


def _allocation_lines(
    session: Session,
    ledger_id: int,
    codes: list[str],
    start: date,
    end: date,
) -> list[DrilldownLine]:
    if not codes:
        return []
    statement = (
        select(CashflowAllocation, VoucherEntry, Voucher, Account, LedgerObject.code)
        .join(VoucherEntry, VoucherEntry.id == CashflowAllocation.entry_id)
        .join(Voucher, Voucher.id == VoucherEntry.voucher_id)
        .join(Account, Account.id == VoucherEntry.account_id)
        .join(CashflowItem, CashflowItem.id == CashflowAllocation.item_id)
        .outerjoin(
            EntryLedgerObject, EntryLedgerObject.entry_id == VoucherEntry.id
        )
        .outerjoin(LedgerObject, LedgerObject.id == EntryLedgerObject.object_id)
        .where(
            Voucher.ledger_id == ledger_id,
            Voucher.status == "posted",
            Voucher.posting_date >= start,
            Voucher.posting_date <= end,
            CashflowItem.code.in_(codes),
        )
        .order_by(Voucher.posting_date, Voucher.id, VoucherEntry.line_no)
    )
    return [
        _drill_line(entry, voucher, account, object_code, allocation.signed_minor)
        for allocation, entry, voucher, account, object_code in session.execute(
            statement
        )
    ]


def _unclassified_lines(
    session: Session, ledger_id: int, start: date, end: date
) -> list[DrilldownLine]:
    from .cashflow import unclassified_entries

    lines: list[DrilldownLine] = []
    for entry in unclassified_entries(session, ledger_id, start, end):
        voucher = session.get(Voucher, entry.voucher_id)
        account = session.get(Account, entry.account_id)
        if voucher is None or account is None:
            continue
        lines.append(
            _drill_line(
                entry,
                voucher,
                account,
                None,
                entry.debit_minor - entry.credit_minor,
            )
        )
    return lines


def _cash_balance_lines(
    session: Session,
    ledger_id: int,
    *,
    before: date | None = None,
    through: date | None = None,
    on: date | None = None,
    kinds: tuple[str, ...] | None = None,
) -> list[DrilldownLine]:
    accounts = _accounts(session, ledger_id)
    signs = {
        account.id: 1
        for account in accounts.values()
        if account.is_cash
    }
    if before is not None:
        return _query_lines(
            session,
            ledger_id,
            signs,
            end=before - timedelta(days=1),
            kinds=kinds,
        )
    return _query_lines(session, ledger_id, signs, end=through, on=on, kinds=kinds)


def _cash_drilldown_codes(
    session: Session, ledger_id: int, row_code: str
) -> list[str]:
    activity = {
        "DAILY": "daily",
        "INVEST": "investing",
        "FINANCE": "financing",
    }[row_code]
    return [
        item.code
        for item in session.scalars(
            select(CashflowItem).where(
                CashflowItem.ledger_id == ledger_id,
                CashflowItem.activity == activity,
            )
        )
    ]


def report_drilldown(
    session: Session,
    ledger_id: int,
    section: str,
    row_code: str,
    *,
    end_date: date,
    start_date: date | None = None,
) -> DrilldownResult:
    """报表行下钻：基础行给分录，汇总/计算行展开为构成行的分录，合计等于行金额。"""
    row = row_def(section, row_code)
    if row is None:
        raise ValidationError(f"未知报表行：{section}/{row_code}")

    # 非资产负债表区间必须从实际取数起点下钻：早于建账日会静默返回与报表行
    # 不一致的明细（期初类凭证只进期初），所以直接拒绝而不是截断。
    if section != "balance_sheet":
        ledger = _require_ledger(session, ledger_id)
        if start_date is not None and start_date < ledger.opening_date:
            raise ValidationError("下钻区间不能早于建账日")

    if section == "balance_sheet":
        ledger = _require_ledger(session, ledger_id)
        version = _require_version(session, ledger_id, end_date)
        lines: list[DrilldownLine] = []
        if row_code == "E04":
            if end_date.year > ledger.opening_date.year:
                lines = _net_income_lines(
                    session,
                    ledger_id,
                    ledger.opening_date,
                    date(end_date.year - 1, 12, 31),
                )
        elif row_code == "E05":
            start = max(ledger.opening_date, date(end_date.year, 1, 1))
            lines = _net_income_lines(session, ledger_id, start, end_date)
            # E05 = 本年业务净收益 - 已结转 E06；下钻同时展示业务和结转分录
            lines += _profit_closing_lines(
                session, ledger_id, start, end_date, multiplier=-1
            )
        elif row_code == "E06":
            start = max(ledger.opening_date, date(end_date.year, 1, 1))
            lines = _profit_closing_lines(session, ledger_id, start, end_date)
        elif row_code == "E90":
            lines = _query_lines(
                session,
                ledger_id,
                _row_signs(session, version, "balance_sheet", ("E01", "E02", "E03")),
                end=end_date,
            )
            if end_date.year > ledger.opening_date.year:
                lines += _net_income_lines(
                    session,
                    ledger_id,
                    ledger.opening_date,
                    date(end_date.year - 1, 12, 31),
                )
            start = max(ledger.opening_date, date(end_date.year, 1, 1))
            lines += _net_income_lines(session, ledger_id, start, end_date)
        elif row_code == "Z99":
            # 负债及净资产合计 = 负债行 + 净资产行（E04/E05 用利润表口径补）
            lines = _query_lines(
                session,
                ledger_id,
                _row_signs(
                    session,
                    version,
                    "balance_sheet",
                    BS_AGGREGATES["L90"] + ("E01", "E02", "E03"),
                ),
                end=end_date,
            )
            if end_date.year > ledger.opening_date.year:
                lines += _net_income_lines(
                    session,
                    ledger_id,
                    ledger.opening_date,
                    date(end_date.year - 1, 12, 31),
                )
            start = max(ledger.opening_date, date(end_date.year, 1, 1))
            lines += _net_income_lines(session, ledger_id, start, end_date)
        elif row_code == "A90":
            lines = _query_lines(
                session,
                ledger_id,
                _row_signs(session, version, "balance_sheet", BS_AGGREGATES["A90"]),
                end=end_date,
            )
        elif row_code == "L90":
            lines = _query_lines(
                session,
                ledger_id,
                _row_signs(session, version, "balance_sheet", BS_AGGREGATES["L90"]),
                end=end_date,
            )
        elif row.kind == BASIC:
            lines = _query_lines(
                session,
                ledger_id,
                _row_signs(session, version, "balance_sheet", (row_code,)),
                end=end_date,
            )
        else:
            raise ValidationError(f"该行暂不支持下钻：{row_code}")
        return DrilldownResult(
            section=section,
            row_code=row_code,
            start_date=None,
            end_date=end_date,
            version_id=version.id,
            lines=tuple(lines),
            total_minor=sum(line.signed_minor for line in lines),
        )

    if section == "income_statement":
        if start_date is None:
            raise ValidationError("利润表下钻需要起始日")
        version = _require_version(session, ledger_id, end_date)
        if row_code == "R90":
            signs = _row_signs(
                session, version, "income_statement", PL_AGGREGATES["R90"]
            )
        elif row_code == "X90":
            signs = _row_signs(
                session, version, "income_statement", PL_AGGREGATES["X90"]
            )
        elif row_code == "N01":
            signs = _row_signs(
                session, version, "income_statement", PL_AGGREGATES["R90"]
            )
            signs.update(
                {
                    account_id: -sign
                    for account_id, sign in _row_signs(
                        session, version, "income_statement", PL_AGGREGATES["X90"]
                    ).items()
                }
            )
        elif row.kind == BASIC:
            signs = _row_signs(
                session, version, "income_statement", (row_code,)
            )
        else:
            raise ValidationError(f"该行暂不支持下钻：{row_code}")
        lines = _query_lines(
            session,
            ledger_id,
            signs,
            start=start_date,
            end=end_date,
            kinds=ACTIVITY_KINDS,
        )
        return DrilldownResult(
            section=section,
            row_code=row_code,
            start_date=start_date,
            end_date=end_date,
            version_id=version.id,
            lines=tuple(lines),
            total_minor=sum(line.signed_minor for line in lines),
        )

    if section == "cash_flow":
        if start_date is None:
            raise ValidationError("现金流量表下钻需要起始日")
        if row_code in ("COPEN", "CCLOSE"):
            if row_code == "COPEN":
                lines = _cash_balance_lines(
                    session, ledger_id, before=start_date
                )
                ledger = _require_ledger(session, ledger_id)
                if start_date == ledger.opening_date:
                    lines += _cash_balance_lines(
                        session,
                        ledger_id,
                        on=start_date,
                        kinds=OPENING_KINDS,
                    )
            else:
                lines = _cash_balance_lines(
                    session, ledger_id, through=end_date
                )
        elif row_code == "UNCLS":
            lines = _unclassified_lines(session, ledger_id, start_date, end_date)
        elif row_code == "CNET":
            codes = [
                item.code
                for item in session.scalars(
                    select(CashflowItem).where(
                        CashflowItem.ledger_id == ledger_id,
                        CashflowItem.activity != "unclassified",
                    )
                )
            ]
            lines = _allocation_lines(session, ledger_id, codes, start_date, end_date)
            lines += _unclassified_lines(session, ledger_id, start_date, end_date)
        elif row_code in ("DAILY", "INVEST", "FINANCE"):
            codes = _cash_drilldown_codes(session, ledger_id, row_code)
            lines = _allocation_lines(session, ledger_id, codes, start_date, end_date)
        else:
            return _cashflow_drilldown(
                session, ledger_id, row_code, start_date, end_date
            )
        return DrilldownResult(
            section=section,
            row_code=row_code,
            start_date=start_date,
            end_date=end_date,
            version_id=0,
            lines=tuple(lines),
            total_minor=sum(line.signed_minor for line in lines),
        )

    if section == "net_assets":
        if start_date is None:
            raise ValidationError("净资产变动表下钻需要起始日")
        ledger = _require_ledger(session, ledger_id)
        version = _require_version(session, ledger_id, end_date)
        lines = []
        if row_code == "N01":
            lines = _net_asset_lines(session, ledger_id, before=start_date)
            if start_date == ledger.opening_date:
                lines += _net_asset_lines(
                    session, ledger_id, on=start_date, kinds=OPENING_KINDS
                )
        elif row_code == "N02":
            lines = _net_income_lines(session, ledger_id, start_date, end_date)
        elif row_code in ("N03", "N04"):
            prefix = "3201" if row_code == "N03" else "3901"
            accounts = _accounts(session, ledger_id)
            signs = {
                account.id: 1
                for account in accounts.values()
                if account.type == "equity" and account.code.startswith(prefix)
            }
            lines = _query_lines(
                session,
                ledger_id,
                signs,
                start=start_date,
                end=end_date,
                kinds=ACTIVITY_KINDS,
            )
        elif row_code == "N05":
            lines = _net_asset_lines(session, ledger_id, through=end_date)
        else:
            raise ValidationError(f"该行暂不支持下钻：{row_code}")
        return DrilldownResult(
            section=section,
            row_code=row_code,
            start_date=start_date,
            end_date=end_date,
            version_id=version.id,
            lines=tuple(lines),
            total_minor=sum(line.signed_minor for line in lines),
        )

    raise ValidationError(f"暂不支持下钻的报表：{section}")


def _cashflow_has_children(
    session: Session, ledger_id: int, code: str
) -> bool:
    return (
        session.scalar(
            select(func.count())
            .select_from(CashflowItem)
            .where(
                CashflowItem.ledger_id == ledger_id,
                CashflowItem.parent_code == code,
            )
        )
        or 0
    ) > 0


def _cashflow_drilldown(
    session: Session,
    ledger_id: int,
    row_code: str,
    start_date: date | None,
    end_date: date,
) -> DrilldownResult:
    item = session.scalar(
        select(CashflowItem).where(
            CashflowItem.ledger_id == ledger_id,
            CashflowItem.code == row_code,
        )
    )
    if item is None:
        raise ValidationError(f"现金流项目不存在：{row_code}")
    codes = [row_code] + [
        code
        for code in session.scalars(
            select(CashflowItem.code).where(
                CashflowItem.ledger_id == ledger_id,
                CashflowItem.parent_code == row_code,
            )
        )
    ]

    statement = (
        select(CashflowAllocation, VoucherEntry, Voucher, Account, LedgerObject.code)
        .join(VoucherEntry, VoucherEntry.id == CashflowAllocation.entry_id)
        .join(Voucher, Voucher.id == VoucherEntry.voucher_id)
        .join(Account, Account.id == VoucherEntry.account_id)
        .join(CashflowItem, CashflowItem.id == CashflowAllocation.item_id)
        .outerjoin(
            EntryLedgerObject, EntryLedgerObject.entry_id == VoucherEntry.id
        )
        .outerjoin(LedgerObject, LedgerObject.id == EntryLedgerObject.object_id)
        .where(
            Voucher.ledger_id == ledger_id,
            Voucher.status == "posted",
            Voucher.posting_date >= start_date,
            Voucher.posting_date <= end_date,
            CashflowItem.code.in_(codes),
        )
        .order_by(Voucher.posting_date, Voucher.id, VoucherEntry.line_no)
    )

    lines: list[DrilldownLine] = []
    for allocation, entry, voucher, account, object_code in session.execute(statement):
        lines.append(
            DrilldownLine(
                entry_id=entry.id,
                voucher_id=voucher.id,
                number=voucher.number,
                kind=voucher.kind,
                posting_date=voucher.posting_date,
                line_no=entry.line_no,
                account_code=account.code,
                account_name=account.name,
                debit_minor=entry.debit_minor,
                credit_minor=entry.credit_minor,
                memo=entry.memo,
                object_code=object_code,
                signed_minor=allocation.signed_minor,
            )
        )

    total = sum(line.signed_minor for line in lines)
    return DrilldownResult(
        section="cash_flow",
        row_code=row_code,
        start_date=start_date,
        end_date=end_date,
        version_id=0,
        lines=tuple(lines),
        total_minor=total,
    )


def _net_assets(
    session: Session,
    ledger_id: int,
    *,
    before: date | None = None,
    on: date | None = None,
    kinds: tuple[str, ...] | None = None,
) -> int:
    accounts = _accounts(session, ledger_id)
    total = 0
    for account_id, (debit, credit) in _raw_sums(
        session, ledger_id, before=before, on=on, kinds=kinds
    ).items():
        account = accounts.get(account_id)
        if account is None:
            continue
        if account.type == "asset":
            total += debit - credit
        elif account.type == "liability":
            total -= credit - debit
    return total


def _equity_movement(
    session: Session, ledger_id: int, start: date, end: date, prefix: str
) -> int:
    accounts = {
        account.id: account
        for account in _accounts(session, ledger_id).values()
        if account.type == "equity" and account.code.startswith(prefix)
    }
    total = 0
    for account_id, (debit, credit) in _raw_sums(
        session, ledger_id, start=start, end=end, kinds=ACTIVITY_KINDS
    ).items():
        if account_id in accounts:
            total += credit - debit
    return total
