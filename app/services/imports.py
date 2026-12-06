"""月末导入：批次登记与原始流水匹配入库。

对应 docs/MONTH_END_IMPORT.md 第 1–2 步和 Phase 5「重导匹配」：

- 同一文件重复导入不重复写流水，也不改已有批次的状态与统计；
- 同一文件里的每个物理行都入库；只有同一批次同一 row_no 的重复 ingest
  才计 duplicate 并跳过，避免同一行被重复写入；
- 可靠外部交易号命中且核心字段（日期 / 入账日 / 金额 / 对方 / 摘要）一致
  -> duplicate，另存 occurrence 行并记录被匹配的 raw id；
- 同号核心字段冲突 -> review，不自动覆盖、不静默跳过；
- 没有交易号时 dedupe_key（整行原始字段）只作为候选指纹，一律不自动判重：
  精确整行命中 -> review（fingerprint）；核心字段候选唯一但行字段变化
  -> review（fingerprint_changed）；多候选 -> review
  （fingerprint_ambiguous）；无候选 -> new；
- 复核行必须显式 resolve_raw_match 接受为新增或确认为重复后才能过账；
- 每次出现都保存批次、行号、匹配依据和被匹配 raw id，不修改原流水金额/日期。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date
from hashlib import sha256

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import Account, ImportBatch, RawTransaction
from .attachments import save_attachment
from .errors import NotFoundError, ValidationError
from .evidence import link_attachment
from .parsers import RawRow, parse_statement

SOURCE_KINDS = ("bank", "credit")

#: 匹配依据（写入 raw_transactions.match_basis）
MATCH_BASIS_EXTERNAL = "external_id"
MATCH_BASIS_EXTERNAL_CONFLICT = "external_id_conflict"
MATCH_BASIS_FINGERPRINT = "fingerprint"
MATCH_BASIS_FINGERPRINT_CHANGED = "fingerprint_changed"
MATCH_BASIS_FINGERPRINT_AMBIGUOUS = "fingerprint_ambiguous"
#: 人工处置依据（resolve_raw_match 写入）
MATCH_BASIS_MANUAL_ACCEPT = "manual_accept"
MATCH_BASIS_MANUAL_REJECT = "manual_reject"

#: 复核处置动作
REVIEW_DECISIONS = ("accept", "reject")


@dataclass(frozen=True)
class IngestResult:
    batch: ImportBatch
    created: int
    duplicates: int
    rows: int
    #: 进入人工复核的行数（同号冲突、指纹命中/多候选/字段变化）
    reviews: int = 0


@dataclass(frozen=True)
class _Match:
    """一条待入库行的匹配结论。"""

    kind: str  # new / duplicate / review
    basis: str | None
    matched_raw_id: int | None


def file_digest(data: bytes) -> str:
    return sha256(data).hexdigest()


def _normalize_text(value: str | None) -> str | None:
    text = (value or "").strip()
    return text or None


def _normalize_raw(raw: dict | None) -> str | None:
    """把原始行规范化成可比较的 JSON 文本；键排序保证同内容同文本。"""
    if raw is None:
        return None
    normalized = {
        str(key).strip(): "" if value is None else str(value).strip()
        for key, value in raw.items()
    }
    return json.dumps(normalized, ensure_ascii=False, sort_keys=True)


def dedupe_key(account_id: int, row: RawRow) -> str:
    """候选指纹：有交易号按账户+交易号；没有则用整行原始字段。

    原始行里的时间、交易后余额等列一起参与指纹，避免把同一天同金额、
    但流水确实不同的两笔消费误判为重复。指纹只产生候选，不再是唯一去重键。
    """
    if row.external_id:
        payload = f"ext|{account_id}|{row.external_id.strip()}"
    elif row.raw:
        payload = "raw|{}|{}".format(account_id, _normalize_raw(row.raw))
    else:
        payload = "nofp|{}|{}|{}|{}|{}".format(
            account_id,
            row.transaction_date.isoformat(),
            row.signed_minor,
            (row.counterparty or "").strip(),
            (row.memo or "").strip(),
        )
    return sha256(payload.encode("utf-8")).hexdigest()


def _core_equal(row: RawRow, existing: RawTransaction) -> bool:
    """核心字段一致：日期、入账日、金额、对方、摘要。"""
    return (
        row.transaction_date == existing.transaction_date
        and row.posting_date == existing.posting_date
        and row.signed_minor == existing.signed_minor
        and _normalize_text(row.counterparty)
        == _normalize_text(existing.counterparty)
        and _normalize_text(row.memo) == _normalize_text(existing.memo)
    )


def _history_statement(batch: ImportBatch):
    """历史候选行：同账套同账户、非本批次、排除重复 occurrence 行。"""
    return select(RawTransaction).where(
        RawTransaction.ledger_id == batch.ledger_id,
        RawTransaction.account_id == batch.account_id,
        RawTransaction.batch_id != batch.id,
        # duplicate/review 都是“本次出现”的 occurrence 行，不能再当原行候选。
        RawTransaction.match_status.notin_(("duplicate", "review")),
    )


def _match_row(
    session: Session, batch: ImportBatch, row: RawRow, key: str
) -> _Match:
    """按优先级给出匹配结论；指纹命中只用于候选，不静默去重。"""
    external_id = _normalize_text(row.external_id)
    if external_id is not None:
        candidates = list(
            session.scalars(
                _history_statement(batch)
                .where(RawTransaction.external_id == external_id)
                .order_by(RawTransaction.id)
            )
        )
        if not candidates:
            return _Match("new", None, None)
        matching = [item for item in candidates if _core_equal(row, item)]
        if len(candidates) == 1 and matching:
            return _Match(
                "duplicate", MATCH_BASIS_EXTERNAL, candidates[0].id
            )
        if len(matching) == 1:
            return _Match("duplicate", MATCH_BASIS_EXTERNAL, matching[0].id)
        # 同号但核心字段冲突：保留本次批次与行号，交人工确认，不覆盖原行。
        return _Match(
            "review", MATCH_BASIS_EXTERNAL_CONFLICT, candidates[0].id
        )

    # 没有可靠交易号：指纹只产生候选，不能静默判重。
    exact = list(
        session.scalars(
            _history_statement(batch)
            .where(RawTransaction.dedupe_key == key)
            .order_by(RawTransaction.id)
        )
    )
    if len(exact) == 1:
        return _Match("review", MATCH_BASIS_FINGERPRINT, exact[0].id)
    if len(exact) > 1:
        # 多条整行指纹相同，无法确定对应哪条原行。
        return _Match("review", MATCH_BASIS_FINGERPRINT_AMBIGUOUS, None)

    # 账户+日期+方向+金额+对方+摘要 生成候选；候选唯一但整行字段变化、
    # 或多候选时都不能自动认定重复。
    core_candidates = [
        item
        for item in session.scalars(
            _history_statement(batch)
            .where(
                RawTransaction.external_id.is_(None),
                RawTransaction.transaction_date == row.transaction_date,
                RawTransaction.signed_minor == row.signed_minor,
            )
            .order_by(RawTransaction.id)
        )
        if _core_equal(row, item)
    ]
    if len(core_candidates) == 1:
        return _Match(
            "review",
            MATCH_BASIS_FINGERPRINT_CHANGED,
            core_candidates[0].id,
        )
    if len(core_candidates) > 1:
        return _Match("review", MATCH_BASIS_FINGERPRINT_AMBIGUOUS, None)
    return _Match("new", None, None)


def _build_raw(
    batch: ImportBatch,
    row_no: int,
    row: RawRow,
    key: str,
    match: _Match,
) -> RawTransaction:
    status = {
        "new": "new",
        "duplicate": "duplicate",
        "review": "review",
    }[match.kind]
    return RawTransaction(
        batch_id=batch.id,
        ledger_id=batch.ledger_id,
        account_id=batch.account_id,
        row_no=row_no,
        external_id=_normalize_text(row.external_id),
        transaction_date=row.transaction_date,
        posting_date=row.posting_date,
        signed_minor=row.signed_minor,
        counterparty=row.counterparty,
        memo=row.memo,
        raw_json=(
            json.dumps(row.raw, ensure_ascii=False)
            if row.raw is not None
            else None
        ),
        dedupe_key=key,
        status=status,
        match_status=match.kind,
        match_basis=match.basis,
        matched_raw_id=match.matched_raw_id,
    )


def register_batch(
    session: Session,
    ledger_id: int,
    account_id: int,
    *,
    source_kind: str,
    file_name: str,
    data: bytes,
    parser_version: str = "v1",
) -> tuple[ImportBatch, bool]:
    """登记批次；同一账套同一份文件返回已有批次（created=False）。"""
    if source_kind not in SOURCE_KINDS:
        raise ValidationError(f"不支持的导入来源：{source_kind}")
    account = session.get(Account, account_id)
    if account is None or account.ledger_id != ledger_id:
        raise NotFoundError("账户不存在或不属于本账套")
    if not account.is_leaf:
        raise ValidationError("导入账户必须是末级科目")

    digest = file_digest(data)
    existing = session.scalar(
        select(ImportBatch).where(
            ImportBatch.ledger_id == ledger_id,
            ImportBatch.file_sha256 == digest,
        )
    )
    if existing is not None:
        return existing, False

    batch = ImportBatch(
        ledger_id=ledger_id,
        account_id=account_id,
        source_kind=source_kind,
        file_name=file_name,
        file_sha256=digest,
        parser_version=parser_version,
        status="parsed",
    )
    session.add(batch)
    session.flush()
    return batch, True


def ingest_rows(
    session: Session, batch: ImportBatch, rows: list[RawRow]
) -> IngestResult:
    """把解析后的行写入原始流水；重复/待复核只计数并保留出现记录。"""
    created = 0
    duplicates = 0
    reviews = 0

    for index, row in enumerate(rows, start=1):
        if row.signed_minor == 0:
            raise ValidationError(f"第 {index} 行金额为零，无法导入")
        if not isinstance(row.transaction_date, date):
            raise ValidationError(f"第 {index} 行交易日期不合法")

        # 同一批次同一行重复 ingest 幂等：只计 duplicate，不重复插入。
        existing_row = session.scalar(
            select(RawTransaction.id).where(
                RawTransaction.batch_id == batch.id,
                RawTransaction.row_no == index,
            )
        )
        if existing_row is not None:
            duplicates += 1
            continue

        # 同一文件内的每个物理行都是独立出现，必须入库；
        # 指纹相似只产生复核候选，不能把同批的两条真实流水合并成一条。
        key = dedupe_key(batch.account_id, row)
        match = _match_row(session, batch, row, key)
        session.add(_build_raw(batch, index, row, key, match))
        if match.kind == "duplicate":
            duplicates += 1
        elif match.kind == "review":
            reviews += 1
        else:
            created += 1

    batch.row_count = len(rows)
    batch.new_count = created
    batch.duplicate_count = duplicates
    batch.review_count = reviews
    if reviews:
        batch.status = "pending_review"
    elif rows and created == 0 and duplicates:
        batch.status = "duplicate"
    elif created:
        batch.status = "parsed"
    session.flush()
    return IngestResult(
        batch=batch,
        created=created,
        duplicates=duplicates,
        rows=len(rows),
        reviews=reviews,
    )


def resolve_raw_match(
    session: Session, raw_id: int, decision: str
) -> RawTransaction:
    """处置一条待复核流水，并同步批次复核计数。

    - 'accept'：接受为新增，清掉被匹配原行，可正常绑定分录/过账；
    - 'reject'：确认为重复，保留原行引用并置为 ignored，不再计入外部流水净额。

    只有 match_status='review' 的行可以处置；重复处置或处置普通行报错。
    批次状态只在复核计数归零时重算，且绝不覆盖 posted。
    """
    if decision not in REVIEW_DECISIONS:
        raise ValidationError(f"不支持的复核处置：{decision}")
    raw = session.get(RawTransaction, raw_id)
    if raw is None:
        raise NotFoundError("原始流水不存在")
    if raw.match_status != "review":
        raise ValidationError("只有待复核流水可以处置")
    batch = session.get(ImportBatch, raw.batch_id)
    if batch is None:
        raise NotFoundError("导入批次不存在")

    if decision == "accept":
        raw.match_status = "new"
        raw.status = "new"
        raw.matched_raw_id = None
        raw.match_basis = MATCH_BASIS_MANUAL_ACCEPT
        batch.new_count += 1
    else:
        raw.match_status = "duplicate"
        raw.status = "ignored"
        # 保留原 matched_raw_id：拒绝即确认它确实是候选原行的重复出现。
        raw.match_basis = MATCH_BASIS_MANUAL_REJECT
        batch.duplicate_count += 1

    batch.review_count = max(0, batch.review_count - 1)
    if batch.review_count == 0 and batch.status != "posted":
        batch.status = "parsed" if batch.new_count > 0 else "duplicate"
    session.flush()
    return raw


def assert_raw_postable(raw: RawTransaction) -> None:
    """待复核/重复出现行不能过账或绑定分录；必须先 resolve_raw_match。"""
    if raw.match_status == "duplicate":
        raise ValidationError(
            f"流水 {raw.id}：重复流水不能过账，请先处置"
        )
    if raw.match_status == "review":
        raise ValidationError(
            f"流水 {raw.id} 待复核：待复核流水不能过账，请先处置"
        )


def import_file(
    session: Session,
    ledger_id: int,
    account_id: int,
    *,
    source_kind: str,
    file_name: str,
    data: bytes,
) -> IngestResult:
    """解析并导入一份账单；解析失败时批次标记 failed 且不落任何流水。"""
    batch, created_batch = register_batch(
        session,
        ledger_id,
        account_id,
        source_kind=source_kind,
        file_name=file_name,
        data=data,
    )
    # 同一文件重复导入：不重复解析/写流水，也不改已有批次的状态
    # （posted / pending_review / duplicate / parsed 原样保留），只回读统计。
    # 失败批次仍允许用同一份文件重试解析。
    if not created_batch and batch.status != "failed":
        return IngestResult(
            batch=batch,
            created=0,
            duplicates=batch.row_count,
            rows=batch.row_count,
            reviews=batch.review_count,
        )
    attachment = save_attachment(
        session, ledger_id, file_name=file_name, data=data
    )
    link_attachment(
        session, attachment.id, "import_batch", batch.id, role="statement"
    )
    # 失败批次允许用同一份文件重试
    if batch.status == "failed":
        batch.status = "parsed"
        batch.error = None
    try:
        parsed = parse_statement(data, source_kind)
    except ValidationError as exc:
        batch.status = "failed"
        batch.error = str(exc)[:500]
        session.flush()
        raise
    return ingest_rows(session, batch, parsed.rows)
