"""V2 项目核算辅助余额表与人生台账页面（只读）。

对应 ``docs/UI_V2_AND_PERSONAL_REPORTING_DESIGN.md`` 第 6、7 节：

- ``/reports/projects``：按固定 19 区间取 ``periods`` 起止日，再调用
  ``project_balance`` 展开资产负债表科目；未归项目单独成行，项目合计与
  报表科目余额的差异显式展示，不静默丢数。
- ``/life``：领域台账（财务/非财务）与近期事项记录。
- ``/life/<domain>``：单个领域的事项时间线，只读。

本模块不写任何表，也不提供新增/编辑表单；金额展示统一走 Jinja
``money`` 过滤器（库内仍为整数分）。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from types import SimpleNamespace
from urllib.parse import urlencode

from flask import Blueprint, abort, redirect, render_template, request, url_for
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..models import (
    AccountingPeriod,
    Ledger,
    LedgerObject,
    LifeLedger,
    LifeRecord,
    Voucher,
)
from ..services.dimensions import list_dimension_types
from ..services.errors import ValidationError
from ..services.life import (
    DEFAULT_NON_FINANCIAL_DOMAIN_MAP,
    DEFAULT_NON_FINANCIAL_DOMAINS,
    get_life_ledger_by_domain,
    list_life_ledgers,
    list_life_records,
    parse_attachment_ids,
)
from ..services.periods import (
    build_period_key,
    get_report_period,
    list_report_periods,
)
from ..services.pivot import (
    PIVOT_DIMENSION_ORDER,
    PivotDimensionColumn,
    pivot_balance,
    resolve_dimension_columns,
)
from .views import ledger_required

#: 独立蓝图；由 ``app.web.init_app`` 注册。路由路径沿用现有约定的绝对路径。
bp = Blueprint("life", __name__)


def init_app(app) -> None:
    """供应用工厂显式注册本蓝图（root 在 ``app/web/__init__.py`` 调用）。"""
    app.register_blueprint(bp)


register = init_app

LIFE_KIND_LABELS = {
    "financial": "财务台账",
    "non_financial": "非财务台账",
}

#: 人生台账总览展示的近期记录条数。
RECENT_RECORD_LIMIT = 10

#: 财务类固定入口：全部链到既有专业页面，``/life`` 本身不提供表单。
FINANCIAL_PAGE_ENTRIES: tuple[dict[str, str], ...] = (
    {
        "name": "资产与负债",
        "description": "资产、债务对象与台账科目覆盖。",
        "endpoint": "web.ledger_list",
        "icon": "wallet",
    },
    {
        "name": "房租",
        "description": "合同条款、付款计划与月度计提。",
        "endpoint": "web.rent_contract_list",
        "icon": "house",
    },
    {
        "name": "分期",
        "description": "期次、剩余本金与未来利息。",
        "endpoint": "web.installment_list",
        "icon": "credit-card",
    },
    {
        "name": "信用卡",
        "description": "已出账、未出账消费与账单状态。",
        "endpoint": "web.card_transaction_list",
        "icon": "list",
    },
)

#: 非财务默认领域的图标（对应 base.html 的 SVG sprite id）。
DEFAULT_DOMAIN_ICONS = {
    "health": "spark",
    "learning": "book",
    "career": "chart",
    "travel": "calendar",
    "family": "house",
    "major_event": "layers",
}

#: 已建财务领域的说明；未知自定义财务领域回退到通用说明。
FINANCIAL_DOMAIN_DESCRIPTIONS = {
    "assets": "资产、负债与台账科目覆盖。",
    "rent": "房租合同与付款记录。",
    "installment": "分期计划与还款记录。",
    "credit_card": "信用卡消费与账单记录。",
}


@dataclass(frozen=True)
class LifeDomainEntry:
    """``/life`` 目录项：真实 LifeLedger 行或默认领域占位。"""

    domain: LifeLedger | SimpleNamespace
    record_count: int
    has_ledger: bool
    description: str
    icon: str


# ---------------------------------------------------------------------------
# 项目核算辅助余额表
# ---------------------------------------------------------------------------


def _latest_closed_month(
    session: Session, ledger_id: int
) -> AccountingPeriod | None:
    return session.scalar(
        select(AccountingPeriod)
        .where(
            AccountingPeriod.ledger_id == ledger_id,
            AccountingPeriod.status == "closed",
        )
        .order_by(AccountingPeriod.year.desc(), AccountingPeriod.month.desc())
        .limit(1)
    )


def _default_period_key(session: Session, ledger: Ledger) -> str:
    """默认选最近关账月；从未关账时选当前月（不早于建账月）。"""
    latest = _latest_closed_month(session, ledger.id)
    if latest is not None:
        return build_period_key(latest.year, "month", latest.month)

    today = date.today()
    opening = ledger.opening_date
    if (today.year, today.month) < (opening.year, opening.month):
        return build_period_key(opening.year, "month", opening.month)
    return build_period_key(today.year, "month", today.month)


def _resolve_period(session: Session, ledger: Ledger):
    """取请求的 period；非法 key 回退默认区间并把中文原因交给页面。"""
    requested = (request.args.get("period") or "").strip()
    if requested:
        try:
            return get_report_period(session, ledger.id, requested), None
        except ValidationError as exc:
            return (
                get_report_period(
                    session, ledger.id, _default_period_key(session, ledger)
                ),
                str(exc),
            )
    return (
        get_report_period(
            session, ledger.id, _default_period_key(session, ledger)
        ),
        None,
    )


def _pivot_dimension_options(
    session: Session, ledger: Ledger
) -> tuple[PivotDimensionColumn, ...]:
    """页面上可勾选的固定三类维度（项目、客户、供应商），保持固定顺序。"""
    codes = {
        dimension_type.code
        for dimension_type in list_dimension_types(session, ledger.id)
    }
    present = [code for code in PIVOT_DIMENSION_ORDER if code in codes]
    if not present:
        return ()
    return resolve_dimension_columns(session, ledger.id, present)


def _flatten_dimension_args(values: list[str]) -> list[str]:
    """把 dims=a,b 与表单重复参数 dims=a&dims=b 统一展平。"""
    codes: list[str] = []
    for raw in values:
        for part in (raw or "").split(","):
            code = part.strip()
            if code:
                codes.append(code)
    return codes


@bp.get("/reports/projects")
@ledger_required
def project_balance_page(session: Session, ledger: Ledger):
    """项目/客户/供应商多维透视辅助余额表。

    GET 参数：

    - ``period``：固定报表区间 key（缺省取最近关账月）；
    - ``dims``：逗号分隔的维度类型编码（缺省 ``project``）。页面只提供
      项目/客户/供应商三类勾选框，列顺序固定，不随勾选顺序变化。

    未选择任何维度、未知维度或服务勾稽失败时都会在页面上显式提示，
    不会静默出表；表单勾选多个维度时 302 到固定顺序的规范 URL。
    """
    period, error = _resolve_period(session, ledger)
    periods = list_report_periods(session, ledger.id, period.year)
    dimension_options = _pivot_dimension_options(session, ledger)
    available_codes = {column.type_code for column in dimension_options}

    raw_dimension_args = request.args.getlist("dims")
    requested = _flatten_dimension_args(raw_dimension_args)
    selected_codes: tuple[str, ...] = ()
    columns: tuple[PivotDimensionColumn, ...] = ()
    page_error: str | None = None

    if not raw_dimension_args:
        # 缺省视图与旧项目表一致：只按 project 展开。
        requested = ["project"] if "project" in available_codes else []
        if not requested:
            page_error = "账套未初始化项目维度主数据，暂不能出透视表。"
    elif not requested:
        page_error = "请至少勾选一个维度（项目、客户、供应商）。"

    if page_error is None:
        try:
            columns = resolve_dimension_columns(
                session, ledger.id, requested
            )
        except ValidationError as exc:
            page_error = str(exc)
            selected_codes = tuple(
                code for code in requested if code in available_codes
            )
        else:
            selected_codes = tuple(column.type_code for column in columns)
            if len(raw_dimension_args) > 1 and error is None:
                # 表单里的多个复选框天然是重复参数；转到逗号分隔的规范 URL。
                canonical = ",".join(selected_codes)
                query = urlencode(
                    {"period": period.key, "dims": canonical}, safe=","
                )
                return redirect(
                    f"{url_for('life.project_balance_page')}?{query}",
                    code=302,
                )

    report = None
    note = None
    if page_error is None:
        # 起始年度使用实际取数窗口：建账前月份不补 0，从建账日（含）起算。
        start_date, end_date = period.window
        if end_date < ledger.opening_date:
            note = (
                f"所选区间 {period.start_date} 至 {period.end_date} 早于建账日 "
                f"{ledger.opening_date}，没有可列示的项目余额。"
            )
        else:
            try:
                report = pivot_balance(
                    session,
                    ledger.id,
                    start_date,
                    end_date,
                    dimensions=selected_codes,
                )
            except ValidationError as exc:
                page_error = str(exc)

    messages = [message for message in (error, page_error) if message]
    return render_template(
        "projects/index.html",
        ledger=ledger,
        period=period,
        periods=periods,
        report=report,
        note=note,
        error="；".join(messages) or None,
        dimension_options=dimension_options,
        selected_codes=selected_codes,
    )


# ---------------------------------------------------------------------------
# 人生台账
# ---------------------------------------------------------------------------


def _record_counts(session: Session, ledger_id: int) -> dict[int, int]:
    rows = session.execute(
        select(LifeRecord.life_ledger_id, func.count(LifeRecord.id))
        .join(LifeLedger, LifeLedger.id == LifeRecord.life_ledger_id)
        .where(LifeLedger.ledger_id == ledger_id)
        .group_by(LifeRecord.life_ledger_id)
    )
    return {int(life_ledger_id): int(count) for life_ledger_id, count in rows}


def _life_entry(
    life_ledger: LifeLedger, record_count: int
) -> LifeDomainEntry:
    definition = DEFAULT_NON_FINANCIAL_DOMAIN_MAP.get(life_ledger.domain)
    if definition is not None:
        description = definition.description
    elif life_ledger.kind == "financial":
        description = FINANCIAL_DOMAIN_DESCRIPTIONS.get(
            life_ledger.domain, "财务领域时间线。"
        )
    else:
        description = "自定义领域。"
    return LifeDomainEntry(
        domain=life_ledger,
        record_count=record_count,
        has_ledger=True,
        description=description,
        icon=DEFAULT_DOMAIN_ICONS.get(
            life_ledger.domain,
            "wallet" if life_ledger.kind == "financial" else "layers",
        ),
    )


def _life_directory(
    ledgers: list[LifeLedger], counts: dict[int, int]
) -> tuple[list[LifeDomainEntry], list[LifeDomainEntry]]:
    """把实际领域与默认非财务领域合并成页面目录。

    财务类只列实际存在的 ``LifeLedger``；非财务类先按固定默认顺序展示，
    没有行的领域用占位项补足，再追加默认目录之外的自定义领域。
    """
    financial: list[LifeDomainEntry] = []
    non_financial: list[LifeDomainEntry] = []
    for item in ledgers:
        entry = _life_entry(item, counts.get(item.id, 0))
        if item.kind == "financial":
            financial.append(entry)
        else:
            non_financial.append(entry)

    actual_non_financial = {entry.domain.domain: entry for entry in non_financial}
    existing_domains = {item.domain for item in ledgers}
    ordered: list[LifeDomainEntry] = []
    for definition in DEFAULT_NON_FINANCIAL_DOMAINS:
        actual = actual_non_financial.get(definition.domain)
        if actual is not None:
            ordered.append(actual)
            continue
        # 领域存在但被标成财务类时，不重复放进非财务默认目录。
        if definition.domain in existing_domains:
            continue
        ordered.append(
            LifeDomainEntry(
                domain=SimpleNamespace(
                    id=None,
                    ledger_id=None,
                    domain=definition.domain,
                    name=definition.name,
                    kind="non_financial",
                    active=True,
                ),
                record_count=0,
                has_ledger=False,
                description=definition.description,
                icon=DEFAULT_DOMAIN_ICONS.get(definition.domain, "layers"),
            )
        )
    ordered.extend(
        entry
        for entry in non_financial
        if entry.domain.domain not in DEFAULT_NON_FINANCIAL_DOMAIN_MAP
    )
    return financial, ordered


@bp.get("/life")
@ledger_required
def life_index(session: Session, ledger: Ledger):
    ledgers = list_life_ledgers(session, ledger.id, include_inactive=True)
    counts = _record_counts(session, ledger.id)
    financial, non_financial = _life_directory(ledgers, counts)

    domains_by_id = {item.id: item for item in ledgers}
    recent = list(
        session.scalars(
            select(LifeRecord)
            .join(LifeLedger, LifeLedger.id == LifeRecord.life_ledger_id)
            .where(LifeLedger.ledger_id == ledger.id)
            .order_by(LifeRecord.occurred_on.desc(), LifeRecord.id.desc())
            .limit(RECENT_RECORD_LIMIT)
        )
    )
    recent_rows = [
        (record, domains_by_id.get(record.life_ledger_id)) for record in recent
    ]

    return render_template(
        "life/index.html",
        ledger=ledger,
        financial_pages=FINANCIAL_PAGE_ENTRIES,
        financial=financial,
        non_financial=non_financial,
        recent_rows=recent_rows,
        recent_limit=RECENT_RECORD_LIMIT,
    )


@bp.get("/life/<domain>")
@ledger_required
def life_domain(session: Session, ledger: Ledger, domain: str):
    try:
        life_ledger = get_life_ledger_by_domain(session, ledger.id, domain)
    except ValidationError:
        abort(404)

    is_default = False
    if life_ledger is None:
        # 默认非财务领域没有 LifeLedger 行时不写库，用占位对象渲染空时间线。
        definition = DEFAULT_NON_FINANCIAL_DOMAIN_MAP.get(domain.strip())
        if definition is None:
            abort(404)
        is_default = True
        life_ledger = SimpleNamespace(
            id=None,
            ledger_id=ledger.id,
            domain=definition.domain,
            name=definition.name,
            kind="non_financial",
            active=True,
        )
        records: list[LifeRecord] = []
    else:
        records = list_life_records(session, ledger.id, life_ledger.id)

    available_years = sorted({record.occurred_on.year for record in records}, reverse=True)
    year_choice = request.args.get("year", type=int)
    selected_year = year_choice if year_choice in available_years else next(iter(available_years), None)
    records = [record for record in records if record.occurred_on.year == selected_year]

    voucher_ids = {
        record.linked_voucher_id
        for record in records
        if record.linked_voucher_id is not None
    }
    object_ids = {
        record.linked_object_id
        for record in records
        if record.linked_object_id is not None
    }
    vouchers = (
        {
            voucher.id: voucher
            for voucher in session.scalars(
                select(Voucher).where(Voucher.id.in_(voucher_ids))
            )
        }
        if voucher_ids
        else {}
    )
    ledger_objects = (
        {
            item.id: item
            for item in session.scalars(
                select(LedgerObject).where(LedgerObject.id.in_(object_ids))
            )
        }
        if object_ids
        else {}
    )

    timeline = [
        {
            "record": record,
            "voucher": vouchers.get(record.linked_voucher_id),
            "ledger_object": ledger_objects.get(record.linked_object_id),
            "attachment_count": len(parse_attachment_ids(record)),
        }
        for record in records
    ]

    records_by_month: dict[int, list[dict]] = {}
    for item in reversed(timeline):
        records_by_month.setdefault(item["record"].occurred_on.month, []).append(item)
    timeline_months = [
        (f"{selected_year:04d}-{month:02d}", records_by_month.get(month, []))
        for month in range(1, 13)
    ] if selected_year is not None else []
    return render_template(
        "life/domain.html",
        ledger=ledger,
        life_ledger=life_ledger,
        kind_label=LIFE_KIND_LABELS.get(
            life_ledger.kind, life_ledger.kind
        ),
        is_default=is_default,
        timeline=timeline,
        timeline_months=timeline_months,
        available_years=available_years,
        selected_year=selected_year,
        records_count=len(records),
    )
