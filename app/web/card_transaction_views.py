"""信用卡流水账页面。"""

from __future__ import annotations

from flask import render_template
from sqlalchemy.orm import Session

from ..services.card_transactions import (
    card_transaction_summary,
    list_card_transactions,
)
from . import bp
from .views import ledger_required


@bp.get("/ledgers/card-transactions")
@ledger_required
def card_transaction_list(session: Session, ledger):
    return render_template(
        "card_transactions/list.html",
        items=list_card_transactions(session, ledger.id),
        summary=card_transaction_summary(session, ledger.id),
    )
