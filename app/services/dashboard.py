"""首页总览：只聚合现有报表、凭证、待办，不产生新会计口径。"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..models import (
    Account,
    AccountingPeriod,
    PendingLead,
    RawTransaction,
    Reconciliation,
    Voucher,
)
from .auxiliary import reconcile_auxiliary
from .cashflow import cash_flow
from .errors import LedgerError, ValidationError
from .periods import list_periods, month_bounds
from .reconciliation import account_balance
from .report_comparison import (
    STATEMENT_LABELS,
    STATEMENT_SECTIONS,
    compare_statement,
)
from .reports import (
    BS_AGGREGATES,
    ReportResult,
    balance_sheet,
    income_statement,
    net_assets_change,
    report_drilldown,
)
from .variance import is_material, list_variance_notes

TREND_METRICS = {
    "net_assets": ("净资产",),
    "position": ("资产", "负债"),
    "income": ("收入", "费用"),
}
TREND_RANGES = {"6": "近 6 个月", "12": "近 12 个月", "36": "近 36 个月", "all": "全部历史"}
TREND_CODES = {"net_assets": ("E90",), "position": ("A90", "L90"), "income": ("R90", "X90")}


@dataclass
class DashboardPoint:
    month: date
    end: date
    status: str
    amounts: tuple[int, ...] = ()


@dataclass(frozen=True)
class DashboardBreakdown:
    code: str
    label: str
    amount_minor: int


@dataclass(frozen=True)
class DashboardBrief:
    label: str
    amount_minor: int
    reason: str
    section: str
    code: str


@dataclass
class DashboardAccount:
    id: int
    name: str
    code: str
    balance_minor: int
    account_type: str


@dataclass
class DashboardVoucher:
    id: int
    date: date
    number: str
    description: str
    amount_minor: int


@dataclass
class DashboardTodo:
    label: str
    count: int
    detail: str
    url: str
    tone: str = "neutral"


@dataclass(frozen=True)
class ExpenseOverview:
    start: date
    end: date
    status: str
    total_minor: int
    accounts: tuple[DashboardBreakdown, ...]


def build_expense_overview(
    session: Session, ledger_id: int, start: date, end: date, status: str
) -> ExpenseOverview:
    """用利润表的费用明细按实际会计科目分组，保留退款及冲回的符号。"""
    profit = income_statement(session, ledger_id, start, end)
    detail = report_drilldown(
        session, ledger_id, "income_statement", "X90", start_date=start, end_date=end
    )
    amount_by_account: dict[tuple[str, str], int] = defaultdict(int)
    for line in detail.lines:
        amount_by_account[line.account_code, line.account_name] += line.signed_minor
    total = profit.amount("X90")
    if detail.version_id != profit.mapping_version_id or sum(amount_by_account.values()) != total:
        raise ValidationError("月度消费科目与同期利润表费用合计不一致")
    accounts = tuple(
        DashboardBreakdown(code, name, amount)
        for (code, name), amount in sorted(
            amount_by_account.items(), key=lambda item: (-abs(item[1]), item[0][0])
        )
        if amount
    )
    return ExpenseOverview(start, end, status, total, accounts)


@dataclass
class DashboardData:
    as_of: date
    start: date
    period_label: str
    period_status: str
    net_assets_minor: int
    assets_minor: int
    liabilities_minor: int
    income_minor: int | None
    expense_minor: int | None
    surplus_minor: int | None
    net_change_minor: int | None
    previous_net_assets_minor: int | None
    cash_assets_minor: int
    asset_rows: tuple[DashboardBreakdown, ...]
    liability_rows: tuple[DashboardBreakdown, ...]
    prior_indicators: dict[str, int] = field(default_factory=dict)
    brief: list[DashboardBrief] = field(default_factory=list)
    trend: list[DashboardPoint] = field(default_factory=list)
    accounts: list[DashboardAccount] = field(default_factory=list)
    vouchers: list[DashboardVoucher] = field(default_factory=list)
    todos: list[DashboardTodo] = field(default_factory=list)
    daily_minor: int | None = None
    invest_minor: int | None = None
    finance_minor: int | None = None
    net_cash_minor: int | None = None
    unclassified_minor: int | None = None
    reconciled_accounts: int = 0
    reconciliation_differences: int = 0
    #: 取数失败的报表清单；degraded 为真表示首页数字不是完整口径。
    report_errors: list[DashboardReportError] = field(default_factory=list)

    @property
    def degraded(self) -> bool:
        return bool(self.report_errors)

    @property
    def failed_sections(self) -> tuple[str, ...]:
        return tuple(item.section for item in self.report_errors)


@dataclass(frozen=True)
class DashboardReportError:
    """首页一张报表的取数失败；保留可见状态，不折叠成 0 或“无差异”。"""

    section: str
    label: str
    message: str


def _record_report_error(
    errors: list[DashboardReportError], section: str, exc: LedgerError
) -> None:
    """同一张报表只记一条；重复取数失败不刷屏，也不吞掉失败。"""
    if any(item.section == section for item in errors):
        return
    errors.append(
        DashboardReportError(
            section=section,
            label=STATEMENT_LABELS.get(section, section),
            message=str(exc),
        )
    )


def _load_report(
    errors: list[DashboardReportError],
    section: str,
    report: Callable[..., ReportResult],
    *args,
) -> ReportResult | None:
    """读取报表；LedgerError 记录为可见 report_errors。

    失败与“当期金额为 0”是两回事：调用方得到 None 时必须在页面上标出
    取数异常，不能当无差异；非业务异常继续向上传播。
    """
    try:
        return report(*args)
    except LedgerError as exc:
        _record_report_error(errors, section, exc)
        return None


def _breakdown(sheet: ReportResult, total_code: str) -> tuple[DashboardBreakdown, ...]:
    rows = tuple(sheet.row(code) for code in BS_AGGREGATES[total_code])
    if sum(row.amount_minor for row in rows) != sheet.amount(total_code):
        raise ValidationError("总览构成与资产负债表合计不一致")
    return tuple(DashboardBreakdown(row.code, row.label, row.amount_minor) for row in rows if row.amount_minor)


def _trend(
    session,
    ledger,
    periods,
    as_of,
    period_status,
    metric,
    window,
    current,
    errors: list[DashboardReportError],
):
    first = ledger.opening_date.replace(day=1)
    month = as_of.replace(day=1)
    points = []
    while month >= first and (window == "all" or len(points) < int(window)):
        period = periods.get(month)
        end = month_bounds(month.year, month.month)[1]
        status = period.status if period else "missing"
        report = None
        if month == as_of.replace(day=1):
            report, end, status = current, as_of, period_status
        elif status == "closed":
            if metric == "income":
                report = _load_report(
                    errors,
                    "income_statement",
                    income_statement,
                    session,
                    ledger.id,
                    max(month, ledger.opening_date),
                    end,
                )
            else:
                report = _load_report(
                    errors,
                    "balance_sheet",
                    balance_sheet,
                    session,
                    ledger.id,
                    end,
                )
        if report:
            amounts = tuple(report.amount(code) for code in TREND_CODES[metric])
        else:
            amounts = ()
            status = "unavailable" if status == "closed" or month == as_of.replace(day=1) else "missing"
        points.append(DashboardPoint(month, end, status, amounts))
        month = (month - timedelta(days=1)).replace(day=1)
    return list(reversed(points))


def _closed_brief(
    session: Session,
    ledger_id: int,
    period_key: str,
    errors: list[DashboardReportError],
) -> list[DashboardBrief]:
    notes = {
        note.scope_code: note
        for note in list_variance_notes(session, ledger_id, period_key=period_key, scope_type="statement_row")
    }
    items = []
    for section in STATEMENT_SECTIONS:
        try:
            comparison = compare_statement(session, ledger_id, section, period_key)
        except LedgerError as exc:
            # 差异分析失败必须可见：记录失败报表，不能让简报看起来“没有变动”。
            _record_report_error(errors, section, exc)
            continue
        for row in comparison.rows:
            if row.kind != "basic" or not is_material(row.current_minor, row.prior_minor)[0]:
                continue
            note = notes.get(f"{section}:{row.code}")
            reason = "未识别，需补充说明"
            if note and (note.current_minor, note.prior_minor) == (row.current_minor, row.prior_minor):
                if note.status == "waived":
                    continue
                if note.status == "confirmed" and note.reason_short:
                    reason = note.reason_short
            items.append(DashboardBrief(row.label, row.delta_minor, reason, section, row.code))
    return sorted(items, key=lambda item: abs(item.amount_minor), reverse=True)


def build_dashboard(
    session: Session, ledger, *, metric: str = "net_assets", window: str = "12", today: date | None = None
) -> DashboardData | None:
    today = today or date.today()
    if today < ledger.opening_date:
        return None
    errors: list[DashboardReportError] = []
    periods = {
        date(item.year, item.month, 1): item
        for item in list_periods(session, ledger.id)
    }
    eligible = [month for month in periods if ledger.opening_date.replace(day=1) <= month <= today]
    period = periods[max(eligible)] if eligible else None
    if period:
        period_end = month_bounds(period.year, period.month)[1]
        as_of = min(period_end, today)
        period_status = period.status if as_of == period_end else "open"
    else:
        as_of = ledger.opening_date
        period_status = "open"
    sheet = _load_report(
        errors, "balance_sheet", balance_sheet, session, ledger.id, as_of
    )
    if sheet is None:
        # 核心资产负债表失败时整页数据不可拼装；页面显示“总览暂不可用”，
        # 与“当天没有业务”不同，不能返回零值仪表盘。
        return None
    period_label = f"{as_of.year} 年 {as_of.month} 月"
    start = max(as_of.replace(day=1), ledger.opening_date)
    profit = _load_report(
        errors, "income_statement", income_statement, session, ledger.id, start, as_of
    )
    cash = _load_report(
        errors, "cash_flow", cash_flow, session, ledger.id, start, as_of
    )

    net_assets = sheet.amount("E90")
    assets = sheet.amount("A90")
    liabilities = sheet.amount("L90")
    income = profit.amount("R90") if profit else None
    expense = profit.amount("X90") if profit else None
    surplus = profit.amount("N01") if profit else None
    asset_rows = _breakdown(sheet, "A90")
    liability_rows = _breakdown(sheet, "L90")
    prior_end = as_of.replace(day=1) - timedelta(days=1)
    prior_period = periods.get(prior_end.replace(day=1))
    prior = None
    if prior_period and prior_period.status == "closed":
        prior = _load_report(
            errors, "balance_sheet", balance_sheet, session, ledger.id, prior_end
        )
    prior_indicators = {}
    if prior:
        prior_indicators.update({code: prior.amount(code) for code in ("A90", "L90", "A01")})
        prior_start = prior_end.replace(day=1)
        if prior_start >= ledger.opening_date:
            prior_profit_end = prior_end
            if period_status == "open":
                prior_profit_end = prior_end.replace(day=min(prior_end.day, as_of.day))
            prior_profit = _load_report(
                errors,
                "income_statement",
                income_statement,
                session,
                ledger.id,
                prior_start,
                prior_profit_end,
            )
            if prior_profit:
                prior_indicators.update({code: prior_profit.amount(code) for code in ("R90", "X90", "N01")})
    movement = _load_report(
        errors, "net_assets", net_assets_change, session, ledger.id, start, as_of
    )
    previous_net_assets = prior.amount("E90") if prior else None
    net_change = None
    if (
        prior and movement
        and movement.amount("N01") == previous_net_assets
        and movement.amount("N02") == surplus
        and movement.amount("N05") == net_assets
    ):
        net_change = movement.amount("N05") - previous_net_assets
    brief = []
    if net_change:
        brief.append(DashboardBrief("净资产变动", net_change, "查看净收益、估值及直接调整", "net_assets", "N05"))
    if period_status == "closed" and prior:
        period_key = f"{as_of:%Y}-M{as_of:%m}"
        brief.extend(
            _closed_brief(session, ledger.id, period_key, errors)[
                : 5 - len(brief)
            ]
        )
    trend = _trend(
        session,
        ledger,
        periods,
        as_of,
        period_status,
        metric,
        window,
        profit if metric == "income" else sheet,
        errors,
    )

    accounts: list[DashboardAccount] = []
    for account in session.scalars(
        select(Account).where(
            Account.ledger_id == ledger.id,
            Account.is_leaf.is_(True),
            Account.is_active.is_(True),
        )
    ):
        if not (account.is_cash or account.code.startswith(("2001", "2002"))):
            continue
        balance = account_balance(session, ledger.id, account.id, as_of)
        if balance:
            accounts.append(DashboardAccount(account.id, account.name, account.code, balance, account.type))
    accounts.sort(key=lambda item: abs(item.balance_minor), reverse=True)

    vouchers = list(
        session.scalars(
            select(Voucher)
            .where(
                Voucher.ledger_id == ledger.id,
                Voucher.status == "posted",
                Voucher.posting_date <= as_of,
            )
            .order_by(Voucher.posting_date.desc(), Voucher.id.desc())
            .limit(5)
        )
    )
    voucher_rows = [
        DashboardVoucher(
            id=item.id,
            date=item.posting_date,
            number=item.number,
            description=item.description or "凭证",
            amount_minor=sum(entry.debit_minor for entry in item.entries),
        )
        for item in vouchers
    ]

    pending_raw = session.scalar(
        select(func.count()).select_from(RawTransaction).where(
            RawTransaction.ledger_id == ledger.id,
            RawTransaction.status.in_(("new", "review", "matched")),
        )
    ) or 0
    draft_count = session.scalar(
        select(func.count()).select_from(Voucher).where(
            Voucher.ledger_id == ledger.id, Voucher.status == "draft"
        )
    ) or 0
    open_periods = session.scalar(
        select(func.count()).select_from(AccountingPeriod).where(
            AccountingPeriod.ledger_id == ledger.id,
            AccountingPeriod.status == "open",
        )
    ) or 0
    reconciliations = session.scalars(
        select(Reconciliation)
        .where(Reconciliation.ledger_id == ledger.id)
        .order_by(Reconciliation.id.desc())
    )
    latest_by_account = {}
    for item in reconciliations:
        end = item.end_date or month_bounds(item.year, item.month)[1]
        previous = latest_by_account.get(item.account_id)
        if end <= as_of and (previous is None or end > previous[0]):
            latest_by_account[item.account_id] = (end, item)
    aux_bad = sum(
        1 for item in reconcile_auxiliary(session, ledger.id, as_of) if not item.is_balanced
    )

    todos: list[DashboardTodo] = []
    pending_leads = session.scalar(
        select(func.count()).select_from(PendingLead).where(
            PendingLead.ledger_id == ledger.id,
            PendingLead.status == "pending",
        )
    ) or 0
    if aux_bad:
        todos.append(DashboardTodo("辅助账勾稽异常", aux_bad, "查看控制科目差异", "/ledgers/reconciliation", "error"))
    difference_count = sum(bool(item.difference_minor) for _, item in latest_by_account.values())
    if difference_count:
        todos.append(DashboardTodo("银行对账差异", difference_count, "查看存在差异的账户", "/reconciliations", "error"))
    if pending_leads:
        todos.append(DashboardTodo("待补证据", pending_leads, "查看已记录的线索", "/inbox", "pending"))
    if pending_raw:
        todos.append(DashboardTodo("银行流水待复核", pending_raw, "确认事项/生成草稿", "/banking/review", "pending"))
    if draft_count:
        todos.append(DashboardTodo("待过账草稿", draft_count, "检查后正式过账", "/drafts", "info"))
    if open_periods:
        todos.append(DashboardTodo("会计期间待处理", open_periods, "按业务状态关账", "/banking/month-end", "neutral"))
    if errors:
        # 首页必须把取数失败当失败：列出失败报表，不能显示成“没有变动”。
        detail = "；".join(
            f"{item.label}：{item.message}" for item in errors
        )
        if len(detail) > 120:
            detail = detail[:119] + "…"
        todos.insert(
            0,
            DashboardTodo(
                "报表取数失败",
                len(errors),
                detail,
                "/reports/v2",
                "error",
            ),
        )

    return DashboardData(
        as_of=as_of,
        start=start,
        period_label=period_label,
        period_status=period_status,
        net_assets_minor=net_assets,
        assets_minor=assets,
        liabilities_minor=liabilities,
        income_minor=income,
        expense_minor=expense,
        surplus_minor=surplus,
        net_change_minor=net_change,
        previous_net_assets_minor=previous_net_assets,
        cash_assets_minor=sheet.amount("A01"),
        asset_rows=asset_rows,
        liability_rows=liability_rows,
        prior_indicators=prior_indicators,
        brief=brief,
        trend=trend,
        accounts=accounts[:5],
        vouchers=voucher_rows,
        todos=todos,
        daily_minor=cash.amount("DAILY") if cash else None,
        invest_minor=cash.amount("INVEST") if cash else None,
        finance_minor=cash.amount("FINANCE") if cash else None,
        net_cash_minor=cash.amount("CNET") if cash else None,
        unclassified_minor=cash.amount("UNCLS") if cash else None,
        reconciled_accounts=len(latest_by_account),
        reconciliation_differences=difference_count,
        report_errors=errors,
    )
