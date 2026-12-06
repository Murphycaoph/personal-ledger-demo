"""房租台账页面：合同、义务计划与月度计提。"""

from __future__ import annotations

from datetime import date

from flask import flash, redirect, render_template, request, url_for
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import Contract, ObligationSchedule, RentContractTerms
from ..services.attachments import save_attachment
from ..services.contracts import create_rent_contract, list_contracts
from ..services.errors import LedgerError
from ..services.evidence import link_attachment, linked_attachments
from ..services.rent import accrue_month, contract_events, schedule_progress
from . import bp
from .forms import parse_amount, parse_date, parse_int
from .views import ledger_required


def _require_contract(session: Session, ledger, contract_id: int) -> Contract | None:
    contract = session.get(Contract, contract_id)
    if contract is None or contract.ledger_id != ledger.id:
        return None
    return contract


@bp.get("/ledgers/rent")
@ledger_required
def rent_contract_list(session: Session, ledger):
    contracts = list_contracts(session, ledger.id, domain="rent")
    rows = []
    for contract in contracts:
        terms = session.get(RentContractTerms, contract.id)
        schedules = list(
            session.scalars(
                select(ObligationSchedule).where(
                    ObligationSchedule.contract_id == contract.id
                )
            )
        )
        rows.append(
            {
                "contract": contract,
                "terms": terms,
                "schedule_count": len(schedules),
                "rent_count": sum(
                    1 for item in schedules if item.kind == "rent"
                ),
            }
        )
    return render_template("rent/list.html", ledger=ledger, rows=rows)


@bp.route("/ledgers/rent/new", methods=["GET", "POST"])
@ledger_required
def rent_contract_new(session: Session, ledger):
    error: str | None = None
    form = {
        "title": "",
        "property_address": "",
        "counterparty": "",
        "monthly_rent": "",
        "deposit": "0",
        "payment_cycle": "monthly",
        "due_day": "1",
        "start_date": "",
        "end_date": "",
        "term_months": "",
        "includes_property_fee": False,
        "property_fee": "0",
        "escalation_note": "",
    }
    if request.method == "POST":
        form.update(
            {
                "title": (request.form.get("title") or "").strip(),
                "property_address": (
                    request.form.get("property_address") or ""
                ).strip(),
                "counterparty": (request.form.get("counterparty") or "").strip(),
                "monthly_rent": (request.form.get("monthly_rent") or "").strip(),
                "deposit": (request.form.get("deposit") or "0").strip(),
                "payment_cycle": request.form.get("payment_cycle") or "monthly",
                "due_day": (request.form.get("due_day") or "1").strip(),
                "start_date": (request.form.get("start_date") or "").strip(),
                "end_date": (request.form.get("end_date") or "").strip(),
                "term_months": (request.form.get("term_months") or "").strip(),
                "includes_property_fee": bool(
                    request.form.get("includes_property_fee")
                ),
                "property_fee": (request.form.get("property_fee") or "0").strip(),
                "escalation_note": (
                    request.form.get("escalation_note") or ""
                ).strip(),
            }
        )
        try:
            contract = create_rent_contract(
                session,
                ledger.id,
                title=form["title"],
                property_address=form["property_address"],
                monthly_rent_minor=parse_amount(
                    form["monthly_rent"], "月租金"
                ),
                deposit_minor=parse_amount(form["deposit"], "押金"),
                payment_cycle=form["payment_cycle"],
                due_day=parse_int(form["due_day"], "应付日"),
                start_date=parse_date(form["start_date"], "开始日"),
                end_date=parse_date(form["end_date"], "结束日"),
                term_months=(
                    parse_int(form["term_months"], "租期月数")
                    if form["term_months"]
                    else None
                ),
                counterparty=form["counterparty"] or None,
                includes_property_fee=form["includes_property_fee"],
                property_fee_minor=parse_amount(
                    form["property_fee"], "物业费"
                ),
                escalation_note=form["escalation_note"] or None,
            )
            flash("房租合同已创建，义务计划已生成", "ok")
            return redirect(
                url_for("web.rent_contract_detail", contract_id=contract.id)
            )
        except LedgerError as exc:
            error = str(exc)
            flash(error, "error")
    return render_template(
        "rent/new.html", ledger=ledger, form=form, error=error
    )


@bp.get("/ledgers/rent/<int:contract_id>")
@ledger_required
def rent_contract_detail(session: Session, ledger, contract_id: int):
    contract = _require_contract(session, ledger, contract_id)
    if contract is None:
        return (
            render_template(
                "error.html",
                message=f"房租合同不存在：{contract_id}",
                back_url=url_for("web.rent_contract_list"),
            ),
            404,
        )
    terms = session.get(RentContractTerms, contract.id)
    schedules = list(
        session.scalars(
            select(ObligationSchedule)
            .where(ObligationSchedule.contract_id == contract.id)
            .order_by(ObligationSchedule.kind, ObligationSchedule.period_start)
        )
    )
    events = contract_events(session, contract.id)
    files = linked_attachments(session, "contract", contract.id)
    progress = schedule_progress(session, contract.id)
    planned = sum(item["schedule"].amount_minor for item in progress)
    accrued = sum(item["accrued_minor"] for item in progress)
    paid = sum(item["paid_minor"] for item in progress)
    next_due = min(
        (
            item["schedule"].due_date
            for item in progress
            if item["schedule"].status not in ("settled", "cancelled")
        ),
        default=None,
    )
    return render_template(
        "rent/detail.html",
        ledger=ledger,
        contract=contract,
        terms=terms,
        schedules=schedules,
        progress=progress,
        events=events,
        files=files,
        today=date.today(),
        summary={
            "planned": planned,
            "accrued": accrued,
            "paid": paid,
            "prepaid": max(paid - accrued, 0),
            "payable": max(accrued - paid, 0),
            "next_due": next_due,
        },
    )


@bp.post("/ledgers/rent/<int:contract_id>/files")
@ledger_required
def rent_contract_file_upload(session: Session, ledger, contract_id: int):
    contract = _require_contract(session, ledger, contract_id)
    if contract is None:
        flash("房租合同不存在", "error")
        return redirect(url_for("web.rent_contract_list"))
    upload = request.files.get("file")
    if upload is None or not upload.filename:
        flash("请选择要上传的文件", "error")
        return redirect(
            url_for("web.rent_contract_detail", contract_id=contract.id)
        )
    try:
        attachment = save_attachment(
            session,
            ledger.id,
            file_name=upload.filename,
            data=upload.read(),
        )
        link_attachment(
            session, attachment.id, "contract", contract.id, role="contract"
        )
        flash("合同文件已归档", "ok")
    except LedgerError as exc:
        flash(str(exc), "error")
    return redirect(url_for("web.rent_contract_detail", contract_id=contract.id))


@bp.post("/ledgers/rent/<int:contract_id>/accrue")
@ledger_required
def rent_accrue(session: Session, ledger, contract_id: int):
    contract = _require_contract(session, ledger, contract_id)
    if contract is None:
        flash("房租合同不存在", "error")
        return redirect(url_for("web.rent_contract_list"))
    try:
        year = parse_int(request.form.get("year"), "年份")
        month = parse_int(request.form.get("month"), "月份")
        results = accrue_month(
            session, ledger.id, year, month, contract_id=contract.id
        )
        created = sum(1 for item in results if not item["skipped"])
        flash(
            f"{year} 年 {month} 月计提完成：新建草稿 {created} 张，"
            f"已存在 {len(results) - created} 张",
            "ok",
        )
    except LedgerError as exc:
        flash(str(exc), "error")
    return redirect(url_for("web.rent_contract_detail", contract_id=contract.id))
