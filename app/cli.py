"""命令行入口：供 `flask --app app <command>` 使用。"""

from __future__ import annotations

import functools
import json
import mimetypes
from datetime import date
from pathlib import Path

from decimal import Decimal

import click
from flask import Flask
from sqlalchemy import select

from .db import session_scope
from .services import ai_entry as ai_entry_service
from .models import Account, ImportBatch, Ledger, RawTransaction, Voucher
from .services.audit import WriteLockBusy, log_operation, write_lock
from .services.bank import (
    create_draft_for_event,
    create_proposal,
)
from .services.confirmations import (
    confirm_draft,
    confirm_drafts,
    draft_hash,
    post_batch_with_confirmations,
    post_with_confirmation,
)
from .services.events import confirm_event
from .services.errors import LedgerError
from .services.evidence_policy import evidence_attachment_ids, policy_active
from .services.evidence_policy import evaluate_evidence
from .services.imports import file_digest, import_file, resolve_raw_match
from .services.life import (
    add_life_record,
    create_life_ledger,
    get_life_ledger_by_domain,
    list_life_ledgers,
    list_life_records,
)
from .services.pending_leads import (
    create_pending_lead,
    list_pending_leads,
    match_pending_lead,
    suggest_lead_matches,
)
from .services.personal_report import (
    build_report_snapshot,
    finalize_report,
    list_reports,
)
from .services.variance import list_unresolved_notes
from .services.variance_report import generate_period_variance
from .services.seed import seed_ledger


def _ledger(session, name: str | None) -> Ledger:
    if name:
        ledger = session.scalar(select(Ledger).where(Ledger.name == name))
    else:
        ledger = session.scalar(select(Ledger).order_by(Ledger.id))
    if ledger is None:
        raise CliError("账套不存在，请先运行 seed", error_type="NotFoundError")
    return ledger


def _account(session, ledger_id: int, code: str) -> Account:
    account = session.scalar(
        select(Account).where(
            Account.ledger_id == ledger_id, Account.code == code
        )
    )
    if account is None:
        raise CliError(f"科目不存在：{code}", error_type="NotFoundError")
    return account


def _emit(payload) -> None:
    click.echo(json.dumps(payload, ensure_ascii=False, indent=2))


class CliError(click.ClickException):
    """业务错误的结构化输出。

    CLI 面向 Agent：一次调用输出一个 JSON 文档，错误也写到 stdout，
    便于调用方统一 ``json.loads(result.output)``；退出码仍为 1。
    """

    def __init__(self, message: str, *, error_type: str = "ValidationError"):
        super().__init__(message)
        self.error_type = error_type

    def show(self, file=None) -> None:  # noqa: D401 - Click 钩子
        _emit(
            {
                "ok": False,
                "error": {"type": self.error_type, "message": self.message},
            }
        )


def _as_cli_error(exc: Exception) -> CliError:
    return CliError(str(exc), error_type=type(exc).__name__)


_ACTOR = "agent"
_SESSION_REF: str | None = None


def _require_user_confirmation(text: str | None) -> None:
    if not _SESSION_REF:
        raise CliError(
            "确认必须提供 --session-ref（对话/会话引用）",
            error_type="AuthorizationRequired",
        )
    if not text or not text.strip():
        raise CliError(
            "确认必须提供 --text（用户确认语）",
            error_type="AuthorizationRequired",
        )


def _write_command(fn):
    """写命令统一：本地写锁 + 业务错误转结构化 JSON。"""

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            with write_lock():
                return fn(*args, **kwargs)
        except WriteLockBusy as exc:
            raise CliError(str(exc), error_type="WriteLockBusy") from exc
        except LedgerError as exc:
            raise _as_cli_error(exc) from exc

    return wrapper


def _read_command(fn):
    """读命令不拿写锁、不写操作日志，但错误同样结构化。"""

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except LedgerError as exc:
            raise _as_cli_error(exc) from exc

    return wrapper


def register(app: Flask) -> None:
    @app.cli.command("seed")
    @click.option("--name", default=None, help="账套名称，缺省为「默认账套」")
    @click.option("--opening-date", default=None, help="建账日 YYYY-MM-DD，缺省 2026-01-01")
    def seed_command(name: str | None, opening_date: str | None) -> None:
        """从 seeds/accounts.csv 初始化或更新科目（可重复执行）。"""
        if opening_date:
            try:
                start = date.fromisoformat(opening_date)
            except ValueError as exc:
                raise CliError(
                    f"建账日格式不合法：{opening_date}", error_type="ValidationError"
                ) from exc
        else:
            start = None
        with session_scope() as session:
            result = seed_ledger(session, name=name, opening_date=start)
            click.echo(
                f"账套 {result.ledger.name}（建账日 {result.ledger.opening_date}）："
                f"新增 {result.created}，更新 {result.updated}，未变 {result.unchanged}"
            )

    @app.cli.group("agent")
    @click.option("--actor", default="agent", help="操作者：deepseek/codex/agent")
    @click.option("--session-ref", default=None, help="对话/会话引用")
    @click.pass_context
    def agent_group(ctx, actor: str, session_ref: str | None) -> None:
        """本地 Agent 最小闭环：导入 → 提案 → 草稿 → 确认 → 过账。"""
        global _ACTOR, _SESSION_REF
        ctx.ensure_object(dict)
        _ACTOR = actor
        _SESSION_REF = session_ref
        ctx.obj["actor"] = actor
        ctx.obj["session_ref"] = session_ref

    @agent_group.command("import")
    @click.option("--ledger", default=None, help="账套名称")
    @click.option("--account", "account_code", required=True, help="银行账户科目代码")
    @click.option("--file", "file_path", required=True, type=click.Path(exists=True, dir_okay=False, path_type=Path))
    @click.option("--kind", default="bank", type=click.Choice(["bank", "credit"]))
    @_write_command
    def agent_import(ledger: str | None, account_code: str, file_path: Path, kind: str) -> None:
        """导入账单文件，并把原件挂到导入批次作为证据。"""
        with session_scope() as session:
            item = _ledger(session, ledger)
            account = _account(session, item.id, account_code)
            data = file_path.read_bytes()
            try:
                result = import_file(
                    session,
                    item.id,
                    account.id,
                    source_kind=kind,
                    file_name=file_path.name,
                    data=data,
                )
            except LedgerError:
                # 与 Web 导入一致：解析失败时保留 failed 批次供追溯，
                # 其他失败（逐行校验等）整笔回滚，不落半份流水。
                failed = session.scalar(
                    select(ImportBatch).where(
                        ImportBatch.ledger_id == item.id,
                        ImportBatch.file_sha256 == file_digest(data),
                        ImportBatch.status == "failed",
                    )
                )
                if failed is not None:
                    session.commit()
                raise
            log_operation(
                session,
                item.id,
                actor=_ACTOR,
                session_ref=_SESSION_REF,
                action="agent.import",
                target_type="import_batch",
                target_id=result.batch.id,
                detail={
                    "file": file_path.name,
                    "rows": result.rows,
                    "created": result.created,
                    "duplicates": result.duplicates,
                    "reviews": result.reviews,
                },
            )
            suggestions = []
            for raw in session.scalars(
                select(RawTransaction).where(
                    RawTransaction.batch_id == result.batch.id
                )
            ):
                for lead in suggest_lead_matches(session, raw.id):
                    suggestions.append(
                        {
                            "raw_id": raw.id,
                            "lead_id": lead.id,
                            "lead_amount_minor": lead.signed_minor,
                            "description": lead.description,
                        }
                    )
            _emit(
                {
                    "ledger": item.name,
                    "batch_id": result.batch.id,
                    "rows": result.rows,
                    "created": result.created,
                    "duplicates": result.duplicates,
                    "reviews": result.reviews,
                    "lead_suggestions": suggestions,
                }
            )

    @agent_group.command("import-review")
    @click.option("--ledger", default=None, help="账套名称")
    @click.option("--raw", "raw_id", required=True, type=int, help="待复核流水 ID")
    @click.option(
        "--decision",
        required=True,
        help="accept=接受为新增；reject=确认为重复",
    )
    @_write_command
    def agent_import_review(
        ledger: str | None, raw_id: int, decision: str
    ) -> None:
        """处置待复核流水：接受为新增或确认为重复。"""
        with session_scope() as session:
            item = _ledger(session, ledger)
            raw = session.get(RawTransaction, raw_id)
            if raw is None or raw.ledger_id != item.id:
                raise CliError("流水不存在", error_type="NotFoundError")
            resolved = resolve_raw_match(session, raw_id, decision)
            batch = session.get(ImportBatch, resolved.batch_id)
            log_operation(
                session,
                item.id,
                actor=_ACTOR,
                session_ref=_SESSION_REF,
                action="agent.import_review",
                target_type="raw_transaction",
                target_id=resolved.id,
                detail={
                    "decision": decision,
                    "match_status": resolved.match_status,
                    "match_basis": resolved.match_basis,
                    "batch_id": resolved.batch_id,
                },
            )
            _emit(
                {
                    "raw_id": resolved.id,
                    "batch_id": resolved.batch_id,
                    "decision": decision,
                    "status": resolved.status,
                    "match_status": resolved.match_status,
                    "match_basis": resolved.match_basis,
                    "matched_raw_id": resolved.matched_raw_id,
                    "review_count": batch.review_count if batch else 0,
                    "batch_status": batch.status if batch else None,
                }
            )

    @agent_group.command("propose")
    @click.option("--ledger", default=None)
    @click.option("--raw", "raw_id", required=True, type=int)
    @click.option("--domain", required=True)
    @click.option("--event-type", required=True)
    @click.option("--category", "category_code", required=True, help="支出/收入对方科目代码")
    @click.option("--description", default=None)
    @_write_command
    def agent_propose(
        ledger: str | None,
        raw_id: int,
        domain: str,
        event_type: str,
        category_code: str,
        description: str | None,
    ) -> None:
        """为一条原始流水生成待确认事项。"""
        with session_scope() as session:
            item = _ledger(session, ledger)
            raw = session.get(RawTransaction, raw_id)
            if raw is None or raw.ledger_id != item.id:
                raise CliError("流水不存在", error_type="NotFoundError")
            bank = _account(session, item.id, _code_of(session, raw.account_id))
            category = _account(session, item.id, category_code)
            amount = abs(raw.signed_minor)
            if raw.signed_minor < 0:
                entries = [
                    {"account_code": category.code, "debit_minor": amount},
                    {"account_code": bank.code, "credit_minor": amount},
                ]
            else:
                entries = [
                    {"account_code": bank.code, "debit_minor": amount},
                    {"account_code": category.code, "credit_minor": amount},
                ]
            event = create_proposal(
                session,
                raw.id,
                domain=domain,
                event_type=event_type,
                entries=entries,
                description=description or raw.memo,
                origin="harness",
            )
            log_operation(
                session,
                item.id,
                actor=_ACTOR,
                session_ref=_SESSION_REF,
                action="agent.propose",
                target_type="event",
                target_id=event.id,
                detail={"raw_id": raw.id, "domain": domain},
            )
            _emit({"event_id": event.id, "status": event.status})

    @agent_group.command("confirm-event")
    @click.option("--ledger", default=None)
    @click.option("--event", "event_id", required=True, type=int)
    @_write_command
    def agent_confirm_event(ledger: str | None, event_id: int) -> None:
        with session_scope() as session:
            item = _ledger(session, ledger)
            event = confirm_event(session, event_id)
            log_operation(
                session,
                item.id,
                actor=_ACTOR,
                session_ref=_SESSION_REF,
                action="agent.confirm_event",
                target_type="event",
                target_id=event.id,
            )
            _emit({"event_id": event.id, "status": event.status})

    @agent_group.command("draft")
    @click.option("--ledger", default=None)
    @click.option("--event", "event_id", required=True, type=int)
    @_write_command
    def agent_draft(ledger: str | None, event_id: int) -> None:
        with session_scope() as session:
            item = _ledger(session, ledger)
            voucher = create_draft_for_event(session, event_id)
            evidence_ids = sorted(evidence_attachment_ids(session, voucher))
            evaluation = evaluate_evidence(session, item, voucher)
            required = policy_active(item, voucher.posting_date)
            log_operation(
                session,
                item.id,
                actor=_ACTOR,
                session_ref=_SESSION_REF,
                action="agent.draft",
                target_type="voucher",
                target_id=voucher.id,
            )
            _emit(
                {
                    "draft_id": voucher.id,
                    "hash": draft_hash(session, voucher),
                    "status": voucher.status,
                    "evidence_required": required,
                    "evidence_count": len(evidence_ids),
                    "evidence_status": evaluation.status,
                    "missing_evidence": evaluation.missing_labels,
                    "evidence_ok": evaluation.ok,
                }
            )

    @agent_group.command("lead-add")
    @click.option("--ledger", default=None)
    @click.option("--date", "date_text", required=True, help="业务日期 YYYY-MM-DD")
    @click.option("--amount", required=True, help="带符号金额，如 -3000 或 120")
    @click.option("--description", required=True)
    @click.option("--domain", default=None)
    @click.option("--event-type", default=None)
    @click.option("--counterparty", default=None)
    @_write_command
    def agent_lead_add(
        ledger: str | None,
        date_text: str,
        amount: str,
        description: str,
        domain: str | None,
        event_type: str | None,
        counterparty: str | None,
    ) -> None:
        """记录一条待证据线索；不生成凭证，不进报表。"""
        try:
            business_date = date.fromisoformat(date_text)
            signed_minor = int(Decimal(amount) * 100)
        except (ArithmeticError, ValueError) as exc:
            raise CliError(
                "业务日期或金额格式不合法", error_type="ValidationError"
            ) from exc
        with session_scope() as session:
            item = _ledger(session, ledger)
            lead = create_pending_lead(
                session,
                item.id,
                business_date=business_date,
                signed_minor=signed_minor,
                description=description,
                expected_domain=domain,
                expected_event_type=event_type,
                counterparty=counterparty,
            )
            log_operation(
                session,
                item.id,
                actor=_ACTOR,
                session_ref=_SESSION_REF,
                action="agent.lead_add",
                target_type="pending_lead",
                target_id=lead.id,
            )
            _emit({"lead_id": lead.id, "status": lead.status})

    @agent_group.command("leads")
    @click.option("--ledger", default=None)
    @click.option("--status", default="pending")
    @_read_command
    def agent_leads(ledger: str | None, status: str) -> None:
        """列出待证据线索；只读。"""
        with session_scope() as session:
            item = _ledger(session, ledger)
            _emit(
                [
                    {
                        "id": lead.id,
                        "date": lead.business_date.isoformat(),
                        "amount_minor": lead.signed_minor,
                        "description": lead.description,
                        "status": lead.status,
                    }
                    for lead in list_pending_leads(session, item.id, status)
                ]
            )

    @agent_group.command("lead-match")
    @click.option("--ledger", default=None)
    @click.option("--lead", "lead_id", required=True, type=int)
    @click.option("--raw", "raw_id", default=None, type=int)
    @click.option("--event", "event_id", default=None, type=int)
    @_write_command
    def agent_lead_match(
        ledger: str | None,
        lead_id: int,
        raw_id: int | None,
        event_id: int | None,
    ) -> None:
        """把待证据线索匹配到流水/事项；线索关闭，不生成凭证。"""
        with session_scope() as session:
            item = _ledger(session, ledger)
            lead = match_pending_lead(
                session,
                lead_id,
                raw_transaction_id=raw_id,
                event_id=event_id,
            )
            log_operation(
                session,
                item.id,
                actor=_ACTOR,
                session_ref=_SESSION_REF,
                action="agent.lead_match",
                target_type="pending_lead",
                target_id=lead.id,
                detail={"raw_id": raw_id, "event_id": event_id},
            )
            _emit({"lead_id": lead.id, "status": lead.status})

    @agent_group.command("confirm-batch")
    @click.option("--ledger", default=None)
    @click.option("--draft", "draft_ids", multiple=True, type=int, required=True)
    @click.option("--text", default=None, help="用户确认语，必须显式提供")
    @click.option("--hash", "expected_hashes", multiple=True, required=True, help="预览草稿哈希，按 --draft 顺序")
    @_write_command
    def agent_confirm_batch(
        ledger: str | None,
        draft_ids: tuple[int, ...],
        text: str | None,
        expected_hashes: tuple[str, ...],
    ) -> None:
        _require_user_confirmation(text)
        if len(expected_hashes) != len(draft_ids):
            raise CliError(
                "每个草稿都必须提供对应的 --hash",
                error_type="AuthorizationRequired",
            )
        with session_scope() as session:
            item = _ledger(session, ledger)
            confirmations = confirm_drafts(
                session,
                item.id,
                list(draft_ids),
                actor=_ACTOR,
                session_ref=_SESSION_REF,
                text=text,
                expected_hashes=list(expected_hashes),
            )
            log_operation(
                session,
                item.id,
                actor=_ACTOR,
                session_ref=_SESSION_REF,
                action="agent.confirm_batch",
                detail={"draft_ids": list(draft_ids)},
            )
            _emit(
                {
                    "items": [
                        {
                            "draft_id": confirmation.voucher_id,
                            "confirmation_id": confirmation.id,
                            "hash": confirmation.draft_hash,
                        }
                        for confirmation in confirmations
                    ]
                }
            )

    @agent_group.command("post-batch")
    @click.option("--ledger", default=None)
    @click.option(
        "--item",
        "items",
        multiple=True,
        required=True,
        help="draft_id:confirmation_id",
    )
    @_write_command
    def agent_post_batch(ledger: str | None, items: tuple[str, ...]) -> None:
        pairs: list[tuple[int, int]] = []
        for value in items:
            parts = value.split(":")
            if len(parts) != 2 or not all(part.isdigit() for part in parts):
                raise CliError(
                    "--item 格式必须是 draft_id:confirmation_id"
                )
            pairs.append((int(parts[0]), int(parts[1])))
        with session_scope() as session:
            item = _ledger(session, ledger)
            vouchers = post_batch_with_confirmations(session, item.id, pairs)
            log_operation(
                session,
                item.id,
                actor=_ACTOR,
                session_ref=_SESSION_REF,
                action="agent.post_batch",
                detail={"voucher_ids": [voucher.id for voucher in vouchers]},
            )
            _emit(
                [
                    {
                        "voucher_id": voucher.id,
                        "number": voucher.number,
                        "status": voucher.status,
                    }
                    for voucher in vouchers
                ]
            )

    @agent_group.command("life-ledger-add")
    @click.option("--ledger", default=None)
    @click.option("--domain", required=True)
    @click.option("--name", required=True)
    @click.option(
        "--kind",
        default="non_financial",
        type=click.Choice(["financial", "non_financial"]),
    )
    @_write_command
    def agent_life_ledger_add(
        ledger: str | None, domain: str, name: str, kind: str
    ) -> None:
        with session_scope() as session:
            item = _ledger(session, ledger)
            life = create_life_ledger(
                session, item.id, domain=domain, name=name, kind=kind
            )
            log_operation(
                session,
                item.id,
                actor=_ACTOR,
                session_ref=_SESSION_REF,
                action="agent.life_ledger_add",
                target_type="life_ledger",
                target_id=life.id,
            )
            _emit(
                {
                    "life_ledger_id": life.id,
                    "domain": life.domain,
                    "name": life.name,
                }
            )

    @agent_group.command("life-record-add")
    @click.option("--ledger", default=None)
    @click.option("--domain", required=True)
    @click.option("--date", "date_text", required=True)
    @click.option("--title", required=True)
    @click.option("--category", default=None)
    @click.option("--narrative", default=None)
    @click.option("--amount", default=None)
    @click.option("--object-id", default=None, type=int)
    @click.option("--voucher-id", default=None, type=int)
    @_write_command
    def agent_life_record_add(
        ledger: str | None,
        domain: str,
        date_text: str,
        title: str,
        category: str | None,
        narrative: str | None,
        amount: str | None,
        object_id: int | None,
        voucher_id: int | None,
    ) -> None:
        with session_scope() as session:
            item = _ledger(session, ledger)
            life = get_life_ledger_by_domain(session, item.id, domain)
            if life is None:
                raise click.ClickException(
                    f"领域台账不存在：{domain}，请先 life-ledger-add"
                )
            record = add_life_record(
                session,
                life.id,
                occurred_on=date.fromisoformat(date_text),
                title=title,
                category=category,
                narrative=narrative,
                amount_minor=(
                    int(Decimal(amount) * 100) if amount else None
                ),
                linked_object_id=object_id,
                linked_voucher_id=voucher_id,
            )
            log_operation(
                session,
                item.id,
                actor=_ACTOR,
                session_ref=_SESSION_REF,
                action="agent.life_record_add",
                target_type="life_record",
                target_id=record.id,
            )
            _emit(
                {
                    "life_record_id": record.id,
                    "domain": life.domain,
                    "occurred_on": record.occurred_on.isoformat(),
                }
            )

    @agent_group.command("life")
    @click.option("--ledger", default=None)
    @click.option("--domain", default=None)
    @_read_command
    def agent_life(ledger: str | None, domain: str | None) -> None:
        with session_scope() as session:
            item = _ledger(session, ledger)
            if domain:
                life = get_life_ledger_by_domain(session, item.id, domain)
                if life is None:
                    raise click.ClickException(f"领域台账不存在：{domain}")
                records = list_life_records(session, life.id)
                _emit(
                    [
                        {
                            "id": record.id,
                            "date": record.occurred_on.isoformat(),
                            "title": record.title,
                            "category": record.category,
                        }
                        for record in records
                    ]
                )
                return
            _emit(
                [
                    {
                        "life_ledger_id": life.id,
                        "domain": life.domain,
                        "name": life.name,
                        "kind": life.kind,
                    }
                    for life in list_life_ledgers(session, item.id)
                ]
            )

    @agent_group.command("report-build")
    @click.option("--ledger", default=None)
    @click.option("--period", "period_key", required=True, help="2027-Q1/H1/FY")
    @_write_command
    def agent_report_build(ledger: str | None, period_key: str) -> None:
        with session_scope() as session:
            item = _ledger(session, ledger)
            snapshot = build_report_snapshot(session, item.id, period_key)
            log_operation(
                session,
                item.id,
                actor=_ACTOR,
                session_ref=_SESSION_REF,
                action="agent.report_build",
                target_type="report",
                target_id=snapshot.id,
                detail={"period": period_key},
            )
            _emit(
                {
                    "report_id": snapshot.id,
                    "period": snapshot.period_key,
                    "kind": snapshot.kind,
                    "status": snapshot.status,
                }
            )

    @agent_group.command("report-finalize")
    @click.option("--ledger", default=None)
    @click.option("--report", "report_id", required=True, type=int)
    @_write_command
    def agent_report_finalize(ledger: str | None, report_id: int) -> None:
        with session_scope() as session:
            item = _ledger(session, ledger)
            snapshot = finalize_report(session, item.id, report_id)
            log_operation(
                session,
                item.id,
                actor=_ACTOR,
                session_ref=_SESSION_REF,
                action="agent.report_finalize",
                target_type="report",
                target_id=snapshot.id,
            )
            _emit(
                {
                    "report_id": snapshot.id,
                    "period": snapshot.period_key,
                    "status": snapshot.status,
                }
            )

    @agent_group.command("reports")
    @click.option("--ledger", default=None)
    @click.option("--status", default=None)
    @_read_command
    def agent_reports(ledger: str | None, status: str | None) -> None:
        with session_scope() as session:
            item = _ledger(session, ledger)
            _emit(
                [
                    {
                        "report_id": snapshot.id,
                        "period": snapshot.period_key,
                        "kind": snapshot.kind,
                        "status": snapshot.status,
                        "generated_at": snapshot.generated_at.isoformat(),
                    }
                    for snapshot in list_reports(
                        session, item.id, status=status
                    )
                ]
            )

    @agent_group.command("variance")
    @click.option("--ledger", default=None)
    @click.option("--period", "period_key", required=True)
    @_read_command
    def agent_variance(ledger: str | None, period_key: str) -> None:
        with session_scope() as session:
            item = _ledger(session, ledger)
            _emit(
                [
                    {
                        "id": note.id,
                        "scope": note.scope_code,
                        "delta_minor": note.delta_minor,
                        "reason": note.reason_short,
                        "status": note.status,
                    }
                    for note in list_unresolved_notes(
                        session, item.id, period_key=period_key
                    )
                ]
            )

    @agent_group.command("variance-generate")
    @click.option("--ledger", default=None)
    @click.option("--period", "period_key", required=True)
    @_write_command
    def agent_variance_generate(
        ledger: str | None, period_key: str
    ) -> None:
        with session_scope() as session:
            item = _ledger(session, ledger)
            notes = generate_period_variance(session, item.id, period_key)
            log_operation(
                session,
                item.id,
                actor=_ACTOR,
                session_ref=_SESSION_REF,
                action="agent.variance_generate",
                detail={"period": period_key, "count": len(notes)},
            )
            _emit(
                {
                    "period": period_key,
                    "count": len(notes),
                    "unresolved": sum(
                        1 for note in notes if note.status == "unresolved"
                    ),
                }
            )

    @agent_group.command("confirm")
    @click.option("--ledger", default=None)
    @click.option("--draft", "draft_id", required=True, type=int)
    @click.option("--text", default=None, help="用户确认语，必须显式提供")
    @click.option("--hash", "expected_hash", required=True, help="预览时返回的草稿哈希")
    @_write_command
    def agent_confirm(
        ledger: str | None,
        draft_id: int,
        text: str | None,
        expected_hash: str,
    ) -> None:
        _require_user_confirmation(text)
        with session_scope() as session:
            item = _ledger(session, ledger)
            confirmation = confirm_draft(
                session,
                item.id,
                draft_id,
                actor=_ACTOR,
                session_ref=_SESSION_REF,
                text=text,
                expected_hash=expected_hash,
            )
            log_operation(
                session,
                item.id,
                actor=_ACTOR,
                session_ref=_SESSION_REF,
                action="agent.confirm",
                target_type="voucher",
                target_id=draft_id,
                detail={"confirmation_id": confirmation.id},
            )
            _emit(
                {
                    "confirmation_id": confirmation.id,
                    "draft_id": draft_id,
                    "hash": confirmation.draft_hash,
                }
            )

    @agent_group.command("post")
    @click.option("--ledger", default=None)
    @click.option("--draft", "draft_id", required=True, type=int)
    @click.option("--confirmation", "confirmation_id", required=True, type=int)
    @_write_command
    def agent_post(ledger: str | None, draft_id: int, confirmation_id: int) -> None:
        with session_scope() as session:
            item = _ledger(session, ledger)
            voucher = post_with_confirmation(
                session, item.id, draft_id, confirmation_id
            )
            log_operation(
                session,
                item.id,
                actor=_ACTOR,
                session_ref=_SESSION_REF,
                action="agent.post",
                target_type="voucher",
                target_id=voucher.id,
            )
            _emit(
                {
                    "voucher_id": voucher.id,
                    "number": voucher.number,
                    "status": voucher.status,
                    "amount_minor": sum(entry.debit_minor for entry in voucher.entries),
                }
            )

    @agent_group.command("status")
    @click.option("--ledger", default=None)
    @click.option("--draft", "draft_id", required=True, type=int)
    @_read_command
    def agent_status(ledger: str | None, draft_id: int) -> None:
        with session_scope() as session:
            item = _ledger(session, ledger)
            voucher = session.get(Voucher, draft_id)
            if voucher is None or voucher.ledger_id != item.id:
                raise CliError("草稿不存在", error_type="NotFoundError")
            evaluation = evaluate_evidence(session, item, voucher)
            _emit(
                {
                    "draft_id": voucher.id,
                    "status": voucher.status,
                    "hash": draft_hash(session, voucher),
                    "evidence_required": policy_active(
                        item, voucher.posting_date
                    ),
                    "evidence_count": len(evaluation.attachment_ids),
                    "evidence_status": evaluation.status,
                    "missing_evidence": evaluation.missing_labels,
                    "evidence_ok": evaluation.ok,
                }
            )

    # -----------------------------------------------------------------
    # AI 自然语言记账入口（A11）：提案 → 确认 → 过账
    # -----------------------------------------------------------------

    @agent_group.command("ai-propose")
    @click.option("--ledger", default=None, help="账套名称")
    @click.option("--text", "source_text", default=None, help="自然语言原文")
    @click.option(
        "--image",
        "image_path",
        default=None,
        type=click.Path(exists=True, dir_okay=False, path_type=Path),
        help="账单/收据截图路径",
    )
    @click.option("--raw", "raw_id", default=None, type=int, help="原始流水 ID")
    @click.option("--request-key", default=None, help="幂等键，同键返回原提案")
    @click.option("--default-date", default=None, help="缺省记账日 YYYY-MM-DD")
    @_write_command
    def agent_ai_propose(
        ledger: str | None,
        source_text: str | None,
        image_path: Path | None,
        raw_id: int | None,
        request_key: str | None,
        default_date: str | None,
    ) -> None:
        """把原话/图片/指定流水变成结构化提案；不过账。"""
        sources = sum(
            [bool((source_text or "").strip()), image_path is not None, raw_id is not None]
        )
        if sources != 1:
            raise CliError(
                "必须且只能提供 --text / --image / --raw 之一",
                error_type="ValidationError",
            )
        day = _cli_date(default_date, "--default-date")
        with session_scope() as session:
            item = _ledger(session, ledger)
            if source_text:
                proposal = ai_entry_service.propose(
                    session,
                    item.id,
                    source_kind="text",
                    source_text=source_text,
                    request_key=request_key,
                    default_date=day,
                )
            elif image_path is not None:
                mime = (
                    mimetypes.guess_type(image_path.name)[0]
                    or "application/octet-stream"
                )
                proposal = ai_entry_service.propose(
                    session,
                    item.id,
                    source_kind="image",
                    image_bytes=image_path.read_bytes(),
                    image_mime=mime,
                    request_key=request_key,
                    default_date=day,
                )
            else:
                proposal = ai_entry_service.propose(
                    session,
                    item.id,
                    source_kind="raw_transaction",
                    raw_transaction_id=raw_id,
                    request_key=request_key,
                    default_date=day,
                )
            log_operation(
                session,
                item.id,
                actor=_ACTOR,
                session_ref=_SESSION_REF,
                action="agent.ai_propose",
                target_type="ai_entry_proposal",
                target_id=proposal.id,
                detail={
                    "source_kind": proposal.source_kind,
                    "business_kind": proposal.business_kind,
                },
            )
            _emit(ai_entry_service.proposal_dict(session, proposal))

    @agent_group.command("ai-show")
    @click.option("--ledger", default=None, help="账套名称")
    @click.option("--proposal", "proposal_id", required=True, type=int)
    @_read_command
    def agent_ai_show(ledger: str | None, proposal_id: int) -> None:
        """查看一条提案（含载荷、缺失字段与确认记录）。"""
        with session_scope() as session:
            item = _ledger(session, ledger)
            proposal = _owned_proposal(session, item, proposal_id)
            _emit(ai_entry_service.proposal_dict(session, proposal))

    @agent_group.command("ai-list")
    @click.option("--ledger", default=None, help="账套名称")
    @click.option("--status", default=None, help="proposed/confirmed/posted/rejected/failed")
    @_read_command
    def agent_ai_list(ledger: str | None, status: str | None) -> None:
        """列出提案（新的在前）；只读。"""
        with session_scope() as session:
            item = _ledger(session, ledger)
            proposals = ai_entry_service.list_proposals(
                session, item.id, status=status
            )
            _emit(
                [
                    ai_entry_service.proposal_dict(session, proposal)
                    for proposal in proposals
                ]
            )

    @agent_group.command("ai-update")
    @click.option("--ledger", default=None, help="账套名称")
    @click.option("--proposal", "proposal_id", required=True, type=int)
    @click.option(
        "--patch",
        "patch_text",
        required=True,
        help='JSON 对象，如 {"amount_minor": 4200}',
    )
    @_write_command
    def agent_ai_update(
        ledger: str | None, proposal_id: int, patch_text: str
    ) -> None:
        """人工修正 AI 建议（proposed 状态）；变更写操作日志。"""
        try:
            patch = json.loads(patch_text)
        except json.JSONDecodeError as exc:
            raise CliError(
                f"--patch 不是合法 JSON：{exc}", error_type="ValidationError"
            ) from exc
        if not isinstance(patch, dict):
            raise CliError("--patch 必须是 JSON 对象", error_type="ValidationError")
        with session_scope() as session:
            item = _ledger(session, ledger)
            _owned_proposal(session, item, proposal_id)
            proposal = ai_entry_service.update_proposal(
                session, proposal_id, patch=patch, actor=_ACTOR
            )
            log_operation(
                session,
                item.id,
                actor=_ACTOR,
                session_ref=_SESSION_REF,
                action="agent.ai_update",
                target_type="ai_entry_proposal",
                target_id=proposal.id,
                detail={"fields": sorted(patch)},
            )
            _emit(ai_entry_service.proposal_dict(session, proposal))

    @agent_group.command("ai-reject")
    @click.option("--ledger", default=None, help="账套名称")
    @click.option("--proposal", "proposal_id", required=True, type=int)
    @click.option("--reason", required=True, help="拒绝原因")
    @_write_command
    def agent_ai_reject(
        ledger: str | None, proposal_id: int, reason: str
    ) -> None:
        """拒绝一条提案（proposed/confirmed → rejected）。"""
        with session_scope() as session:
            item = _ledger(session, ledger)
            _owned_proposal(session, item, proposal_id)
            proposal = ai_entry_service.reject_proposal(
                session, proposal_id, reason=reason, actor=_ACTOR
            )
            log_operation(
                session,
                item.id,
                actor=_ACTOR,
                session_ref=_SESSION_REF,
                action="agent.ai_reject",
                target_type="ai_entry_proposal",
                target_id=proposal.id,
                detail={"reason": reason},
            )
            _emit(ai_entry_service.proposal_dict(session, proposal))

    @agent_group.command("ai-confirm")
    @click.option("--ledger", default=None, help="账套名称")
    @click.option("--proposal", "proposal_id", required=True, type=int)
    @click.option(
        "--session-ref",
        "command_session_ref",
        default=None,
        help="对话/会话引用（也可在 agent 组上提供）",
    )
    @click.option("--text", default=None, help="用户确认语，必须显式提供")
    @_write_command
    def agent_ai_confirm(
        ledger: str | None,
        proposal_id: int,
        command_session_ref: str | None,
        text: str | None,
    ) -> None:
        """用户确认提案：必须带 --session-ref 与 --text。"""
        global _SESSION_REF
        if command_session_ref:
            _SESSION_REF = command_session_ref
        _require_user_confirmation(text)
        with session_scope() as session:
            item = _ledger(session, ledger)
            _owned_proposal(session, item, proposal_id)
            proposal = ai_entry_service.confirm_proposal(
                session,
                proposal_id,
                session_ref=_SESSION_REF or "",
                confirmation_text=text or "",
                actor=_ACTOR,
            )
            log_operation(
                session,
                item.id,
                actor=_ACTOR,
                session_ref=_SESSION_REF,
                action="agent.ai_confirm",
                target_type="ai_entry_proposal",
                target_id=proposal.id,
                detail={"business_kind": proposal.business_kind},
            )
            _emit(ai_entry_service.proposal_dict(session, proposal))

    @agent_group.command("ai-post")
    @click.option("--ledger", default=None, help="账套名称")
    @click.option("--proposal", "proposal_id", required=True, type=int)
    @_write_command
    def agent_ai_post(ledger: str | None, proposal_id: int) -> None:
        """把已确认提案过账；返回凭证号、期间、对象与金额。"""
        with session_scope() as session:
            item = _ledger(session, ledger)
            _owned_proposal(session, item, proposal_id)
            result = ai_entry_service.post_proposal(
                session, proposal_id, actor=_ACTOR
            )
            log_operation(
                session,
                item.id,
                actor=_ACTOR,
                session_ref=_SESSION_REF,
                action="agent.ai_post",
                target_type="ai_entry_proposal",
                target_id=proposal_id,
                detail={
                    "voucher_ids": result["voucher_ids"],
                    "business_kind": result["business_kind"],
                },
            )
            _emit(result)


def _cli_date(value: str | None, option: str) -> date | None:
    if not value:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise CliError(
            f"{option} 日期格式不合法：{value}（应为 YYYY-MM-DD）",
            error_type="ValidationError",
        ) from exc


def _owned_proposal(session, ledger, proposal_id: int):
    proposal = ai_entry_service.get_proposal(session, proposal_id)
    if proposal.ledger_id != ledger.id:
        raise CliError("提案不属于本账套", error_type="ValidationError")
    return proposal


def _code_of(session, account_id: int) -> str:
    account = session.get(Account, account_id)
    if account is None:
        raise CliError("账户不存在", error_type="NotFoundError")
    return account.code
