"""Web 视图。

页面范围（路线图首批任务 5）：首页摘要、凭证录入/详情/冲销、序时账、
科目余额表（旧版兼容）、科目明细、台账对象余额、关账。

约束：
- 展示金额一律走 ``format_cents``（模板过滤器 ``money``），库内仍是整数分。
- 录入、冲销、关账都调用 ``app.services``，不在视图里写会计规则。
- ``LedgerError`` 一律显示为中文业务错误；录入失败重新渲染时回填 request.form。
"""

from __future__ import annotations

import json
from contextlib import contextmanager
from dataclasses import replace
from datetime import date, datetime
from functools import wraps
from pathlib import Path
from typing import Callable, Iterator, TypeVar

from flask import (
    current_app,
    flash,
    redirect,
    render_template,
    request,
    send_file,
    url_for,
)
from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session

from ..config import BASE_DIR
from ..db import get_session, session_scope
from ..money import format_cents
from ..models import (
    Account,
    AccountingPeriod,
    AssetCard,
    Attachment,
    AttachmentLink,
    CashflowAllocation,
    CashflowItem,
    DimensionItem,
    DimensionType,
    EconomicEvent,
    EntryLedgerObject,
    EntrySource,
    EventEntry,
    EventVoucher,
    GenerationRun,
    ImportBatch,
    Ledger,
    LedgerObject,
    LedgerObjectAccount,
    LoanCard,
    PendingLead,
    PrepaidCard,
    RawTransaction,
    ReceivableCard,
    Reconciliation,
    TransactionEvidence,
    Voucher,
    VoucherEntry,
)
from ..services.backup import create_backup, verify_backup
from ..services.cashflow import (
    AllocationPart,
    allocate,
    cash_flow,
    unclassified_entries,
)
from ..services.closing import close_month
from ..services.confirmations import confirm_drafts, post_batch_with_confirmations
from ..services.dimensions import entry_dimension_pairs
from ..services.drafts import (
    create_draft,
    discard_draft,
    link_source,
    post_drafts,
    update_draft,
)
from ..services.errors import LedgerError, ValidationError
from ..services.evidence_policy import evidence_attachment_ids, policy_active
from ..services.generation import generate_month
from ..services.imports import file_digest, import_file
from ..services.ledgers import ledger_kind
from ..services.periods import close_period, get_period, list_periods, month_bounds
from ..services.posting import EntryDraft, POSTABLE_KINDS, post_voucher, reverse_voucher
from ..services.queries import (
    account_ledger,
    journal,
    object_balances,
    object_coverage,
    trial_balance,
)
from ..services.reconciliation import (
    list_reconciliations,
    reconcile_account,
    reconcile_period,
)
from ..services.report_layout import BASIC, SECTION_LABELS, row_def
from ..services.reports import (
    balance_sheet,
    income_statement,
    net_assets_change,
    report_drilldown,
)
from . import bp
from .account_admin import disable_account, enable_account
from .forms import (
    KIND_CHOICES,
    default_posting_date,
    parse_amount,
    parse_date,
    parse_entries,
    parse_int,
    parse_month,
    parse_signed_amount,
    voucher_form_state,
)
from .labels import DIRECTION_LABELS, PURPOSE_LABELS, REPAYMENT_MODE_LABELS

ViewT = TypeVar("ViewT", bound=Callable)


# --------------------------------------------------------------------------
# 公共辅助
# --------------------------------------------------------------------------


def _load_ledger(session: Session) -> Ledger | None:
    """单账套：按 config.DEFAULT_LEDGER_NAME 找账套。"""
    name = current_app.config.get("DEFAULT_LEDGER_NAME")
    return session.scalar(select(Ledger).where(Ledger.name == name))


def ledger_required(view: ViewT) -> ViewT:
    """要求账套已初始化；未初始化时回首页看初始化提示。"""

    @wraps(view)
    def wrapped(*args, **kwargs):
        session = get_session()
        ledger = _load_ledger(session)
        if ledger is None:
            flash("尚未初始化账套，请先运行 flask --app app seed", "error")
            return redirect(url_for("web.index"))
        return view(session, ledger, *args, **kwargs)

    return wrapped


def _report_end(ledger: Ledger) -> date:
    """报表默认截止日：今天，但不早于建账日。"""
    return default_posting_date(ledger)


def _assert_window_not_future(value: date, label: str) -> None:
    """旧报表/下钻公共窗口守卫：截止日不能晚于今天。

    旧报表页原先把任意 ``end``/``as_of`` 直接交给服务，未来窗口会把未来
    记账日的分录提前纳入；这里统一拒绝，页面按业务错误显示中文提示。
    """
    today = date.today()
    if value > today:
        raise ValidationError(f"{label}不能晚于今天（{today.isoformat()}）")


def _default_month(session: Session, ledger: Ledger) -> tuple[date, date]:
    """序时账默认月份：最近一张已记账凭证所在月，否则建账月。"""
    latest = session.scalar(
        select(func.max(Voucher.posting_date)).where(
            Voucher.ledger_id == ledger.id, Voucher.status == "posted"
        )
    )
    anchor = latest or ledger.opening_date
    return month_bounds(anchor.year, anchor.month)


def _shift_month(anchor: date, offset: int) -> str:
    index = anchor.year * 12 + (anchor.month - 1) + offset
    year, month = divmod(index, 12)
    return f"{year:04d}-{month + 1:02d}"


def _get_voucher(
    session: Session, ledger: Ledger, voucher_id: int
) -> Voucher | None:
    voucher = session.get(Voucher, voucher_id)
    if voucher is None or voucher.ledger_id != ledger.id:
        return None
    return voucher


def _entry_rows(session: Session, voucher: Voucher) -> list[dict]:
    stmt = (
        select(VoucherEntry, Account, LedgerObject.code)
        .join(Account, Account.id == VoucherEntry.account_id)
        .outerjoin(
            EntryLedgerObject, EntryLedgerObject.entry_id == VoucherEntry.id
        )
        .outerjoin(
            LedgerObject, LedgerObject.id == EntryLedgerObject.object_id
        )
        .where(VoucherEntry.voucher_id == voucher.id)
        .order_by(VoucherEntry.line_no)
    )
    return [
        {"entry": entry, "account": account, "object_code": object_code}
        for entry, account, object_code in session.execute(stmt)
    ]


def _trial_balance_totals(rows: list) -> dict[str, int]:
    """余额表合计只加一级科目：rollup 行已含子树，逐行相加会父子重复。"""
    tops = [row for row in rows if row.level == 1]
    return {
        "opening_debit": sum(row.opening_signed for row in tops if row.opening_signed > 0),
        "opening_credit": sum(-row.opening_signed for row in tops if row.opening_signed < 0),
        "period_debit": sum(row.period_debit for row in tops),
        "period_credit": sum(row.period_credit for row in tops),
        "closing_debit": sum(row.closing_signed for row in tops if row.closing_signed > 0),
        "closing_credit": sum(-row.closing_signed for row in tops if row.closing_signed < 0),
    }


def _report_row_urls(
    section: str,
    rows: list,
    *,
    as_of: date | None = None,
    start: date | None = None,
    end: date | None = None,
) -> dict[str, str]:
    """基础行 → 下钻链接；汇总行/计算行不链接。"""
    urls: dict[str, str] = {}
    for row in rows:
        if row.kind != BASIC and section != "net_assets":
            continue
        if section == "balance_sheet" and as_of is not None:
            urls[row.code] = url_for(
                "web.report_drilldown_page",
                section=section,
                row_code=row.code,
                as_of=as_of.isoformat(),
            )
        elif start is not None and end is not None:
            urls[row.code] = url_for(
                "web.report_drilldown_page",
                section=section,
                row_code=row.code,
                start=start.isoformat(),
                end=end.isoformat(),
            )
    return urls


def _cashflow_children(rows: list) -> dict[str, list]:
    children: dict[str, list] = {}
    for row in rows:
        if row.level == 2 and row.parent:
            children.setdefault(row.parent, []).append(row)
    return children


def _cashflow_groups(rows: list) -> list[tuple[str, list]]:
    summary_codes = {"DAILY", "INVEST", "FINANCE", "UNCLS", "CNET", "COPEN", "CCLOSE"}
    daily = [
        row
        for row in rows
        if row.code.startswith("D")
        and row.level == 1
        and row.code not in summary_codes
    ]
    investing = [
        row
        for row in rows
        if row.code.startswith("I")
        and row.level == 1
        and row.code not in summary_codes
    ]
    financing = [
        row
        for row in rows
        if row.code.startswith("F")
        and row.level == 1
        and row.code not in summary_codes
    ]
    summary = [row for row in rows if row.code in summary_codes]
    return [
        ("日常活动", daily),
        ("投资活动", investing),
        ("筹资活动", financing),
        ("净额与现金余额", summary),
    ]


def _enabled_leaf_accounts(session: Session, ledger: Ledger) -> list[Account]:
    return list(
        session.scalars(
            select(Account)
            .where(
                Account.ledger_id == ledger.id,
                Account.is_leaf.is_(True),
                Account.is_active.is_(True),
            )
            .order_by(Account.code)
        )
    )


# --------------------------------------------------------------------------
# 首页
# --------------------------------------------------------------------------


@bp.get("/")
def index():
    session = get_session()
    ledger = _load_ledger(session)
    if ledger is None:
        return render_template("index.html", ledger=None)

    account_total = session.scalar(
        select(func.count())
        .select_from(Account)
        .where(Account.ledger_id == ledger.id)
    ) or 0
    active_leaf_total = session.scalar(
        select(func.count())
        .select_from(Account)
        .where(
            Account.ledger_id == ledger.id,
            Account.is_leaf.is_(True),
            Account.is_active.is_(True),
        )
    ) or 0
    voucher_total = session.scalar(
        select(func.count())
        .select_from(Voucher)
        .where(Voucher.ledger_id == ledger.id, Voucher.status == "posted")
    ) or 0
    periods = list_periods(session, ledger.id)
    journal_start, _ = _default_month(session, ledger)
    from ..services.dashboard import TREND_METRICS, TREND_RANGES, build_dashboard, build_expense_overview
    from ..services.payment_forecast import build_payment_forecast

    metric = request.args.get("metric", "net_assets")
    window = request.args.get("window", "12")
    if metric not in TREND_METRICS:
        metric = "net_assets"
    if window not in TREND_RANGES:
        window = "12"
    dashboard = build_dashboard(session, ledger, metric=metric, window=window)
    forecast_error = None
    try:
        forecast = build_payment_forecast(session, ledger.id, date.today())
    except LedgerError as exc:
        forecast = None
        forecast_error = str(exc)
    payment_month = request.args.get("payment_month", "")
    if forecast and forecast.months:
        planned_months = [period.month.strftime("%Y-%m") for period in forecast.months]
        if payment_month not in planned_months:
            payment_month = planned_months[0]
    else:
        payment_month = ""

    expense = None
    expense_error = None
    expense_month = ""
    expense_months = {}
    if dashboard:
        current_month = dashboard.as_of.replace(day=1)
        dates = {
            date(period.year, period.month, 1): period.status
            for period in periods
            if ledger.opening_date.replace(day=1) <= date(period.year, period.month, 1) <= current_month
        }
        dates[current_month] = dashboard.period_status
        expense_months = {month.strftime("%Y-%m"): month for month in sorted(dates, reverse=True)}
        expense_month = request.args.get("expense_month", "")
        if expense_month not in expense_months:
            expense_month = current_month.strftime("%Y-%m")
        selected_month = expense_months[expense_month]
        start = max(selected_month, ledger.opening_date)
        end = min(month_bounds(selected_month.year, selected_month.month)[1], dashboard.as_of)
        try:
            expense = build_expense_overview(session, ledger.id, start, end, dates[selected_month])
        except LedgerError as exc:
            expense_error = str(exc)
    return render_template(
        "index.html",
        ledger=ledger,
        account_total=account_total,
        active_leaf_total=active_leaf_total,
        voucher_total=voucher_total,
        periods=periods,
        journal_month=f"{journal_start:%Y-%m}",
        report_start=ledger.opening_date.isoformat(),
        report_end=_report_end(ledger).isoformat(),
        dashboard=dashboard,
        forecast=forecast,
        forecast_error=forecast_error,
        payment_month=payment_month,
        expense=expense,
        expense_error=expense_error,
        expense_month=expense_month,
        expense_months=expense_months,
        trend_metrics=TREND_METRICS,
        trend_ranges=TREND_RANGES,
        trend_metric=metric,
        trend_window=window,
    )


@bp.get("/inbox")
@ledger_required
def pending_inbox(session: Session, ledger: Ledger):
    leads = list(
        session.scalars(
            select(PendingLead)
            .where(PendingLead.ledger_id == ledger.id)
            .order_by(PendingLead.business_date.desc(), PendingLead.id.desc())
        )
    )
    rows = []
    for lead in leads:
        evidence_count = session.scalar(
            select(func.count())
            .select_from(AttachmentLink)
            .where(
                AttachmentLink.target_type == "pending_lead",
                AttachmentLink.target_id == lead.id,
            )
        ) or 0
        rows.append({"lead": lead, "evidence_count": int(evidence_count)})
    return render_template("inbox.html", ledger=ledger, rows=rows)


# --------------------------------------------------------------------------
# 凭证：序时账、录入、详情、冲销
# --------------------------------------------------------------------------


@bp.get("/vouchers")
@ledger_required
def journal_list(session: Session, ledger: Ledger):
    error: str | None = None
    month_text = (request.args.get("month") or "").strip()
    start: date | None = None
    end: date | None = None
    if not month_text:
        start, end = _default_month(session, ledger)
        month_text = f"{start:%Y-%m}"
    else:
        try:
            year, month = parse_month(month_text)
            start, end = month_bounds(year, month)
        except ValidationError as exc:
            error = str(exc)

    lines: list = []
    if error is None and start is not None and end is not None:
        if start < ledger.opening_date:
            error = f"月份不能早于建账日期 {ledger.opening_date}"
        else:
            try:
                lines = journal(session, ledger.id, start, end)
            except LedgerError as exc:
                error = str(exc)

    prev_month: str | None = None
    next_month: str | None = None
    if start is not None:
        prev_month = _shift_month(start, -1)
        next_month = _shift_month(start, 1)
        if start <= ledger.opening_date.replace(day=1):
            # 建账月之前没有账簿，不提供"上一月"，避免点进空报错。
            prev_month = None

    return render_template(
        "vouchers/list.html",
        ledger=ledger,
        month=month_text,
        lines=lines,
        error=error,
        start_iso=start.isoformat() if start else "",
        end_iso=end.isoformat() if end else "",
        total_debit=sum(line.debit_minor for line in lines),
        total_credit=sum(line.credit_minor for line in lines),
        prev_month=prev_month,
        next_month=next_month,
        evidence_states=_evidence_states(session, ledger, lines),
    )


def _evidence_states(session: Session, ledger: Ledger, lines: list) -> dict[int, str]:
    voucher_ids = sorted({line.voucher_id for line in lines})
    if not voucher_ids:
        return {}
    states: dict[int, str] = {}
    for voucher in session.scalars(
        select(Voucher).where(Voucher.id.in_(voucher_ids))
    ):
        required = policy_active(
            ledger, voucher.posting_date, voucher.created_at.date()
        )
        if not required:
            states[voucher.id] = "legacy"
        elif evidence_attachment_ids(session, voucher):
            states[voucher.id] = "ok"
        else:
            states[voucher.id] = "missing"
    return states


@bp.route("/vouchers/new", methods=["GET", "POST"])
@ledger_required
def voucher_new(session: Session, ledger: Ledger):
    accounts = _enabled_leaf_accounts(session, ledger)
    requested_kind = (
        (request.args.get("kind") or "").strip()
        if request.method == "GET"
        else None
    )
    form_state = voucher_form_state(
        request.form, ledger, kind=requested_kind or None
    )
    error: str | None = None

    if request.method == "POST":
        try:
            posting_date = parse_date(request.form.get("posting_date"), "记账日期")
            transaction_date = parse_date(
                request.form.get("transaction_date"), "业务日期", required=False
            )
            kind = (request.form.get("kind") or "normal").strip()
            if kind not in POSTABLE_KINDS:
                raise ValidationError(f"不支持的凭证类型：{kind}")
            entries = parse_entries(request.form)
            description = (request.form.get("description") or "").strip() or None
            with session_scope() as scoped:
                voucher = post_voucher(
                    scoped,
                    ledger.id,
                    kind=kind,
                    posting_date=posting_date,
                    entries=entries,
                    description=description,
                    transaction_date=transaction_date,
                )
            flash(f"凭证 {voucher.number} 已记账", "ok")
            return redirect(
                url_for("web.voucher_detail", voucher_id=voucher.id)
            )
        except LedgerError as exc:
            error = str(exc)

    return render_template(
        "vouchers/new.html",
        ledger=ledger,
        accounts=accounts,
        form=form_state,
        error=error,
        kind_choices=KIND_CHOICES,
    )


def _cashflow_item_groups(session: Session, ledger: Ledger) -> list[dict]:
    """可分配的现金流末级项目，按活动分组。"""
    items = list(
        session.scalars(
            select(CashflowItem)
            .where(CashflowItem.ledger_id == ledger.id)
            .order_by(CashflowItem.sort_order, CashflowItem.code)
        )
    )
    parent_codes = {item.parent_code for item in items if item.parent_code}
    leaves = [
        item
        for item in items
        if item.code not in parent_codes and item.activity != "unclassified"
    ]
    groups: list[dict] = []
    for activity, label in (
        ("daily", "日常"),
        ("investing", "投资"),
        ("financing", "筹资"),
        ("internal", "内部转移"),
    ):
        members = [item for item in leaves if item.activity == activity]
        if members:
            groups.append(
                {"activity": activity, "label": label, "items": members}
            )
    return groups


def _cashflow_entries(session: Session, voucher: Voucher) -> list[dict]:
    """凭证里需要现金流分类的现金分录及其现有分类。"""
    result: list[dict] = []
    for entry in voucher.entries:
        account = session.get(Account, entry.account_id)
        if account is None or not account.is_cash:
            continue
        allocations = list(
            session.scalars(
                select(CashflowAllocation).where(
                    CashflowAllocation.entry_id == entry.id
                )
            )
        )
        item_ids = [allocation.item_id for allocation in allocations]
        items = (
            {
                item.id: item
                for item in session.scalars(
                    select(CashflowItem).where(CashflowItem.id.in_(item_ids))
                )
            }
            if item_ids
            else {}
        )
        result.append(
            {
                "entry": entry,
                "account": account,
                "signed_minor": entry.debit_minor - entry.credit_minor,
                "allocations": [
                    {
                        "code": items[allocation.item_id].code,
                        "label": items[allocation.item_id].label,
                        "signed_minor": allocation.signed_minor,
                    }
                    for allocation in allocations
                    if allocation.item_id in items
                ],
            }
        )
    return result


def _render_voucher_detail(
    session: Session,
    ledger: Ledger,
    voucher: Voucher,
    *,
    error: str | None = None,
    reverse_form: dict | None = None,
):
    rows = _entry_rows(session, voucher)
    reversal = session.scalar(
        select(Voucher).where(
            Voucher.reversal_of_id == voucher.id,
            Voucher.status == "posted",
        )
    )
    original = (
        session.get(Voucher, voucher.reversal_of_id)
        if voucher.reversal_of_id
        else None
    )
    if reverse_form is None:
        reverse_form = {
            "posting_date": _report_end(ledger).isoformat(),
            "reason": "",
        }
    cash_entries = _cashflow_entries(session, voucher)
    period = session.scalar(
        select(AccountingPeriod).where(
            AccountingPeriod.ledger_id == ledger.id,
            AccountingPeriod.year == voucher.posting_date.year,
            AccountingPeriod.month == voucher.posting_date.month,
        )
    )
    cashflow_locked = period is not None and period.status == "closed"
    entry_events: dict[int, list] = {}
    entry_ids = [row["entry"].id for row in rows]
    if entry_ids:
        for link, event in session.execute(
            select(EventEntry, EconomicEvent)
            .join(EconomicEvent, EconomicEvent.id == EventEntry.event_id)
            .where(EventEntry.entry_id.in_(entry_ids))
            .order_by(EventEntry.id)
        ):
            entry_events.setdefault(link.entry_id, []).append(
                {"event": event, "role": link.role, "amount_minor": link.amount_minor}
            )

    evidence_rows: list[dict] = []
    source_rows: list[dict] = []
    seen_attachments: set[int] = set()

    def add_evidence(attachment: Attachment, role: str, target: str) -> None:
        if attachment.id in seen_attachments:
            return
        seen_attachments.add(attachment.id)
        evidence_rows.append({"attachment": attachment, "role": role, "target": target})

    for link, attachment in session.execute(
        select(AttachmentLink, Attachment)
        .join(Attachment, Attachment.id == AttachmentLink.attachment_id)
        .where(
            AttachmentLink.target_type == "voucher",
            AttachmentLink.target_id == voucher.id,
        )
    ):
        add_evidence(attachment, link.role, "凭证")

    event_ids = set(
        session.scalars(
            select(EventVoucher.event_id).where(EventVoucher.voucher_id == voucher.id)
        )
    )
    for event_id in event_ids:
        event = session.get(EconomicEvent, event_id)
        if event is not None and event.contract_id is not None:
            for link, attachment in session.execute(
                select(AttachmentLink, Attachment)
                .join(Attachment, Attachment.id == AttachmentLink.attachment_id)
                .where(
                    AttachmentLink.target_type == "contract",
                    AttachmentLink.target_id == event.contract_id,
                )
            ):
                add_evidence(
                    attachment, link.role, f"合同 #{event.contract_id}"
                )
        for link, attachment in session.execute(
            select(AttachmentLink, Attachment)
            .join(Attachment, Attachment.id == AttachmentLink.attachment_id)
            .where(
                AttachmentLink.target_type == "event",
                AttachmentLink.target_id == event_id,
            )
        ):
            add_evidence(attachment, link.role, f"事项 #{event_id}")

    for raw, source, batch in session.execute(
        select(RawTransaction, EntrySource, ImportBatch)
        .join(EntrySource, EntrySource.raw_transaction_id == RawTransaction.id)
        .join(VoucherEntry, VoucherEntry.id == EntrySource.entry_id)
        .join(ImportBatch, ImportBatch.id == RawTransaction.batch_id)
        .where(VoucherEntry.voucher_id == voucher.id)
    ):
        source_rows.append(
            {
                "raw": raw,
                "batch": batch,
            }
        )
        for link, attachment in session.execute(
            select(AttachmentLink, Attachment)
            .join(Attachment, Attachment.id == AttachmentLink.attachment_id)
            .where(
                AttachmentLink.target_type == "import_batch",
                AttachmentLink.target_id == batch.id,
            )
        ):
            add_evidence(attachment, link.role, f"导入批次 #{batch.id}")
        for link, attachment in session.execute(
            select(AttachmentLink, Attachment)
            .join(Attachment, Attachment.id == AttachmentLink.attachment_id)
            .where(
                AttachmentLink.target_type == "raw_transaction",
                AttachmentLink.target_id == raw.id,
            )
        ):
            add_evidence(attachment, link.role, f"流水 #{raw.id}")
        for evidence, attachment in session.execute(
            select(TransactionEvidence, Attachment)
            .join(Attachment, Attachment.id == TransactionEvidence.attachment_id)
            .where(TransactionEvidence.raw_transaction_id == raw.id)
        ):
            add_evidence(attachment, "statement", f"流水 #{raw.id}")

    return render_template(
        "vouchers/detail.html",
        ledger=ledger,
        voucher=voucher,
        entry_rows=rows,
        debit_total=sum(row["entry"].debit_minor for row in rows),
        credit_total=sum(row["entry"].credit_minor for row in rows),
        reversal=reversal,
        original=original,
        error=error,
        reverse_form=reverse_form,
        cash_entries=cash_entries,
        cashflow_items=_cashflow_item_groups(session, ledger),
        cashflow_locked=cashflow_locked,
        entry_events=entry_events,
        evidence_rows=evidence_rows,
        source_rows=source_rows,
    )


@bp.get("/vouchers/<int:voucher_id>")
@ledger_required
def voucher_detail(session: Session, ledger: Ledger, voucher_id: int):
    voucher = _get_voucher(session, ledger, voucher_id)
    if voucher is None:
        return (
            render_template(
                "error.html",
                message=f"凭证不存在：{voucher_id}",
                back_url=url_for("web.journal_list"),
            ),
            404,
        )
    return _render_voucher_detail(session, ledger, voucher)


@bp.post("/vouchers/<int:voucher_id>/reverse")
@ledger_required
def voucher_reverse(session: Session, ledger: Ledger, voucher_id: int):
    voucher = _get_voucher(session, ledger, voucher_id)
    if voucher is None:
        return (
            render_template(
                "error.html",
                message=f"凭证不存在：{voucher_id}",
                back_url=url_for("web.journal_list"),
            ),
            404,
        )

    reverse_form = {
        "posting_date": (
            request.form.get("posting_date")
            or _report_end(ledger).isoformat()
        ).strip(),
        "reason": (request.form.get("reason") or "").strip(),
    }
    error: str | None = None
    try:
        posting_date = parse_date(
            request.form.get("posting_date"), "冲销日期"
        )
        reason = reverse_form["reason"] or None
        with session_scope() as scoped:
            reversal = reverse_voucher(
                scoped,
                ledger.id,
                voucher.id,
                posting_date=posting_date,
                reason=reason,
            )
        flash(f"已生成冲销凭证 {reversal.number}", "ok")
        return redirect(url_for("web.voucher_detail", voucher_id=reversal.id))
    except LedgerError as exc:
        error = str(exc)

    return _render_voucher_detail(
        session, ledger, voucher, error=error, reverse_form=reverse_form
    )


@bp.post("/vouchers/<int:voucher_id>/cashflow")
@ledger_required
def voucher_cashflow(session: Session, ledger: Ledger, voucher_id: int):
    voucher = _get_voucher(session, ledger, voucher_id)
    if voucher is None:
        return (
            render_template(
                "error.html",
                message=f"凭证不存在：{voucher_id}",
                back_url=url_for("web.journal_list"),
            ),
            404,
        )
    try:
        entry_id = parse_int(request.form.get("entry_id"), "分录")
        entry = session.get(VoucherEntry, entry_id)
        if entry is None or entry.voucher_id != voucher.id:
            raise ValidationError("分录不属于该凭证")
        signed = entry.debit_minor - entry.credit_minor
        parts: list[AllocationPart] = []
        for index in (1, 2, 3):
            item_code = (request.form.get(f"item_{index}") or "").strip()
            amount_text = (request.form.get(f"amount_{index}") or "").strip()
            if not item_code and not amount_text:
                continue
            if not item_code or not amount_text:
                raise ValidationError("分类项目与金额需要成对填写")
            amount = parse_amount(amount_text, "分类金额")
            if amount <= 0:
                raise ValidationError("分类金额必须大于零")
            parts.append(
                AllocationPart(
                    item_code=item_code,
                    signed_minor=amount if signed > 0 else -amount,
                )
            )
        with session_scope() as scoped:
            allocate(scoped, entry_id, parts)
        flash(
            "现金流分类已保存" if parts else "已清空该分录的现金流分类",
            "ok",
        )
    except LedgerError as exc:
        flash(str(exc), "error")
    return redirect(url_for("web.voucher_detail", voucher_id=voucher.id))


# --------------------------------------------------------------------------
# 账户管理：启用/停用种子里的示例金融账户
# --------------------------------------------------------------------------


@bp.get("/accounts")
@ledger_required
def account_list(session: Session, ledger: Ledger):
    accounts = list(
        session.scalars(
            select(Account)
            .where(
                Account.ledger_id == ledger.id,
                or_(
                    Account.is_placeholder.is_(True),
                    Account.is_active.is_(False),
                ),
            )
            .order_by(Account.code)
        )
    )
    used_account_ids = set(
        session.scalars(
            select(VoucherEntry.account_id)
            .join(Voucher, Voucher.id == VoucherEntry.voucher_id)
            .where(Voucher.ledger_id == ledger.id)
            .distinct()
        )
    )
    return render_template(
        "accounts/list.html",
        ledger=ledger,
        accounts=accounts,
        used_account_ids=used_account_ids,
    )


@bp.post("/accounts/<int:account_id>/enable")
@ledger_required
def account_enable(session: Session, ledger: Ledger, account_id: int):
    name = (request.form.get("name") or "").strip() or None
    masked_ref = (request.form.get("masked_ref") or "").strip() or None
    try:
        with session_scope() as scoped:
            account = enable_account(
                scoped,
                ledger.id,
                account_id,
                name=name,
                masked_ref=masked_ref,
            )
        flash(f"账户 {account.code} {account.name} 已启用", "ok")
    except LedgerError as exc:
        flash(str(exc), "error")
    return redirect(url_for("web.account_list"))


@bp.post("/accounts/<int:account_id>/disable")
@ledger_required
def account_disable(session: Session, ledger: Ledger, account_id: int):
    try:
        with session_scope() as scoped:
            account = disable_account(scoped, ledger.id, account_id)
        flash(f"账户 {account.code} {account.name} 已停用", "ok")
    except LedgerError as exc:
        flash(str(exc), "error")
    return redirect(url_for("web.account_list"))


# --------------------------------------------------------------------------
# 报表与账簿
# --------------------------------------------------------------------------


@bp.get("/reports")
@ledger_required
def report_hub(session: Session, ledger: Ledger):
    return render_template("reports/index.html", ledger=ledger)


@bp.get("/reports/balance-sheet")
@ledger_required
def balance_sheet_page(session: Session, ledger: Ledger):
    as_of_text = (request.args.get("as_of") or "").strip() or (
        _report_end(ledger).isoformat()
    )
    as_of = _report_end(ledger)
    result = None
    error: str | None = None
    try:
        as_of = parse_date(as_of_text, "报告日期")
        _assert_window_not_future(as_of, "报告日期")
        result = balance_sheet(session, ledger.id, as_of)
    except LedgerError as exc:
        error = str(exc)

    groups: list[tuple[str, list]] = []
    drilldown_urls: dict[str, str] = {}
    check = None
    if result is not None:
        groups = [
            ("资产", [row for row in result.rows if row.code.startswith("A")]),
            ("负债", [row for row in result.rows if row.code.startswith("L")]),
            ("净资产", [row for row in result.rows if row.code.startswith("E")]),
            ("总计", [row for row in result.rows if row.code == "Z99"]),
        ]
        drilldown_urls = _report_row_urls(
            "balance_sheet", result.rows, as_of=as_of
        )
        check = {
            "assets": result.amount("A90"),
            "liabilities": result.amount("L90"),
            "net_assets": result.amount("E90"),
        }
    return render_template(
        "reports/balance_sheet.html",
        ledger=ledger,
        result=result,
        groups=groups,
        drilldown_urls=drilldown_urls,
        check=check,
        error=error,
        as_of_text=as_of_text,
        as_of_iso=as_of.isoformat(),
    )


@bp.get("/reports/income-statement")
@ledger_required
def income_statement_page(session: Session, ledger: Ledger):
    default_start, default_end = _default_month(session, ledger)
    start_text = (request.args.get("start") or "").strip() or (
        default_start.isoformat()
    )
    end_text = (request.args.get("end") or "").strip() or (
        default_end.isoformat()
    )
    cumulative = (request.args.get("cumulative") or "").strip().lower() in {
        "1",
        "true",
        "on",
        "yes",
    }
    start = default_start
    end = default_end
    result = None
    error: str | None = None
    try:
        start = parse_date(start_text, "起始日")
        end = parse_date(end_text, "结束日")
        _assert_window_not_future(end, "结束日")
        result = income_statement(
            session, ledger.id, start, end, cumulative=cumulative
        )
    except LedgerError as exc:
        error = str(exc)

    groups: list[tuple[str, list]] = []
    drilldown_urls: dict[str, str] = {}
    check = None
    if result is not None:
        groups = [
            ("收入", [row for row in result.rows if row.code.startswith("R")]),
            ("费用", [row for row in result.rows if row.code.startswith("X")]),
            ("净收益", [row for row in result.rows if row.code == "N01"]),
        ]
        drilldown_urls = _report_row_urls(
            "income_statement",
            result.rows,
            start=result.start_date or start,
            end=result.end_date,
        )
        check = {
            "income": result.amount("R90"),
            "expenses": result.amount("X90"),
            "net_income": result.amount("N01"),
        }
    return render_template(
        "reports/income_statement.html",
        ledger=ledger,
        result=result,
        groups=groups,
        drilldown_urls=drilldown_urls,
        check=check,
        error=error,
        start_text=start_text,
        end_text=end_text,
        cumulative=cumulative,
        start_iso=start.isoformat(),
        end_iso=end.isoformat(),
    )


@bp.get("/reports/cash-flow")
@ledger_required
def cash_flow_page(session: Session, ledger: Ledger):
    default_start, default_end = _default_month(session, ledger)
    start_text = (request.args.get("start") or "").strip() or (
        default_start.isoformat()
    )
    end_text = (request.args.get("end") or "").strip() or (
        default_end.isoformat()
    )
    start = default_start
    end = default_end
    result = None
    error: str | None = None
    try:
        start = parse_date(start_text, "起始日")
        end = parse_date(end_text, "结束日")
        _assert_window_not_future(end, "结束日")
        result = cash_flow(session, ledger.id, start, end)
    except LedgerError as exc:
        error = str(exc)

    groups: list[tuple[str, list]] = []
    children: dict[str, list] = {}
    drilldown_urls: dict[str, str] = {}
    check = None
    if result is not None:
        groups = _cashflow_groups(result.rows)
        children = _cashflow_children(result.rows)
        drilldown_urls = _report_row_urls(
            "cash_flow", result.rows, start=start, end=end
        )
        check = {
            "opening": result.amount("COPEN"),
            "net": result.amount("CNET"),
            "closing": result.amount("CCLOSE"),
            "daily": result.amount("DAILY"),
            "investing": result.amount("INVEST"),
            "financing": result.amount("FINANCE"),
        }
    pending: list[dict] = []
    if result is not None:
        for entry in unclassified_entries(session, ledger.id, start, end):
            voucher = session.get(Voucher, entry.voucher_id)
            pending.append(
                {
                    "voucher_id": entry.voucher_id,
                    "number": voucher.number if voucher is not None else "",
                    "posting_date": (
                        voucher.posting_date if voucher is not None else None
                    ),
                    "amount_minor": entry.debit_minor - entry.credit_minor,
                }
            )
    return render_template(
        "reports/cash_flow.html",
        ledger=ledger,
        result=result,
        groups=groups,
        children=children,
        drilldown_urls=drilldown_urls,
        check=check,
        pending=pending,
        error=error,
        start_text=start_text,
        end_text=end_text,
        start_iso=start.isoformat(),
        end_iso=end.isoformat(),
    )


@bp.get("/reports/net-assets")
@ledger_required
def net_assets_page(session: Session, ledger: Ledger):
    default_start, default_end = _default_month(session, ledger)
    start_text = (request.args.get("start") or "").strip() or (
        default_start.isoformat()
    )
    end_text = (request.args.get("end") or "").strip() or (
        default_end.isoformat()
    )
    start = default_start
    end = default_end
    result = None
    error: str | None = None
    try:
        start = parse_date(start_text, "起始日")
        end = parse_date(end_text, "结束日")
        _assert_window_not_future(end, "结束日")
        result = net_assets_change(session, ledger.id, start, end)
    except LedgerError as exc:
        error = str(exc)

    check = None
    drilldown_urls: dict[str, str] = {}
    if result is not None:
        check = {
            "opening": result.amount("N01"),
            "net_income": result.amount("N02"),
            "valuation": result.amount("N03"),
            "direct": result.amount("N04"),
            "closing": result.amount("N05"),
        }
        drilldown_urls = _report_row_urls(
            "net_assets", result.rows, start=start, end=end
        )
    return render_template(
        "reports/net_assets.html",
        ledger=ledger,
        result=result,
        check=check,
        drilldown_urls=drilldown_urls,
        error=error,
        start_text=start_text,
        end_text=end_text,
        start_iso=start.isoformat(),
        end_iso=end.isoformat(),
    )


@bp.get("/reports/drilldown/<section>/<row_code>")
@ledger_required
def report_drilldown_page(
    session: Session, ledger: Ledger, section: str, row_code: str
):
    if section not in (
        "balance_sheet",
        "income_statement",
        "cash_flow",
        "net_assets",
    ):
        return (
            render_template(
                "error.html",
                message=f"不支持下钻的报表：{section}",
                back_url=url_for("web.report_hub"),
            ),
            404,
        )
    row = row_def(section, row_code)
    if row is None:
        return (
            render_template(
                "error.html",
                message=f"未知报表行：{section}/{row_code}",
                back_url=url_for("web.report_hub"),
            ),
            404,
        )

    start_text = (request.args.get("start") or "").strip()
    end_text = (request.args.get("end") or "").strip()
    as_of_text = (request.args.get("as_of") or "").strip()
    if section == "balance_sheet":
        as_of_text = as_of_text or _report_end(ledger).isoformat()
    else:
        default_start, default_end = _default_month(session, ledger)
        start_text = start_text or default_start.isoformat()
        end_text = end_text or default_end.isoformat()

    start_date: date | None = None
    end_date: date | None = None
    result = None
    drill = None
    account_name = None
    row_amount: int | None = None
    error: str | None = None
    report_url = url_for("web.report_hub")
    try:
        if section == "balance_sheet":
            end_date = parse_date(as_of_text, "报告日期")
            _assert_window_not_future(end_date, "报告日期")
            result = balance_sheet(session, ledger.id, end_date)
            report_url = url_for(
                "web.balance_sheet_page", as_of=end_date.isoformat()
            )
        else:
            start_date = parse_date(start_text, "起始日")
            end_date = parse_date(end_text, "结束日")
            _assert_window_not_future(end_date, "结束日")
            if section == "income_statement":
                result = income_statement(
                    session, ledger.id, start_date, end_date
                )
                report_url = url_for(
                    "web.income_statement_page",
                    start=start_date.isoformat(),
                    end=end_date.isoformat(),
                )
            elif section == "net_assets":
                result = net_assets_change(
                    session, ledger.id, start_date, end_date
                )
                report_url = url_for(
                    "web.net_assets_page",
                    start=start_date.isoformat(),
                    end=end_date.isoformat(),
                )
            else:
                result = cash_flow(session, ledger.id, start_date, end_date)
                report_url = url_for(
                    "web.cash_flow_page",
                    start=start_date.isoformat(),
                    end=end_date.isoformat(),
                )
        row_amount = result.amount(row_code)
        drill = report_drilldown(
            session,
            ledger.id,
            section,
            row_code,
            start_date=start_date,
            end_date=end_date,
        )
        account_code = request.args.get("expense_account", "")
        if section == "income_statement" and row_code == "X90" and account_code:
            if drill.total_minor != row_amount or drill.version_id != result.mapping_version_id:
                raise ValidationError("费用明细与利润表不一致")
            lines = tuple(line for line in drill.lines if line.account_code == account_code)
            if not lines:
                raise ValidationError("该费用科目没有符合区间的分录")
            account_name = f"{account_code} {lines[0].account_name}"
            row_amount = sum(line.signed_minor for line in lines)
            drill = replace(drill, lines=lines, total_minor=row_amount)
    except LedgerError as exc:
        error = str(exc)

    difference: int | None = None
    consistent: bool | None = None
    if drill is not None and row_amount is not None:
        difference = drill.total_minor - row_amount
        consistent = difference == 0

    if section == "balance_sheet":
        range_label = f"截至 {end_date}" if end_date else as_of_text
    elif start_date and end_date:
        range_label = f"{start_date} 至 {end_date}"
    else:
        range_label = f"{start_text} 至 {end_text}"

    return render_template(
        "reports/drilldown.html",
        ledger=ledger,
        section=section,
        section_label=SECTION_LABELS.get(section, section),
        row=row,
        account_name=account_name,
        row_amount=row_amount,
        drill=drill,
        difference=difference,
        consistent=consistent,
        error=error,
        report_url=report_url,
        range_label=range_label,
        start_text=start_text,
        end_text=end_text,
        as_of_text=as_of_text,
        mapping_version_id=(
            result.mapping_version_id
            if result is not None and result.mapping_version_id
            else None
        ),
    )


@bp.get("/reports/trial-balance")
@ledger_required
def trial_balance_page(session: Session, ledger: Ledger):
    start_text = (request.args.get("start") or "").strip() or (
        ledger.opening_date.isoformat()
    )
    end_text = (request.args.get("end") or "").strip() or (
        _report_end(ledger).isoformat()
    )
    rows: list = []
    error: str | None = None
    start = ledger.opening_date
    end = _report_end(ledger)
    try:
        start = parse_date(start_text, "起始日")
        end = parse_date(end_text, "结束日")
        rows = trial_balance(session, ledger.id, start, end, rollup=True)
    except LedgerError as exc:
        error = str(exc)

    return render_template(
        "reports/trial_balance.html",
        ledger=ledger,
        rows=rows,
        totals=_trial_balance_totals(rows),
        error=error,
        start_text=start_text,
        end_text=end_text,
        start_iso=start.isoformat(),
        end_iso=end.isoformat(),
    )


@bp.get("/accounts/<int:account_id>")
@ledger_required
def account_ledger_page(session: Session, ledger: Ledger, account_id: int):
    account = session.get(Account, account_id)
    if account is None or account.ledger_id != ledger.id:
        return (
            render_template(
                "error.html",
                message=f"科目不存在：{account_id}",
                back_url=url_for("web.journal_list"),
            ),
            404,
        )
    start_text = (request.args.get("start") or "").strip() or (
        ledger.opening_date.isoformat()
    )
    end_text = (request.args.get("end") or "").strip() or (
        _report_end(ledger).isoformat()
    )
    data = None
    error: str | None = None
    try:
        start = parse_date(start_text, "起始日")
        end = parse_date(end_text, "结束日")
        data = account_ledger(
            session, ledger.id, account_id, start, end
        )
    except LedgerError as exc:
        error = str(exc)

    return render_template(
        "accounts/ledger.html",
        ledger=ledger,
        account=account,
        data=data,
        error=error,
        start_text=start_text,
        end_text=end_text,
    )


@bp.get("/objects")
@ledger_required
def object_list(session: Session, ledger: Ledger):
    as_of_text = (request.args.get("as_of") or "").strip() or (
        _report_end(ledger).isoformat()
    )
    items: list = []
    error: str | None = None
    try:
        as_of = parse_date(as_of_text, "报告日期")
        items = object_balances(
            session, ledger.id, as_of
        )
    except LedgerError as exc:
        error = str(exc)

    return render_template(
        "objects/list.html",
        ledger=ledger,
        items=items,
        error=error,
        as_of_text=as_of_text,
    )


# --------------------------------------------------------------------------
# 关账
# --------------------------------------------------------------------------


@bp.post("/periods/<int:year>/<int:month>/close")
@ledger_required
def period_close(session: Session, ledger: Ledger, year: int, month: int):
    if not 1 <= month <= 12:
        flash(f"会计期间不合法：{year}-{month:02d}", "error")
        return redirect(url_for("web.index"))
    try:
        with session_scope() as scoped:
            period, _closing = close_month(scoped, ledger.id, year, month)
    except LedgerError as exc:
        flash(str(exc), "error")
    else:
        flash(f"{period.year} 年 {period.month} 月已关账", "ok")
    return redirect(url_for("web.index"))

# --------------------------------------------------------------------------
# 台账卡片、月度生成与草稿
# --------------------------------------------------------------------------


def _latest_year_month(session: Session, ledger: Ledger) -> tuple[int, int]:
    latest = session.scalar(
        select(func.max(Voucher.posting_date)).where(
            Voucher.ledger_id == ledger.id, Voucher.status == "posted"
        )
    )
    anchor = latest or ledger.opening_date
    return anchor.year, anchor.month


def _ledger_object(
    session: Session, ledger: Ledger, object_id: int
) -> LedgerObject | None:
    ledger_object = session.get(LedgerObject, object_id)
    if ledger_object is None or ledger_object.ledger_id != ledger.id:
        return None
    return ledger_object


def _object_params(
    session: Session, ledger_object: LedgerObject, kind: str | None
) -> list[tuple[str, str]]:
    if kind == "asset":
        card = session.get(AssetCard, ledger_object.id)
        params = [
            ("购置日", str(ledger_object.acquired_date or "—")),
            ("启用日", str(ledger_object.in_service_date or "—")),
            (
                "使用寿命",
                f"{ledger_object.useful_life_months} 个月"
                if ledger_object.useful_life_months
                else "—",
            ),
        ]
        if card is not None and card.category:
            params.append(("分类", card.category))
        return params
    if kind == "loan":
        card = session.get(LoanCard, ledger_object.id)
        if card is None:
            return []
        return [
            ("本金", f"{format_cents(card.principal_minor)} 元"),
            ("年利率", f"{card.annual_rate_bp / 100:.2f}%"),
            ("期数", f"{card.term_months} 期"),
            (
                "还款方式",
                REPAYMENT_MODE_LABELS.get(card.repayment_mode, card.repayment_mode),
            ),
            ("对方", card.counterparty or "—"),
        ]
    if kind == "prepaid":
        card = session.get(PrepaidCard, ledger_object.id)
        if card is None:
            return []
        return [
            ("预付总额", f"{format_cents(card.total_minor)} 元"),
            ("受益起", str(card.benefit_start)),
            ("受益月数", f"{card.benefit_months} 个月"),
        ]
    if kind == "receivable":
        card = session.get(ReceivableCard, ledger_object.id)
        if card is None:
            return []
        return [
            ("方向", DIRECTION_LABELS.get(card.direction, card.direction)),
            ("金额", f"{format_cents(card.amount_minor)} 元"),
            ("发生日", str(card.occurred_date)),
            ("对方", card.counterparty or "—"),
        ]
    return []


def _object_balance_rows(
    session: Session, ledger_id: int, object_id: int
) -> list[dict]:
    """按用途汇总对象已记账分录；余额按科目正常方向计算。"""
    links = session.execute(
        select(LedgerObjectAccount.purpose, Account)
        .join(Account, Account.id == LedgerObjectAccount.account_id)
        .where(LedgerObjectAccount.object_id == object_id)
        .order_by(LedgerObjectAccount.purpose, Account.code)
    ).all()
    sums = {
        (purpose, account_id): (int(debit or 0), int(credit or 0))
        for purpose, account_id, debit, credit in session.execute(
            select(
                LedgerObjectAccount.purpose,
                VoucherEntry.account_id,
                func.sum(VoucherEntry.debit_minor),
                func.sum(VoucherEntry.credit_minor),
            )
            .select_from(VoucherEntry)
            .join(Voucher, Voucher.id == VoucherEntry.voucher_id)
            .join(
                EntryLedgerObject,
                EntryLedgerObject.entry_id == VoucherEntry.id,
            )
            .join(
                LedgerObjectAccount,
                and_(
                    LedgerObjectAccount.object_id == EntryLedgerObject.object_id,
                    LedgerObjectAccount.account_id == VoucherEntry.account_id,
                ),
            )
            .where(
                Voucher.ledger_id == ledger_id,
                Voucher.status == "posted",
                EntryLedgerObject.object_id == object_id,
            )
            .group_by(LedgerObjectAccount.purpose, VoucherEntry.account_id)
        )
    }
    rows: list[dict] = []
    for purpose, account in links:
        debit, credit = sums.get((purpose, account.id), (0, 0))
        signed = (
            debit - credit
            if account.normal_side == "debit"
            else credit - debit
        )
        rows.append(
            {
                "purpose": purpose,
                "label": PURPOSE_LABELS.get(purpose, purpose),
                "account": account,
                "debit": debit,
                "credit": credit,
                "signed": signed,
            }
        )
    return rows


@bp.get("/ledgers")
@ledger_required
def ledger_list(session: Session, ledger: Ledger):
    objects = list(
        session.scalars(
            select(LedgerObject)
            .where(LedgerObject.ledger_id == ledger.id)
            .order_by(LedgerObject.code)
        )
    )
    items = [
        {
            "object": ledger_object,
            "kind": ledger_kind(session, ledger_object.id),
            "params": _object_params(
                session,
                ledger_object,
                ledger_kind(session, ledger_object.id),
            ),
        }
        for ledger_object in objects
    ]
    return render_template(
        "ledgers/list.html",
        ledger=ledger,
        items=items,
        coverage=object_coverage(session, ledger.id, _report_end(ledger)),
    )


@bp.get("/ledgers/<int:object_id>")
@ledger_required
def ledger_detail(session: Session, ledger: Ledger, object_id: int):
    ledger_object = _ledger_object(session, ledger, object_id)
    if ledger_object is None:
        return (
            render_template(
                "error.html",
                message=f"台账不存在：{object_id}",
                back_url=url_for("web.ledger_list"),
            ),
            404,
        )
    kind = ledger_kind(session, ledger_object.id)
    return render_template(
        "ledgers/detail.html",
        ledger=ledger,
        object=ledger_object,
        kind=kind,
        params=_object_params(session, ledger_object, kind),
        balance_rows=_object_balance_rows(session, ledger.id, ledger_object.id),
    )


@bp.route("/ledgers/generate", methods=["GET", "POST"])
@ledger_required
def ledger_generate(session: Session, ledger: Ledger):
    default_year, default_month = _latest_year_month(session, ledger)
    year, month = default_year, default_month
    if request.method == "POST":
        try:
            year = parse_int(request.form.get("year"), "年份")
            month = parse_int(request.form.get("month"), "月份")
            with session_scope() as scoped:
                runs = generate_month(scoped, ledger.id, year, month)
            failed = [run for run in runs if run.status == "failed"]
            if runs:
                message = f"{year} 年 {month:02d} 月生成 {len(runs)} 条草稿"
                if failed:
                    message += f"；{len(failed)} 条失败，见下表原因"
                flash(message, "ok" if not failed else "error")
            else:
                flash(
                    "没有可生成的规则：该月已生成过，或没有适用的资产/预付/借款台账",
                    "ok",
                )
        except LedgerError as exc:
            flash(str(exc), "error")
        return redirect(url_for("web.ledger_generate", year=year, month=month))

    try:
        if request.args.get("year"):
            year = parse_int(request.args.get("year"), "年份")
        if request.args.get("month"):
            month = parse_int(request.args.get("month"), "月份")
    except ValidationError as exc:
        flash(str(exc), "error")
    if not 1 <= month <= 12:
        month = default_month

    runs = list(
        session.scalars(
            select(GenerationRun)
            .where(
                GenerationRun.ledger_id == ledger.id,
                GenerationRun.period_year == year,
                GenerationRun.period_month == month,
            )
            .order_by(GenerationRun.rule, GenerationRun.object_id)
        )
    )
    objects = {
        item.id: item
        for item in session.scalars(
            select(LedgerObject).where(LedgerObject.ledger_id == ledger.id)
        )
    }
    run_rows = []
    for run in runs:
        voucher = session.get(Voucher, run.voucher_id) if run.voucher_id else None
        amount = 0
        if voucher is not None:
            amount = (
                session.scalar(
                    select(
                        func.coalesce(func.sum(VoucherEntry.debit_minor), 0)
                    ).where(VoucherEntry.voucher_id == voucher.id)
                )
                or 0
            )
        run_rows.append(
            {
                "run": run,
                "object": objects.get(run.object_id),
                "voucher": voucher,
                "amount": amount,
            }
        )
    return render_template(
        "ledgers/generate.html",
        ledger=ledger,
        year=year,
        month=month,
        run_rows=run_rows,
    )


@bp.get("/drafts")
@ledger_required
def draft_list(session: Session, ledger: Ledger):
    drafts = list(
        session.scalars(
            select(Voucher)
            .where(Voucher.ledger_id == ledger.id, Voucher.status == "draft")
            .order_by(Voucher.posting_date, Voucher.id)
        )
    )
    account_ids = {
        entry.account_id for draft in drafts for entry in draft.entries
    }
    accounts = (
        {
            account.id: account
            for account in session.scalars(
                select(Account).where(Account.id.in_(list(account_ids)))
            )
        }
        if account_ids
        else {}
    )
    rows = []
    generated_ids = set(
        session.scalars(
            select(GenerationRun.voucher_id).where(
                GenerationRun.voucher_id.in_([draft.id for draft in drafts])
            )
        )
    ) if drafts else set()
    for draft in drafts:
        entries = sorted(draft.entries, key=lambda entry: entry.line_no)
        rows.append(
            {
                "voucher": draft,
                "amount": sum(entry.debit_minor for entry in entries),
                "generated": draft.id in generated_ids,
                "lines": [
                    {"entry": entry, "account": accounts.get(entry.account_id)}
                    for entry in entries
                ],
            }
        )
    return render_template("drafts/list.html", ledger=ledger, rows=rows)


@bp.post("/drafts/post")
@ledger_required
def draft_post(session: Session, ledger: Ledger):
    ids: list[int] = []
    for raw in request.form.getlist("ids"):
        try:
            ids.append(int(raw))
        except ValueError:
            flash(f"草稿编号不合法：{raw}", "error")
            return redirect(url_for("web.draft_list"))
    if not ids:
        flash("请至少选择一张草稿凭证再提交过账", "error")
        return redirect(url_for("web.draft_list"))
    try:
        with session_scope() as scoped:
            confirmations = confirm_drafts(
                scoped,
                ledger.id,
                ids,
                actor="web",
                text="Web 手工确认过账",
            )
            posted = post_batch_with_confirmations(
                scoped,
                ledger.id,
                [
                    (confirmation.voucher_id, confirmation.id)
                    for confirmation in confirmations
                ],
            )
        flash(f"已过账 {len(posted)} 张草稿凭证", "ok")
    except LedgerError as exc:
        flash(str(exc), "error")
    return redirect(url_for("web.draft_list"))


def _draft_lines(session: Session, voucher: Voucher) -> list[dict]:
    entries = sorted(voucher.entries, key=lambda entry: entry.line_no)
    account_ids = {entry.account_id for entry in entries}
    accounts = (
        {
            account.id: account
            for account in session.scalars(
                select(Account).where(Account.id.in_(list(account_ids)))
            )
        }
        if account_ids
        else {}
    )
    entries_by_id = {entry.id: entry for entry in entries}
    links = {
        link.entry_id: link
        for link in session.scalars(
            select(EntryLedgerObject).where(
                EntryLedgerObject.entry_id.in_(list(entries_by_id))
            )
        )
    }
    object_ids = {link.object_id for link in links.values()}
    objects = (
        {
            obj.id: obj
            for obj in session.scalars(
                select(LedgerObject).where(LedgerObject.id.in_(list(object_ids)))
            )
        }
        if object_ids
        else {}
    )
    return [
        {
            "entry": entry,
            "account": accounts.get(entry.account_id),
            "object_code": (
                objects[links[entry.id].object_id].code
                if entry.id in links and links[entry.id].object_id in objects
                else None
            ),
            "debit_text": f"{entry.debit_minor / 100:.2f}" if entry.debit_minor else "",
            "credit_text": f"{entry.credit_minor / 100:.2f}" if entry.credit_minor else "",
        }
        for entry in entries
    ]


def _draft_entry_dimensions(
    session: Session, voucher: Voucher
) -> dict[int, tuple[tuple[str, str], ...]]:
    """读取草稿现有分录维度（type_code, item_code），含已停用项。

    Web 编辑只调整金额与备注，不重新选择维度；历史归属（含停用客户/
    供应商/项目）必须原样保留。主数据缺失时直接报业务错误，不静默丢维度。
    """
    entry_ids = [entry.id for entry in voucher.entries]
    return entry_dimension_pairs(
        session, voucher.ledger_id, entry_ids, allow_inactive=True
    )


def _map_draft_entry_dimensions(
    old_entries: list[VoucherEntry],
    old_dimensions: dict[int, tuple[tuple[str, str], ...]],
    new_entries: list[EntryDraft],
) -> list[tuple[tuple[str, str], ...]]:
    """按分录行序把旧草稿维度映射到新分录。

    本页只允许调整金额/备注/摘要，不改行数与账户；若提交的行数或账户顺序
    与草稿不一致，说明分录被整体重排/改账户：带客户、供应商等业务维度的
    草稿不能安全映射，整笔拒绝，避免把历史归属挪到别的科目下。只含项目/
    旧对象维度时仍由表单 object_code 保留并双写。
    """
    old_accounts = [entry.account_id for entry in old_entries]
    new_accounts = [entry.account_id for entry in new_entries]
    if old_accounts != new_accounts:
        if any(
            type_code != "project"
            for pairs in old_dimensions.values()
            for type_code, _item_code in pairs
        ):
            raise ValidationError(
                "该草稿含客户/供应商维度，不能在此页面整体重排/改账户；"
                "请先移除维度或使用 API"
            )
        return [() for _ in new_entries]
    return [old_dimensions.get(entry.id, ()) for entry in old_entries]


@contextmanager
def _allow_inactive_draft_master_data(
    session: Session,
    ledger_id: int,
    dimensions: dict[int, tuple[tuple[str, str], ...]],
    object_codes: set[str],
) -> Iterator[None]:
    """在同一写事务内临时放行草稿已引用的停用维度主数据。

    update_draft 整体替换分录时仍按“新选择”校验 active；Web 编辑只改
    金额，不应重新选择维度。这里把草稿已引用的停用类型/维度项/台账对象暂时
    置为启用，update_draft 返回后立即恢复原状态，提交或回滚都会让恢复
    落到最终状态；事务外看不到临时启用。
    """
    type_codes = {
        type_code
        for pairs in dimensions.values()
        for type_code, _item_code in pairs
    }
    item_codes = {
        item_code
        for pairs in dimensions.values()
        for _type_code, item_code in pairs
    }
    types = (
        list(
            session.scalars(
                select(DimensionType).where(
                    DimensionType.ledger_id == ledger_id,
                    DimensionType.code.in_(type_codes),
                )
            )
        )
        if type_codes
        else []
    )
    items = (
        list(
            session.scalars(
                select(DimensionItem).where(
                    DimensionItem.ledger_id == ledger_id,
                    DimensionItem.code.in_(item_codes),
                )
            )
        )
        if item_codes
        else []
    )
    object_ids = {
        item.ledger_object_id
        for item in items
        if item.ledger_object_id is not None
    }
    lookups = []
    if object_ids:
        lookups.append(LedgerObject.id.in_(object_ids))
    if object_codes:
        lookups.append(LedgerObject.code.in_(object_codes))
    objects = (
        list(
            session.scalars(
                select(LedgerObject).where(
                    LedgerObject.ledger_id == ledger_id, or_(*lookups)
                )
            )
        )
        if lookups
        else []
    )

    changed: list[tuple[object, str, bool]] = []
    for dimension_type in types:
        if not dimension_type.active:
            changed.append((dimension_type, "active", False))
            dimension_type.active = True
    for item in items:
        if not item.active:
            changed.append((item, "active", False))
            item.active = True
    for ledger_object in objects:
        if not ledger_object.is_active:
            changed.append((ledger_object, "is_active", False))
            ledger_object.is_active = True
    try:
        yield
    finally:
        for row, attribute, previous in changed:
            setattr(row, attribute, previous)


@bp.route("/drafts/<int:voucher_id>/edit", methods=["GET", "POST"])
@ledger_required
def draft_edit(session: Session, ledger: Ledger, voucher_id: int):
    voucher = session.get(Voucher, voucher_id)
    if voucher is None or voucher.ledger_id != ledger.id:
        return (
            render_template(
                "error.html",
                message=f"草稿不存在：{voucher_id}",
                back_url=url_for("web.draft_list"),
            ),
            404,
        )
    if voucher.status != "draft":
        flash("只能编辑草稿凭证", "error")
        return redirect(url_for("web.draft_list"))

    generated = (
        session.scalar(
            select(GenerationRun.id).where(
                GenerationRun.voucher_id == voucher.id
            )
        )
        is not None
    )
    error: str | None = None
    if request.method == "POST":
        try:
            # 先读旧分录维度：update_draft 会整体替换分录，不保留会丢失
            # 客户/供应商等维度。映射安全前不允许重排/改账户/改行数。
            old_entries = sorted(
                voucher.entries, key=lambda entry: entry.line_no
            )
            old_dimensions = _draft_entry_dimensions(session, voucher)
            posting_date = (
                voucher.posting_date
                if generated
                else parse_date(request.form.get("posting_date"), "记账日期")
            )
            description = (request.form.get("description") or "").strip() or None
            entries: list[EntryDraft] = []
            for line in _draft_lines(session, voucher):
                entry = line["entry"]
                debit_text = (request.form.get(f"debit_{entry.id}") or "").strip()
                credit_text = (request.form.get(f"credit_{entry.id}") or "").strip()
                entries.append(
                    EntryDraft(
                        account_id=entry.account_id,
                        debit_minor=(
                            parse_amount(debit_text, "借方") if debit_text else 0
                        ),
                        credit_minor=(
                            parse_amount(credit_text, "贷方") if credit_text else 0
                        ),
                        memo=(request.form.get(f"memo_{entry.id}") or "").strip()
                        or entry.memo,
                        object_code=(
                            request.form.get(f"object_{entry.id}") or ""
                        ).strip()
                        or None,
                    )
                )
            mapped_dimensions = _map_draft_entry_dimensions(
                old_entries, old_dimensions, entries
            )
            entries = [
                replace(entry, dimensions=dimensions)
                for entry, dimensions in zip(entries, mapped_dimensions)
            ]
            with session_scope() as scoped:
                with _allow_inactive_draft_master_data(
                    scoped,
                    ledger.id,
                    old_dimensions,
                    {
                        entry.object_code
                        for entry in entries
                        if entry.object_code
                    },
                ):
                    update_draft(
                        scoped,
                        voucher.id,
                        entries=entries,
                        posting_date=posting_date,
                        description=description,
                    )
            flash("草稿已更新", "ok")
            return redirect(url_for("web.draft_list"))
        except LedgerError as exc:
            error = str(exc)
            flash(error, "error")

    return render_template(
        "drafts/edit.html",
        ledger=ledger,
        voucher=voucher,
        lines=_draft_lines(session, voucher),
        generated=generated,
        error=error,
    )


@bp.post("/drafts/<int:voucher_id>/discard")
@ledger_required
def draft_discard(session: Session, ledger: Ledger, voucher_id: int):
    try:
        with session_scope() as scoped:
            discard_draft(scoped, voucher_id)
        flash("草稿已废弃", "ok")
    except LedgerError as exc:
        flash(str(exc), "error")
    return redirect(url_for("web.draft_list"))


# --------------------------------------------------------------------------
# 月末导入
# --------------------------------------------------------------------------


@bp.route("/imports", methods=["GET", "POST"])
@ledger_required
def import_page(session: Session, ledger: Ledger):
    # 导入账户只列现金/支付类与信用卡类科目，避免把消费科目当账单账户
    accounts = list(
        session.scalars(
            select(Account)
            .where(
                Account.ledger_id == ledger.id,
                Account.is_leaf.is_(True),
                Account.is_active.is_(True),
                or_(
                    Account.is_cash.is_(True),
                    Account.code.startswith("2001"),
                ),
            )
            .order_by(Account.code)
        )
    )
    if request.method == "POST":
        upload = request.files.get("file")
        try:
            if upload is None or not upload.filename:
                raise ValidationError("请选择要上传的 CSV 文件")
            account_id = parse_int(request.form.get("account_id"), "账户")
            source_kind = (request.form.get("source_kind") or "").strip()
            if source_kind not in ("bank", "credit"):
                raise ValidationError("请选择账单类型（银行 / 信用卡）")
            data = upload.read()
            if not data:
                raise ValidationError("上传的文件是空的")
        except LedgerError as exc:
            flash(str(exc), "error")
            return redirect(url_for("web.import_batches"))

        error_message: str | None = None
        result = None
        with session_scope() as scoped:
            try:
                result = import_file(
                    scoped,
                    ledger.id,
                    account_id,
                    source_kind=source_kind,
                    file_name=upload.filename,
                    data=data,
                )
            except LedgerError as exc:
                error_message = str(exc)
                # 解析失败时 import_file 已把批次标成 failed；保留这条失败批次，
                # 其他失败（如逐行校验）回滚，避免半份流水落库。
                failed_batch = session.scalar(
                    select(ImportBatch).where(
                        ImportBatch.ledger_id == ledger.id,
                        ImportBatch.file_sha256 == file_digest(data),
                        ImportBatch.status == "failed",
                    )
                )
                if failed_batch is None:
                    scoped.rollback()
        if error_message is not None:
            flash(error_message, "error")
            return redirect(url_for("web.import_batches"))
        assert result is not None
        flash(
            f"导入 {result.batch.file_name}：{result.rows} 行，"
            f"新增 {result.created}，重复 {result.duplicates}，"
            f"待复核 {result.reviews}",
            "ok",
        )
        return redirect(
            url_for("web.import_transactions", batch_id=result.batch.id)
        )
    return render_template("imports/index.html", ledger=ledger, accounts=accounts)


@bp.get("/imports/batches")
@ledger_required
def import_batches(session: Session, ledger: Ledger):
    batches = list(
        session.scalars(
            select(ImportBatch)
            .where(ImportBatch.ledger_id == ledger.id)
            .order_by(ImportBatch.id.desc())
        )
    )
    accounts = {
        account.id: account
        for account in session.scalars(
            select(Account).where(Account.ledger_id == ledger.id)
        )
    }
    rows = [
        {"batch": batch, "account": accounts.get(batch.account_id)}
        for batch in batches
    ]
    return render_template("imports/batches.html", ledger=ledger, rows=rows)


@bp.get("/imports/transactions")
@ledger_required
def import_transactions(session: Session, ledger: Ledger):
    batch = None
    error: str | None = None
    statement = select(RawTransaction).where(
        RawTransaction.ledger_id == ledger.id
    )
    batch_id_text = (request.args.get("batch_id") or "").strip()
    if batch_id_text:
        try:
            batch_id = int(batch_id_text)
        except ValueError:
            error = f"批次编号不合法：{batch_id_text}"
        else:
            candidate = session.get(ImportBatch, batch_id)
            if candidate is None or candidate.ledger_id != ledger.id:
                error = f"批次不存在：{batch_id}"
            else:
                batch = candidate
                statement = statement.where(
                    RawTransaction.batch_id == candidate.id
                )
    raws = list(
        session.scalars(
            statement.order_by(
                RawTransaction.transaction_date, RawTransaction.id
            )
        )
    )
    accounts = {
        account.id: account
        for account in session.scalars(
            select(Account).where(Account.ledger_id == ledger.id)
        )
    }
    rows = [
        {"raw": raw, "account": accounts.get(raw.account_id)} for raw in raws
    ]
    return render_template(
        "imports/transactions.html",
        ledger=ledger,
        batch=batch,
        rows=rows,
        accounts=_enabled_leaf_accounts(session, ledger),
        error=error,
    )


def _draft_date_for_raw(session: Session, ledger: Ledger, raw: RawTransaction) -> date:
    """信用卡/银行导入草稿的默认记账日：开放的发生月优先用交易日，入账日只用于对账。"""
    for day in (raw.transaction_date, raw.posting_date):
        if day is None:
            continue
        period = get_period(session, ledger.id, day.year, day.month)
        if period is None or period.status == "open":
            return day
    raise ValidationError("交易日与入账日所在期间都已锁定，请先在开放期间补录")


@bp.post("/imports/transactions/<int:transaction_id>/draft")
@ledger_required
def import_transaction_draft(
    session: Session, ledger: Ledger, transaction_id: int
):
    raw = session.get(RawTransaction, transaction_id)
    if raw is None or raw.ledger_id != ledger.id:
        flash("原始流水不存在", "error")
        return redirect(url_for("web.import_batches"))
    redirect_url = url_for(
        "web.import_transactions", batch_id=raw.batch_id
    )
    try:
        contra_id = parse_int(request.form.get("account_id"), "对方科目")
        description = (request.form.get("description") or "").strip()
        posting_date = _draft_date_for_raw(session, ledger, raw)
        amount = abs(raw.signed_minor)
        if raw.signed_minor > 0:
            entries = [
                EntryDraft(
                    account_id=raw.account_id,
                    debit_minor=amount,
                    memo=raw.memo,
                ),
                EntryDraft(
                    account_id=contra_id,
                    credit_minor=amount,
                    memo=raw.counterparty,
                ),
            ]
        else:
            entries = [
                EntryDraft(
                    account_id=raw.account_id,
                    credit_minor=amount,
                    memo=raw.memo,
                ),
                EntryDraft(
                    account_id=contra_id,
                    debit_minor=amount,
                    memo=raw.counterparty,
                ),
            ]
        with session_scope() as scoped:
            draft = create_draft(
                scoped,
                ledger.id,
                kind="normal",
                posting_date=posting_date,
                transaction_date=raw.transaction_date,
                entries=entries,
                description=description
                or f"导入流水：{raw.memo or raw.counterparty or raw.external_id or raw.id}",
            )
            cash_entry = next(
                entry
                for entry in draft.entries
                if entry.account_id == raw.account_id
            )
            link_source(scoped, cash_entry.id, raw.id)
        flash(f"已生成草稿凭证 #{draft.id}，请到草稿页复核后过账", "ok")
    except LedgerError as exc:
        flash(str(exc), "error")
    except StopIteration:
        flash("未能定位流水账户对应的分录，草稿未生成", "error")
    return redirect(redirect_url)


# --------------------------------------------------------------------------
# 对账与备份
# --------------------------------------------------------------------------


@bp.route("/reconciliations", methods=["GET", "POST"])
@ledger_required
def reconciliation_page(session: Session, ledger: Ledger):
    default_year, default_month = _latest_year_month(session, ledger)
    year, month = default_year, default_month
    if request.method == "POST":
        try:
            year = parse_int(request.form.get("year"), "年份")
            month = parse_int(request.form.get("month"), "月份")
            account_id = parse_int(request.form.get("account_id"), "账户")
            statement_balance = parse_signed_amount(
                request.form.get("statement_balance"), "账单余额"
            )
            opening_text = (
                request.form.get("statement_opening") or ""
            ).strip()
            statement_opening = (
                parse_signed_amount(opening_text, "账单期初")
                if opening_text
                else None
            )
            note = (request.form.get("note") or "").strip() or None
            start_text = (request.form.get("start_date") or "").strip()
            end_text = (request.form.get("end_date") or "").strip()
            with session_scope() as scoped:
                if start_text or end_text:
                    if not start_text or not end_text:
                        raise ValidationError("任意区间对账需同时填写起始日和结束日")
                    start = parse_date(start_text, "账单起始日")
                    end = parse_date(end_text, "账单结束日")
                    reconciliation = reconcile_period(
                        scoped,
                        ledger.id,
                        account_id,
                        start,
                        end,
                        statement_balance,
                        statement_opening_minor=statement_opening,
                        note=note,
                    )
                    year, month = end.year, end.month
                else:
                    reconciliation = reconcile_account(
                        scoped,
                        ledger.id,
                        account_id,
                        year,
                        month,
                        statement_balance,
                        statement_opening_minor=statement_opening,
                        note=note,
                    )
            difference = reconciliation.difference_minor
            if reconciliation.status == "matched":
                flash(
                    f"对账一致：账面 {format_cents(reconciliation.book_balance_minor)} 元",
                    "ok",
                )
            else:
                flash(
                    "对账保存，存在差异："
                    f"账面 {format_cents(reconciliation.book_balance_minor)} 元，"
                    f"账单 {format_cents(reconciliation.statement_balance_minor)} 元，"
                    f"差异 {format_cents(difference)} 元",
                    "error",
                )
        except LedgerError as exc:
            flash(str(exc), "error")
        return redirect(
            url_for("web.reconciliation_page", year=year, month=month)
        )

    error: str | None = None
    try:
        if request.args.get("year"):
            year = parse_int(request.args.get("year"), "年份")
        if request.args.get("month"):
            month = parse_int(request.args.get("month"), "月份")
    except ValidationError as exc:
        error = str(exc)
    if not 1 <= month <= 12:
        error = "月份必须在 1–12 之间"
        month = default_month

    reconciliations = list_reconciliations(session, ledger.id, year, month)
    accounts = {
        account.id: account
        for account in session.scalars(
            select(Account).where(Account.ledger_id == ledger.id)
        )
    }
    rows = [
        {
            "reconciliation": item,
            "account": accounts.get(item.account_id),
        }
        for item in reconciliations
    ]
    return render_template(
        "reconciliations/index.html",
        ledger=ledger,
        year=year,
        month=month,
        rows=rows,
        accounts=_enabled_leaf_accounts(session, ledger),
        error=error,
    )


def _local_data_dir() -> Path:
    configured = current_app.config.get("LOCAL_DATA_DIR")
    if configured:
        return Path(configured)
    return BASE_DIR / "local-data"


@bp.get("/attachments/<int:attachment_id>")
@ledger_required
def attachment_download(session: Session, ledger: Ledger, attachment_id: int):
    attachment = session.get(Attachment, attachment_id)
    if attachment is None or attachment.ledger_id != ledger.id:
        return (
            render_template(
                "error.html",
                message=f"附件不存在：{attachment_id}",
                back_url=url_for("web.index"),
            ),
            404,
        )
    root = (_local_data_dir() / "attachments").resolve()
    path = (root / attachment.relative_path).resolve()
    if not path.is_relative_to(root) or not path.is_file():
        return (
            render_template(
                "error.html",
                message="附件文件不存在或路径非法",
                back_url=url_for("web.index"),
            ),
            404,
        )
    return send_file(
        path, as_attachment=True, download_name=attachment.file_name
    )


def _database_file_path() -> Path | None:
    url = str(current_app.config.get("DATABASE_URL", ""))
    if not url.startswith("sqlite:///"):
        return None
    raw = url.removeprefix("sqlite:///")
    if raw in {"", ":memory:"}:
        return None
    return Path(raw)


@bp.route("/backups", methods=["GET", "POST"])
@ledger_required
def backup_page(session: Session, ledger: Ledger):
    local_dir = _local_data_dir()
    attachments_dir = local_dir / "attachments"
    backups_dir = local_dir / "backups"
    db_path = _database_file_path()

    if request.method == "POST":
        try:
            if db_path is None:
                raise ValidationError("当前数据库不是 SQLite 文件，无法备份")
            # 先把当前事务落盘，保证在线备份读到一致快照。
            session.commit()
            result = create_backup(db_path, attachments_dir, backups_dir)
            flash(
                f"备份已创建：{result.path.name}（附件 {result.files} 个）",
                "ok",
            )
        except LedgerError as exc:
            flash(str(exc), "error")
        except OSError as exc:
            flash(f"备份写入失败：{exc}", "error")
        return redirect(url_for("web.backup_page"))

    entries = []
    if backups_dir.exists():
        for path in sorted(
            (item for item in backups_dir.iterdir() if item.is_dir()),
            reverse=True,
        ):
            manifest: dict = {}
            try:
                manifest = json.loads(
                    (path / "manifest.json").read_text(encoding="utf-8")
                )
            except (OSError, json.JSONDecodeError):
                manifest = {}
            created_at = manifest.get("created_at")
            created_label = ""
            if created_at:
                try:
                    created_label = (
                        datetime.fromisoformat(str(created_at))
                        .astimezone()
                        .strftime("%Y-%m-%d %H:%M")
                    )
                except ValueError:
                    created_label = str(created_at)
            entries.append(
                {
                    "path": path,
                    "name": path.name,
                    "created_label": created_label,
                    "attachments": len(manifest.get("attachments", [])),
                    "problems": verify_backup(path),
                }
            )
    return render_template(
        "backups/index.html",
        ledger=ledger,
        entries=entries,
        db_path=db_path,
        local_dir=local_dir,
        attachments_dir=attachments_dir,
        backups_dir=backups_dir,
    )
