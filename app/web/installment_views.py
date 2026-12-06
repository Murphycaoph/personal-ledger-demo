"""消费分期台账页面。"""

from __future__ import annotations

from sqlalchemy.orm import Session

from ..services.installments import list_installment_plans
from . import bp
from .labels import INSTALLMENT_STATUS_LABELS
from .views import ledger_required
from flask import render_template


@bp.get("/ledgers/installments")
@ledger_required
def installment_list(session: Session, ledger):
    return render_template(
        "installments/list.html",
        rows=list_installment_plans(session, ledger.id),
        status_labels=INSTALLMENT_STATUS_LABELS,
    )
