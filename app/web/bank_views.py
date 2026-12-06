"""银行工作台页面：账户概览、复核队列、事项详情与操作。"""

from __future__ import annotations

from datetime import date

from flask import flash, redirect, render_template, request, url_for
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from ..db import session_scope
from ..models import (
    Account,
    AccountingPeriod,
    EconomicEvent,
    EventEntry,
    EventSource,
    EventVoucher,
    RawTransaction,
    Reconciliation,
    Voucher,
    VoucherEntry,
)
from ..services.confirmations import draft_hash
from ..services.reconciliation import account_balance
from ..services.bank import (
    bank_close_readiness,
    candidate_vouchers,
    confirm_events,
    create_card_repayment,
    create_drafts_for_events,
    create_draft_for_event,
    create_proposal,
    create_transfer,
    ignore_raw,
    match_existing_voucher,
    month_end_summary,
    post_event_drafts,
    post_events,
    review_rows,
)
from ..services.errors import LedgerError
from ..services.events import confirm_event
from ..services.rent import match_rent_payment, suggest_rent_matches
from ..services.periods import month_bounds
from . import bp
from .forms import parse_date, parse_int
from .views import ledger_required


def _accounts(session: Session, ledger):
    return list(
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


def _default_period(session: Session, ledger) -> tuple[date, date]:
    latest = session.scalar(
        select(func.max(RawTransaction.transaction_date)).where(
            RawTransaction.ledger_id == ledger.id
        )
    )
    day = latest or date.today()
    return month_bounds(day.year, day.month)


def _period_from_request(session: Session, ledger) -> tuple[date, date]:
    start, end = _default_period(session, ledger)
    start_text = (request.args.get("start") or "").strip()
    end_text = (request.args.get("end") or "").strip()
    try:
        start = parse_date(start_text, "起始日") if start_text else start
        end = parse_date(end_text, "结束日") if end_text else end
    except LedgerError:
        pass
    return start, end


def _account_from_request(session: Session, ledger) -> Account | None:
    accounts = _accounts(session, ledger)
    if not accounts:
        return None
    account_id_text = (request.args.get("account_id") or "").strip()
    if account_id_text:
        try:
            account_id = int(account_id_text)
        except ValueError:
            account_id = None
        if account_id:
            for account in accounts:
                if account.id == account_id:
                    return account
    return accounts[0]


#: 复核队列同一屏的筛选状态；单笔/批量 POST 后原样带回。
REVIEW_FILTER_KEYS = ("account_id", "start", "end", "q", "status", "page")


def _preserved_review_params(source) -> dict[str, str]:
    """从 query/form 中收集复核队列筛选参数，空值不写进 URL。"""
    params: dict[str, str] = {}
    for key in (*REVIEW_FILTER_KEYS, "raw_id"):
        value = source.get(key)
        if isinstance(value, str):
            value = value.strip()
        if value:
            params[key] = value
    return params


def _review_redirect():
    """回到复核队列并保留账户、区间、筛选、页码和当前流水。"""
    params = _preserved_review_params(request.form)
    return redirect(url_for("web.banking_review", **params))


def _event_redirect(event_id: int):
    """回到事项页；若从复核队列进入，连带筛选参数一起带回。"""
    params = _preserved_review_params(request.form)
    return redirect(url_for("web.banking_event", event_id=event_id, **params))


def _return_to_review() -> bool:
    return (request.form.get("return_to") or "").strip() == "review"


def _wants_review_fragment() -> bool:
    """fetch 局部更新只取详情/操作两栏，普通链接仍拿到完整页面。"""
    return (
        request.args.get("partial") == "1"
        or request.headers.get("X-Bank-Partial") == "1"
    )


@bp.get("/banking")
@ledger_required
def banking_page(session: Session, ledger):
    accounts = _accounts(session, ledger)
    account = _account_from_request(session, ledger)
    start, end = _period_from_request(session, ledger)
    stats = {"total": 0, "new": 0, "matched": 0, "posted": 0, "ignored": 0}
    if account is not None:
        rows = list(
            session.scalars(
                select(RawTransaction).where(
                    RawTransaction.ledger_id == ledger.id,
                    RawTransaction.account_id == account.id,
                    RawTransaction.transaction_date >= start,
                    RawTransaction.transaction_date <= end,
                )
            )
        )
        stats["total"] = len(rows)
        for raw in rows:
            if raw.status in stats:
                stats[raw.status] += 1
    return render_template(
        "banking/index.html",
        ledger=ledger,
        accounts=accounts,
        account=account,
        start=start,
        end=end,
        start_text=start.isoformat(),
        end_text=end.isoformat(),
        stats=stats,
    )


@bp.get("/banking/review")
@ledger_required
def banking_review(session: Session, ledger):
    accounts = _accounts(session, ledger)
    account = _account_from_request(session, ledger)
    start, end = _period_from_request(session, ledger)
    rows = []
    candidates: dict[int, list] = {}
    rent_candidates: dict[int, list] = {}
    if account is not None:
        rows = review_rows(session, ledger.id, account.id, start, end)
        for row in rows:
            if row["event"] is None:
                found = candidate_vouchers(session, row["raw"].id)
                if found:
                    candidates[row["raw"].id] = found
                rent_found = suggest_rent_matches(session, row["raw"].id)
                if rent_found:
                    rent_candidates[row["raw"].id] = rent_found
    leaf_accounts = list(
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

    q = (request.args.get("q") or "").strip()
    status_filter = (request.args.get("status") or "all").strip()
    if status_filter not in ("all", "new", "posted", "ignored", "matched"):
        status_filter = "all"
    filtered = []
    for row in rows:
        raw = row["raw"]
        if q and q.lower() not in f"{raw.memo or ''} {raw.counterparty or ''}".lower():
            continue
        if status_filter != "all" and raw.status != status_filter:
            continue
        filtered.append(row)
    page = max(parse_int(request.args.get("page") or "1", "页码"), 1)
    page_size = 20
    total = len(filtered)
    pages = max((total + page_size - 1) // page_size, 1)
    page = min(page, pages)
    page_rows = filtered[(page - 1) * page_size : page * page_size]

    selected = None
    selected_id = (request.args.get("raw_id") or "").strip()
    if selected_id.isdigit():
        selected = next(
            (row for row in page_rows if row["raw"].id == int(selected_id)), None
        )
    if selected is None and page_rows:
        selected = page_rows[0]

    reconciliation = None
    if account is not None:
        reconciliation = session.scalar(
            select(Reconciliation)
            .where(
                Reconciliation.ledger_id == ledger.id,
                Reconciliation.account_id == account.id,
                Reconciliation.start_date == start,
                Reconciliation.end_date == end,
            )
            .order_by(Reconciliation.id.desc())
        )
    summary = {
        "opening_minor": reconciliation.statement_opening_minor if reconciliation else None,
        "closing_minor": reconciliation.statement_balance_minor if reconciliation else None,
        "book_minor": account_balance(session, ledger.id, account.id, end) if account else 0,
        "difference_minor": reconciliation.difference_minor if reconciliation else None,
        "in_transit_minor": reconciliation.in_transit_minor if reconciliation else None,
        "status": reconciliation.status if reconciliation else "unreconciled",
    }
    pagination = {
        "page": page,
        "pages": pages,
        "total": total,
        "q": q,
        "status": status_filter,
    }
    selected_index = (
        page_rows.index(selected) if selected in page_rows else -1
    )
    prev_row = page_rows[selected_index - 1] if selected_index > 0 else None
    next_row = (
        page_rows[selected_index + 1]
        if 0 <= selected_index < len(page_rows) - 1
        else None
    )
    preview_lines = []
    selected_voucher = None
    if selected is not None and selected.get("event") is not None:
        link = session.scalar(
            select(EventVoucher).where(EventVoucher.event_id == selected["event"].id)
        )
        if link:
            selected_voucher = session.get(Voucher, link.voucher_id)
            if selected_voucher is not None:
                account_map = {
                    account.id: account
                    for account in session.scalars(
                        select(Account).where(Account.ledger_id == ledger.id)
                    )
                }
                preview_lines = [
                    {
                        "code": account_map[entry.account_id].code,
                        "name": account_map[entry.account_id].name,
                        "debit": entry.debit_minor,
                        "credit": entry.credit_minor,
                    }
                    for entry in selected_voucher.entries
                ]
    event_draft_hashes = {}
    for row in page_rows:
        event = row.get("event")
        if event is None:
            continue
        link = session.scalar(
            select(EventVoucher).where(EventVoucher.event_id == event.id)
        )
        if link is not None:
            voucher = session.get(Voucher, link.voucher_id)
            if voucher is not None and voucher.status == "draft":
                event_draft_hashes[event.id] = draft_hash(session, voucher)
    return render_template(
        "banking/review.html",
        ledger=ledger,
        accounts=accounts,
        account=account,
        rows=page_rows,
        all_total=total,
        candidates=candidates,
        rent_candidates=rent_candidates,
        leaf_accounts=leaf_accounts,
        start_text=start.isoformat(),
        end_text=end.isoformat(),
        summary=summary,
        reconciliation=reconciliation,
        pagination=pagination,
        selected=selected,
        prev_row=prev_row,
        next_row=next_row,
        preview_lines=preview_lines,
        selected_voucher=selected_voucher,
        event_draft_hashes=event_draft_hashes,
        partial=_wants_review_fragment(),
    )


@bp.route("/banking/transfer", methods=["GET", "POST"])
@ledger_required
def banking_transfer(session: Session, ledger):
    accounts = _accounts(session, ledger)
    raws = list(
        session.scalars(
            select(RawTransaction)
            .where(
                RawTransaction.ledger_id == ledger.id,
                RawTransaction.status.in_(("new", "review")),
            )
            .order_by(RawTransaction.transaction_date, RawTransaction.id)
        )
    )
    accounts_map = {
        account.id: account
        for account in session.scalars(
            select(Account).where(Account.ledger_id == ledger.id)
        )
    }
    raw_rows = [
        {"raw": raw, "account": accounts_map.get(raw.account_id)} for raw in raws
    ]
    if request.method == "POST":
        try:
            action = (request.form.get("action") or "").strip()
            with session_scope():
                if action == "transfer":
                    create_transfer(
                        session,
                        ledger.id,
                        parse_int(request.form.get("out_raw_id"), "转出流水"),
                        parse_int(request.form.get("in_raw_id"), "转入流水"),
                    )
                elif action == "card_repayment":
                    card_raw_text = (request.form.get("card_raw_id") or "").strip()
                    bank_raw_text = (
                        request.form.get("bank_raw_id")
                        or request.form.get("out_raw_id")
                    )
                    create_card_repayment(
                        session,
                        ledger.id,
                        parse_int(bank_raw_text, "银行流水"),
                        parse_int(request.form.get("card_account_id"), "信用卡账户"),
                        card_raw_id=int(card_raw_text) if card_raw_text else None,
                    )
                else:
                    raise LedgerError("请选择互转或信用卡还款")
            flash("双边草稿已生成，请到草稿页复核过账", "ok")
            return redirect(url_for("web.draft_list"))
        except LedgerError as exc:
            flash(str(exc), "error")
    return render_template(
        "banking/transfer.html",
        ledger=ledger,
        accounts=accounts,
        raw_rows=raw_rows,
    )


@bp.route("/banking/month-end", methods=["GET", "POST"])
@ledger_required
def banking_month_end(session: Session, ledger):
    accounts = _accounts(session, ledger)
    account = _account_from_request(session, ledger)
    start, end = _period_from_request(session, ledger)
    cutoff = month_bounds(start.year, start.month)[1]
    readiness = bank_close_readiness(session, ledger.id, cutoff)
    summary = None
    if account is not None:
        summary = month_end_summary(
            session, ledger.id, account.id, start.year, start.month
        )
    if request.method == "POST":
        try:
            # 统一关账入口：由 close_month 在创建结转凭证/锁期前执行
            # A01/A02、辅助账、信用卡与现金流门禁；页面不再只校验
            # 当前选中账户的 summary[ready]。
            from ..services.closing import close_month

            with session_scope():
                close_month(session, ledger.id, start.year, start.month)
            flash(f"{start.year} 年 {start.month} 月已结转并关账", "ok")
        except LedgerError as exc:
            flash(str(exc), "error")
        return redirect(
            url_for(
                "web.banking_month_end",
                account_id=account.id if account else None,
                start=start.isoformat(),
                end=end.isoformat(),
            )
        )
    return render_template(
        "banking/month_end.html",
        ledger=ledger,
        accounts=accounts,
        account=account,
        summary=summary,
        readiness=readiness,
        start_text=start.isoformat(),
        end_text=end.isoformat(),
    )


@bp.post("/banking/batch/confirm")
@ledger_required
def banking_batch_confirm(session: Session, ledger):
    try:
        with session_scope():
            count = confirm_events(session, _selected_event_ids())
        flash(f"已确认 {count} 个事项", "ok")
    except LedgerError as exc:
        flash(str(exc), "error")
    return _review_redirect()


@bp.post("/banking/batch/draft")
@ledger_required
def banking_batch_draft(session: Session, ledger):
    try:
        with session_scope():
            drafts = create_drafts_for_events(session, _selected_event_ids())
        flash(f"已生成 {len(drafts)} 张草稿", "ok")
    except LedgerError as exc:
        flash(str(exc), "error")
    return _review_redirect()


@bp.post("/banking/batch/post")
@ledger_required
def banking_batch_post(session: Session, ledger):
    try:
        with session_scope():
            confirm_text = (request.form.get("confirm_text") or "").strip()
            if confirm_text != "确认过账":
                raise LedgerError("请输入确认语「确认过账」")
            event_ids = _selected_event_ids()
            for event_id in event_ids:
                expected = (request.form.get(f"preview_hash_{event_id}") or "").strip()
                link = session.scalar(
                    select(EventVoucher).where(EventVoucher.event_id == event_id)
                )
                voucher = session.get(Voucher, link.voucher_id) if link else None
                current = (
                    draft_hash(session, voucher)
                    if voucher is not None and voucher.status == "draft"
                    else ""
                )
                if not expected or expected != current:
                    raise LedgerError("草稿在打开页面后发生变化，请刷新后重新确认")
            posted = post_events(
                session,
                event_ids,
                actor="web",
                session_ref=(request.form.get("session_ref") or "web").strip(),
                text=confirm_text,
            )
        flash(f"已过账 {len(posted)} 张凭证", "ok")
    except LedgerError as exc:
        flash(str(exc), "error")
    return _review_redirect()


def _selected_event_ids() -> list[int]:
    ids: list[int] = []
    for raw in request.form.getlist("event_ids"):
        try:
            ids.append(int(raw))
        except ValueError as exc:
            raise LedgerError(f"事项编号不合法：{raw}") from exc
    if not ids:
        raise LedgerError("请至少选择一个事项")
    return ids


@bp.post("/banking/raw/<int:raw_id>/rent-match")
@ledger_required
def banking_rent_match(session: Session, ledger, raw_id: int):
    try:
        raw = session.get(RawTransaction, raw_id)
        if raw is None or raw.ledger_id != ledger.id:
            raise LedgerError("流水不存在")
        contract_id = parse_int(request.form.get("contract_id"), "房租合同")
        schedule_ids = []
        for raw_id_text in request.form.getlist("schedule_ids"):
            try:
                schedule_ids.append(int(raw_id_text))
            except ValueError as exc:
                raise LedgerError("义务计划编号不合法") from exc
        with session_scope():
            match_rent_payment(session, raw.id, contract_id, schedule_ids)
        flash("已匹配房租合同并生成付款草稿", "ok")
        return _review_redirect()
    except LedgerError as exc:
        flash(str(exc), "error")
    return _review_redirect()


@bp.post("/banking/raw/<int:raw_id>/match")
@ledger_required
def banking_match(session: Session, ledger, raw_id: int):
    try:
        raw = session.get(RawTransaction, raw_id)
        if raw is None or raw.ledger_id != ledger.id:
            raise LedgerError("流水不存在")
        voucher_id = parse_int(request.form.get("voucher_id"), "凭证")
        entry_id_text = (request.form.get("entry_id") or "").strip()
        entry_id = int(entry_id_text) if entry_id_text else None
        with session_scope():
            match_existing_voucher(session, raw.id, voucher_id, entry_id=entry_id)
        flash("流水已匹配到已有凭证", "ok")
    except LedgerError as exc:
        flash(str(exc), "error")
    return _review_redirect()


@bp.post("/banking/raw/<int:raw_id>/propose")
@ledger_required
def banking_propose(session: Session, ledger, raw_id: int):
    try:
        raw = session.get(RawTransaction, raw_id)
        if raw is None or raw.ledger_id != ledger.id:
            raise LedgerError("流水不存在")
        debit_id = parse_int(request.form.get("debit_account_id"), "借方科目")
        credit_id = parse_int(request.form.get("credit_account_id"), "贷方科目")
        debit = session.get(Account, debit_id)
        credit = session.get(Account, credit_id)
        if debit is None or credit is None:
            raise LedgerError("科目不存在")
        amount = abs(raw.signed_minor)
        with session_scope():
            create_proposal(
                session,
                raw.id,
                domain=(request.form.get("domain") or "unclassified").strip(),
                event_type=(request.form.get("event_type") or "expense").strip(),
                entries=[
                    {"account_code": debit.code, "debit_minor": amount},
                    {"account_code": credit.code, "credit_minor": amount},
                ],
                description=(request.form.get("description") or "").strip() or None,
            )
        flash("事项提案已生成，请在复核队列确认", "ok")
    except LedgerError as exc:
        flash(str(exc), "error")
    return _review_redirect()


@bp.post("/banking/events/<int:event_id>/confirm")
@ledger_required
def banking_confirm(session: Session, ledger, event_id: int):
    try:
        event = session.get(EconomicEvent, event_id)
        if event is None or event.ledger_id != ledger.id:
            raise LedgerError("事项不存在")
        with session_scope():
            confirm_event(session, event.id)
        flash("事项已确认", "ok")
    except LedgerError as exc:
        flash(str(exc), "error")
    if _return_to_review():
        return _review_redirect()
    return _event_redirect(event_id)


@bp.post("/banking/events/<int:event_id>/draft")
@ledger_required
def banking_event_draft(session: Session, ledger, event_id: int):
    created = False
    try:
        event = session.get(EconomicEvent, event_id)
        if event is None or event.ledger_id != ledger.id:
            raise LedgerError("事项不存在")
        with session_scope():
            create_draft_for_event(session, event.id)
        message = (
            "草稿已生成，可继续正式过账"
            if _return_to_review() or _preserved_review_params(request.form)
            else "草稿已生成，请到草稿页复核过账"
        )
        flash(message, "ok")
        created = True
    except LedgerError as exc:
        flash(str(exc), "error")
    if _return_to_review():
        return _review_redirect()
    if created and not _preserved_review_params(request.form):
        return redirect(url_for("web.draft_list"))
    return _event_redirect(event_id)


@bp.post("/banking/events/<int:event_id>/post")
@ledger_required
def banking_event_post(session: Session, ledger, event_id: int):
    try:
        event = session.get(EconomicEvent, event_id)
        if event is None or event.ledger_id != ledger.id:
            raise LedgerError("事项不存在")
        confirm_text = (request.form.get("confirm_text") or "").strip()
        if confirm_text != "确认过账":
            raise LedgerError("请输入确认语「确认过账」")
        current_hashes = []
        for link in session.scalars(
            select(EventVoucher).where(EventVoucher.event_id == event.id)
        ):
            voucher = session.get(Voucher, link.voucher_id)
            if voucher is not None and voucher.status == "draft":
                current_hashes.append(draft_hash(session, voucher))
        submitted_hashes = [
            value
            for value in request.form.getlist("preview_hash")
            if value
        ]
        if sorted(submitted_hashes) != sorted(current_hashes):
            raise LedgerError("草稿在打开页面后发生变化，请刷新事项页后重新确认")
        with session_scope():
            post_event_drafts(
                session,
                [event.id],
                actor="web",
                session_ref=(request.form.get("session_ref") or "web").strip(),
                text=confirm_text,
            )
        flash("事项已过账", "ok")
    except LedgerError as exc:
        flash(str(exc), "error")
    if _return_to_review():
        return _review_redirect()
    return _event_redirect(event_id)


@bp.post("/banking/raw/<int:raw_id>/ignore")
@ledger_required
def banking_ignore(session: Session, ledger, raw_id: int):
    try:
        raw = session.get(RawTransaction, raw_id)
        if raw is None or raw.ledger_id != ledger.id:
            raise LedgerError("流水不存在")
        with session_scope():
            ignore_raw(session, raw.id, request.form.get("reason") or "")
        flash("流水已忽略", "ok")
    except LedgerError as exc:
        flash(str(exc), "error")
    return _review_redirect()


@bp.get("/banking/events/<int:event_id>")
@ledger_required
def banking_event(session: Session, ledger, event_id: int):
    event = session.get(EconomicEvent, event_id)
    if event is None or event.ledger_id != ledger.id:
        return (
            render_template(
                "error.html",
                message=f"事项不存在：{event_id}",
                back_url=url_for("web.banking_review"),
            ),
            404,
        )
    sources = list(
        session.scalars(
            select(EventSource).where(EventSource.event_id == event.id)
        )
    )
    raw_ids = [
        source.raw_transaction_id
        for source in sources
        if source.raw_transaction_id
    ]
    raws = {
        raw.id: raw
        for raw in session.scalars(
            select(RawTransaction).where(RawTransaction.id.in_(raw_ids))
        )
    } if raw_ids else {}
    links = list(
        session.scalars(
            select(EventVoucher).where(EventVoucher.event_id == event.id)
        )
    )
    vouchers = {
        voucher.id: voucher
        for voucher in session.scalars(
            select(Voucher).where(
                Voucher.id.in_([link.voucher_id for link in links])
            )
        )
    } if links else {}
    entry_rows = list(
        session.execute(
            select(VoucherEntry, Voucher)
            .join(Voucher, Voucher.id == VoucherEntry.voucher_id)
            .where(Voucher.id.in_(list(vouchers)))
            .order_by(Voucher.posting_date, Voucher.id, VoucherEntry.line_no)
        )
    ) if vouchers else []
    account_ids = {entry.account_id for entry, _voucher in entry_rows}
    accounts = {
        account.id: account
        for account in session.scalars(
            select(Account).where(Account.id.in_(account_ids))
        )
    } if account_ids else {}
    event_entries = list(
        session.execute(
            select(EventEntry, VoucherEntry, Voucher, Account)
            .join(VoucherEntry, VoucherEntry.id == EventEntry.entry_id)
            .join(Voucher, Voucher.id == VoucherEntry.voucher_id)
            .join(Account, Account.id == VoucherEntry.account_id)
            .where(EventEntry.event_id == event.id)
            .order_by(Voucher.posting_date, Voucher.id, VoucherEntry.line_no)
        )
    ) if event.status == "posted" else []
    draft_hashes = {
        voucher.id: draft_hash(session, voucher)
        for voucher in vouchers.values()
        if voucher.status == "draft"
    }
    review_params = _preserved_review_params(request.args)
    return render_template(
        "banking/event.html",
        ledger=ledger,
        event=event,
        sources=sources,
        raws=raws,
        links=links,
        vouchers=vouchers,
        entry_rows=entry_rows,
        accounts=accounts,
        event_entries=event_entries,
        draft_hashes=draft_hashes,
        review_params=review_params,
        review_url=url_for("web.banking_review", **review_params),
    )
