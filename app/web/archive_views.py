"""个人报告归档：只读列出报告快照并查看章节。

报告由 CLI/对话在关账后生成，本页不提供生成、编辑或定稿操作。
Blueprint 单独导出，由应用装配时注册；测试里可按需注册。

页面契约（只读）：

- ``GET /reports/archive``：按季度 / 半年度 / 年度筛选，只列数据库里
  实际存在的快照，不预生成空期间；
- ``GET /reports/archive/<id>``：把 ``sections_json`` 展开成四表关键数字、
  两期变动、非财务事项、未解释项与快照元数据。
"""

from __future__ import annotations

from collections import Counter
from datetime import datetime
from typing import Any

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
from ..models import Ledger
from ..money import format_cents
from ..services.errors import NotFoundError
from ..services.personal_report import (
    REPORT_LABELS,
    get_report,
    list_reports,
    report_sections,
)

bp = Blueprint("reports_archive", __name__, static_folder=None)

STATUS_LABELS = {"draft": "草稿", "final": "定稿"}
NOTE_STATUS_LABELS = {
    "proposed": "待确认",
    "confirmed": "已确认",
    "unresolved": "未解释",
    "waived": "已豁免",
}
NOTE_BADGE_CLASSES = {
    "proposed": "pending",
    "confirmed": "closed",
    "unresolved": "variance",
    "waived": "ignored",
}

#: 报告类型；与 ``personal_report.REPORT_KIND_BY_PERIOD`` 的落库值一致。
REPORT_KINDS = ("quarterly", "half", "annual")

#: 四个报表章节的关键行：章节键、默认标题、行码与显示标签。
#: 只展示快照里确实存在的行，缺失的报表不补占位。
STATEMENT_KEY_METRICS: tuple[
    tuple[str, str, tuple[tuple[str, str], ...]], ...
] = (
    (
        "balance_sheet",
        "资产负债表",
        (
            ("A90", "资产合计"),
            ("L90", "负债合计"),
            ("E90", "净资产合计"),
        ),
    ),
    (
        "income_statement",
        "利润表",
        (
            ("R90", "收入合计"),
            ("X90", "费用合计"),
            ("N01", "净收益"),
        ),
    ),
    (
        "cash_flow",
        "现金流量表",
        (
            ("COPEN", "期初现金"),
            ("CNET", "现金净变动"),
            ("CCLOSE", "期末现金"),
        ),
    ),
    (
        "net_assets",
        "净资产变动表",
        (
            ("N01", "期初净资产"),
            ("N02", "本期净收益"),
            ("N05", "期末净资产"),
        ),
    ),
)


def _current_ledger(session: Session) -> Ledger | None:
    """单账套：按 config.DEFAULT_LEDGER_NAME 找账套。"""
    name = current_app.config.get("DEFAULT_LEDGER_NAME")
    return session.scalar(select(Ledger).where(Ledger.name == name))


def _format_time(value: datetime | None) -> str:
    return value.strftime("%Y-%m-%d %H:%M") if value is not None else "—"


def _minor(value: Any) -> int | None:
    """只接受真正的整数分；JSON 里的布尔/文本不做金额解释。"""
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return None


def _format_delta(delta_minor: int | None) -> str:
    if delta_minor is None:
        return "—"
    if delta_minor == 0:
        return "0.00"
    sign = "+" if delta_minor > 0 else "-"
    return f"{sign}{format_cents(abs(delta_minor))}"


def _format_ratio(ratio_bp: int | None) -> str:
    if ratio_bp is None:
        return "—"
    if ratio_bp == 0:
        return "0.00%"
    sign = "+" if ratio_bp > 0 else "-"
    whole, frac = divmod(abs(ratio_bp), 100)
    return f"{sign}{whole}.{frac:02d}%"


def _statement_metrics(sections: list[Any]) -> list[dict[str, Any]]:
    """汇总四张报表的关键行：本期、上期、两期变动与变动率。

    数据全部来自 ``sections_json``；快照里没有的报表或行静默跳过，
    由模板决定空状态，绝不补造期间或金额。
    """
    statements: dict[str, dict[str, Any]] = {}
    labels: dict[str, str] = {}
    for section in sections:
        if not isinstance(section, dict):
            continue
        for statement in section.get("statements") or []:
            if not isinstance(statement, dict):
                continue
            section_key = statement.get("section")
            if not isinstance(section_key, str):
                continue
            labels.setdefault(
                section_key, str(statement.get("label") or section_key)
            )
            row_values = statements.setdefault(section_key, {})
            for row in statement.get("rows") or []:
                if not isinstance(row, dict):
                    continue
                code = row.get("code")
                if not isinstance(code, str):
                    continue
                current = _minor(row.get("current_minor"))
                if current is None:
                    continue
                prior = _minor(row.get("prior_minor"))
                delta = _minor(row.get("delta_minor"))
                if delta is None and prior is not None:
                    delta = current - prior
                row_values[code] = {
                    "current_minor": current,
                    "prior_minor": prior,
                    "delta_minor": delta,
                    "ratio_bp": _minor(row.get("ratio_bp")),
                }

    groups: list[dict[str, Any]] = []
    for section_key, fallback_label, metric_defs in STATEMENT_KEY_METRICS:
        row_values = statements.get(section_key)
        if not row_values:
            continue
        metrics: list[dict[str, Any]] = []
        for code, label in metric_defs:
            item = row_values.get(code)
            if item is None:
                continue
            prior = item["prior_minor"]
            delta = item["delta_minor"]
            ratio = item["ratio_bp"]
            metrics.append(
                {
                    "code": code,
                    "label": label,
                    "current_minor": item["current_minor"],
                    "current_text": format_cents(item["current_minor"]),
                    "prior_minor": prior,
                    "prior_text": (
                        "无上期" if prior is None else format_cents(prior)
                    ),
                    "delta_minor": delta,
                    "delta_text": _format_delta(delta),
                    "ratio_bp": ratio,
                    "ratio_text": _format_ratio(ratio),
                }
            )
        if metrics:
            groups.append(
                {
                    "section": section_key,
                    "label": labels.get(section_key, fallback_label),
                    "metrics": metrics,
                }
            )
    return groups


def _unresolved_items(sections: list[Any]) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for section in sections:
        if not isinstance(section, dict):
            continue
        for item in section.get("unresolved") or []:
            if isinstance(item, dict):
                items.append(item)
    return items


def _report_period(sections: list[Any]) -> dict[str, Any] | None:
    """取报告首个章节里的期间信息（含是否可比上期）。"""
    for section in sections:
        if not isinstance(section, dict):
            continue
        period = section.get("period")
        if isinstance(period, dict):
            return period
    return None


def _normalize_sections(raw: list[Any]) -> list[dict[str, Any]]:
    """保证章节是字典，模板只处理结构化数据。"""
    sections: list[dict[str, Any]] = []
    for index, item in enumerate(raw, start=1):
        if not isinstance(item, dict):
            sections.append({"title": f"第 {index} 节", "body": str(item)})
            continue
        section = dict(item)
        section.setdefault("title", f"第 {index} 节")
        for key in ("statements", "records", "notes", "unresolved", "actions"):
            value = section.get(key)
            if value is not None and not isinstance(value, list):
                section[key] = [value]
        sections.append(section)
    return sections


@bp.get("/reports/archive")
def archive_list():
    session = get_session()
    ledger = _current_ledger(session)
    kind = (request.args.get("kind") or "").strip() or None
    if kind not in (None, *REPORT_KINDS):
        kind = None
    heading = REPORT_LABELS.get(kind, "报告归档") if kind else "报告归档"
    if ledger is None:
        # 空库也给出可读的空状态，不把只读归档页变成跳转。
        return render_template(
            "reports_archive/list.html",
            ledger=None,
            rows=[],
            no_ledger=True,
            kind=kind,
            heading=heading,
            total=0,
            filters=[],
        )

    reports = list_reports(session, ledger.id)
    counts = Counter(report.kind for report in reports)
    # 只为归档里实际有的类型显示筛选项；手工指定空类型时保留当前项，
    # 让 URL 直接访问也能看到明确的空状态而不是“筛选消失”。
    filters = [
        {
            "value": value,
            "label": REPORT_LABELS[value],
            "count": counts.get(value, 0),
        }
        for value in REPORT_KINDS
        if counts.get(value, 0) > 0 or value == kind
    ]
    rows = [
        {
            "report": report,
            "kind_label": REPORT_LABELS.get(report.kind, report.kind),
            "status_label": STATUS_LABELS.get(report.status, report.status),
            "generated_text": _format_time(report.generated_at),
        }
        for report in reports
        if kind is None or report.kind == kind
    ]
    return render_template(
        "reports_archive/list.html",
        ledger=ledger,
        rows=rows,
        no_ledger=False,
        kind=kind,
        heading=heading,
        total=len(reports),
        filters=filters,
    )


@bp.get("/reports/archive/<int:report_id>")
def archive_detail(report_id: int):
    session = get_session()
    ledger = _current_ledger(session)
    if ledger is None:
        flash("尚未初始化账套，请先运行 flask --app app seed", "error")
        return redirect(url_for("web.index"))

    try:
        report = get_report(session, ledger.id, report_id)
    except NotFoundError:
        return (
            render_template(
                "error.html",
                message=f"报告不存在：{report_id}",
                back_url=url_for("reports_archive.archive_list"),
            ),
            404,
        )

    sections: list[Any]
    sections_error: str | None = None
    try:
        sections = report_sections(report)
    except ValueError:
        sections = []
        sections_error = "报告章节数据无法解析，仅展示快照信息。"
    if not isinstance(sections, list):
        sections = []
        sections_error = "报告章节结构异常，仅展示快照信息。"
    else:
        sections = _normalize_sections(sections)

    return render_template(
        "reports_archive/detail.html",
        ledger=ledger,
        report=report,
        sections=sections,
        sections_error=sections_error,
        report_period=_report_period(sections),
        kind_label=REPORT_LABELS.get(report.kind, report.kind),
        status_label=STATUS_LABELS.get(report.status, report.status),
        status_class="draft" if report.status == "draft" else "closed",
        generated_text=_format_time(report.generated_at),
        finalized_text=_format_time(report.finalized_at),
        metrics=_statement_metrics(sections),
        unresolved_items=_unresolved_items(sections),
        note_status_labels=NOTE_STATUS_LABELS,
        note_badge_classes=NOTE_BADGE_CLASSES,
    )
