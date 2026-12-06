"""银行流水工作台服务：提案、确认、草稿、过账与忽略。

提案必须由用户/Harness/本地 Agent 给出科目；没有模型时也能用同一 JSON 入口。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..models import (
    Account,
    EconomicEvent,
    EntrySource,
    EventEntry,
    EventSource,
    EventVoucher,
    ImportBatch,
    Ledger,
    RawTransaction,
    Reconciliation,
    Voucher,
    VoucherEntry,
)
from ..models.ledger import utcnow
from .confirmations import confirm_draft, post_batch_with_confirmations
from .drafts import create_draft, link_source, post_drafts
from .errors import ConflictError, NotFoundError, ValidationError
from .events import add_source, confirm_event, create_event, link_voucher
from .imports import assert_raw_postable
from .posting import EntryDraft, _prepare_lines
from .reconciliation import (
    ReconciliationCoverage,
    account_balance,
    build_reconciliation_coverage,
)


def _require_raw(session: Session, raw_id: int) -> RawTransaction:
    raw = session.get(RawTransaction, raw_id)
    if raw is None:
        raise NotFoundError("原始流水不存在")
    return raw


def _entries_from_payload(
    session: Session, ledger: Ledger, payload: list[dict[str, Any]]
) -> list[EntryDraft]:
    if not payload:
        raise ValidationError("提案至少需要一条分录")
    entries: list[EntryDraft] = []
    for item in payload:
        code = str(item.get("account_code") or "").strip()
        account = session.scalar(
            select(Account).where(
                Account.ledger_id == ledger.id, Account.code == code
            )
        )
        if account is None:
            raise ValidationError(f"科目不存在：{code}")
        entries.append(
            EntryDraft(
                account_id=account.id,
                debit_minor=int(item.get("debit_minor") or 0),
                credit_minor=int(item.get("credit_minor") or 0),
                memo=(item.get("memo") or None),
                object_code=(item.get("object_code") or None),
            )
        )
    return entries


def create_proposal(
    session: Session,
    raw_id: int,
    *,
    domain: str,
    event_type: str,
    entries: list[dict[str, Any]],
    description: str | None = None,
    counterparty: str | None = None,
    origin: str = "harness",
) -> EconomicEvent:
    raw = _require_raw(session, raw_id)
    ledger = session.get(Ledger, raw.ledger_id)
    if ledger is None:
        raise NotFoundError("账套不存在")
    # 待复核/重复出现行必须先处置，不能直接进提案。
    assert_raw_postable(raw)

    existing = session.scalar(
        select(EventSource.event_id).where(
            EventSource.raw_transaction_id == raw.id,
            EventSource.role == "settlement",
        )
    )
    if existing is not None:
        event = session.get(EconomicEvent, existing)
        if event is not None:
            return event

    if raw.status in ("posted", "ignored", "duplicate", "error"):
        raise ValidationError("该流水已处理或状态异常，不能生成提案")

    prepared = _entries_from_payload(session, ledger, entries)
    lines = _prepare_lines(session, ledger, "normal", prepared)
    total_debit = sum(line.debit_minor for line in lines)
    total_credit = sum(line.credit_minor for line in lines)
    if total_debit != total_credit:
        raise ValidationError("提案分录借贷不平")
    if total_debit != abs(raw.signed_minor):
        raise ValidationError("提案金额必须等于流水金额")

    bank_lines = [line for line in lines if line.account.id == raw.account_id]
    if len(bank_lines) != 1:
        raise ValidationError("提案必须且只能包含一条银行账户分录")
    bank_line = bank_lines[0]
    if raw.signed_minor < 0 and bank_line.credit_minor != abs(raw.signed_minor):
        raise ValidationError("支出流水的银行分录必须在贷方且金额一致")
    if raw.signed_minor > 0 and bank_line.debit_minor != abs(raw.signed_minor):
        raise ValidationError("收入流水的银行分录必须在借方且金额一致")

    event = create_event(
        session,
        raw.ledger_id,
        domain=domain,
        event_type=event_type,
        business_date=raw.transaction_date,
        amount_minor=abs(raw.signed_minor),
        direction="out" if raw.signed_minor < 0 else "in",
        counterparty=counterparty or raw.counterparty,
        description=description or raw.memo,
        origin=origin,
        idempotency_key=f"raw:{raw.id}",
        proposal_json=json.dumps({"entries": entries}, ensure_ascii=False),
    )
    add_source(
        session,
        event.id,
        raw_transaction_id=raw.id,
        role="settlement",
        allocated_minor=abs(raw.signed_minor),
    )
    session.flush()
    return event


def _proposal_entries(event: EconomicEvent) -> list[dict[str, Any]]:
    if not event.proposal_json:
        raise ValidationError("事项没有可生成凭证的提案分录")
    try:
        payload = json.loads(event.proposal_json)
    except json.JSONDecodeError as exc:
        raise ValidationError("事项提案 JSON 不合法") from exc
    entries = payload.get("entries") or []
    if not entries:
        raise ValidationError("事项没有可生成凭证的提案分录")
    return entries


def create_draft_for_event(session: Session, event_id: int) -> Voucher:
    event = session.get(EconomicEvent, event_id)
    if event is None:
        raise NotFoundError("事项不存在")
    existing = session.scalar(
        select(EventVoucher).where(EventVoucher.event_id == event.id)
    )
    if existing is not None and existing.voucher_id is not None:
        voucher = session.get(Voucher, existing.voucher_id)
        if voucher is not None and voucher.status == "draft":
            return voucher
    if event.status != "confirmed":
        raise ValidationError("事项确认后才能生成草稿")

    ledger = session.get(Ledger, event.ledger_id)
    if ledger is None:
        raise NotFoundError("账套不存在")
    payload = _proposal_entries(event)
    prepared = _entries_from_payload(session, ledger, payload)

    # 流水 ↔ 草稿分录占用：银行分录必须与流水账户、金额、方向一致。
    # 先校验来源流水可过账，避免先生成草稿再在绑定阶段失败。
    raw_links = list(
        session.scalars(
            select(EventSource).where(
                EventSource.event_id == event.id,
                EventSource.raw_transaction_id.is_not(None),
                EventSource.role == "settlement",
            )
        )
    )
    linked_raws: list[RawTransaction] = []
    for link in raw_links:
        raw = session.get(RawTransaction, link.raw_transaction_id)
        if raw is None:
            continue
        assert_raw_postable(raw)
        linked_raws.append(raw)

    draft = create_draft(
        session,
        event.ledger_id,
        kind="normal",
        posting_date=event.business_date,
        entries=prepared,
        description=event.description,
    )
    link_voucher(
        session,
        event.id,
        draft.id,
        role="settlement",
        amount_minor=event.amount_minor,
    )

    for raw in linked_raws:
        candidates = [
            entry
            for entry in draft.entries
            if entry.account_id == raw.account_id
            and (
                (raw.signed_minor < 0 and entry.credit_minor == abs(raw.signed_minor))
                or (raw.signed_minor > 0 and entry.debit_minor == abs(raw.signed_minor))
            )
        ]
        if len(candidates) != 1:
            raise ValidationError("草稿中找不到唯一匹配流水的银行分录")
        link_source(session, candidates[0].id, raw.id)
    session.flush()
    return draft


def post_event_drafts(
    session: Session,
    event_ids: list[int],
    *,
    actor: str | None = None,
    session_ref: str | None = None,
    text: str | None = None,
) -> list[Voucher]:
    if not event_ids:
        raise ValidationError("没有选择事项")
    events = [
        session.get(EconomicEvent, event_id) for event_id in event_ids
    ]
    if any(event is None for event in events):
        raise NotFoundError("事项不存在")
    links = list(
        session.scalars(
            select(EventVoucher).where(EventVoucher.event_id.in_(event_ids))
        )
    )
    voucher_ids = sorted({link.voucher_id for link in links})
    if not voucher_ids:
        raise ValidationError("事项还没有草稿凭证")
    if actor is not None or session_ref is not None or text is not None:
        if not (actor and session_ref and text):
            raise ValidationError("正式过账必须记录确认人、会话和确认语")
        confirmations = [
            confirm_draft(
                session,
                events[0].ledger_id,
                voucher_id,
                actor=actor,
                session_ref=session_ref,
                text=text,
            )
            for voucher_id in voucher_ids
        ]
        posted = post_batch_with_confirmations(
            session,
            events[0].ledger_id,
            [
                (confirmation.voucher_id, confirmation.id)
                for confirmation in confirmations
            ],
        )
    else:
        posted = post_drafts(session, events[0].ledger_id, voucher_ids)
    for event in events:
        event.status = "posted"
        for entry in _voucher_entries(session, event):
            role = "settlement" if entry.account_id != _primary_account(session, event) else "expense"
            session.add(
                EventEntry(
                    event_id=event.id,
                    entry_id=entry.id,
                    role=role,
                    amount_minor=max(entry.debit_minor, entry.credit_minor),
                )
            )
    session.flush()
    return posted


def _voucher_entries(session: Session, event: EconomicEvent):
    links = session.scalars(
        select(EventVoucher).where(EventVoucher.event_id == event.id)
    )
    for link in links:
        voucher = session.get(Voucher, link.voucher_id)
        if voucher is not None and voucher.status == "posted":
            yield from voucher.entries


def _primary_account(session: Session, event: EconomicEvent) -> int | None:
    """提案中第一条非银行分录的科目，用于简单区分费用/结算角色。"""
    try:
        payload = json.loads(event.proposal_json or "{}")
    except json.JSONDecodeError:
        return None
    entries = payload.get("entries") or []
    raw_link = session.scalar(
        select(EventSource.raw_transaction_id).where(
            EventSource.event_id == event.id,
            EventSource.raw_transaction_id.is_not(None),
        )
    )
    raw = session.get(RawTransaction, raw_link) if raw_link else None
    for item in entries:
        code = str(item.get("account_code") or "")
        account = session.scalar(
            select(Account).where(
                Account.ledger_id == event.ledger_id, Account.code == code
            )
        )
        if account is not None and (raw is None or account.id != raw.account_id):
            return account.id
    return None


# ---------------------------------------------------------------------------
# 银行流水与对账的关账门禁（A01 / A02）
# ---------------------------------------------------------------------------
#
# A01（账套级）：截至关账截止日，任何已导入但尚未落账的流水都阻断关账。
#   - new / review / error 阻断；
#   - matched / posted 必须能追到已过账凭证（EntrySource 或事项绑定）；
#   - ignored / duplicate 视为已解释；
#   - 关账月内仍有草稿凭证也阻断。
# A02（仅纳管账户）：关账月必须被对账区间集合完整覆盖，且覆盖用的记录
#   按保存的外部证据和当前账簿重算后仍 matched。
#   - accounts.reconcile_required=True 强制纳入，False 排除；
#   - NULL 时：is_cash 且启用，且截至截止日曾经有外部流水（含历史月份）。
# 两个检查只读；关账服务在创建结转凭证/锁期之前调用同一入口。

RAW_STATUS_LABELS = {
    "new": "未处理",
    "review": "待复核",
    "matched": "已匹配",
    "posted": "已过账",
    "ignored": "已忽略",
    "duplicate": "重复出现",
    "error": "导入异常",
}
BLOCKING_RAW_STATUSES = ("new", "review", "error")
TRACEABLE_RAW_STATUSES = ("matched", "posted")


@dataclass(frozen=True)
class RawCloseIssue:
    """一条阻断关账的原始流水及原因。"""

    raw_id: int
    effective_date: date
    status: str
    signed_minor: int
    reason: str

    @property
    def label(self) -> str:
        return (
            f"流水 {self.raw_id}（{self.effective_date.isoformat()}，"
            f"{RAW_STATUS_LABELS.get(self.status, self.status)}）"
        )

    @property
    def message(self) -> str:
        return f"{self.label}：{self.reason}"


@dataclass(frozen=True)
class BankAccountCloseStatus:
    """单个账户的关账就绪摘要（只读）。"""

    account_id: int
    account_code: str
    account_name: str
    managed: bool
    scope: str | None
    period_start: date
    period_end: date
    total: int
    counts: dict[str, int]
    pending_raws: tuple[RawCloseIssue, ...]
    coverage: ReconciliationCoverage | None
    issues: tuple[str, ...]

    @property
    def ready(self) -> bool:
        return not self.issues

    @property
    def pending_count(self) -> int:
        return len(self.pending_raws)

    @property
    def coverage_label(self) -> str:
        if not self.managed:
            return "未纳管"
        if self.coverage is None:
            return "未对账"
        if self.coverage.covered:
            return "已覆盖"
        return "未覆盖"


@dataclass(frozen=True)
class BankCloseReadiness:
    """账套级关账就绪摘要：A01 流水 + A02 纳管账户对账 + 草稿。"""

    ledger_id: int
    period_start: date
    period_end: date
    accounts: tuple[BankAccountCloseStatus, ...]
    drafts: int
    issues: tuple[str, ...]

    @property
    def managed_accounts(self) -> tuple[BankAccountCloseStatus, ...]:
        return tuple(item for item in self.accounts if item.managed)

    @property
    def ready(self) -> bool:
        return not self.issues and all(item.ready for item in self.accounts)

    @property
    def blockers(self) -> tuple[str, ...]:
        items: list[str] = []
        for item in self.accounts:
            for issue in item.issues:
                items.append(
                    f"账户 {item.account_code} {item.account_name}：{issue}"
                )
        items.extend(self.issues)
        return tuple(items)


def _bank_raw_date():
    """门禁日期口径：优先入账日，缺省退回交易日（与对账一致）。"""
    return func.coalesce(
        RawTransaction.posting_date, RawTransaction.transaction_date
    )


def _raw_effective_date(raw: RawTransaction) -> date:
    return raw.posting_date or raw.transaction_date


def _raws_until(
    session: Session, ledger_id: int, cutoff: date
) -> list[RawTransaction]:
    raw_date = _bank_raw_date()
    return list(
        session.scalars(
            select(RawTransaction)
            .where(
                RawTransaction.ledger_id == ledger_id,
                raw_date <= cutoff,
            )
            .order_by(raw_date, RawTransaction.id)
        )
    )


def _period_draft_count(
    session: Session, ledger_id: int, start: date, cutoff: date
) -> int:
    return int(
        session.scalar(
            select(func.count())
            .select_from(Voucher)
            .where(
                Voucher.ledger_id == ledger_id,
                Voucher.status == "draft",
                Voucher.posting_date >= start,
                Voucher.posting_date <= cutoff,
            )
        )
        or 0
    )


def _posted_trace_issue(session: Session, raw: RawTransaction) -> str | None:
    """matched/posted 流水追已过账凭证；返回阻断原因，None 表示可追溯。"""
    source = session.scalar(
        select(EntrySource).where(
            EntrySource.raw_transaction_id == raw.id
        )
    )
    if source is not None:
        entry = session.get(VoucherEntry, source.entry_id)
        if entry is None:
            return "来源分录不存在"
        voucher = session.get(Voucher, entry.voucher_id)
        if voucher is None:
            return "来源分录的凭证不存在"
        if voucher.status != "posted":
            return f"来源凭证 {voucher.id} 尚未过账"
        if entry.account_id != raw.account_id:
            return "来源分录账户与流水不一致"
        if raw.signed_minor != entry.debit_minor - entry.credit_minor:
            return "来源分录金额或方向与流水不一致"
        return None

    event_ids = list(
        session.scalars(
            select(EventSource.event_id).where(
                EventSource.raw_transaction_id == raw.id,
                EventSource.role == "settlement",
            )
        )
    )
    for event_id in event_ids:
        event = session.get(EconomicEvent, event_id)
        if event is None or event.status != "posted":
            continue
        if event.amount_minor != abs(raw.signed_minor):
            continue
        posted = session.scalar(
            select(EventVoucher.id)
            .join(Voucher, Voucher.id == EventVoucher.voucher_id)
            .where(
                EventVoucher.event_id == event.id,
                Voucher.status == "posted",
            )
        )
        if posted is not None:
            return None
    if event_ids:
        return "已绑定事项但事项或凭证尚未过账"
    return "已匹配但未关联已过账凭证"


def _raw_close_issue(
    session: Session, raw: RawTransaction
) -> RawCloseIssue | None:
    if raw.status in ("ignored", "duplicate"):
        return None
    if raw.status in BLOCKING_RAW_STATUSES:
        return RawCloseIssue(
            raw_id=raw.id,
            effective_date=_raw_effective_date(raw),
            status=raw.status,
            signed_minor=raw.signed_minor,
            reason=f"流水尚未落账（{RAW_STATUS_LABELS.get(raw.status, raw.status)}）",
        )
    if raw.status in TRACEABLE_RAW_STATUSES:
        problem = _posted_trace_issue(session, raw)
        if problem is None:
            return None
        return RawCloseIssue(
            raw_id=raw.id,
            effective_date=_raw_effective_date(raw),
            status=raw.status,
            signed_minor=raw.signed_minor,
            reason=problem,
        )
    return RawCloseIssue(
        raw_id=raw.id,
        effective_date=_raw_effective_date(raw),
        status=raw.status,
        signed_minor=raw.signed_minor,
        reason="流水状态无法识别，不能确认已落账",
    )


def _managed_scope(
    account: Account, used_account_ids: set[int]
) -> str | None:
    """返回 required / auto / None；None 表示该账户不要求 A02 对账。"""
    if account.reconcile_required is False:
        return None
    if account.reconcile_required is True:
        return "required"
    if account.is_cash and account.is_active and account.id in used_account_ids:
        return "auto"
    return None


def _build_account_close_status(
    session: Session,
    ledger_id: int,
    account: Account,
    scope: str | None,
    start: date,
    cutoff: date,
    all_raws: list[RawTransaction],
) -> BankAccountCloseStatus:
    period_raws = [
        raw for raw in all_raws if start <= _raw_effective_date(raw) <= cutoff
    ]
    counts: dict[str, int] = {}
    for raw in period_raws:
        counts[raw.status] = counts.get(raw.status, 0) + 1
    pending = tuple(
        issue
        for issue in (_raw_close_issue(session, raw) for raw in all_raws)
        if issue is not None
    )
    issues: list[str] = [issue.message for issue in pending]
    coverage = None
    if scope is not None:
        coverage = build_reconciliation_coverage(
            session, ledger_id, account.id, start, cutoff
        )
        issues.extend(coverage.problems)
    return BankAccountCloseStatus(
        account_id=account.id,
        account_code=account.code,
        account_name=account.name,
        managed=scope is not None,
        scope=scope,
        period_start=start,
        period_end=cutoff,
        total=len(period_raws),
        counts=counts,
        pending_raws=pending,
        coverage=coverage,
        issues=tuple(issues),
    )


def bank_close_readiness(
    session: Session, ledger_id: int, cutoff: date
) -> BankCloseReadiness:
    """只读关账就绪摘要：A01 账套级流水 + A02 纳管账户对账 + 期间草稿。"""
    if session.get(Ledger, ledger_id) is None:
        raise NotFoundError("账套不存在")
    if not isinstance(cutoff, date):
        raise ValidationError("关账截止日不合法")
    start = date(cutoff.year, cutoff.month, 1)
    all_raws = _raws_until(session, ledger_id, cutoff)
    grouped: dict[int, list[RawTransaction]] = {}
    for raw in all_raws:
        grouped.setdefault(raw.account_id, []).append(raw)
    used_account_ids = set(grouped)
    accounts = list(
        session.scalars(
            select(Account)
            .where(Account.ledger_id == ledger_id)
            .order_by(Account.code)
        )
    )
    statuses: list[BankAccountCloseStatus] = []
    for account in accounts:
        scope = _managed_scope(account, used_account_ids)
        if scope is None and account.id not in grouped:
            continue
        statuses.append(
            _build_account_close_status(
                session,
                ledger_id,
                account,
                scope,
                start,
                cutoff,
                grouped.get(account.id, []),
            )
        )
    drafts = _period_draft_count(session, ledger_id, start, cutoff)
    issues: list[str] = []
    if drafts:
        issues.append(f"期间内还有 {drafts} 张草稿凭证，不能关账")
    return BankCloseReadiness(
        ledger_id=ledger_id,
        period_start=start,
        period_end=cutoff,
        accounts=tuple(statuses),
        drafts=drafts,
        issues=tuple(issues),
    )


def assert_bank_close_ready(
    session: Session, ledger_id: int, cutoff: date
) -> BankCloseReadiness:
    """关账统一门禁；不通过时抛出带账户与原因的 ValidationError。"""
    readiness = bank_close_readiness(session, ledger_id, cutoff)
    blockers = readiness.blockers
    if blockers:
        raise ValidationError(
            "银行月结门禁未通过：" + "；".join(blockers)
        )
    return readiness


def bank_account_close_status(
    session: Session, ledger_id: int, account_id: int, cutoff: date
) -> BankAccountCloseStatus:
    """单个账户的就绪摘要（月结页面用），口径与统一门禁一致。"""
    account = session.get(Account, account_id)
    if account is None or account.ledger_id != ledger_id:
        raise NotFoundError("账户不存在或不属于本账套")
    start = date(cutoff.year, cutoff.month, 1)
    all_raws = [
        raw
        for raw in _raws_until(session, ledger_id, cutoff)
        if raw.account_id == account_id
    ]
    used_account_ids = {account.id} if all_raws else set()
    scope = _managed_scope(account, used_account_ids)
    return _build_account_close_status(
        session, ledger_id, account, scope, start, cutoff, all_raws
    )


def month_end_summary(
    session: Session,
    ledger_id: int,
    account_id: int,
    year: int,
    month: int,
) -> dict:
    """月结页单账户摘要；保留既有字段，ready 改按该账户门禁口径。"""
    from .periods import get_period, month_bounds

    start, end = month_bounds(year, month)
    status = bank_account_close_status(session, ledger_id, account_id, end)
    drafts = _period_draft_count(session, ledger_id, start, end)
    reconciliation = session.scalar(
        select(Reconciliation)
        .where(
            Reconciliation.account_id == account_id,
            Reconciliation.year == year,
            Reconciliation.month == month,
        )
        .order_by(Reconciliation.checked_at.desc())
        .limit(1)
    )
    period = get_period(session, ledger_id, year, month)
    issues = list(status.issues)
    if drafts:
        issues.append(f"期间内还有 {drafts} 张草稿凭证，不能关账")
    ready = not issues
    return {
        "account_id": account_id,
        "year": year,
        "month": month,
        "total": status.total,
        "counts": status.counts,
        "pending_raws": status.pending_count,
        "drafts": drafts,
        "reconciliation": reconciliation,
        "period": period,
        "ready": ready,
        "managed": status.managed,
        "scope": status.scope,
        "issues": issues,
        "coverage": status.coverage,
    }


def candidate_vouchers(
    session: Session, raw_id: int, *, days: int = 7, limit: int = 10
) -> list[dict]:
    """为一条流水找已过账、未占用、金额方向一致的银行分录。"""
    raw = _require_raw(session, raw_id)
    amount = abs(raw.signed_minor)
    window_start = raw.transaction_date - timedelta(days=days)
    window_end = raw.transaction_date + timedelta(days=days)
    statement = (
        select(VoucherEntry, Voucher)
        .join(Voucher, Voucher.id == VoucherEntry.voucher_id)
        .outerjoin(EntrySource, EntrySource.entry_id == VoucherEntry.id)
        .where(
            Voucher.ledger_id == raw.ledger_id,
            Voucher.status == "posted",
            VoucherEntry.account_id == raw.account_id,
            EntrySource.id.is_(None),
            Voucher.posting_date >= window_start,
            Voucher.posting_date <= window_end,
        )
        .order_by(Voucher.posting_date.desc(), Voucher.id.desc())
        .limit(limit)
    )
    rows = []
    for entry, voucher in session.execute(statement):
        delta = abs((voucher.posting_date - raw.transaction_date).days)
        if delta > days:
            continue
        if raw.signed_minor < 0 and entry.credit_minor != amount:
            continue
        if raw.signed_minor > 0 and entry.debit_minor != amount:
            continue
        rows.append({"voucher": voucher, "entry": entry, "days": delta})
    return rows


def match_existing_voucher(
    session: Session,
    raw_id: int,
    voucher_id: int,
    *,
    entry_id: int | None = None,
) -> EconomicEvent:
    """把流水关联到已有已过账银行分录，不重复记账。"""
    raw = _require_raw(session, raw_id)
    assert_raw_postable(raw)
    voucher = session.get(Voucher, voucher_id)
    if voucher is None or voucher.ledger_id != raw.ledger_id:
        raise NotFoundError("凭证不存在或不属于本账套")
    if voucher.status != "posted":
        raise ValidationError("只能匹配已过账凭证")

    if session.scalar(
        select(EntrySource.id).where(
            EntrySource.raw_transaction_id == raw.id
        )
    ):
        raise ConflictError("该流水已关联分录")
    if session.scalar(
        select(EventSource.id).where(
            EventSource.raw_transaction_id == raw.id,
            EventSource.role == "settlement",
        )
    ):
        raise ConflictError("该流水已绑定事项")

    entries = [
        entry
        for entry in voucher.entries
        if entry.account_id == raw.account_id
        and (
            (raw.signed_minor < 0 and entry.credit_minor == abs(raw.signed_minor))
            or (raw.signed_minor > 0 and entry.debit_minor == abs(raw.signed_minor))
        )
    ]
    if entry_id is not None:
        entries = [entry for entry in entries if entry.id == entry_id]
    if len(entries) != 1:
        raise ValidationError("凭证中没有唯一匹配该流水的银行分录")
    entry = entries[0]

    event = create_event(
        session,
        raw.ledger_id,
        domain="unclassified",
        event_type="matched_payment",
        business_date=raw.transaction_date,
        amount_minor=abs(raw.signed_minor),
        direction="out" if raw.signed_minor < 0 else "in",
        counterparty=raw.counterparty,
        description=raw.memo,
        origin="manual",
        idempotency_key=f"match:{raw.id}",
    )
    add_source(
        session,
        event.id,
        raw_transaction_id=raw.id,
        role="settlement",
        allocated_minor=abs(raw.signed_minor),
    )
    link_voucher(
        session,
        event.id,
        voucher.id,
        role="settlement",
        amount_minor=abs(raw.signed_minor),
    )
    link_source(session, entry.id, raw.id)
    session.add(
        EventEntry(
            event_id=event.id,
            entry_id=entry.id,
            role="settlement",
            amount_minor=abs(raw.signed_minor),
        )
    )
    event.status = "posted"
    event.confirmed_at = utcnow()
    raw.status = "posted"
    session.flush()
    return event


def _assert_raw_available(session: Session, raw: RawTransaction) -> None:
    # 待复核/重复出现行先按匹配状态给出明确拒绝，再检查普通占用。
    assert_raw_postable(raw)
    if raw.status in ("posted", "ignored", "error", "duplicate"):
        raise ValidationError(f"流水 {raw.id} 已处理或状态异常")
    if session.scalar(
        select(EventSource.id).where(
            EventSource.raw_transaction_id == raw.id,
            EventSource.role == "settlement",
        )
    ):
        raise ConflictError(f"流水 {raw.id} 已绑定事项")
    if session.scalar(
        select(EntrySource.id).where(EntrySource.raw_transaction_id == raw.id)
    ):
        raise ConflictError(f"流水 {raw.id} 已关联分录")


def create_transfer(
    session: Session,
    ledger_id: int,
    out_raw_id: int,
    in_raw_id: int,
) -> Voucher:
    """本人账户互转：一条转出、一条转入，一张凭证，两条分录各绑一条流水。"""
    out_raw = _require_raw(session, out_raw_id)
    in_raw = _require_raw(session, in_raw_id)
    if out_raw.ledger_id != ledger_id or in_raw.ledger_id != ledger_id:
        raise ValidationError("流水不属于本账套")
    if out_raw.account_id == in_raw.account_id:
        raise ValidationError("互转的两条流水必须属于不同账户")
    if out_raw.signed_minor >= 0 or in_raw.signed_minor <= 0:
        raise ValidationError("互转需要一条转出（负）和一条转入（正）")
    amount = abs(out_raw.signed_minor)
    if amount != in_raw.signed_minor:
        raise ValidationError("互转两侧金额不一致")
    _assert_raw_available(session, out_raw)
    _assert_raw_available(session, in_raw)

    event = create_event(
        session,
        ledger_id,
        domain="transfer",
        event_type="transfer",
        business_date=out_raw.transaction_date,
        amount_minor=amount,
        direction="none",
        description=f"本人互转：{out_raw.memo or out_raw.id} → {in_raw.memo or in_raw.id}",
        origin="manual",
        idempotency_key=f"transfer:{out_raw.id}:{in_raw.id}",
    )
    add_source(session, event.id, raw_transaction_id=out_raw.id)
    add_source(session, event.id, raw_transaction_id=in_raw.id)
    draft = create_draft(
        session,
        ledger_id,
        kind="normal",
        posting_date=out_raw.transaction_date,
        transaction_date=out_raw.transaction_date,
        entries=[
            EntryDraft(account_id=in_raw.account_id, debit_minor=amount),
            EntryDraft(account_id=out_raw.account_id, credit_minor=amount),
        ],
        description="本人账户互转",
    )
    link_voucher(
        session, event.id, draft.id, role="settlement", amount_minor=amount
    )
    debit_entry = next(entry for entry in draft.entries if entry.debit_minor)
    credit_entry = next(entry for entry in draft.entries if entry.credit_minor)
    link_source(session, debit_entry.id, in_raw.id)
    link_source(session, credit_entry.id, out_raw.id)
    event.status = "confirmed"
    event.confirmed_at = utcnow()
    session.flush()
    return draft


def create_card_repayment(
    session: Session,
    ledger_id: int,
    bank_raw_id: int,
    card_account_id: int,
    *,
    card_raw_id: int | None = None,
    allow_overpay: bool = False,
) -> Voucher:
    """信用卡还款：借信用卡负债 / 贷银行；可同时绑定卡侧还款流水。"""
    bank_raw = _require_raw(session, bank_raw_id)
    if bank_raw.ledger_id != ledger_id:
        raise ValidationError("流水不属于本账套")
    if bank_raw.signed_minor >= 0:
        raise ValidationError("还款需要一条银行转出流水")
    card_account = session.get(Account, card_account_id)
    if card_account is None or card_account.ledger_id != ledger_id:
        raise ValidationError("信用卡账户不存在")
    if not card_account.code.startswith("2001"):
        raise ValidationError("还款对象必须是信用卡负债科目")
    amount = abs(bank_raw.signed_minor)
    _assert_raw_available(session, bank_raw)

    # 没有卡债期初/消费时，还款会把负债做成借方余额；先拦住，要求补期初或卡侧流水
    card_balance = account_balance(
        session, ledger_id, card_account.id, bank_raw.transaction_date
    )
    if card_balance < amount and not allow_overpay:
        raise ValidationError(
            "信用卡账户现有负债不足，直接还款会产生借方余额；"
            "请先补信用卡期初/消费分录，或提供卡侧还款流水"
        )

    card_raw = None
    if card_raw_id is not None:
        card_raw = _require_raw(session, card_raw_id)
        if card_raw.ledger_id != ledger_id:
            raise ValidationError("卡侧流水不属于本账套")
        if card_raw.account_id != card_account.id:
            raise ValidationError("卡侧流水账户与所选信用卡不一致")
        if card_raw.signed_minor != amount:
            raise ValidationError("卡侧还款流水金额与银行支出不一致")
        _assert_raw_available(session, card_raw)

    event = create_event(
        session,
        ledger_id,
        domain="transfer",
        event_type="card_repayment",
        business_date=bank_raw.transaction_date,
        amount_minor=amount,
        direction="out",
        description="信用卡还款",
        origin="manual",
        idempotency_key=f"card-repay:{bank_raw.id}",
    )
    add_source(session, event.id, raw_transaction_id=bank_raw.id)
    if card_raw is not None:
        add_source(session, event.id, raw_transaction_id=card_raw.id)
    draft = create_draft(
        session,
        ledger_id,
        kind="normal",
        posting_date=bank_raw.transaction_date,
        transaction_date=bank_raw.transaction_date,
        entries=[
            EntryDraft(account_id=card_account.id, debit_minor=amount),
            EntryDraft(account_id=bank_raw.account_id, credit_minor=amount),
        ],
        description="信用卡还款",
    )
    link_voucher(
        session, event.id, draft.id, role="settlement", amount_minor=amount
    )
    debit_entry = next(entry for entry in draft.entries if entry.debit_minor)
    credit_entry = next(entry for entry in draft.entries if entry.credit_minor)
    link_source(session, credit_entry.id, bank_raw.id)
    if card_raw is not None:
        link_source(session, debit_entry.id, card_raw.id)
    event.status = "confirmed"
    event.confirmed_at = utcnow()
    session.flush()
    return draft


def confirm_events(session: Session, event_ids: list[int]) -> int:
    if not event_ids:
        raise ValidationError("没有选择事项")
    confirmed = 0
    for event_id in event_ids:
        event = session.get(EconomicEvent, event_id)
        if event is None:
            raise NotFoundError(f"事项不存在：{event_id}")
        if event.status == "proposed":
            confirm_event(session, event.id)
            confirmed += 1
        elif event.status not in ("confirmed", "posted"):
            raise ValidationError(f"事项 {event.id} 状态不允许确认")
    session.flush()
    return confirmed


def create_drafts_for_events(session: Session, event_ids: list[int]) -> list[Voucher]:
    if not event_ids:
        raise ValidationError("没有选择事项")
    drafts: list[Voucher] = []
    for event_id in event_ids:
        event = session.get(EconomicEvent, event_id)
        if event is None:
            raise NotFoundError(f"事项不存在：{event_id}")
        if event.status != "confirmed":
            raise ValidationError(f"事项 {event.id} 尚未确认，不能生成草稿")
        drafts.append(create_draft_for_event(session, event.id))
    session.flush()
    return drafts


def post_events(
    session: Session,
    event_ids: list[int],
    *,
    actor: str | None = None,
    session_ref: str | None = None,
    text: str | None = None,
) -> list[Voucher]:
    return post_event_drafts(
        session,
        event_ids,
        actor=actor,
        session_ref=session_ref,
        text=text,
    )


def ignore_raw(session: Session, raw_id: int, reason: str) -> None:
    reason = (reason or "").strip()
    if not reason:
        raise ValidationError("忽略流水必须填写原因")
    raw = _require_raw(session, raw_id)
    if raw.status == "posted":
        raise ValidationError("已过账流水不能忽略")
    linked = session.scalar(
        select(EventSource.id).where(
            EventSource.raw_transaction_id == raw.id,
            EventSource.role == "settlement",
        )
    )
    if linked is not None:
        raise ConflictError("流水已绑定事项，不能直接忽略")
    raw.status = "ignored"
    raw.error = reason[:255]
    session.flush()


def review_rows(
    session: Session,
    ledger_id: int,
    account_id: int,
    start: date,
    end: date,
) -> list[dict]:
    raws = list(
        session.scalars(
            select(RawTransaction)
            .where(
                RawTransaction.ledger_id == ledger_id,
                RawTransaction.account_id == account_id,
                RawTransaction.transaction_date >= start,
                RawTransaction.transaction_date <= end,
            )
            .order_by(RawTransaction.transaction_date, RawTransaction.id)
        )
    )
    sources = {
        source.raw_transaction_id: source
        for source in session.scalars(
            select(EventSource).where(
                EventSource.event_id.in_(
                    select(EventSource.event_id).where(
                        EventSource.raw_transaction_id.in_(
                            [raw.id for raw in raws]
                        )
                    )
                )
            )
        )
    }
    events = {
        event.id: event
        for event in session.scalars(
            select(EconomicEvent).where(
                EconomicEvent.id.in_(
                    [source.event_id for source in sources.values()]
                )
            )
        )
    } if sources else {}
    return [
        {
            "raw": raw,
            "event": events.get(sources[raw.id].event_id)
            if raw.id in sources
            else None,
        }
        for raw in raws
    ]
