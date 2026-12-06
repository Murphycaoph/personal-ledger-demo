"""V2 财务报表页面：19 个固定区间与两期变动（只读）。

对应 ``docs/UI_V2_AND_PERSONAL_REPORTING_DESIGN.md`` 第 3/4/5 节：

- 区间只允许 12 月 + 4 季 + 2 半年 + 全年，共 19 个；不提供 YTD/自定义起止；
- 只有组成月份全部已关账的区间可选，禁用项显示具体未关账月份；
- 资产负债表列：期初（上期期末）/ 期末 / 两期变动 / 变动率 / 原因；
- 利润表、现金流量表、净资产变动表列：本期 / 上期 / 两期变动 / 变动率 / 原因；
- 原因列暂为占位（``未识别，需补充说明``），后续接 ``VarianceNote``；
- 行下钻复用旧 ``/reports/drilldown/<section>/<code>`` 页面。

本模块是独立蓝图 ``reports_v2``，由 ``app/web/__init__.py`` 注册，路由写
绝对路径。只读：不写数据库、不改报表服务。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from functools import wraps
from typing import Callable, TypeVar

from flask import (
    Blueprint,
    current_app,
    flash,
    redirect,
    render_template,
    request,
    url_for,
)
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..db import get_session
from ..models import Ledger, VarianceNote
from ..money import format_cents
from ..services.cashflow import cash_flow
from ..services.counterparty_ledger import counterparty_ledger
from ..services.errors import LedgerError, ValidationError
from ..services.periods import (
    OpenMonth,
    ReportPeriod,
    current_open_month,
    get_report_period,
    latest_closed_period,
    list_report_periods,
    open_month_report_period,
    parse_period_key,
)
from ..services.report_comparison import STATEMENT_LABELS, compare_statement
from ..services.reports import balance_sheet, income_statement, net_assets_change
from ..services.variance import list_variance_notes

bp = Blueprint("reports_v2", __name__, static_folder=None)

ViewT = TypeVar("ViewT", bound=Callable)

SECTION_ENDPOINTS: dict[str, str] = {
    "balance_sheet": "reports_v2.balance_sheet_page",
    "income_statement": "reports_v2.income_statement_page",
    "cash_flow": "reports_v2.cash_flow_page",
    "net_assets": "reports_v2.net_assets_page",
}

SECTION_DESCRIPTIONS: dict[str, str] = {
    "balance_sheet": (
        "截至期末的余额：期初列取上期期末余额；只有第一期时显示“无上期”。"
        "资产 − 负债 = 净资产由报表服务校验后才出表。"
    ),
    "income_statement": (
        "所选区间的收入与费用发生额，并与环比上期对比；"
        "净收益 = 收入合计 − 费用合计。"
    ),
    "cash_flow": (
        "直接法现金流：日常 / 投资 / 筹资三类活动 + 待分类；"
        "本期与环比上期对比，期初现金 + 净变动 = 期末现金。"
    ),
    "net_assets": (
        "期初净资产 + 本期净收益 + 估值调整 + 直接调整 = 期末净资产；"
        "期末与资产负债表净资产勾稽。"
    ),
}

#: 未结账开放月：只有本月、只含已过账，不出现环比措辞。
SECTION_DESCRIPTIONS_OPEN: dict[str, str] = {
    "balance_sheet": (
        "截至数据截止日的余额：期初列取上月期末余额；"
        "资产 − 负债 = 净资产由报表服务校验后才出表。"
    ),
    "income_statement": (
        "开放月内的收入与费用发生额；净收益 = 收入合计 − 费用合计。"
    ),
    "cash_flow": (
        "直接法现金流：日常 / 投资 / 筹资三类活动 + 待分类；"
        "期初现金 + 净变动 = 期末现金。"
    ),
    "net_assets": (
        "期初净资产 + 本期净收益 + 估值调整 + 直接调整 = 期末净资产；"
        "期末与资产负债表净资产勾稽。"
    ),
}

#: 设计稿 5.1 的暂行重要性水平（配置项后续可调）。
IMPORTANCE_MINOR = 50_000  # 500 元
IMPORTANCE_RATIO_BP = 500  # 5%

#: 现金流量表里的小计/余额行；其余 D/I/F 行为活动明细。
CASHFLOW_SUMMARY_CODES = frozenset(
    {"DAILY", "INVEST", "FINANCE", "UNCLS", "CNET", "COPEN", "CCLOSE"}
)


# ---------------------------------------------------------------------------
# 账套与区间上下文
# ---------------------------------------------------------------------------


def _ledger_required(view: ViewT) -> ViewT:
    """单账套页面装饰器；未初始化账套时回首页看初始化提示。"""

    @wraps(view)
    def wrapped(*args, **kwargs):
        session = get_session()
        name = current_app.config.get("DEFAULT_LEDGER_NAME")
        ledger = session.scalar(select(Ledger).where(Ledger.name == name))
        if ledger is None:
            flash("尚未初始化账套，请先运行 flask --app app seed", "error")
            return redirect(url_for("web.index"))
        return view(session, ledger, *args, **kwargs)

    return wrapped


@dataclass(frozen=True)
class _PeriodContext:
    """一次请求的年份 + 19 区间 + 当前选中区间 + 开放月入口。"""

    period: ReportPeriod | None
    selected_year: int
    periods: tuple[ReportPeriod, ...]
    year_options: tuple[int, ...]
    #: 当前未结账开放月；选择器据此决定是否显示入口
    open_month: OpenMonth | None = None
    #: 本次请求是否显式要求 period=open
    open_month_requested: bool = False
    #: 所选区间是否就是开放月（模板据此隐藏环比/原因/AI 内容）
    open_month_selected: bool = False

    @property
    def selected_key(self) -> str | None:
        return self.period.key if self.period is not None else None

    @property
    def period_param(self) -> str | None:
        """URL 里应回传的 period 参数：开放月固定用 open，避免借用正式 key。"""
        if self.open_month_selected:
            return "open"
        return self.selected_key


def _latest_available_month(
    session: Session, ledger_id: int
) -> ReportPeriod | None:
    """默认区间：最近一个已关账月份（也就是“最新可用月”）。"""
    closed = latest_closed_period(session, ledger_id)
    if closed is None:
        return None
    period = get_report_period(
        session, ledger_id, f"{closed.year}-M{closed.month:02d}"
    )
    return period if period.available else None


def _latest_available_month_in_year(
    session: Session, ledger_id: int, year: int
) -> ReportPeriod | None:
    """显式切换年份时的默认区间：该年最新可用的月份。"""
    for period in reversed(list_report_periods(session, ledger_id, year)):
        if period.kind == "month" and period.available:
            return period
    return None


def _year_options(
    session: Session, ledger: Ledger, selected_year: int
) -> tuple[int, ...]:
    years = {ledger.opening_date.year, selected_year, date.today().year}
    closed = latest_closed_period(session, ledger.id)
    if closed is not None:
        years.add(closed.year)
    low, high = min(years), max(years)
    # 只补齐合理跨度，避免异常年份参数生成上百个下拉项
    if high - low <= 20:
        years.update(range(low, high + 1))
    return tuple(sorted(years, reverse=True))


def _request_as_of() -> date | None:
    """开放月数据截止日；缺省为查询日（today）。只影响只读取数窗口。

    ``as_of`` 是公开 URL 参数，不得晚于今天：否则可以把未来记账日的分录
    提前纳入开放月。服务层仍可显式传未来 ``as_of`` 复现数据，但 Web 入口
    一律拒绝。数据窗口统一截止到 ``min(as_of, 今天)``。
    """
    text = (request.args.get("as_of") or "").strip()
    if not text:
        return None
    try:
        value = date.fromisoformat(text)
    except ValueError as exc:
        raise ValidationError(f"截止日参数不合法：{text!r}") from exc
    today = date.today()
    if value > today:
        raise ValidationError(
            f"截止日不能晚于今天（{today.isoformat()}）：{text}"
        )
    return value


def _period_context(session: Session, ledger: Ledger) -> _PeriodContext:
    as_of = _request_as_of()
    today = as_of or date.today()
    period_text = (request.args.get("period") or "").strip()
    open_requested = period_text.lower() == "open"
    # 选择器始终知道当前开放月；只有 period=open 才把它当作出表区间。
    open_month = current_open_month(session, ledger.id, as_of)

    if open_requested:
        period = open_month_report_period(session, ledger.id, as_of)
        selected_year = period.year if period is not None else today.year
        periods = tuple(list_report_periods(session, ledger.id, selected_year))
        return _PeriodContext(
            period=period,
            selected_year=selected_year,
            periods=periods,
            year_options=_year_options(session, ledger, selected_year),
            open_month=open_month,
            open_month_requested=True,
            open_month_selected=period is not None,
        )

    if period_text:
        spec = parse_period_key(period_text)
        period = get_report_period(session, ledger.id, period_text)
        selected_year = spec.year
    else:
        year_text = (request.args.get("year") or "").strip()
        if year_text:
            try:
                selected_year = int(year_text)
            except ValueError as exc:
                raise ValidationError(f"年份参数不合法：{year_text!r}") from exc
            if not 1 <= selected_year <= 9999:
                raise ValidationError(f"年份超出范围：{selected_year}")
            period = _latest_available_month_in_year(
                session, ledger.id, selected_year
            )
        else:
            period = _latest_available_month(session, ledger.id)
            selected_year = (
                period.year if period is not None else ledger.opening_date.year
            )
    periods = tuple(list_report_periods(session, ledger.id, selected_year))
    return _PeriodContext(
        period=period,
        selected_year=selected_year,
        periods=periods,
        year_options=_year_options(session, ledger, selected_year),
        open_month=open_month,
    )


# ---------------------------------------------------------------------------
# 两期数据视图模型
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _RawRow:
    """两期取数的中间行；``prior_minor=None`` 表示本期没有可比上期。"""

    code: str
    label: str
    kind: str
    level: int
    current_minor: int
    prior_minor: int | None


@dataclass(frozen=True)
class V2Row:
    """模板直接消费的报表行（金额文本已格式化，避免模板里算数）。"""

    code: str
    label: str
    kind: str
    level: int
    current_minor: int
    current_text: str
    prior_minor: int | None
    prior_text: str
    delta_minor: int | None
    delta_text: str
    ratio_bp: int | None
    ratio_text: str
    significant: bool
    reason: str
    drill_url: str | None


@dataclass(frozen=True)
class V2View:
    section: str
    label: str
    period: ReportPeriod
    prior: ReportPeriod | None
    comparable: bool
    rows: tuple[V2Row, ...]
    groups: tuple[tuple[str, tuple[V2Row, ...]], ...]
    check: dict[str, int]
    summary_metrics: tuple[tuple[str, int], ...]
    check_ok: str
    analysis: tuple[V2Row, ...]
    unclassified_count: int
    unclassified_minor: int

    @property
    def is_balance_sheet(self) -> bool:
        return self.section == "balance_sheet"


def _current_result(session: Session, ledger_id: int, section: str, period: ReportPeriod):
    """没有可比上期时只取本期；服务层仍保证区间可用且报表内勾稽。"""
    if section == "balance_sheet":
        return balance_sheet(session, ledger_id, period.end_date)
    # 统一传实际取数窗口：起始年度从建账日起算，不写零期初。
    if section == "income_statement":
        return income_statement(session, ledger_id, *period.window)
    if section == "cash_flow":
        return cash_flow(session, ledger_id, *period.window)
    if section == "net_assets":
        return net_assets_change(session, ledger_id, *period.window)
    raise ValidationError(f"不支持的报表：{section}")


def _load_rows(
    session: Session, ledger: Ledger, section: str, period: ReportPeriod
) -> tuple[tuple[_RawRow, ...], ReportPeriod | None]:
    """有上期时用 ``compare_statement``；第一期则只取本期并显示“无上期”。"""
    if period.comparable:
        comparison = compare_statement(session, ledger.id, section, period.key)
        rows = tuple(
            _RawRow(
                code=row.code,
                label=row.label,
                kind=row.kind,
                level=row.level,
                current_minor=row.current_minor,
                prior_minor=row.prior_minor,
            )
            for row in comparison.rows
        )
        return rows, comparison.prior

    result = _current_result(session, ledger.id, section, period)
    rows = tuple(
        _RawRow(
            code=row.code,
            label=row.label,
            kind=row.kind,
            level=row.level,
            current_minor=row.amount_minor,
            prior_minor=None,
        )
        for row in result.rows
    )
    return rows, None


def _ratio_bp(delta_minor: int, prior_minor: int) -> int:
    """变动率（基点，整数，四舍五入）；仅在上期非 0 时调用。"""
    base = abs(prior_minor)
    numerator = delta_minor * 10_000
    if numerator >= 0:
        return (numerator + base // 2) // base
    return -((-numerator + base // 2) // base)


def _format_ratio(ratio_bp: int | None) -> str:
    if ratio_bp is None:
        return "—"
    if ratio_bp == 0:
        return "0.00%"
    sign = "+" if ratio_bp > 0 else "-"
    whole, frac = divmod(abs(ratio_bp), 100)
    return f"{sign}{whole}.{frac:02d}%"


def _format_delta(delta_minor: int | None) -> str:
    if delta_minor is None:
        return "—"
    if delta_minor == 0:
        return "0.00"
    sign = "+" if delta_minor > 0 else "-"
    return f"{sign}{format_cents(abs(delta_minor))}"


def _is_significant(delta_minor: int, prior_minor: int) -> bool:
    """设计稿 5.1：|变动| ≥ 500 元，或上期非 0 且 |变动| / |上期| ≥ 5%。"""
    if delta_minor == 0:
        return False
    if abs(delta_minor) >= IMPORTANCE_MINOR:
        return True
    return prior_minor != 0 and (
        abs(delta_minor) * 10_000 >= abs(prior_minor) * IMPORTANCE_RATIO_BP
    )


def _reason_text(
    kind: str,
    delta_minor: int | None,
    significant: bool,
    note: VarianceNote | None = None,
) -> str:
    if kind != "basic" or delta_minor is None or delta_minor == 0:
        return "—"
    if note is not None:
        if note.status == "confirmed" and note.reason_short:
            return note.reason_short
        if note.status == "waived":
            return "已标记不解释"
        if note.status == "unresolved":
            return "未识别，需补充说明"
        if note.reason_short:
            return f"{note.reason_short}（待确认）"
    if significant:
        return "未识别，需补充说明"
    return "其他零星变动"


def _drill_url(
    section: str, row: _RawRow, period: ReportPeriod
) -> str | None:
    """基础行链接到旧下钻页；汇总/计算行留空。"""
    if row.kind != "basic":
        return None
    if section == "balance_sheet":
        return url_for(
            "web.report_drilldown_page",
            section=section,
            row_code=row.code,
            as_of=period.end_date.isoformat(),
        )
    return url_for(
        "web.report_drilldown_page",
        section=section,
        row_code=row.code,
        start=period.actual_start_date.isoformat(),
        end=period.end_date.isoformat(),
    )


def _group_rows(
    section: str, rows: tuple[V2Row, ...]
) -> tuple[tuple[str, tuple[V2Row, ...]], ...]:
    if section == "balance_sheet":
        return (
            ("资产", tuple(row for row in rows if row.code.startswith("A"))),
            ("负债", tuple(row for row in rows if row.code.startswith("L"))),
            ("净资产", tuple(row for row in rows if row.code.startswith("E"))),
            ("总计", tuple(row for row in rows if row.code.startswith("Z"))),
        )
    if section == "income_statement":
        return (
            ("收入", tuple(row for row in rows if row.code.startswith("R"))),
            ("费用", tuple(row for row in rows if row.code.startswith("X"))),
            ("净收益", tuple(row for row in rows if row.code.startswith("N"))),
        )
    if section == "cash_flow":
        return (
            (
                "日常活动",
                tuple(
                    row
                    for row in rows
                    if row.code.startswith("D")
                    and row.code not in CASHFLOW_SUMMARY_CODES
                ),
            ),
            (
                "投资活动",
                tuple(
                    row
                    for row in rows
                    if row.code.startswith("I")
                    and row.code not in CASHFLOW_SUMMARY_CODES
                ),
            ),
            (
                "筹资活动",
                tuple(
                    row
                    for row in rows
                    if row.code.startswith("F")
                    and row.code not in CASHFLOW_SUMMARY_CODES
                ),
            ),
            (
                "活动小计、现金变动与余额",
                tuple(
                    row for row in rows if row.code in CASHFLOW_SUMMARY_CODES
                ),
            ),
        )
    return (("净资产变动", rows),)


def _check_payload(
    section: str, check: dict[str, int]
) -> tuple[tuple[tuple[str, int], ...], str]:
    """页头统计与勾稽说明；金额格式与旧报表页保持一致。"""
    if section == "balance_sheet":
        metrics = (
            ("资产合计", check["A90"]),
            ("负债合计", check["L90"]),
            ("净资产合计", check["E90"]),
        )
        text = (
            f"勾稽通过：资产 {format_cents(check['A90'])} − 负债 "
            f"{format_cents(check['L90'])} = 净资产 {format_cents(check['E90'])}"
            "（A90 − L90 = E90）。"
        )
        return metrics, text
    if section == "income_statement":
        metrics = (
            ("收入合计", check["R90"]),
            ("费用合计", check["X90"]),
            ("净收益", check["N01"]),
        )
        text = (
            f"勾稽通过：收入 {format_cents(check['R90'])} − 费用 "
            f"{format_cents(check['X90'])} = 净收益 {format_cents(check['N01'])}"
            "（R90 − X90 = N01）。"
        )
        return metrics, text
    if section == "cash_flow":
        metrics = (
            ("期初现金", check["COPEN"]),
            ("现金净变动", check["CNET"]),
            ("期末现金", check["CCLOSE"]),
        )
        text = (
            f"勾稽通过：日常 {format_cents(check['DAILY'])} + 投资 "
            f"{format_cents(check['INVEST'])} + 筹资 "
            f"{format_cents(check['FINANCE'])} + 待分类 "
            f"{format_cents(check['UNCLS'])} = 现金净变动 "
            f"{format_cents(check['CNET'])}；期初现金 "
            f"{format_cents(check['COPEN'])} + 净变动 "
            f"{format_cents(check['CNET'])} = 期末现金 "
            f"{format_cents(check['CCLOSE'])}。"
        )
        return metrics, text
    metrics = (
        ("期初净资产", check["N01"]),
        ("本期净收益", check["N02"]),
        ("期末净资产", check["N05"]),
    )
    text = (
        f"勾稽通过：期初净资产 {format_cents(check['N01'])} + 净收益 "
        f"{format_cents(check['N02'])} + 估值调整 {format_cents(check['N03'])} "
        f"+ 直接调整 {format_cents(check['N04'])} = 期末净资产 "
        f"{format_cents(check['N05'])}（与资产负债表 E90 一致）。"
    )
    return metrics, text


def _build_view(
    session: Session,
    ledger: Ledger,
    section: str,
    period: ReportPeriod,
    *,
    open_month: bool = False,
) -> V2View:
    raw_rows, prior = _load_rows(session, ledger, section, period)
    # 开放月不读原因库：未结账不出两期变动，也不显示 AI/人工原因。
    notes: dict[str, VarianceNote] = {}
    if not open_month:
        notes = {
            note.scope_code: note
            for note in list_variance_notes(
                session,
                ledger.id,
                period_key=period.key,
                scope_type="statement_row",
            )
        }
    rows: list[V2Row] = []
    for raw in raw_rows:
        delta_minor: int | None = None
        ratio_bp: int | None = None
        if raw.prior_minor is not None:
            delta_minor = raw.current_minor - raw.prior_minor
            if raw.prior_minor != 0:
                ratio_bp = _ratio_bp(delta_minor, raw.prior_minor)
        significant = (
            raw.kind == "basic"
            and delta_minor is not None
            and _is_significant(delta_minor, raw.prior_minor or 0)
        )
        rows.append(
            V2Row(
                code=raw.code,
                label=raw.label,
                kind=raw.kind,
                level=raw.level,
                current_minor=raw.current_minor,
                current_text=format_cents(raw.current_minor),
                prior_minor=raw.prior_minor,
                prior_text=(
                    "无上期"
                    if raw.prior_minor is None
                    else format_cents(raw.prior_minor)
                ),
                delta_minor=delta_minor,
                delta_text=_format_delta(delta_minor),
                ratio_bp=ratio_bp,
                ratio_text=_format_ratio(ratio_bp),
                significant=significant,
                reason=_reason_text(
                    raw.kind,
                    delta_minor,
                    significant,
                    notes.get(f"{section}:{raw.code}") or notes.get(raw.code),
                ),
                drill_url=_drill_url(section, raw, period),
            )
        )

    check = {row.code: row.current_minor for row in rows}
    summary_metrics, check_ok = _check_payload(section, check)
    analysis = tuple(
        sorted(
            (row for row in rows if row.significant),
            key=lambda row: abs(row.delta_minor or 0),
            reverse=True,
        )[:5]
    )

    unclassified_count = 0
    unclassified_minor = 0
    if section == "cash_flow":
        flow = cash_flow(session, ledger.id, *period.window)
        unclassified_count = flow.unclassified_count
        unclassified_minor = flow.amount("UNCLS")

    return V2View(
        section=section,
        label=STATEMENT_LABELS[section],
        period=period,
        prior=prior,
        comparable=prior is not None,
        rows=tuple(rows),
        groups=_group_rows(section, tuple(rows)),
        check=check,
        summary_metrics=summary_metrics,
        check_ok=check_ok,
        analysis=analysis,
        unclassified_count=unclassified_count,
        unclassified_minor=unclassified_minor,
    )


# ---------------------------------------------------------------------------
# 路由
# ---------------------------------------------------------------------------


@bp.get("/reports/v2")
@_ledger_required
def report_home(session: Session, ledger: Ledger):
    context = _period_context(session, ledger)
    period = context.period
    metrics: list[tuple[str, int | None, str]] = []
    metric_errors: list[str] = []

    if period is not None and period.available:
        balance_view: V2View | None = None
        income_view: V2View | None = None
        try:
            balance_view = _build_view(
                session,
                ledger,
                "balance_sheet",
                period,
                open_month=context.open_month_selected,
            )
        except LedgerError as exc:
            metric_errors.append(f"资产负债表：{exc}")
        try:
            income_view = _build_view(
                session,
                ledger,
                "income_statement",
                period,
                open_month=context.open_month_selected,
            )
        except LedgerError as exc:
            metric_errors.append(f"利润表：{exc}")

        if balance_view is not None:
            check = balance_view.check
            metrics.extend(
                [
                    ("净资产合计", check["E90"], f"{period.key} 期末"),
                    ("资产合计", check["A90"], f"{period.key} 期末"),
                    ("负债合计", check["L90"], f"{period.key} 期末"),
                ]
            )
        else:
            metrics.extend(
                [
                    ("净资产合计", None, "取数失败"),
                    ("资产合计", None, "取数失败"),
                    ("负债合计", None, "取数失败"),
                ]
            )

        if income_view is not None:
            check = income_view.check
            metrics.extend(
                [
                    ("本期收入", check["R90"], "所选区间发生额"),
                    ("本期费用", check["X90"], "所选区间发生额"),
                    ("本期净收益", check["N01"], "所选区间发生额"),
                ]
            )
        else:
            metrics.extend(
                [
                    ("本期收入", None, "取数失败"),
                    ("本期费用", None, "取数失败"),
                    ("本期净收益", None, "取数失败"),
                ]
            )

    return render_template(
        "reports_v2/home.html",
        ledger=ledger,
        selected_period=period,
        selected_key=context.selected_key,
        selected_year=context.selected_year,
        periods=context.periods,
        year_options=context.year_options,
        picker_endpoint="reports_v2.report_home",
        open_month=context.open_month,
        open_month_requested=context.open_month_requested,
        open_month_selected=context.open_month_selected,
        period_param=context.period_param,
        metrics=metrics,
        metric_errors=metric_errors,
    )


def _render_statement(session: Session, ledger: Ledger, section: str):
    context = _period_context(session, ledger)
    period = context.period
    view: V2View | None = None
    error: str | None = None
    if period is not None and period.available:
        try:
            view = _build_view(
                session,
                ledger,
                section,
                period,
                open_month=context.open_month_selected,
            )
        except LedgerError as exc:
            error = str(exc)
    description = (
        SECTION_DESCRIPTIONS_OPEN[section]
        if context.open_month_selected
        else SECTION_DESCRIPTIONS[section]
    )
    return render_template(
        "reports_v2/statement.html",
        ledger=ledger,
        section=section,
        section_label=STATEMENT_LABELS[section],
        section_description=description,
        view=view,
        error=error,
        selected_period=period,
        selected_key=context.selected_key,
        selected_year=context.selected_year,
        periods=context.periods,
        year_options=context.year_options,
        picker_endpoint=SECTION_ENDPOINTS[section],
        open_month=context.open_month,
        open_month_requested=context.open_month_requested,
        open_month_selected=context.open_month_selected,
        period_param=context.period_param,
    )


@bp.get("/reports/v2/balance-sheet")
@_ledger_required
def balance_sheet_page(session: Session, ledger: Ledger):
    return _render_statement(session, ledger, "balance_sheet")


@bp.get("/reports/v2/income-statement")
@_ledger_required
def income_statement_page(session: Session, ledger: Ledger):
    return _render_statement(session, ledger, "income_statement")


@bp.get("/reports/v2/cash-flow")
@_ledger_required
def cash_flow_page(session: Session, ledger: Ledger):
    return _render_statement(session, ledger, "cash_flow")


@bp.get("/reports/v2/net-assets")
@_ledger_required
def net_assets_page(session: Session, ledger: Ledger):
    return _render_statement(session, ledger, "net_assets")


# ---------------------------------------------------------------------------
# 往来辅助账（模式 B）
# ---------------------------------------------------------------------------


@bp.get("/reports/counterparties")
@_ledger_required
def counterparty_ledger_page(session: Session, ledger: Ledger):
    """往来辅助账：按 1201/1202/2201/2204 分组展开客户/供应商对象。

    period 与 V2 报表共用 19 固定区间与“当前开放月”入口：

    - 缺省取最近一个已关账月份；尚未关账时回退到当前开放月（如有）；
    - period=open 只出当前未结账月，页头标“未结账”；
    - 未全部关账的区间仍显示核对底稿，同时明确提示不可作为正式出表依据；
    - 控制科目辅助合计与总账四列不勾稽时显示差异，并标注“不可正式出表”。
    """
    context = _period_context(session, ledger)
    period = context.period
    open_month_selected = context.open_month_selected
    # 还没有任何已关账月份时，把当前开放月作为缺省视图，避免空白页。
    if (
        period is None
        and not context.open_month_requested
        and context.open_month is not None
    ):
        period = open_month_report_period(
            session, ledger.id, context.open_month.as_of
        )
        open_month_selected = period is not None

    selected_key = period.key if period is not None else None
    period_param = "open" if open_month_selected else context.selected_key

    result = None
    error: str | None = None
    note: str | None = None
    if period is not None:
        start_date, end_date = period.window
        if end_date < ledger.opening_date:
            note = (
                f"所选区间 {period.start_date} 至 {period.end_date} 早于建账日 "
                f"{ledger.opening_date}，没有可列示的往来余额。"
            )
        else:
            try:
                result = counterparty_ledger(
                    session, ledger.id, start_date, end_date
                )
            except LedgerError as exc:
                error = str(exc)

    return render_template(
        "reports_v2/counterparties.html",
        ledger=ledger,
        period=period,
        result=result,
        error=error,
        note=note,
        selected_period=period,
        selected_key=selected_key,
        selected_year=context.selected_year,
        periods=context.periods,
        year_options=context.year_options,
        picker_endpoint="reports_v2.counterparty_ledger_page",
        open_month=context.open_month,
        open_month_requested=context.open_month_requested,
        open_month_selected=open_month_selected,
        period_param=period_param,
    )


# 供应用工厂/测试显式注册；主应用由 app/web/__init__.py 注册该蓝图。
def init_app(app) -> None:
    app.register_blueprint(bp)


register = init_app
