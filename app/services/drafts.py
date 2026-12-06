"""草稿凭证：生成、编辑、作废、过账，以及与原始流水的来源占用。

草稿不进入任何报表、不参与现金流、不占用期间余额；草稿凭证号为空，
过账时才分配编号并更新来源状态。校验复用 posting 的同一套规则，避免分叉。
"""

from __future__ import annotations

from datetime import date

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..models import (
    Account,
    AttachmentLink,
    EconomicEvent,
    EntryDimension,
    EntryLedgerObject,
    EntrySource,
    EventEntry,
    EventVoucher,
    GenerationRun,
    Ledger,
    LedgerObject,
    RawTransaction,
    Voucher,
    VoucherEntry,
)
from ..models.ledger import utcnow
from .dimensions import entry_dimension_pairs
from .errors import ConflictError, NotFoundError, ValidationError
from .evidence_policy import assert_posting_evidence
from .imports import assert_raw_postable
from .periods import require_open_period
from .posting import (
    EntryDraft,
    _prepare_lines,
    _validate_dates,
    _write_line_links,
)

DRAFT_KINDS = ("normal", "opening", "opening_correction")


def create_draft(
    session: Session,
    ledger_id: int,
    *,
    kind: str,
    posting_date: date,
    entries: list[EntryDraft],
    description: str | None = None,
    transaction_date: date | None = None,
    request_key: str | None = None,
) -> Voucher:
    ledger = session.get(Ledger, ledger_id)
    if ledger is None:
        raise NotFoundError("账套不存在")
    if kind not in DRAFT_KINDS:
        raise ValidationError(f"不支持的草稿类型：{kind}")
    _validate_dates(ledger, kind, posting_date, transaction_date, description)
    lines = _prepare_lines(session, ledger, kind, entries)

    voucher = Voucher(
        ledger_id=ledger_id,
        period_id=require_open_period(session, ledger_id, posting_date).id,
        kind=kind,
        posting_date=posting_date,
        transaction_date=transaction_date,
        status="draft",
        description=description,
        request_key=request_key,
    )
    try:
        session.add(voucher)
        session.flush()
        for line_no, line in enumerate(lines, start=1):
            entry = VoucherEntry(
                voucher_id=voucher.id,
                line_no=line_no,
                account_id=line.account.id,
                debit_minor=line.debit_minor,
                credit_minor=line.credit_minor,
                memo=line.memo,
            )
            session.add(entry)
            session.flush()
            _write_line_links(session, entry, line)
        session.flush()
    except IntegrityError as exc:
        session.rollback()
        raise ConflictError("草稿写入冲突，请检查幂等键是否重复") from exc
    return voucher


def update_draft(
    session: Session,
    voucher_id: int,
    *,
    entries: list[EntryDraft] | None = None,
    posting_date: date | None = None,
    description: str | None = None,
    transaction_date: date | None = None,
) -> Voucher:
    voucher = _require_draft(session, voucher_id)
    ledger = session.get(Ledger, voucher.ledger_id)
    assert ledger is not None

    effective_date = posting_date or voucher.posting_date
    effective_transaction_date = (
        transaction_date if transaction_date is not None else voucher.transaction_date
    )
    effective_description = (
        description if description is not None else voucher.description
    )
    _validate_dates(
        ledger,
        voucher.kind,
        effective_date,
        effective_transaction_date,
        effective_description,
    )

    if entries is not None:
        if _has_sources(session, voucher):
            raise ValidationError("已关联原始流水的草稿不能直接改分录，请先解除来源")
        lines = _prepare_lines(session, ledger, voucher.kind, entries)
        for entry in list(voucher.entries):
            session.delete(entry)
        session.flush()
        for line_no, line in enumerate(lines, start=1):
            entry = VoucherEntry(
                voucher_id=voucher.id,
                line_no=line_no,
                account_id=line.account.id,
                debit_minor=line.debit_minor,
                credit_minor=line.credit_minor,
                memo=line.memo,
            )
            session.add(entry)
            session.flush()
            _write_line_links(session, entry, line)

    voucher.posting_date = effective_date
    voucher.transaction_date = effective_transaction_date
    voucher.description = effective_description
    voucher.period_id = require_open_period(
        session, voucher.ledger_id, effective_date
    ).id
    session.flush()
    if entries is not None:
        # 分录被整体替换，让调用方重新加载关系，避免拿到旧对象
        session.expire(voucher, ["entries"])
    return voucher


def discard_draft(session: Session, voucher_id: int) -> None:
    voucher = _require_draft(session, voucher_id)
    for source in _sources(session, voucher):
        raw = session.get(RawTransaction, source.raw_transaction_id)
        if raw is not None and raw.status == "matched":
            raw.status = "new"
    for link in session.scalars(
        select(AttachmentLink).where(
            AttachmentLink.target_type == "voucher",
            AttachmentLink.target_id == voucher.id,
        )
    ):
        session.delete(link)
    # 生成记录随草稿一起删除，否则同月重跑会被 request_key 挡住、无法生成替代草稿
    for run in session.scalars(
        select(GenerationRun).where(GenerationRun.voucher_id == voucher.id)
    ):
        session.delete(run)
    session.delete(voucher)
    session.flush()


def post_draft(session: Session, voucher_id: int) -> Voucher:
    voucher = _require_draft(session, voucher_id)
    ledger = session.get(Ledger, voucher.ledger_id)
    if ledger is None:
        raise NotFoundError("账套不存在")
    period = require_open_period(session, voucher.ledger_id, voucher.posting_date)

    if voucher.kind == "opening":
        existing = session.scalar(
            select(Voucher.id).where(
                Voucher.ledger_id == voucher.ledger_id,
                Voucher.kind == "opening",
                Voucher.status == "posted",
            )
        )
        if existing is not None:
            raise ConflictError("已存在已记账的初始期初凭证")

    entry_ids = [entry.id for entry in voucher.entries]
    dimension_pairs = entry_dimension_pairs(
        session, voucher.ledger_id, entry_ids, allow_inactive=True
    )
    object_by_entry = _entry_ledger_objects(
        session, voucher.ledger_id, entry_ids
    )
    entries = [
        EntryDraft(
            account_id=entry.account_id,
            debit_minor=entry.debit_minor,
            credit_minor=entry.credit_minor,
            memo=entry.memo,
            object_code=object_by_entry.get(entry.id),
            dimensions=dimension_pairs.get(entry.id, ()),
        )
        for entry in voucher.entries
    ]
    lines = _prepare_lines(
        session,
        ledger,
        voucher.kind,
        entries,
        allow_inactive_dimensions=True,
        allow_inactive_objects=True,
    )
    _assert_sources_match(session, voucher)
    _assert_generation_draft_valid(session, voucher)
    assert_posting_evidence(
        session,
        ledger,
        voucher,
        posting_date=voucher.posting_date,
        kind=voucher.kind,
        is_closing=voucher.is_closing,
        entered_on=voucher.created_at.date(),
    )
    _ensure_entry_links(session, voucher, lines)

    voucher.period_id = period.id
    voucher.status = "posted"
    voucher.posted_at = utcnow()
    voucher.number = f"{voucher.posting_date:%Y%m}-{voucher.id:05d}"
    for source in _sources(session, voucher):
        raw = session.get(RawTransaction, source.raw_transaction_id)
        if raw is not None:
            raw.status = "posted"
    for link in session.scalars(
        select(EventVoucher).where(EventVoucher.voucher_id == voucher.id)
    ):
        event = session.get(EconomicEvent, link.event_id)
        if event is not None:
            event.status = "posted"
    try:
        session.flush()
    except IntegrityError as exc:
        session.rollback()
        raise ConflictError("草稿过账冲突，请刷新后重试") from exc
    return voucher


def post_drafts(
    session: Session, ledger_id: int, voucher_ids: list[int]
) -> list[Voucher]:
    """显式批量过账：任一失败整批回滚。

    调用方应先把草稿提交（草稿与原始流水先落库），本函数只处理过账阶段。
    """
    posted: list[Voucher] = []
    try:
        for voucher_id in voucher_ids:
            voucher = session.get(Voucher, voucher_id)
            if voucher is None or voucher.ledger_id != ledger_id:
                raise NotFoundError(f"草稿不存在：{voucher_id}")
            posted.append(post_draft(session, voucher_id))
        session.flush()
    except Exception:
        session.rollback()
        raise
    return posted


def link_source(
    session: Session,
    entry_id: int,
    raw_transaction_id: int,
    note: str | None = None,
) -> EntrySource:
    """把一条凭证分录关联到一条原始流水；一条流水只能被占用一次。"""
    entry = session.get(VoucherEntry, entry_id)
    if entry is None:
        raise NotFoundError("分录不存在")
    voucher = session.get(Voucher, entry.voucher_id)
    if voucher is None:
        raise NotFoundError("凭证不存在")
    raw = session.get(RawTransaction, raw_transaction_id)
    if raw is None:
        raise NotFoundError("原始流水不存在")
    if raw.ledger_id != voucher.ledger_id:
        raise ValidationError("原始流水与凭证不属于同一账套")
    if raw.account_id != entry.account_id:
        raise ValidationError("原始流水与分录的账户不一致")
    if raw.signed_minor != entry.debit_minor - entry.credit_minor:
        raise ValidationError("原始流水金额或方向与分录不一致")
    existing = session.scalar(
        select(EntrySource).where(
            EntrySource.raw_transaction_id == raw_transaction_id
        )
    )
    if existing is not None or raw.status == "posted":
        raise ConflictError("原始流水已被占用")
    # 待复核/重复出现行不能绑定分录，先显式处置复核结论。
    assert_raw_postable(raw)
    if raw.status not in ("new", "review", "matched"):
        raise ValidationError("该流水状态不允许关联分录")
    session.add(
        EntrySource(entry_id=entry.id, raw_transaction_id=raw.id)
    )
    # 绑定到已过账凭证（直接过账路径，如 AI 提案确认后调用统一过账服务）时，
    # 流水本身已经完成落账，必须直接置 posted；只有草稿阶段才是 matched。
    # 否则 matched 与已过账 EntrySource/分录净值口径不一致，会让对账重算
    # 判为 variance 并误阻断关账门禁。
    raw.status = "posted" if voucher.status == "posted" else "matched"
    session.flush()
    return session.scalar(
        select(EntrySource).where(
            EntrySource.raw_transaction_id == raw_transaction_id
        )
    )


def _assert_generation_draft_valid(session: Session, voucher: Voucher) -> None:
    from .generation import validate_generation_draft

    validate_generation_draft(session, voucher)


def _assert_sources_match(session: Session, voucher: Voucher) -> None:
    for source in _sources(session, voucher):
        entry = session.get(VoucherEntry, source.entry_id)
        raw = session.get(RawTransaction, source.raw_transaction_id)
        if entry is None or raw is None:
            raise ValidationError("来源关联不完整，已阻止过账")
        assert_raw_postable(raw)
        if (
            raw.account_id != entry.account_id
            or raw.signed_minor
            != entry.debit_minor - entry.credit_minor
        ):
            raise ValidationError("原始流水与分录金额或方向不一致，已阻止过账")


def _require_draft(session: Session, voucher_id: int) -> Voucher:
    voucher = session.get(Voucher, voucher_id)
    if voucher is None:
        raise NotFoundError("草稿不存在")
    if voucher.status != "draft":
        raise ValidationError("只能修改草稿凭证")
    return voucher


def _sources(session: Session, voucher: Voucher) -> list[EntrySource]:
    entry_ids = [entry.id for entry in voucher.entries]
    if not entry_ids:
        return []
    return list(
        session.scalars(
            select(EntrySource).where(EntrySource.entry_id.in_(entry_ids))
        )
    )


def _has_sources(session: Session, voucher: Voucher) -> bool:
    return bool(_sources(session, voucher))


def _entry_ledger_objects(
    session: Session, ledger_id: int, entry_ids: list[int]
) -> dict[int, str]:
    if not entry_ids:
        return {}
    result: dict[int, str] = {}
    for entry_id, code, object_ledger_id in session.execute(
        select(
            EntryLedgerObject.entry_id,
            LedgerObject.code,
            LedgerObject.ledger_id,
        )
        .join(LedgerObject, LedgerObject.id == EntryLedgerObject.object_id)
        .where(EntryLedgerObject.entry_id.in_(entry_ids))
    ):
        if object_ledger_id != ledger_id:
            raise ValidationError("分录关联的台账对象不属于本账套")
        result[entry_id] = code
    return result


def _ensure_entry_links(
    session: Session, voucher: Voucher, lines
) -> None:
    """补齐草稿缺失的 project 维度/旧对象关联，不删除不重建已有行。"""
    entry_ids = [entry.id for entry in voucher.entries]
    if not entry_ids:
        return
    existing_types: dict[int, set[int]] = {}
    for entry_id, type_id in session.execute(
        select(EntryDimension.entry_id, EntryDimension.type_id).where(
            EntryDimension.entry_id.in_(entry_ids)
        )
    ):
        existing_types.setdefault(entry_id, set()).add(type_id)
    existing_objects = set(
        session.scalars(
            select(EntryLedgerObject.entry_id).where(
                EntryLedgerObject.entry_id.in_(entry_ids)
            )
        )
    )
    for entry, line in zip(voucher.entries, lines):
        type_ids = existing_types.setdefault(entry.id, set())
        for dimension in line.dimensions:
            if dimension.type_id in type_ids:
                continue
            session.add(
                EntryDimension(
                    entry_id=entry.id,
                    type_id=dimension.type_id,
                    item_id=dimension.item_id,
                )
            )
            type_ids.add(dimension.type_id)
        if (
            line.ledger_object is not None
            and entry.id not in existing_objects
        ):
            session.add(
                EntryLedgerObject(
                    entry_id=entry.id,
                    object_id=line.ledger_object.id,
                )
            )
            existing_objects.add(entry.id)
