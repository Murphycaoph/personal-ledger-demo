"""会计期间：按月自动建期、关账锁定。

期间状态只有 open / closed。关账后拒绝任何过账；跨期更正走当期冲销，
不修改已锁定期间的历史凭证（对应 ACCOUNTING_POLICY「更正与关账」）。

文件末尾另有 V2 报表区间（19 个固定区间、关账可用性、上期可比）。那组函数
只读，不建期也不改关账状态，原有按月接口保持兼容。
"""

from __future__ import annotations

import calendar
import re
from dataclasses import dataclass
from datetime import date

from sqlalchemy import func, select
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from ..models import AccountingPeriod, Ledger, Voucher
from ..models.ledger import utcnow
from .errors import NotFoundError, ValidationError
from .mapping import resolve_version_or_none


def month_bounds(year: int, month: int) -> tuple[date, date]:
    return date(year, month, 1), date(year, month, calendar.monthrange(year, month)[1])


def get_period(
    session: Session, ledger_id: int, year: int, month: int
) -> AccountingPeriod | None:
    return session.scalar(
        select(AccountingPeriod).where(
            AccountingPeriod.ledger_id == ledger_id,
            AccountingPeriod.year == year,
            AccountingPeriod.month == month,
        )
    )


def ensure_period(session: Session, ledger_id: int, day: date) -> AccountingPeriod:
    """取期间；不存在则按需建期（默认开放）。

    用 INSERT ... ON CONFLICT DO NOTHING 建期，避免两个并发过账同时为新月份
    建期时撞唯一键（SQLite 本地库，文档已确定只支持 SQLite）。
    """
    period = get_period(session, ledger_id, day.year, day.month)
    if period is not None:
        return period
    session.execute(
        sqlite_insert(AccountingPeriod)
        .values(
            ledger_id=ledger_id,
            year=day.year,
            month=day.month,
            status="open",
        )
        .on_conflict_do_nothing(index_elements=["ledger_id", "year", "month"])
    )
    period = get_period(session, ledger_id, day.year, day.month)
    if period is None:
        raise ValidationError(f"无法创建 {day.year} 年 {day.month} 月会计期间")
    return period


def latest_closed_period(
    session: Session, ledger_id: int
) -> AccountingPeriod | None:
    """最近一个已关账期间；用于阻止向已关账截止月及以前补账。"""
    return session.scalar(
        select(AccountingPeriod)
        .where(
            AccountingPeriod.ledger_id == ledger_id,
            AccountingPeriod.status == "closed",
        )
        .order_by(AccountingPeriod.year.desc(), AccountingPeriod.month.desc())
        .limit(1)
    )


def require_open_period(
    session: Session, ledger_id: int, day: date
) -> AccountingPeriod:
    period = get_period(session, ledger_id, day.year, day.month)
    if period is not None and period.status != "open":
        raise ValidationError(f"{period.year} 年 {period.month} 月已锁定，不能过账")
    closed = latest_closed_period(session, ledger_id)
    if closed is not None and (day.year, day.month) <= (
        closed.year,
        closed.month,
    ):
        raise ValidationError(
            f"{closed.year} 年 {closed.month} 月已关账，"
            f"不能在 {day.year} 年 {day.month} 月补记账或新建期间"
        )
    period = ensure_period(session, ledger_id, day)
    if period.status != "open":
        raise ValidationError(f"{period.year} 年 {period.month} 月已锁定，不能过账")
    return period


def close_period(
    session: Session,
    ledger_id: int,
    year: int,
    month: int,
    *,
    enforce_cashflow: bool = True,
) -> AccountingPeriod:
    period = get_period(session, ledger_id, year, month)
    if period is None:
        raise NotFoundError(f"{year} 年 {month} 月没有账务记录，无法关账")
    if period.status == "closed":
        raise ValidationError(f"{year} 年 {month} 月已经锁定")
    ledger = session.get(Ledger, ledger_id)
    if ledger is None:
        raise NotFoundError("账套不存在")
    if (year, month) < (ledger.opening_date.year, ledger.opening_date.month):
        raise ValidationError("不能关账早于建账月份")
    closed_after = latest_closed_period(session, ledger_id)
    if closed_after is not None and (year, month) < (
        closed_after.year,
        closed_after.month,
    ):
        raise ValidationError(
            f"已存在更晚的关账月份 {closed_after.year} 年 {closed_after.month} 月，"
            "不能倒序关账"
        )
    # 必须按月份顺序关账：否则后月锁定后仍能从前期补账，改写已关账的累计余额。
    cursor_year, cursor_month = ledger.opening_date.year, ledger.opening_date.month
    while (cursor_year, cursor_month) < (year, month):
        prior = get_period(session, ledger_id, cursor_year, cursor_month)
        if prior is not None and prior.status != "closed":
            voucher_count = session.scalar(
                select(func.count())
                .select_from(Voucher)
                .where(Voucher.period_id == prior.id)
            )
            if voucher_count:
                raise ValidationError(
                    f"请按月份顺序关账：{cursor_year} 年 {cursor_month} 月尚未关账"
                    f"（还有 {voucher_count} 张凭证/草稿）"
                )
            # 历史遗留的空开放期间：顺带关闭，避免它永久卡住后续关账
            prior.status = "closed"
            prior.closed_at = utcnow()
            version = resolve_version_or_none(
                session, ledger_id, month_bounds(cursor_year, cursor_month)[1]
            )
            if version is not None:
                prior.mapping_version_id = version.id
            session.flush()
        if prior is None:
            start, end = month_bounds(cursor_year, cursor_month)
            posted = session.scalar(
                select(func.count())
                .select_from(Voucher)
                .where(
                    Voucher.ledger_id == ledger_id,
                    Voucher.status == "posted",
                    Voucher.posting_date >= start,
                    Voucher.posting_date <= end,
                )
            )
            if posted:
                raise ValidationError(
                    f"请按月份顺序关账：{cursor_year} 年 {cursor_month} 月尚未关账"
                )
        cursor_month += 1
        if cursor_month > 12:
            cursor_month = 1
            cursor_year += 1
    drafts = session.scalar(
        select(func.count())
        .select_from(Voucher)
        .where(Voucher.period_id == period.id, Voucher.status == "draft")
    )
    if drafts:
        raise ValidationError(f"期间内还有 {drafts} 张草稿凭证，不能关账")
    # 锁期入口统一强制银行流水/对账门禁：close_month 之外直接调用
    # close_period 也不能绕过 A01/A02。局部导入避免模块级依赖成环。
    from .bank import assert_bank_close_ready

    assert_bank_close_ready(session, ledger_id, month_bounds(year, month)[1])
    # 锁期入口统一强制信用卡门禁：close_month 之外直接调用 close_period
    # 也不能绕过。局部导入避免 periods 模块顶层依赖账单服务；卡账户不在
    # 纳管范围时本检查为空操作。
    from .card_reconciliation import assert_card_reconciled

    assert_card_reconciled(session, ledger_id, month_bounds(year, month)[1])
    if enforce_cashflow:
        # 局部导入避免与 cashflow -> periods 的模块级依赖成环
        from .cashflow import assert_period_ready_to_close

        assert_period_ready_to_close(session, ledger_id, year, month)
    period.status = "closed"
    period.closed_at = utcnow()
    # 锁定当时解析到的映射版本，复算沿用该版本
    version = resolve_version_or_none(
        session, ledger_id, month_bounds(year, month)[1]
    )
    if version is not None:
        period.mapping_version_id = version.id
    # autoflush 关闭时，同一事务内后续的截止检查必须能读到关账状态
    session.flush()
    return period


def list_periods(session: Session, ledger_id: int) -> list[AccountingPeriod]:
    return list(
        session.scalars(
            select(AccountingPeriod)
            .where(AccountingPeriod.ledger_id == ledger_id)
            .order_by(AccountingPeriod.year, AccountingPeriod.month)
        )
    )


# ---------------------------------------------------------------------------
# V2 报表区间：每个自然年固定 19 个（12 月 + 4 季 + 2 半年 + 1 全年）
# ---------------------------------------------------------------------------
#
# 设计见 docs/UI_V2_AND_PERSONAL_REPORTING_DESIGN.md 第 3 节、
# docs/REPORT_RULES.md「起始年度实际存量区间」：
# - key 形如 2027-M04 / 2027-Q1 / 2027-H1 / 2027-FY；
# - 只有组成月份全部 closed 的区间才 available，禁用时列出未关账月份；
# - 起始年度（1 月 1 日之后建账）的实际取数起点取 max(自然起点, 建账日)，
#   覆盖月份从建账月起算，H2/Q4/FY 照常生成；
# - 起始年度所有区间不做环比；上期部分覆盖时本期也不做环比；
# - 上期：月→上月、季→上季、半年→上个半年、全年→上一年；
# - 第一年（上期整段早于建账月）没有上期，prior_key 为 None；
# - 不支持 YTD、累计或自定义起止日期。
#
# 这组函数只读：可用性完全由 accounting_periods.status 推导，不自动建期。

_FIXED_KINDS = {"month": 12, "quarter": 4, "half": 2, "year": 1}
REPORT_PERIOD_KINDS = ("month", "quarter", "half", "year")
_PERIOD_KEY_RE = re.compile(r"^([0-9]{4})-(M(?:0[1-9]|1[0-2])|Q[1-4]|H[12]|FY)$")


@dataclass(frozen=True)
class PeriodSpec:
    """固定报表区间的结构定义；尚未结合账套关账状态。"""

    year: int
    kind: str
    ordinal: int

    def __post_init__(self) -> None:
        if self.kind not in _FIXED_KINDS:
            raise ValidationError(
                f"不支持的报表区间类型 {self.kind!r}；"
                "只允许 month/quarter/half/year"
            )
        if not 1 <= self.year <= 9999:
            raise ValidationError(f"报表区间年份超出范围：{self.year}")
        max_ordinal = _FIXED_KINDS[self.kind]
        if not 1 <= self.ordinal <= max_ordinal:
            raise ValidationError(
                f"{self.kind} 的序号必须在 1..{max_ordinal}：{self.ordinal}"
            )

    @property
    def key(self) -> str:
        if self.kind == "month":
            return f"{self.year}-M{self.ordinal:02d}"
        if self.kind == "quarter":
            return f"{self.year}-Q{self.ordinal}"
        if self.kind == "half":
            return f"{self.year}-H{self.ordinal}"
        return f"{self.year}-FY"

    @property
    def months(self) -> tuple[int, ...]:
        if self.kind == "month":
            return (self.ordinal,)
        if self.kind == "quarter":
            first = (self.ordinal - 1) * 3 + 1
            return (first, first + 1, first + 2)
        if self.kind == "half":
            return tuple(range(1, 7)) if self.ordinal == 1 else tuple(range(7, 13))
        return tuple(range(1, 13))

    @property
    def start_date(self) -> date:
        return date(self.year, self.months[0], 1)

    @property
    def end_date(self) -> date:
        month = self.months[-1]
        return date(self.year, month, calendar.monthrange(self.year, month)[1])


@dataclass(frozen=True)
class ReportPeriod:
    """结合账套关账状态后的固定报表区间。

    只有 ``available`` 为真才允许出表；禁用原因具体列出未关账月份，例如
    ``5、6 月未关账``、``5–12 月未关账``（对应设计稿 3.2）。``prior_key``
    为 None 表示第一年/第一期没有可比上期；上期存在但未全部关账时
    ``prior_available=False``，并在禁用原因中说明。

    ``start_date`` 仍是自然区间起点；``actual_start_date`` 才是实际取数
    起点（起始年度为 max(自然起点, 建账日)），``coverage_label`` 标注
    建账后实际覆盖的月份。``comparison_suppressed`` 为真时不做环比，
    中文原因见 ``not_comparable_reason``。
    """

    key: str
    year: int
    kind: str
    ordinal: int
    start_date: date
    end_date: date
    months: tuple[int, ...]
    unclosed_months: tuple[int, ...]
    available: bool
    disabled_reason: str | None
    prior_key: str | None
    prior_start_date: date | None
    prior_end_date: date | None
    prior_available: bool
    prior_disabled_reason: str | None
    # 起始年度/部分覆盖口径（Phase 4）：start_date 仍是自然起点，
    # actual_start_date 才是报表实际取数起点（精确到日）。
    actual_start_date: date
    coverage_months: tuple[int, ...]
    coverage_label: str | None
    partial_coverage: bool
    comparison_suppressed: bool
    not_comparable_reason: str | None

    @property
    def label(self) -> str:
        """选择器里的短标签：``4 月`` / ``Q1`` / ``H1`` / ``全年``。"""
        if self.kind == "month":
            return f"{self.ordinal} 月"
        if self.kind == "quarter":
            return f"Q{self.ordinal}"
        if self.kind == "half":
            return f"H{self.ordinal}"
        return "全年"

    @property
    def enabled(self) -> bool:
        """UI 用词：该区间是否可选。与 available 同义。"""
        return self.available

    @property
    def comparable(self) -> bool:
        """本期可选且上期已关账，才能做环比。

        起始年度与部分覆盖区间由 comparison_suppressed 标记；抑制时
        prior_available 一定为 False，因此这里自然不可比。
        """
        return self.available and self.prior_available

    @property
    def window(self) -> tuple[date, date]:
        """报表实际取数窗口（含首尾日），只在 available 区间上使用。

        所有报表调用方统一传本窗口，不再另传“自然起点”第二参数：
        起始年度 Q4/H2/FY 的起点是 max(自然起始日, 建账日)。
        """
        return self.actual_start_date, self.end_date

    def to_dict(self) -> dict[str, object]:
        """JSON 友好的平面结构，供 Web/报告层直接序列化。"""
        return {
            "key": self.key,
            "year": self.year,
            "kind": self.kind,
            "ordinal": self.ordinal,
            "label": self.label,
            "start_date": self.start_date.isoformat(),
            "end_date": self.end_date.isoformat(),
            "months": list(self.months),
            "actual_start_date": self.actual_start_date.isoformat(),
            "coverage_months": list(self.coverage_months),
            "coverage_label": self.coverage_label,
            "partial_coverage": self.partial_coverage,
            "comparison_suppressed": self.comparison_suppressed,
            "not_comparable_reason": self.not_comparable_reason,
            "unclosed_months": list(self.unclosed_months),
            "available": self.available,
            "enabled": self.available,
            "disabled_reason": self.disabled_reason,
            "prior_key": self.prior_key,
            "prior_start_date": (
                self.prior_start_date.isoformat()
                if self.prior_start_date is not None
                else None
            ),
            "prior_end_date": (
                self.prior_end_date.isoformat()
                if self.prior_end_date is not None
                else None
            ),
            "prior_available": self.prior_available,
            "prior_disabled_reason": self.prior_disabled_reason,
            "comparable": self.comparable,
        }


def build_period_key(year: int, kind: str, ordinal: int = 1) -> str:
    """构造并校验区间 key，例如 ``build_period_key(2027, "month", 4)``。"""
    return PeriodSpec(year=year, kind=kind, ordinal=ordinal).key


def parse_period_key(key: str) -> PeriodSpec:
    """解析区间 key；拒绝 YTD、累计区间和自定义起止日期。"""
    text = key.strip() if isinstance(key, str) else ""
    match = _PERIOD_KEY_RE.match(text)
    if match is None:
        raise ValidationError(
            f"不支持的报表区间 {key!r}：只允许 YYYY-Mnn、YYYY-Qn、YYYY-Hn、"
            "YYYY-FY；不支持 YTD 或自定义起止日期"
        )
    year = int(match.group(1))
    code = match.group(2)
    if code == "FY":
        return PeriodSpec(year=year, kind="year", ordinal=1)
    kind = {"M": "month", "Q": "quarter", "H": "half"}[code[0]]
    return PeriodSpec(year=year, kind=kind, ordinal=int(code[1:]))


def prior_period_key(key: str) -> str | None:
    """仅按日历推算上期 key（不判断账套建账日与关账状态）。"""
    prior = _prior_spec(parse_period_key(key))
    return None if prior is None else prior.key


def report_period_bounds(key: str) -> tuple[date, date]:
    """区间的自然起止日期（含首尾）。"""
    spec = parse_period_key(key)
    return spec.start_date, spec.end_date


def list_report_periods(
    session: Session, ledger_id: int, year: int
) -> list[ReportPeriod]:
    """某自然年的固定 19 个区间，顺序即报表选择器顺序。

    可用性严格按 ``AccountingPeriod.status == "closed"`` 判断：没有凭证因而
    没有建期的空月份不会被当成已关账（本函数只读，不补建期间），禁用原因
    会把这些月份列出来。
    """
    ledger = _require_ledger(session, ledger_id)
    specs = (
        [PeriodSpec(year, "month", month) for month in range(1, 13)]
        + [PeriodSpec(year, "quarter", quarter) for quarter in range(1, 5)]
        + [PeriodSpec(year, "half", half) for half in (1, 2)]
        + [PeriodSpec(year, "year", 1)]
    )
    years = {year} if year <= 1 else {year, year - 1}
    closed = _closed_months_by_year(session, ledger_id, years)
    return [
        _build_report_period(
            spec,
            closed_months=closed,
            opening_date=ledger.opening_date,
        )
        for spec in specs
    ]


def get_report_period(session: Session, ledger_id: int, key: str) -> ReportPeriod:
    """按 key 取单个区间；即使不可选也返回完整信息。"""
    spec = parse_period_key(key)
    ledger = _require_ledger(session, ledger_id)
    prior = _prior_spec(spec)
    years = {spec.year}
    if prior is not None:
        years.add(prior.year)
    closed = _closed_months_by_year(session, ledger_id, years)
    return _build_report_period(
        spec,
        closed_months=closed,
        opening_date=ledger.opening_date,
    )


def require_available_report_period(
    session: Session, ledger_id: int, key: str
) -> ReportPeriod:
    """返回可用区间；未全部关账时抛出带具体月份的 ValidationError。"""
    period = get_report_period(session, ledger_id, key)
    if not period.available:
        raise ValidationError(f"{period.key} 不可选：{period.disabled_reason}")
    return period


def _prior_spec(spec: PeriodSpec) -> PeriodSpec | None:
    if spec.kind == "month":
        if spec.ordinal > 1:
            return PeriodSpec(spec.year, "month", spec.ordinal - 1)
        return PeriodSpec(spec.year - 1, "month", 12) if spec.year > 1 else None
    if spec.kind == "quarter":
        if spec.ordinal > 1:
            return PeriodSpec(spec.year, "quarter", spec.ordinal - 1)
        return PeriodSpec(spec.year - 1, "quarter", 4) if spec.year > 1 else None
    if spec.kind == "half":
        if spec.ordinal == 2:
            return PeriodSpec(spec.year, "half", 1)
        return PeriodSpec(spec.year - 1, "half", 2) if spec.year > 1 else None
    return PeriodSpec(spec.year - 1, "year", 1) if spec.year > 1 else None


def _month_index(year: int, month: int) -> int:
    return year * 12 + month - 1


def _append_month_run(tokens: list[str], start: int, end: int) -> None:
    # 连续 3 个月以上压缩为“5–8”；两个月仍逐个列出，贴合设计稿“5、6 月”
    if end - start >= 2:
        tokens.append(f"{start}–{end}")
    else:
        tokens.extend(str(month) for month in range(start, end + 1))


def _format_unclosed_reason(months: tuple[int, ...]) -> str:
    tokens: list[str] = []
    run_start = run_end = months[0]
    for month in months[1:]:
        if month == run_end + 1:
            run_end = month
            continue
        _append_month_run(tokens, run_start, run_end)
        run_start = run_end = month
    _append_month_run(tokens, run_start, run_end)
    return f"{'、'.join(tokens)} 月未关账"


def _closed_months_by_year(
    session: Session, ledger_id: int, years: set[int]
) -> dict[int, set[int]]:
    wanted = {year for year in years if 1 <= year <= 9999}
    closed: dict[int, set[int]] = {year: set() for year in wanted}
    if not wanted:
        return closed
    rows = session.execute(
        select(AccountingPeriod.year, AccountingPeriod.month).where(
            AccountingPeriod.ledger_id == ledger_id,
            AccountingPeriod.status == "closed",
            AccountingPeriod.year.in_(sorted(wanted)),
        )
    )
    for year, month in rows:
        closed[year].add(month)
    return closed


def _require_ledger(session: Session, ledger_id: int) -> Ledger:
    ledger = session.get(Ledger, ledger_id)
    if ledger is None:
        raise NotFoundError("账套不存在")
    return ledger


def _coverage_label(year: int, months: tuple[int, ...]) -> str:
    """月粒度覆盖标签；上期取上期自己的年份，跨年标注正确。"""
    return f"覆盖 {year}-{months[0]:02d} 至 {year}-{months[-1]:02d}"


def _build_report_period(
    spec: PeriodSpec,
    *,
    closed_months: dict[int, set[int]],
    opening_date: date,
) -> ReportPeriod:
    """把自然区间与账套建账日、关账状态合成一个 ReportPeriod。

    口径（Phase 4，docs/REPORT_RULES.md「起始年度实际存量区间」）：
    - 实际取数起点 actual_start_date = max(自然区间起始日, 建账日)，精确到日；
    - 建账前月份不补 0、不计入 coverage_months；整段在建账前的区间不可出表；
    - 起始年度（1 月 1 日之后建账）所有区间不做环比；
    - 本期部分覆盖，或上期为部分覆盖时，同样不做环比（上期原因单独标注）。
    """
    closed = closed_months.get(spec.year, set())
    opening_year = opening_date.year
    opening_month = opening_date.month
    opening_index = _month_index(opening_year, opening_month)
    opening_label = f"{opening_year} 年 {opening_month} 月"
    # 只有自然月份不早于建账月才算实际覆盖；建账前月份不补 0、不计入覆盖月份。
    applicable = tuple(
        month
        for month in spec.months
        if _month_index(spec.year, month) >= opening_index
    )
    unclosed = tuple(month for month in applicable if month not in closed)
    available = bool(applicable) and not unclosed
    disabled_reason: str | None = None
    if not applicable:
        disabled_reason = f"早于建账日（{opening_label}）"
    elif unclosed:
        disabled_reason = _format_unclosed_reason(unclosed)

    # 实际取数起点精确到日：max(自然区间起始日, 建账日)，不做月初归一。
    # 整段早于建账日的区间按公式会得到晚于 natural end 的起点；它们一律
    # available=False，调用方必须先判断可用性，不能用该窗口取数。
    actual_start = max(spec.start_date, opening_date)
    if applicable:
        coverage_months = applicable
        partial_coverage = actual_start > spec.start_date
    else:
        # 建账前月份不补 0、不计入覆盖月份；也不标成“部分覆盖”。
        coverage_months = ()
        partial_coverage = False
    coverage_label = (
        _coverage_label(spec.year, coverage_months)
        if partial_coverage and coverage_months
        else None
    )

    # 起始年度 = 账套自当年 1 月 1 日之后建账；1 月 1 日建账的完整年度行为不变。
    startup_year = (
        spec.year == opening_year and opening_date > date(opening_year, 1, 1)
    )
    comparison_suppressed = startup_year or partial_coverage
    not_comparable_reason: str | None = None
    if startup_year:
        not_comparable_reason = f"起始年度不做环比（账套自 {opening_label}起）"
    elif partial_coverage:
        not_comparable_reason = f"本期{coverage_label}，覆盖月份不同，不做环比"

    prior = _prior_spec(spec)
    prior_key: str | None = None
    prior_start: date | None = None
    prior_end: date | None = None
    prior_available = False
    prior_disabled_reason: str | None
    prior_partial_reason: str | None = None
    if prior is None or (
        _month_index(prior.end_date.year, prior.end_date.month) < opening_index
    ):
        prior_disabled_reason = f"无上期（账套自 {opening_label}起）"
    else:
        # 抑制时若结构上存在上期，仍保留 prior_key，但 prior_available 一定为 False。
        prior_key = prior.key
        prior_start = prior.start_date
        prior_end = prior.end_date
        prior_closed = closed_months.get(prior.year, set())
        prior_applicable = tuple(
            month
            for month in prior.months
            if _month_index(prior.year, month) >= opening_index
        )
        prior_actual_start = max(prior.start_date, opening_date)
        prior_unclosed = tuple(
            month for month in prior_applicable if month not in prior_closed
        )
        if not prior_applicable:
            prior_disabled_reason = f"无上期（账套自 {opening_label}起）"
        elif prior_unclosed:
            prior_disabled_reason = (
                "上期未关账，无法环比：" + _format_unclosed_reason(prior_unclosed)
            )
        elif prior_actual_start > prior.start_date:
            # 上期只覆盖建账后月份：覆盖月份不同，本期不做环比。
            prior_partial_reason = (
                f"上期{_coverage_label(prior.year, prior_applicable)}，覆盖月份不同"
            )
            prior_disabled_reason = prior_partial_reason
        elif comparison_suppressed:
            prior_disabled_reason = not_comparable_reason
        else:
            prior_available = True
            prior_disabled_reason = None

    if not_comparable_reason is None and prior_partial_reason is not None:
        # 上期覆盖月份不同：本期数字仍出，但不能做环比。
        not_comparable_reason = prior_partial_reason

    return ReportPeriod(
        key=spec.key,
        year=spec.year,
        kind=spec.kind,
        ordinal=spec.ordinal,
        start_date=spec.start_date,
        end_date=spec.end_date,
        months=spec.months,
        unclosed_months=unclosed,
        available=available,
        disabled_reason=disabled_reason,
        prior_key=prior_key,
        prior_start_date=prior_start,
        prior_end_date=prior_end,
        prior_available=prior_available,
        prior_disabled_reason=prior_disabled_reason,
        actual_start_date=actual_start,
        coverage_months=coverage_months,
        coverage_label=coverage_label,
        partial_coverage=partial_coverage,
        comparison_suppressed=comparison_suppressed,
        not_comparable_reason=not_comparable_reason,
    )


# ---------------------------------------------------------------------------
# 未结账开放月：与正式 19 区间分开的只读月报入口
# ---------------------------------------------------------------------------
#
# 设计见 docs/DIMENSION_PIVOT_AND_CLOSEOUT_PLAN.md 第 5.3 节、
# docs/DIMENSION_PIVOT_AND_CLOSEOUT_REVIEW.md「开放月与正式期间分开」：
# - 当前开放月 = 最近已关账月之后的月份；从未关账取建账月；
# - 只能查看“当前开放月”，直接 URL / 服务调用统一走 require_open_month；
# - 数据起点不早于建账日，截止 as_of（自然日）；只取已过账凭证由报表服务保证；
# - 开放月不进入 19 区间列表，关账后自动转为正式区间；
# - 开放月不做环比、不写 VarianceNote、不做 AI 分析。


@dataclass(frozen=True)
class OpenMonth:
    """未结账的当前开放月；只用于本月报，不是正式报表区间。"""

    ledger_id: int
    year: int
    month: int
    key: str
    start_date: date
    end_date: date
    as_of: date
    data_cutoff_label: str
    status: str = "open"


def _next_month(year: int, month: int) -> tuple[int, int]:
    return (year + 1, 1) if month == 12 else (year, month + 1)


def current_open_month(
    session: Session, ledger_id: int, as_of: date | None = None
) -> OpenMonth | None:
    """当前开放月；没有可出表的开放月时返回 None。

    候选月 = 最近已关账月之后；从未关账时取建账月。候选月晚于 as_of
    所在月、或该月已被关账、或截断后起点晚于截止日时返回 None。
    """
    ledger = _require_ledger(session, ledger_id)
    today = as_of or date.today()
    closed = latest_closed_period(session, ledger_id)
    if closed is None:
        year, month = ledger.opening_date.year, ledger.opening_date.month
    else:
        year, month = _next_month(closed.year, closed.month)
    if (year, month) > (today.year, today.month):
        return None
    period = get_period(session, ledger_id, year, month)
    if period is not None and period.status != "open":
        # 防御性兜底：候选月已被关账时不能继续当开放月。
        return None
    first_day, last_day = month_bounds(year, month)
    start = max(first_day, ledger.opening_date)
    end = min(today, last_day)
    if end < start:
        return None
    return OpenMonth(
        ledger_id=ledger_id,
        year=year,
        month=month,
        key=f"{year}-M{month:02d}",
        start_date=start,
        end_date=end,
        as_of=today,
        data_cutoff_label=f"数据截至 {end.isoformat()}",
    )


def require_open_month(
    session: Session,
    ledger_id: int,
    year: int,
    month: int,
    as_of: date | None = None,
) -> OpenMonth:
    """只允许“当前开放月”；直接 URL 和服务调用统一在这里拒绝。"""
    open_month = current_open_month(session, ledger_id, as_of)
    if open_month is None:
        raise ValidationError(
            "当前没有开放月：最近关账月之后没有可出表的月份，"
            "或数据截止日早于建账日"
        )
    if (open_month.year, open_month.month) != (year, month):
        period = get_period(session, ledger_id, year, month)
        if period is not None and period.status == "closed":
            reason = f"{year} 年 {month} 月已关账"
        else:
            reason = f"{year} 年 {month} 月不是当前开放月"
        raise ValidationError(
            f"{reason}，只能查看当前开放月 {open_month.key}；"
            "未结账月只出本月报"
        )
    return open_month


def open_month_report_period(
    session: Session, ledger_id: int, as_of: date | None = None
) -> ReportPeriod | None:
    """把当前开放月转成只读 ReportPeriod；不写入 19 区间列表。

    available=True 只表示“当前开放月可出本月报”，
    comparison_suppressed=True 表示不显示上期/两期变动/变动率/原因，
    也不生成两期变动分析。正式报表可用性完全不受影响。
    """
    open_month = current_open_month(session, ledger_id, as_of)
    if open_month is None:
        return None
    not_comparable = "未结账开放月只出本月报，不做环比与变动分析"
    return ReportPeriod(
        key=open_month.key,
        year=open_month.year,
        kind="month",
        ordinal=open_month.month,
        # start_date 保留自然月语义；实际取数窗口是 actual_start_date。
        start_date=date(open_month.year, open_month.month, 1),
        end_date=open_month.end_date,
        months=(open_month.month,),
        unclosed_months=(open_month.month,),
        available=True,
        disabled_reason=None,
        prior_key=None,
        prior_start_date=None,
        prior_end_date=None,
        prior_available=False,
        prior_disabled_reason=not_comparable,
        actual_start_date=open_month.start_date,
        coverage_months=(open_month.month,),
        coverage_label=(
            f"{open_month.year}-{open_month.month:02d}"
            f"（未结账，数据截至 {open_month.end_date.isoformat()}）"
        ),
        partial_coverage=False,
        comparison_suppressed=True,
        not_comparable_reason=not_comparable,
    )
