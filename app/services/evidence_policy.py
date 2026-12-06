"""统一证据解析与业务最低证据门禁。

证据不是“任意附件”，而是能证明当前业务事实的文件：

- 银行流水/月度账单证明资金变动；
- 合同、发票、分期账单证明性质、期间与归属；
- 结转、折旧、摊销、冲销引用原凭证/资产卡/合同，不要求新附件。

本模块提供三层能力：

1. :func:`resolve_evidence` —— 从凭证出发，沿事项、合同、原始流水、导入批次、
   ``TransactionEvidence``、``EventSource.attachment_id``、台账对象与分期计划
   收集同一组证据。门禁、CLI 与后续 Web 详情页应共用它。
2. :func:`evaluate_evidence` —— 返回结构化证据状态、缺失项，供 posting/drafts
   在正式过账前调用（不抛异常，便于预览）。
3. :func:`assert_posting_evidence` —— 正式过账门禁；缺证据直接拒绝。

生效期：新账套默认 ``Ledger.evidence_policy_start_date = None``（legacy，
不阻塞）。生效日后的新录入即使把 ``posting_date`` 回填到以前，只要录入时间
（草稿的 ``created_at``、直接过账的当天）已到生效日，也必须证据。
"""

from __future__ import annotations

import calendar
from dataclasses import dataclass, field
from datetime import date
from typing import Iterable

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import (
    Account,
    AssetCard,
    Attachment,
    AttachmentLink,
    EconomicEvent,
    EntryLedgerObject,
    EntrySource,
    EventSource,
    EventVoucher,
    GenerationRun,
    ImportBatch,
    InstallmentPeriod,
    InstallmentPlan,
    Ledger,
    LedgerObject,
    LoanCard,
    PrepaidCard,
    RawTransaction,
    TransactionEvidence,
    Voucher,
    VoucherEntry,
)
from .errors import ValidationError
from .evidence import assert_no_orphan_attachment_links

ALLOWED_ROLES = (
    "contract",
    "invoice",
    "payment",
    "receipt",
    "statement",
    "screenshot",
    "deposit_receipt",
    "certificate",
    "other",
)
CARD_REPAYMENT_TYPES = (
    "card_repayment",
    "bnpl_repayment",
    "credit_card_repayment",
)
CARD_ACCOUNT_PREFIXES = ("2001", "2002")
RENT_ACCOUNT_CODES = (
    "61020101",  # 住宅租金
    "12020301",  # 预付房租
    "22010102",  # 应付租金
    "12030101",  # 租赁押金
)
OPENING_SUPPORT_ROLES = (
    "statement",
    "contract",
    "invoice",
    "payment",
    "deposit_receipt",
    "certificate",
)
ASSET_SUPPORT_ROLES = ("contract", "invoice")

_SOURCE_ORDER = {
    "voucher": 0,
    "event": 1,
    "event_source": 2,
    "contract": 3,
    "raw_transaction": 4,
    "import_batch": 5,
    "transaction_evidence": 6,
    "ledger_object": 7,
    "installment_plan": 8,
    "reversal_original": 9,
    "extra": 10,
}


# ---------------------------------------------------------------------------
# 生效期
# ---------------------------------------------------------------------------


def policy_active(
    ledger: Ledger, posting_date: date, entered_on: date | None = None
) -> bool:
    """生效日后的新录入也要强制，避免回填 ``posting_date`` 绕过门禁。

    - 未设置生效日 -> legacy，不强制；
    - ``posting_date >= 生效日`` -> 强制；
    - 回填到生效日之前、但录入日已在生效日之后 -> 强制。
    """
    if ledger.evidence_policy_start_date is None:
        return False
    start = ledger.evidence_policy_start_date
    return posting_date >= start or (entered_on is not None and entered_on >= start)


# ---------------------------------------------------------------------------
# 证据解析
# ---------------------------------------------------------------------------


@dataclass
class EvidenceRow:
    """一条可追溯的证据来源。

    同一附件可能因多个挂链目标出现多行；``attachment_id`` 去重后即
    “同一组证据”。``target_type + target_id`` 始终成对，不做跨对象匹配。
    """

    attachment_id: int
    file_name: str
    sha256: str
    role: str
    target_type: str
    target_id: int
    source: str
    direct: bool = False
    raw_transaction_id: int | None = None
    import_batch_id: int | None = None
    event_id: int | None = None
    contract_id: int | None = None
    ledger_object_id: int | None = None
    installment_plan_id: int | None = None
    relation_role: str | None = None
    attachment: Attachment | None = field(
        default=None, repr=False, compare=False
    )

    def as_dict(self) -> dict:
        return {
            "attachment_id": self.attachment_id,
            "file_name": self.file_name,
            "sha256": self.sha256,
            "role": self.role,
            "target_type": self.target_type,
            "target_id": self.target_id,
            "source": self.source,
            "direct": self.direct,
            "raw_transaction_id": self.raw_transaction_id,
            "import_batch_id": self.import_batch_id,
            "event_id": self.event_id,
            "contract_id": self.contract_id,
            "ledger_object_id": self.ledger_object_id,
            "installment_plan_id": self.installment_plan_id,
            "relation_role": self.relation_role,
        }


def _add_row(
    rows: list[EvidenceRow],
    seen: set[tuple[int, str, int, str]],
    attachment: Attachment | None,
    *,
    role: str,
    target_type: str,
    target_id: int,
    source: str,
    direct: bool = False,
    **context,
) -> None:
    if attachment is None:
        return
    key = (attachment.id, target_type, target_id, role)
    if key in seen:
        return
    seen.add(key)
    allowed = {
        "raw_transaction_id",
        "import_batch_id",
        "event_id",
        "contract_id",
        "ledger_object_id",
        "installment_plan_id",
        "relation_role",
    }
    values = {key: context.get(key) for key in allowed}
    rows.append(
        EvidenceRow(
            attachment_id=attachment.id,
            file_name=attachment.file_name,
            sha256=attachment.sha256,
            role=role,
            target_type=target_type,
            target_id=target_id,
            source=source,
            direct=direct,
            attachment=attachment,
            **values,
        )
    )


def _links_for(
    session: Session, ledger_id: int, target_type: str, target_id: int
) -> list[tuple[AttachmentLink, Attachment]]:
    """按 ``target_type + target_id`` 成对读取挂链，并限定本账套。"""
    return list(
        session.execute(
            select(AttachmentLink, Attachment)
            .join(Attachment, Attachment.id == AttachmentLink.attachment_id)
            .where(
                AttachmentLink.target_type == target_type,
                AttachmentLink.target_id == target_id,
                Attachment.ledger_id == ledger_id,
            )
            .order_by(AttachmentLink.role, AttachmentLink.id)
        )
    )


def _add_links(
    session: Session,
    ledger_id: int,
    rows: list[EvidenceRow],
    seen: set[tuple[int, str, int, str]],
    target_type: str,
    target_id: int | None,
    source: str,
    *,
    direct: bool = False,
    **context,
) -> None:
    if target_id is None:
        return
    for link, attachment in _links_for(
        session, ledger_id, target_type, target_id
    ):
        _add_row(
            rows,
            seen,
            attachment,
            role=link.role,
            target_type=target_type,
            target_id=target_id,
            source=source,
            direct=direct,
            **context,
        )


def _add_raw(
    session: Session,
    ledger_id: int,
    rows: list[EvidenceRow],
    seen: set[tuple[int, str, int, str]],
    raw: RawTransaction,
    *,
    event_id: int | None = None,
) -> None:
    context = {
        "event_id": event_id,
        "raw_transaction_id": raw.id,
        "import_batch_id": raw.batch_id,
    }
    _add_links(
        session,
        ledger_id,
        rows,
        seen,
        "raw_transaction",
        raw.id,
        "raw_transaction",
        **context,
    )
    _add_links(
        session,
        ledger_id,
        rows,
        seen,
        "import_batch",
        raw.batch_id,
        "import_batch",
        **context,
    )
    for evidence, attachment in session.execute(
        select(TransactionEvidence, Attachment)
        .join(Attachment, Attachment.id == TransactionEvidence.attachment_id)
        .where(
            TransactionEvidence.raw_transaction_id == raw.id,
            Attachment.ledger_id == ledger_id,
        )
        .order_by(TransactionEvidence.id)
    ):
        _add_row(
            rows,
            seen,
            attachment,
            role="statement",
            target_type="raw_transaction",
            target_id=raw.id,
            source="transaction_evidence",
            **context,
        )


def _event_rows(session: Session, voucher: Voucher) -> list[EconomicEvent]:
    return list(
        session.scalars(
            select(EconomicEvent)
            .join(EventVoucher, EventVoucher.event_id == EconomicEvent.id)
            .where(EventVoucher.voucher_id == voucher.id)
            .order_by(EventVoucher.id)
        )
    )


def _entry_raws(session: Session, voucher: Voucher) -> list[RawTransaction]:
    return list(
        session.scalars(
            select(RawTransaction)
            .join(EntrySource, EntrySource.raw_transaction_id == RawTransaction.id)
            .join(VoucherEntry, VoucherEntry.id == EntrySource.entry_id)
            .where(VoucherEntry.voucher_id == voucher.id)
            .order_by(RawTransaction.id)
        )
    )


def _event_raws(session: Session, event: EconomicEvent) -> list[RawTransaction]:
    return list(
        session.scalars(
            select(RawTransaction)
            .join(
                EventSource,
                EventSource.raw_transaction_id == RawTransaction.id,
            )
            .where(EventSource.event_id == event.id)
            .order_by(RawTransaction.id)
        )
    )


def _voucher_object_ids(session: Session, voucher: Voucher) -> set[int]:
    return set(
        session.scalars(
            select(EntryLedgerObject.object_id)
            .join(
                VoucherEntry,
                VoucherEntry.id == EntryLedgerObject.entry_id,
            )
            .where(VoucherEntry.voucher_id == voucher.id)
        )
    )


def _voucher_plan_ids(
    session: Session, voucher: Voucher, object_ids: set[int]
) -> set[int]:
    plan_ids: set[int] = set()
    if object_ids:
        plan_ids.update(
            session.scalars(
                select(InstallmentPlan.id).where(
                    InstallmentPlan.ledger_id == voucher.ledger_id,
                    InstallmentPlan.asset_object_id.in_(object_ids),
                )
            )
        )
    plan_ids.update(
        session.scalars(
            select(InstallmentPeriod.plan_id).where(
                InstallmentPeriod.paid_voucher_id == voucher.id
            )
        )
    )
    return plan_ids


def resolve_evidence(
    session: Session,
    voucher: Voucher | None,
    *,
    extra_attachment_ids: Iterable[int] | None = None,
) -> list[EvidenceRow]:
    """解析一张凭证的全部证据，沿业务链继承，按确定顺序返回。

    覆盖：

    - 凭证直挂附件；
    - 事项附件、``EventSource.attachment_id``、事项合同附件；
    - 原始流水附件、导入批次附件、``TransactionEvidence``；
    - 分录关联的台账对象附件；
    - 资产对象关联的分期计划/已还期次凭证附件；
    - 冲销凭证继承原凭证证据链；
    - 调用方显式提供的 ``extra_attachment_ids``（只接受本账套附件）。

    返回行保留 ``target_type + target_id`` 和来源路径，便于详情页追溯；
    证据去重请用 ``{row.attachment_id for row in rows}``。
    """
    rows: list[EvidenceRow] = []
    seen: set[tuple[int, str, int, str]] = set()

    if voucher is not None:
        ledger_id = voucher.ledger_id
        _add_links(
            session,
            ledger_id,
            rows,
            seen,
            "voucher",
            voucher.id,
            "voucher",
            direct=True,
        )

        for event in _event_rows(session, voucher):
            _add_links(
                session,
                ledger_id,
                rows,
                seen,
                "event",
                event.id,
                "event",
                event_id=event.id,
            )
            if event.contract_id is not None:
                _add_links(
                    session,
                    ledger_id,
                    rows,
                    seen,
                    "contract",
                    event.contract_id,
                    "contract",
                    event_id=event.id,
                    contract_id=event.contract_id,
                )
            for source in session.scalars(
                select(EventSource)
                .where(EventSource.event_id == event.id)
                .order_by(EventSource.id)
            ):
                if source.attachment_id is not None:
                    attachment = session.get(Attachment, source.attachment_id)
                    if (
                        attachment is not None
                        and attachment.ledger_id == ledger_id
                    ):
                        _add_row(
                            rows,
                            seen,
                            attachment,
                            role="other",
                            target_type="event",
                            target_id=event.id,
                            source="event_source",
                            event_id=event.id,
                            relation_role=source.role,
                        )
                if source.raw_transaction_id is not None:
                    raw = session.get(
                        RawTransaction, source.raw_transaction_id
                    )
                    if raw is not None and raw.ledger_id == ledger_id:
                        _add_raw(
                            session,
                            ledger_id,
                            rows,
                            seen,
                            raw,
                            event_id=event.id,
                        )

        for raw in _entry_raws(session, voucher):
            _add_raw(session, ledger_id, rows, seen, raw)

        object_ids = _voucher_object_ids(session, voucher)
        for object_id in sorted(object_ids):
            _add_links(
                session,
                ledger_id,
                rows,
                seen,
                "ledger_object",
                object_id,
                "ledger_object",
                ledger_object_id=object_id,
            )

        for plan_id in sorted(_voucher_plan_ids(session, voucher, object_ids)):
            _add_links(
                session,
                ledger_id,
                rows,
                seen,
                "installment_plan",
                plan_id,
                "installment_plan",
                installment_plan_id=plan_id,
            )

        if voucher.reversal_of_id is not None:
            original = session.get(Voucher, voucher.reversal_of_id)
            if (
                original is not None
                and original.ledger_id == ledger_id
                and original.id != voucher.id
                and original.kind != "reversal"
            ):
                for row in resolve_evidence(session, original):
                    _add_row(
                        rows,
                        seen,
                        row.attachment,
                        role=row.role,
                        target_type=row.target_type,
                        target_id=row.target_id,
                        source=f"reversal_original:{row.source}",
                        raw_transaction_id=row.raw_transaction_id,
                        import_batch_id=row.import_batch_id,
                        event_id=row.event_id,
                        contract_id=row.contract_id,
                        ledger_object_id=row.ledger_object_id,
                        installment_plan_id=row.installment_plan_id,
                        relation_role=row.relation_role,
                    )

    if extra_attachment_ids:
        ledger_id_for_extra = (
            voucher.ledger_id
            if voucher is not None
            else None
        )
        for attachment_id in dict.fromkeys(extra_attachment_ids):
            attachment = session.get(Attachment, attachment_id)
            if attachment is None:
                continue
            if (
                ledger_id_for_extra is not None
                and attachment.ledger_id != ledger_id_for_extra
            ):
                continue
            _add_row(
                rows,
                seen,
                attachment,
                role="other",
                target_type="extra",
                target_id=0,
                source="extra",
                direct=True,
            )

    def sort_key(row: EvidenceRow) -> tuple:
        source = row.source.split(":", 1)[0]
        return (
            _SOURCE_ORDER.get(source, 99),
            row.target_type,
            row.target_id,
            row.role,
            row.attachment_id,
        )

    rows.sort(key=sort_key)
    return rows


def evidence_attachment_ids(
    session: Session,
    voucher: Voucher,
    extra_ids: list[int] | None = None,
) -> set[int]:
    """凭证证据附件 ID 集合；门禁/CLI/确认哈希共用同一解析结果。"""
    return {
        row.attachment_id
        for row in resolve_evidence(
            session, voucher, extra_attachment_ids=extra_ids
        )
    }


# ---------------------------------------------------------------------------
# 业务最低证据矩阵
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RequirementResult:
    code: str
    label: str
    satisfied: bool
    detail: str = ""
    event_id: int | None = None


@dataclass
class EvidenceEvaluation:
    ledger_id: int
    voucher_id: int | None
    posting_date: date | None
    kind: str
    policy_start: date | None
    policy_active: bool
    status: str
    evidence: list[EvidenceRow] = field(default_factory=list)
    requirements: list[RequirementResult] = field(default_factory=list)
    missing: list[RequirementResult] = field(default_factory=list)
    derived: bool = False
    derived_from: str | None = None
    message: str = ""

    @property
    def ok(self) -> bool:
        if not self.policy_active:
            return True
        if self.derived:
            return True
        return not self.missing

    @property
    def attachment_ids(self) -> set[int]:
        return {row.attachment_id for row in self.evidence}

    @property
    def missing_labels(self) -> list[str]:
        return [item.label for item in self.missing]

    def assert_ok(self) -> None:
        if not self.ok:
            raise ValidationError(self.message)


def _is_card_account(account: Account | None) -> bool:
    return bool(
        account is not None
        and account.type == "liability"
        and account.code.startswith(CARD_ACCOUNT_PREFIXES)
    )


def _add_requirement(
    results: list[RequirementResult],
    code: str,
    label: str,
    satisfied: bool,
    *,
    detail: str = "",
    event_id: int | None = None,
) -> None:
    if any(item.code == code for item in results):
        return
    results.append(
        RequirementResult(
            code=code,
            label=label,
            satisfied=satisfied,
            detail=detail,
            event_id=event_id,
        )
    )


def _has_contract(
    rows: list[EvidenceRow], *, event: EconomicEvent | None
) -> bool:
    """合同角色必须挂在当前事项或该事项自己的合同上，不能串号。"""
    targets: set[tuple[str, int]] = set()
    if event is not None:
        targets.add(("event", event.id))
        if event.contract_id is not None:
            targets.add(("contract", event.contract_id))
    return any(
        row.role == "contract"
        and (row.target_type, row.target_id) in targets
        for row in rows
    )


def _has_statement_for_raws(
    rows: list[EvidenceRow], raws: Iterable[RawTransaction]
) -> bool:
    raw_list = list(raws)
    raw_ids = {raw.id for raw in raw_list}
    batch_ids = {raw.batch_id for raw in raw_list}
    return any(
        row.role == "statement"
        and (
            row.raw_transaction_id in raw_ids
            or row.import_batch_id in batch_ids
        )
        for row in rows
    )


def _statement_ids_for_batch(
    session: Session, ledger_id: int, batch_id: int
) -> set[int]:
    return set(
        session.scalars(
            select(AttachmentLink.attachment_id)
            .join(Attachment, Attachment.id == AttachmentLink.attachment_id)
            .where(
                AttachmentLink.target_type == "import_batch",
                AttachmentLink.target_id == batch_id,
                AttachmentLink.role == "statement",
                Attachment.ledger_id == ledger_id,
            )
        )
    )


def _card_statement_in_month(
    session: Session,
    ledger_id: int,
    card_account_ids: set[int],
    when: date,
) -> bool:
    if not card_account_ids:
        return False
    start = date(when.year, when.month, 1)
    end = date(
        when.year,
        when.month,
        calendar.monthrange(when.year, when.month)[1],
    )
    batch_ids = set(
        session.scalars(
            select(ImportBatch.id)
            .join(
                RawTransaction,
                RawTransaction.batch_id == ImportBatch.id,
            )
            .where(
                ImportBatch.ledger_id == ledger_id,
                ImportBatch.account_id.in_(card_account_ids),
                RawTransaction.transaction_date >= start,
                RawTransaction.transaction_date <= end,
            )
            .distinct()
        )
    )
    return any(
        _statement_ids_for_batch(session, ledger_id, batch_id)
        for batch_id in batch_ids
    )


def _voucher_accounts(session: Session, voucher: Voucher) -> list[Account]:
    account_ids = {entry.account_id for entry in voucher.entries}
    if not account_ids:
        return []
    return list(
        session.scalars(select(Account).where(Account.id.in_(account_ids)))
    )


def _collect_event_requirements(
    session: Session,
    rows: list[EvidenceRow],
    event: EconomicEvent,
    voucher: Voucher,
) -> list[RequirementResult]:
    results: list[RequirementResult] = []
    raws = _event_raws(session, event)
    domain = (event.domain or "").strip().lower()
    event_type = (event.event_type or "").strip().lower()

    if domain == "rent" or event_type.startswith("rent_"):
        _add_requirement(
            results,
            f"event:{event.id}:contract",
            "房租合同",
            _has_contract(rows, event=event),
            detail="合同需挂到本事项或本事项的合同上",
            event_id=event.id,
        )
        is_payment = event_type in ("rent_payment",) or bool(raws)
        if is_payment:
            batches: list[int] = []
            for raw in raws:
                if raw.batch_id not in batches:
                    batches.append(raw.batch_id)
            ok = bool(batches) and all(
                any(
                    row.role == "statement"
                    and (
                        row.import_batch_id == batch_id
                        or (
                            row.raw_transaction_id
                            in {
                                raw.id
                                for raw in raws
                                if raw.batch_id == batch_id
                            }
                        )
                    )
                    for row in rows
                )
                for batch_id in batches
            )
            if not ok and batches:
                # 单批次允许事项级对账单兜底。
                ok = len(batches) == 1 and any(
                    row.event_id == event.id
                    and row.role == "statement"
                    and row.target_type in ("event", "event_source")
                    for row in rows
                )
            if not batches:
                # 无流水来源的手工房租付款，用事项级对账单证明付款。
                ok = any(
                    row.event_id == event.id
                    and row.role == "statement"
                    and row.target_type in ("event", "event_source")
                    for row in rows
                )
            _add_requirement(
                results,
                f"event:{event.id}:statement",
                "房租付款流水/对账单",
                ok,
                event_id=event.id,
            )
        return results

    if event_type in CARD_REPAYMENT_TYPES:
        card_account_ids: set[int] = set()
        for raw in raws:
            account = session.get(Account, raw.account_id)
            if _is_card_account(account):
                card_account_ids.add(raw.account_id)
        for account in _voucher_accounts(session, voucher):
            if _is_card_account(account):
                card_account_ids.add(account.id)
        bank_raws = [
            raw
            for raw in raws
            if raw.account_id not in card_account_ids
        ]
        card_raws = [
            raw for raw in raws if raw.account_id in card_account_ids
        ]
        bank_ok = _has_statement_for_raws(rows, bank_raws)
        bank_raw_statement = bank_ok
        event_level_ids = {
            row.attachment_id
            for row in rows
            if row.event_id == event.id
            and row.role == "statement"
            and row.target_type in ("event", "event_source")
        }
        if not bank_ok:
            bank_ok = bool(event_level_ids)
        card_ok = _has_statement_for_raws(rows, card_raws)
        if not card_ok and card_account_ids:
            card_ok = _card_statement_in_month(
                session,
                voucher.ledger_id,
                card_account_ids,
                event.business_date,
            )
        if not card_ok:
            # 一个事项级附件不能被同时当作银行流水和卡账单：
            # 银行侧已有批次流水时，多出的事项级附件才视为卡账单；
            # 否则必须至少两份事项级附件。
            card_ok = (bank_raw_statement and bool(event_level_ids)) or (
                len(event_level_ids) >= 2
            )
        _add_requirement(
            results,
            f"event:{event.id}:bank_statement",
            "银行流水/对账单",
            bank_ok,
            event_id=event.id,
        )
        _add_requirement(
            results,
            f"event:{event.id}:card_statement",
            "信用卡月度账单",
            card_ok,
            detail="需银行流水 + 卡侧月度账单，不要求逐笔回单",
            event_id=event.id,
        )
        return results

    if domain == "transfer" or event_type == "transfer":
        if not raws:
            statement_ids = {
                row.attachment_id
                for row in rows
                if row.role in ("statement", "certificate")
            }
            _add_requirement(
                results,
                f"event:{event.id}:transfer_sides",
                "互转两侧流水/账户证明",
                len(statement_ids) >= 2,
                event_id=event.id,
            )
            return results
        by_account: dict[int, list[RawTransaction]] = {}
        for raw in raws:
            by_account.setdefault(raw.account_id, []).append(raw)
        missing_accounts = [
            account_id
            for account_id, account_raws in by_account.items()
            if not _has_statement_for_raws(rows, account_raws)
        ]
        event_level_ids = {
            row.attachment_id
            for row in rows
            if row.event_id == event.id
            and row.role in ("statement", "certificate")
            and row.target_type in ("event", "event_source")
        }
        covered_by_event = len(event_level_ids) >= len(missing_accounts)
        _add_requirement(
            results,
            f"event:{event.id}:transfer_sides",
            "互转两侧流水/账户证明",
            not missing_accounts or covered_by_event,
            detail=(
                "缺少账户 "
                + "、".join(str(item) for item in missing_accounts)
                if missing_accounts and not covered_by_event
                else ""
            ),
            event_id=event.id,
        )
        return results

    if event_type.startswith(("asset_", "depreciation", "amortization")):
        object_ids = _voucher_object_ids(session, voucher)
        plan_ids = _voucher_plan_ids(session, voucher, object_ids)
        support_ok = _asset_support_ok(rows, object_ids, plan_ids)
        statement_ok = _asset_statement_ok(rows, raws)
        _add_requirement(
            results,
            f"event:{event.id}:asset_support",
            "资产合同/发票/分期账单",
            support_ok,
            event_id=event.id,
        )
        if raws or any(
            account.is_cash for account in _voucher_accounts(session, voucher)
        ):
            _add_requirement(
                results,
                f"event:{event.id}:asset_statement",
                "资产购买流水",
                statement_ok,
                event_id=event.id,
            )
        return results

    # 普通银行消费/收入：月度流水即可；收入/支出收据不是门禁。
    if raws:
        batches: list[int] = []
        for raw in raws:
            if raw.batch_id not in batches:
                batches.append(raw.batch_id)
        missing_batches = [
            batch_id
            for batch_id in batches
            if not any(
                row.role == "statement"
                and (
                    row.import_batch_id == batch_id
                    or row.raw_transaction_id
                    in {
                        raw.id
                        for raw in raws
                        if raw.batch_id == batch_id
                    }
                )
                for row in rows
            )
        ]
        ok = not missing_batches
        if not ok and len(batches) == 1:
            ok = any(
                row.event_id == event.id
                and row.role == "statement"
                and row.target_type in ("event", "event_source")
                for row in rows
            )
        _add_requirement(
            results,
            f"event:{event.id}:statement",
            "月度流水/对账单",
            ok,
            detail="；".join(f"批次 {item}" for item in missing_batches),
            event_id=event.id,
        )
        return results

    # 无流水来源的事项至少要有用户附件（收据/合同/对账单等）。
    _add_requirement(
        results,
        f"event:{event.id}:attachment",
        "用户附件",
        any(row.event_id == event.id for row in rows),
        event_id=event.id,
    )
    return results


def _asset_support_ok(
    rows: list[EvidenceRow],
    object_ids: set[int],
    plan_ids: set[int],
) -> bool:
    for row in rows:
        if row.target_type == "installment_plan" and row.target_id in plan_ids:
            return True
        if row.role not in ASSET_SUPPORT_ROLES:
            continue
        if row.target_type == "ledger_object" and row.target_id in object_ids:
            return True
        if row.target_type in ("voucher", "event", "contract"):
            return True
    return False


def _asset_statement_ok(
    rows: list[EvidenceRow], raws: list[RawTransaction]
) -> bool:
    if raws:
        return _has_statement_for_raws(rows, raws)
    return any(row.role == "statement" for row in rows)


def _collect_direct_requirements(
    session: Session,
    voucher: Voucher,
    rows: list[EvidenceRow],
    *,
    accounts: list[Account],
    object_ids: set[int],
    plan_ids: set[int],
) -> list[RequirementResult]:
    results: list[RequirementResult] = []
    codes = {account.code for account in accounts}
    cash_accounts = [account for account in accounts if account.is_cash]
    card_accounts = [account for account in accounts if _is_card_account(account)]
    raws = _entry_raws(session, voucher)
    statement_ids = {
        row.attachment_id for row in rows if row.role == "statement"
    }

    is_rent = bool(codes & set(RENT_ACCOUNT_CODES))
    if is_rent:
        contract_ok = any(
            row.role == "contract"
            and row.target_type in ("voucher", "event", "contract")
            for row in rows
        )
        _add_requirement(
            results,
            "voucher:rent_contract",
            "房租合同",
            contract_ok,
        )
        if cash_accounts or raws:
            _add_requirement(
                results,
                "voucher:rent_statement",
                "房租付款流水/对账单",
                bool(statement_ids),
            )
        return results

    if card_accounts and cash_accounts:
        card_account_ids = {account.id for account in card_accounts}
        bank_ok = bool(statement_ids)
        card_ok = len(statement_ids) >= 2 or _card_statement_in_month(
            session,
            voucher.ledger_id,
            card_account_ids,
            voucher.posting_date,
        )
        _add_requirement(
            results,
            "voucher:bank_statement",
            "银行流水/对账单",
            bank_ok,
        )
        _add_requirement(
            results,
            "voucher:card_statement",
            "信用卡月度账单",
            card_ok,
        )
        return results

    if len(cash_accounts) >= 2:
        _add_requirement(
            results,
            "voucher:transfer_sides",
            "互转两侧流水/账户证明",
            len(
                {
                    row.attachment_id
                    for row in rows
                    if row.role in ("statement", "certificate")
                }
            )
            >= 2,
        )
        return results

    if object_ids and any(
        (session.get(LedgerObject, object_id) is not None)
        for object_id in object_ids
    ):
        asset_objects = [
            session.get(LedgerObject, object_id)
            for object_id in object_ids
        ]
        if any(
            item is not None and item.object_type == "asset"
            for item in asset_objects
        ):
            _add_requirement(
                results,
                "voucher:asset_support",
                "资产合同/发票/分期账单",
                _asset_support_ok(rows, object_ids, plan_ids),
            )
            if cash_accounts or raws:
                _add_requirement(
                    results,
                    "voucher:asset_statement",
                    "资产购买流水",
                    bool(statement_ids)
                    or _has_statement_for_raws(rows, raws),
                )
            return results

    if voucher.kind in ("opening", "opening_correction"):
        _add_requirement(
            results,
            "voucher:opening",
            "对账单/合同/购买凭证",
            any(row.role in OPENING_SUPPORT_ROLES for row in rows),
        )
        return results

    # 应急手工凭证：至少要有一份用户提供的有效附件。
    _add_requirement(
        results,
        "voucher:attachment",
        "用户附件",
        bool(rows),
    )
    return results


def _derived_info(
    session: Session,
    ledger: Ledger,
    voucher: Voucher | None,
    *,
    kind: str,
    is_closing: bool,
) -> tuple[bool, str, str] | None:
    """识别并校验派生凭证链；返回 ``(是否派生, 来源, 错误)``。"""
    if is_closing:
        if voucher is not None and voucher.reversal_of_id is not None:
            raise ValidationError("结转凭证不能同时是冲销凭证")
        return True, "closing", ""

    if kind == "reversal" or (
        voucher is not None and voucher.reversal_of_id is not None
    ):
        if voucher is None or voucher.reversal_of_id is None:
            raise ValidationError("冲销凭证必须引用原凭证")
        original = session.get(Voucher, voucher.reversal_of_id)
        if original is None or original.ledger_id != ledger.id:
            raise ValidationError("冲销凭证引用的原凭证不存在或不属于本账套")
        if original.status != "posted":
            raise ValidationError("冲销凭证只能引用已记账的原凭证")
        if original.is_closing:
            raise ValidationError("结转凭证不能冲销")
        if original.kind == "reversal":
            raise ValidationError("冲销凭证不能再被冲销")
        if original.kind in ("opening", "opening_correction"):
            raise ValidationError("期初凭证不做冲销")
        return True, f"voucher:{original.id}", ""

    if kind == "opening_correction":
        opening = session.scalar(
            select(Voucher)
            .where(
                Voucher.ledger_id == ledger.id,
                Voucher.kind == "opening",
                Voucher.status == "posted",
            )
            .order_by(Voucher.id)
        )
        if opening is None:
            raise ValidationError("期初更正缺少已记账的期初凭证")
        return True, f"voucher:{opening.id}", ""

    if voucher is not None:
        run = session.scalar(
            select(GenerationRun).where(
                GenerationRun.voucher_id == voucher.id
            )
        )
        if run is not None:
            ledger_object = session.get(LedgerObject, run.object_id)
            if (
                ledger_object is None
                or ledger_object.ledger_id != ledger.id
            ):
                raise ValidationError("计提凭证关联的台账对象不存在")
            card_model = {
                "depreciation": AssetCard,
                "amortization": PrepaidCard,
                "loan_interest": LoanCard,
                "installment": None,
            }.get(run.rule)
            if card_model is not None and session.get(
                card_model, ledger_object.id
            ) is None:
                raise ValidationError("计提凭证缺少对应的台账卡片")
            return True, f"generation_run:{run.id}", ""
    return None


def _extra_attachment_validation(
    session: Session, ledger: Ledger, extra_ids: Iterable[int] | None
) -> list[int]:
    if not extra_ids:
        return []
    ids = list(dict.fromkeys(extra_ids))
    if not ids:
        return []
    valid = set(
        session.scalars(
            select(Attachment.id).where(
                Attachment.ledger_id == ledger.id,
                Attachment.id.in_(ids),
            )
        )
    )
    invalid = [item for item in ids if item not in valid]
    if invalid:
        raise ValidationError("附件不属于本账套或不存在，不能过账")
    return ids


def evaluate_evidence(
    session: Session,
    ledger: Ledger,
    voucher: Voucher | None = None,
    *,
    posting_date: date | None = None,
    kind: str | None = None,
    is_closing: bool | None = None,
    extra_attachment_ids: Iterable[int] | None = None,
    entered_on: date | None = None,
) -> EvidenceEvaluation:
    """解析并评估一张凭证（或一份直接过账请求）的证据状态。

    不抛“缺证据”异常，返回结构化结果；调用方可据此提示、阻断或展示。
    只有附件不属于本账套、派生链伪造等结构性错误会直接抛
    :class:`ValidationError`。
    """
    effective_posting_date = posting_date or (
        voucher.posting_date if voucher is not None else None
    )
    effective_kind = kind or (voucher.kind if voucher is not None else "normal")
    effective_closing = (
        bool(is_closing)
        if is_closing is not None
        else bool(voucher.is_closing)
        if voucher is not None
        else False
    )
    effective_entered = entered_on
    if effective_entered is None and voucher is not None:
        effective_entered = voucher.created_at.date()

    extra_ids = _extra_attachment_validation(
        session, ledger, extra_attachment_ids
    )
    evidence = resolve_evidence(
        session, voucher, extra_attachment_ids=extra_ids
    )
    active = (
        policy_active(
            ledger, effective_posting_date, effective_entered
        )
        if effective_posting_date is not None
        else False
    )
    start = ledger.evidence_policy_start_date

    if not active:
        return EvidenceEvaluation(
            ledger_id=ledger.id,
            voucher_id=voucher.id if voucher is not None else None,
            posting_date=effective_posting_date,
            kind=effective_kind,
            policy_start=start,
            policy_active=False,
            status="legacy" if evidence else "legacy_missing",
            evidence=evidence,
            message="证据门禁未生效（legacy）",
        )

    derived = _derived_info(
        session,
        ledger,
        voucher,
        kind=effective_kind,
        is_closing=effective_closing,
    )
    if derived is not None:
        _, source, _ = derived
        return EvidenceEvaluation(
            ledger_id=ledger.id,
            voucher_id=voucher.id if voucher is not None else None,
            posting_date=effective_posting_date,
            kind=effective_kind,
            policy_start=start,
            policy_active=True,
            status="derived",
            evidence=evidence,
            derived=True,
            derived_from=source,
            message="派生凭证引用已入账证据链，不要求新附件",
        )

    requirements: list[RequirementResult] = []
    if voucher is not None:
        accounts = _voucher_accounts(session, voucher)
        object_ids = _voucher_object_ids(session, voucher)
        plan_ids = _voucher_plan_ids(session, voucher, object_ids)
        events = _event_rows(session, voucher)
        for event in events:
            requirements.extend(
                _collect_event_requirements(
                    session, evidence, event, voucher
                )
            )
        if not events:
            requirements.extend(
                _collect_direct_requirements(
                    session,
                    voucher,
                    evidence,
                    accounts=accounts,
                    object_ids=object_ids,
                    plan_ids=plan_ids,
                )
            )
        elif object_ids:
            # 事项路径下仍按台账对象补充资产一次性资料（例如资产采购）。
            asset = [
                session.get(LedgerObject, object_id)
                for object_id in object_ids
            ]
            if any(
                item is not None and item.object_type == "asset"
                for item in asset
            ):
                _add_requirement(
                    requirements,
                    "voucher:asset_support",
                    "资产合同/发票/分期账单",
                    _asset_support_ok(evidence, object_ids, plan_ids),
                )
    else:
        # 直接 post_voucher：服务层目前只传来附件 ID，没有分录/对象上下文，
        # 只能强制“至少一份用户附件”；业务矩阵由草稿/事项路径覆盖。
        _add_requirement(
            requirements,
            "voucher:attachment",
            "用户附件",
            bool(evidence),
        )

    missing = [item for item in requirements if not item.satisfied]
    if missing:
        labels = [
            item.label + (f"（{item.detail}）" if item.detail else "")
            for item in missing
        ]
        if evidence:
            status = "pending"
            message = "证据不完整：" + "；".join(labels)
        else:
            status = "none"
            message = (
                "该业务缺少用户提供的有效附件，不能正式过账；"
                "请先补充银行流水、合同、付款回单或账单"
                "；缺少：" + "；".join(labels)
            )
    else:
        status = "complete"
        message = "证据齐备"
    return EvidenceEvaluation(
        ledger_id=ledger.id,
        voucher_id=voucher.id if voucher is not None else None,
        posting_date=effective_posting_date,
        kind=effective_kind,
        policy_start=start,
        policy_active=True,
        status=status,
        evidence=evidence,
        requirements=requirements,
        missing=missing,
        derived=False,
        message=message,
    )


def check_posting_evidence(
    session: Session,
    ledger: Ledger,
    voucher: Voucher | None = None,
    *,
    posting_date: date | None = None,
    kind: str | None = None,
    is_closing: bool | None = None,
    extra_attachment_ids: Iterable[int] | None = None,
    entered_on: date | None = None,
) -> EvidenceEvaluation:
    """兼容实施计划的检查入口：返回评估结果，不抛缺证据异常。"""
    return evaluate_evidence(
        session,
        ledger,
        voucher,
        posting_date=posting_date,
        kind=kind,
        is_closing=is_closing,
        extra_attachment_ids=extra_attachment_ids,
        entered_on=entered_on,
    )


def assert_posting_evidence(
    session: Session,
    ledger: Ledger,
    voucher: Voucher | None,
    *,
    posting_date: date,
    kind: str,
    is_closing: bool = False,
    extra_attachment_ids: list[int] | None = None,
    entered_on: date | None = None,
) -> None:
    """正式过账门禁：缺证据/孤儿挂链/伪造派生链时抛 ``ValidationError``。"""
    evaluation = evaluate_evidence(
        session,
        ledger,
        voucher,
        posting_date=posting_date,
        kind=kind,
        is_closing=is_closing,
        extra_attachment_ids=extra_attachment_ids,
        entered_on=entered_on,
    )
    if not evaluation.policy_active:
        return
    assert_no_orphan_attachment_links(session, ledger.id)
    if evaluation.derived:
        return
    if evaluation.missing:
        raise ValidationError(evaluation.message)
