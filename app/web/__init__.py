"""Web 界面（最小可用）。

只做展示与表单收集：所有写操作都调用 ``app.services`` 的过账、冲销、关账服务，
金额解析用 ``app.money``，业务错误由 ``app.services.errors.LedgerError`` 表达。
页面不依赖任何 CDN，样式在 ``app/static/app.css``。
"""

from __future__ import annotations

from flask import Blueprint, Flask, render_template, url_for

from ..money import format_cents
from ..services.errors import ConflictError, LedgerError
from .labels import (
    ACCOUNT_TYPE_LABELS,
    DIRECTION_LABELS,
    GENERATION_RULE_LABELS,
    GENERATION_STATUS_LABELS,
    IMPORT_SOURCE_LABELS,
    IMPORT_STATUS_LABELS,
    LEDGER_KIND_LABELS,
    OBJECT_TYPE_LABELS,
    PERIOD_STATUS_LABELS,
    PURPOSE_LABELS,
    RAW_STATUS_LABELS,
    RECONCILIATION_STATUS_LABELS,
    REPAYMENT_MODE_LABELS,
    VOUCHER_KIND_LABELS,
)

bp = Blueprint("web", __name__, static_folder=None)


def init_app(app: Flask) -> None:
    """注册蓝图、模板过滤器与业务错误的兜底处理。"""
    app.register_blueprint(bp)
    app.register_blueprint(reports_v2_views.bp)
    app.register_blueprint(life_views.bp)
    app.register_blueprint(archive_views.bp)
    app.jinja_env.filters["money"] = format_cents
    app.jinja_env.globals.update(
        VOUCHER_KIND_LABELS=VOUCHER_KIND_LABELS,
        PERIOD_STATUS_LABELS=PERIOD_STATUS_LABELS,
        ACCOUNT_TYPE_LABELS=ACCOUNT_TYPE_LABELS,
        OBJECT_TYPE_LABELS=OBJECT_TYPE_LABELS,
        LEDGER_KIND_LABELS=LEDGER_KIND_LABELS,
        PURPOSE_LABELS=PURPOSE_LABELS,
        REPAYMENT_MODE_LABELS=REPAYMENT_MODE_LABELS,
        DIRECTION_LABELS=DIRECTION_LABELS,
        GENERATION_RULE_LABELS=GENERATION_RULE_LABELS,
        GENERATION_STATUS_LABELS=GENERATION_STATUS_LABELS,
        IMPORT_SOURCE_LABELS=IMPORT_SOURCE_LABELS,
        IMPORT_STATUS_LABELS=IMPORT_STATUS_LABELS,
        RAW_STATUS_LABELS=RAW_STATUS_LABELS,
        RECONCILIATION_STATUS_LABELS=RECONCILIATION_STATUS_LABELS,
    )
    # 兜底：任何漏捕获的业务错误都渲染中文提示页，而不是 500。
    app.register_error_handler(LedgerError, _handle_ledger_error)
    app.register_error_handler(404, _handle_not_found)


def _handle_ledger_error(exc: LedgerError):
    status = 409 if isinstance(exc, ConflictError) else 400
    return (
        render_template(
            "error.html",
            message=str(exc),
            back_url=url_for("web.index"),
        ),
        status,
    )


def _handle_not_found(_exc):
    return (
        render_template(
            "error.html",
            message="页面不存在。",
            back_url=url_for("web.index"),
        ),
        404,
    )


from . import views  # noqa: E402,F401  需在 bp 定义后导入，用于注册路由
from . import bank_views  # noqa: E402,F401
from . import rent_views  # noqa: E402,F401
from . import installment_views  # noqa: E402,F401
from . import card_transaction_views  # noqa: E402,F401
from . import auxiliary_views  # noqa: E402,F401
from . import reports_v2_views  # noqa: E402,F401
from . import life_views  # noqa: E402,F401
from . import archive_views  # noqa: E402,F401
