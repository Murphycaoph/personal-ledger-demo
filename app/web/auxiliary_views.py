"""辅助账勾稽页面。"""

from __future__ import annotations

from datetime import date

from flask import render_template, request
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import AccountingPeriod
from ..services.auxiliary import reconcile_auxiliary
from ..services.card_reconciliation import (
    STATEMENT_STATUS_LABELS,
    build_card_reconciliation,
)
from ..services.periods import month_bounds
from . import bp
from .views import ledger_required


@bp.get("/ledgers/reconciliation")
@ledger_required
def auxiliary_reconciliation(session: Session, ledger):
    end_text = (request.args.get("end") or "").strip()
    if end_text:
        end = date.fromisoformat(end_text)
    else:
        last = session.scalar(
            select(AccountingPeriod)
            .where(
                AccountingPeriod.ledger_id == ledger.id,
                AccountingPeriod.status == "closed",
            )
            .order_by(AccountingPeriod.year.desc(), AccountingPeriod.month.desc())
        )
        if last:
            end = month_bounds(last.year, last.month)[1]
        else:
            end = date.today()
    checks = reconcile_auxiliary(session, ledger.id, end)
    card_result = build_card_reconciliation(session, ledger.id, end)
    return render_template(
        "auxiliary/reconciliation.html",
        checks=checks,
        end=end,
        difference=sum(item.difference_minor for item in checks),
        card_statements=card_result.checks,
        card_account_count=card_result.account_count,
        card_unbilled_minor=card_result.unbilled_minor,
        card_unbilled_count=card_result.unbilled_count,
        card_problems=card_result.problems,
        card_status_labels=STATEMENT_STATUS_LABELS,
    )
