"""统一过账服务。

手工录入和批量导入都必须走这里（AGENTS.md：复用同一套凭证过账服务）。
一个业务动作在一个写事务内完成校验与写入，失败整笔回滚，不留半笔凭证。

校验顺序：账套 → 凭证类型与日期 → 期间开放 → 科目可记账 →
往来维度与科目匹配 → 借贷平衡 → 台账对象范围 → 幂等键。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..models import (
    Account,
    AttachmentLink,
    CashflowAllocation,
    EntryDimension,
    EntryLedgerObject,
    Ledger,
    LedgerObject,
    LedgerObjectAccount,
    Voucher,
    VoucherEntry,
)
from ..models.ledger import utcnow
from ..money import MAX_CENTS
from .dimensions import (
    counterparty_aux_type,
    ensure_item_for_ledger_object,
    entry_dimension_pairs,
    resolve_entry_dimension,
)
from .errors import ConflictError, NotFoundError, ValidationError
from .evidence_policy import assert_posting_evidence, policy_active
from .periods import require_open_period

POSTABLE_KINDS = ("opening", "opening_correction", "normal")
OPENING_ACCOUNT_TYPES = ("asset", "liability", "equity")


@dataclass(frozen=True)
class EntryDraft:
    """一待过账分录。金额为正整数分，借贷仅一方大于零。

    dimensions 是分录级维度，元素为 (type_code, item_code)。
    post_voucher 不再提供平铺的 dimensions 参数：维度必须跟随分录，
    这样同一凭证内不同分录可以挂不同项目/客户/供应商，同类型重复值
    由统一校验拒绝。
    """

    account_id: int
    debit_minor: int = 0
    credit_minor: int = 0
    memo: str | None = None
    object_code: str | None = None
    dimensions: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class _PreparedDimension:
    type_id: int
    item_id: int
    type_code: str
    item_code: str
    ledger_object_id: int | None


@dataclass(frozen=True)
class _PreparedLine:
    account: Account
    debit_minor: int
    credit_minor: int
    memo: str | None
    ledger_object: LedgerObject | None
    dimensions: tuple[_PreparedDimension, ...]


def post_voucher(
    session: Session,
    ledger_id: int,
    *,
    kind: str,
    posting_date: date,
    entries: list[EntryDraft],
    description: str | None = None,
    transaction_date: date | None = None,
    request_key: str | None = None,
    evidence_attachment_ids: list[int] | None = None,
    emergency: bool = False,
) -> Voucher:
    """记一张凭证。冲销请用 reverse_voucher()。

    维度只接受分录级 EntryDraft.dimensions；本函数不设平铺 dimensions
    参数，避免同一凭证两种口径。所有维度在同一写事务内校验并写入，
    失败整笔不落账。
    """
    if kind == "reversal":
        raise ValidationError("冲销凭证必须通过 reverse_voucher() 生成")
    if kind not in POSTABLE_KINDS:
        raise ValidationError(f"不支持的凭证类型：{kind}")
    ledger = session.get(Ledger, ledger_id)
    if ledger is None:
        raise NotFoundError("账套不存在")
    if request_key:
        existing = session.scalar(
            select(Voucher).where(
                Voucher.ledger_id == ledger_id,
                Voucher.request_key == request_key,
            )
        )
        if existing is not None:
            assert_request_key_payload(
                session,
                existing,
                ledger_id=ledger_id,
                kind=kind,
                posting_date=posting_date,
                entries=entries,
                evidence_attachment_ids=evidence_attachment_ids,
            )
            return existing
    if kind not in ("opening", "opening_correction") and policy_active(
        ledger, posting_date, date.today()
    ):
        touched = {
            account.code
            for account in session.scalars(
                select(Account).where(
                    Account.id.in_([entry.account_id for entry in entries])
                )
            )
        }
        sensitive = any(
            code.startswith(("2001", "2002"))
            or code in ("61020101", "12020301", "22010102")
            for code in touched
        )
        if sensitive and not emergency:
            raise ValidationError(
                "涉及房租/信用卡/白条/负债的凭证必须通过事项或草稿过账；"
                "应急手工凭证请显式标记 emergency=True"
            )
    assert_posting_evidence(
        session,
        ledger,
        None,
        posting_date=posting_date,
        kind=kind,
        extra_attachment_ids=evidence_attachment_ids,
        entered_on=date.today(),
    )
    voucher, created = _create(
        session,
        ledger_id,
        kind=kind,
        posting_date=posting_date,
        entries=entries,
        description=description,
        transaction_date=transaction_date,
        request_key=request_key,
        reversal_of_id=None,
        evidence_attachment_ids=evidence_attachment_ids,
    )
    if created:
        for attachment_id in evidence_attachment_ids or []:
            session.add(
                AttachmentLink(
                    attachment_id=attachment_id,
                    target_type="voucher",
                    target_id=voucher.id,
                    role="other",
                )
            )
        session.flush()
    return voucher


def assert_request_key_payload(
    session: Session,
    voucher: Voucher,
    *,
    ledger_id: int,
    kind: str,
    posting_date: date,
    entries: list[EntryDraft],
    evidence_attachment_ids: list[int] | None = None,
    label: str | None = None,
) -> None:
    """校验幂等键命中的凭证与本笔请求的载荷完全一致。

    载荷包括账套、凭证类型、记账日期、分录顺序/科目/借贷金额、分录维度
    （含 object_code 对应的项目维度与台账对象）、以及调用方显式传入的
    证据附件集合。一致时由调用方返回原凭证（幂等重试）；任何不一致抛
    ConflictError，绝不把旧凭证当作本笔业务结果返回。

    证据语义：只有调用方传入 evidence_attachment_ids（非 None）时才比对
    旧凭证直挂的证据；未传（None）时不因旧凭证有证据而报错，兼容只带
    幂等键的重试。label 仅用于错误信息前缀（例如“结算请求键已被…”）。
    """
    prefix = (
        f"{label}请求键已被另一笔业务占用"
        if label
        else "请求键已被另一笔业务占用"
    )

    def conflict(detail: str) -> ConflictError:
        return ConflictError(
            f"{prefix}（{detail}），请更换 request_key 或核对原凭证"
        )

    if voucher.status != "posted":
        raise conflict("命中的凭证不是已记账状态")
    if (
        voucher.ledger_id != ledger_id
        or voucher.kind != kind
        or voucher.posting_date != posting_date
    ):
        raise conflict("账套/凭证类型/记账日期不一致")

    actual_entries = sorted(voucher.entries, key=lambda item: item.line_no)
    if len(actual_entries) != len(entries):
        raise conflict("分录数量不一致")

    entry_ids = [entry.id for entry in actual_entries]
    actual_dimensions = entry_dimension_pairs(
        session, ledger_id, entry_ids, allow_inactive=True
    )
    actual_objects = {
        entry_id: code
        for entry_id, code in session.execute(
            select(EntryLedgerObject.entry_id, LedgerObject.code)
            .join(LedgerObject, LedgerObject.id == EntryLedgerObject.object_id)
            .where(EntryLedgerObject.entry_id.in_(entry_ids))
        ).all()
    }

    for index, (actual, expected) in enumerate(
        zip(actual_entries, entries), start=1
    ):
        if actual.account_id != expected.account_id:
            raise conflict(f"第 {index} 行科目不一致")
        if (
            actual.debit_minor != expected.debit_minor
            or actual.credit_minor != expected.credit_minor
        ):
            raise conflict(f"第 {index} 行借贷金额不一致")
        object_code = (expected.object_code or "").strip() or None
        if actual_objects.get(actual.id) != object_code:
            raise conflict(f"第 {index} 行台账对象不一致")
        try:
            expected_dimensions = list(_request_key_dimensions(expected))
        except ValueError as exc:
            raise conflict(f"第 {index} 行维度不一致") from exc
        if object_code is not None and not any(
            type_code == "project" for type_code, _ in expected_dimensions
        ):
            # post_voucher 会把 object_code 自动落成 project 维度（编码=对象编码）。
            expected_dimensions.append(("project", object_code))
        actual_dims = tuple(sorted(actual_dimensions.get(actual.id, ())))
        if actual_dims != tuple(sorted(expected_dimensions)):
            raise conflict(f"第 {index} 行维度不一致")

    if evidence_attachment_ids is not None:
        requested = set(evidence_attachment_ids)
        attached = set(
            session.scalars(
                select(AttachmentLink.attachment_id).where(
                    AttachmentLink.target_type == "voucher",
                    AttachmentLink.target_id == voucher.id,
                )
            )
        )
        if requested != attached:
            raise conflict("证据附件不一致")


def _request_key_dimensions(entry: EntryDraft) -> tuple[tuple[str, str], ...]:
    """把请求分录的维度规范成可比较的 (type_code, item_code) 集合。"""
    raw = entry.dimensions
    if raw is None:
        pairs: list = []
    elif isinstance(raw, (str, bytes)):
        raise ValueError("维度必须是（类型编码，维度项编码）组合")
    else:
        try:
            pairs = list(raw)
        except TypeError as exc:
            raise ValueError("维度必须是（类型编码，维度项编码）组合") from exc
    normalised: list[tuple[str, str]] = []
    for pair in pairs:
        if not isinstance(pair, (tuple, list)) or len(pair) != 2:
            raise ValueError("维度必须是（类型编码，维度项编码）组合")
        type_code, item_code = pair
        if not isinstance(type_code, str) or not isinstance(item_code, str):
            raise ValueError("维度必须是（类型编码，维度项编码）组合")
        type_code = type_code.strip()
        item_code = item_code.strip()
        if not type_code or not item_code:
            raise ValueError("维度必须是（类型编码，维度项编码）组合")
        normalised.append((type_code, item_code))
    return tuple(sorted(normalised))


def reverse_voucher(
    session: Session,
    ledger_id: int,
    voucher_id: int,
    *,
    posting_date: date | None = None,
    reason: str | None = None,
) -> Voucher:
    """按原分录反向全额冲销，保留原凭证与台账对象关联。"""
    original = session.get(Voucher, voucher_id)
    if original is None or original.ledger_id != ledger_id:
        raise NotFoundError("凭证不存在")
    if original.status != "posted":
        raise ValidationError("只能冲销已记账凭证")
    if original.kind == "reversal":
        raise ValidationError("冲销凭证不能再被冲销")
    if original.is_closing:
        raise ValidationError("结转凭证不能冲销；请在开放期间做更正或调整")
    if original.kind in ("opening", "opening_correction"):
        raise ValidationError(
            "期初凭证不做冲销；如需更正请另记期初更正凭证（opening_correction）"
        )
    existing = session.scalar(
        select(Voucher).where(
            Voucher.reversal_of_id == original.id, Voucher.status == "posted"
        )
    )
    if existing is not None:
        raise ConflictError(f"该凭证已被冲销：{existing.number}")

    # A03：冲销日不得早于原凭证记账日（时间倒置会让利润表提前出现反冲），
    # 早于原凭证直接拒绝且不落任何凭证；通过下限后再由 _create 校验可过账期间。
    reversal_date = posting_date or date.today()
    if not isinstance(reversal_date, date) or isinstance(reversal_date, datetime):
        raise ValidationError("冲销日期必须是日期")
    if reversal_date < original.posting_date:
        raise ValidationError(
            f"冲销日期 {reversal_date} 不能早于原凭证记账日 "
            f"{original.posting_date}"
        )

    entry_ids = [entry.id for entry in original.entries]
    dimension_pairs = entry_dimension_pairs(
        session, ledger_id, entry_ids, allow_inactive=True
    )
    object_links = {
        entry_id: (object_id, code, object_ledger_id)
        for entry_id, object_id, code, object_ledger_id in session.execute(
            select(
                EntryLedgerObject.entry_id,
                EntryLedgerObject.object_id,
                LedgerObject.code,
                LedgerObject.ledger_id,
            )
            .join(LedgerObject, LedgerObject.id == EntryLedgerObject.object_id)
            .where(EntryLedgerObject.entry_id.in_(entry_ids))
        )
    }

    entries: list[EntryDraft] = []
    for entry in original.entries:
        pairs = dimension_pairs.get(entry.id, ())
        link = object_links.get(entry.id)
        object_code: str | None = None
        if link is not None:
            object_id, object_code, object_ledger_id = link
            if object_ledger_id != ledger_id:
                raise ValidationError("分录关联的台账对象不属于本账套")
            project_pair = next(
                (pair for pair in pairs if pair[0] == "project"), None
            )
            if project_pair is not None:
                _, project_item = resolve_entry_dimension(
                    session,
                    ledger_id,
                    project_pair[0],
                    project_pair[1],
                    allow_inactive=True,
                )
                if project_item.ledger_object_id != object_id:
                    raise ValidationError(
                        f"分录的台账对象 {object_code} 与项目维度不一致，"
                        "不能冲销"
                    )
        entries.append(
            EntryDraft(
                account_id=entry.account_id,
                debit_minor=entry.credit_minor,
                credit_minor=entry.debit_minor,
                memo=f"冲销第 {entry.line_no} 行",
                object_code=object_code,
                dimensions=pairs,
            )
        )
    reversal, _ = _create(
        session,
        ledger_id,
        kind="reversal",
        posting_date=reversal_date,
        entries=entries,
        description=reason or f"冲销凭证 {original.number}",
        transaction_date=None,
        request_key=None,
        reversal_of_id=original.id,
        allow_inactive_dimensions=True,
        allow_inactive_objects=True,
    )
    # 现金流分类一并反向复制（原分类反转，金额取负）
    _copy_cashflow_allocations(session, original, reversal)
    session.flush()
    return reversal


def _copy_cashflow_allocations(
    session: Session, original: Voucher, reversal: Voucher
) -> None:
    reversal_entries = {entry.line_no: entry for entry in reversal.entries}
    for entry in original.entries:
        target = reversal_entries.get(entry.line_no)
        if target is None:
            continue
        allocations = list(
            session.scalars(
                select(CashflowAllocation).where(
                    CashflowAllocation.entry_id == entry.id
                )
            )
        )
        for allocation in allocations:
            session.add(
                CashflowAllocation(
                    entry_id=target.id,
                    item_id=allocation.item_id,
                    signed_minor=-allocation.signed_minor,
                )
            )


def _create(
    session: Session,
    ledger_id: int,
    *,
    kind: str,
    posting_date: date,
    entries: list[EntryDraft],
    description: str | None,
    transaction_date: date | None,
    request_key: str | None,
    reversal_of_id: int | None,
    allow_inactive_dimensions: bool = False,
    allow_inactive_objects: bool = False,
    evidence_attachment_ids: list[int] | None = None,
) -> tuple[Voucher, bool]:
    """写入凭证；命中幂等键时返回 (原凭证, False)，否则返回 (新凭证, True)。"""
    ledger = session.get(Ledger, ledger_id)
    if ledger is None:
        raise NotFoundError("账套不存在")
    _validate_dates(ledger, kind, posting_date, transaction_date, description)
    if request_key:
        existing = _find_by_request_key(session, ledger.id, request_key)
        if existing is not None:
            assert_request_key_payload(
                session,
                existing,
                ledger_id=ledger.id,
                kind=kind,
                posting_date=posting_date,
                entries=entries,
                evidence_attachment_ids=evidence_attachment_ids,
            )
            return existing, False
    if kind in ("opening", "opening_correction") and _opening_posted(session, ledger.id):
        if kind == "opening":
            raise ConflictError("已存在已记账的期初凭证；更正请使用期初更正")
    period = require_open_period(session, ledger.id, posting_date)
    lines = _prepare_lines(
        session,
        ledger,
        kind,
        entries,
        allow_inactive_dimensions=allow_inactive_dimensions,
        allow_inactive_objects=allow_inactive_objects,
    )

    voucher = Voucher(
        ledger_id=ledger.id,
        period_id=period.id,
        kind=kind,
        posting_date=posting_date,
        transaction_date=transaction_date,
        status="posted",
        description=description,
        reversal_of_id=reversal_of_id,
        request_key=request_key,
        posted_at=utcnow(),
    )
    try:
        with session.begin_nested():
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
            voucher.number = f"{posting_date:%Y%m}-{voucher.id:05d}"
            session.flush()
    except IntegrityError as exc:
        # 并发同键提交：另一个事务先写入并提交，这里必须结束当前读快照，
        # 才能看到对方已提交的凭证（WAL 下旧快照读不到新行）。
        if request_key:
            session.rollback()
            existing = _find_by_request_key(session, ledger.id, request_key)
            if existing is not None:
                assert_request_key_payload(
                    session,
                    existing,
                    ledger_id=ledger.id,
                    kind=kind,
                    posting_date=posting_date,
                    entries=entries,
                    evidence_attachment_ids=evidence_attachment_ids,
                )
                return existing, False
        elif reversal_of_id is not None:
            session.rollback()
            rival = session.scalar(
                select(Voucher).where(
                    Voucher.reversal_of_id == reversal_of_id,
                    Voucher.status == "posted",
                )
            )
            if rival is not None:
                raise ConflictError(f"该凭证已被冲销：{rival.number}") from exc
        raise ConflictError("凭证写入冲突：可能已存在期初或重复冲销，请刷新后重试") from exc
    return voucher, True


def _validate_dates(
    ledger: Ledger,
    kind: str,
    posting_date: date,
    transaction_date: date | None,
    description: str | None,
) -> None:
    if not isinstance(posting_date, date) or isinstance(posting_date, datetime):
        raise ValidationError("记账日期必须是日期")
    if posting_date < ledger.opening_date:
        raise ValidationError("记账日期不能早于建账日")
    if transaction_date is not None and (
        not isinstance(transaction_date, date)
        or isinstance(transaction_date, datetime)
    ):
        raise ValidationError("业务日期必须是日期")
    if kind in ("opening", "opening_correction"):
        if posting_date != ledger.opening_date:
            raise ValidationError("期初凭证只能记在建账日")
        if kind == "opening_correction" and not (description or "").strip():
            raise ValidationError("期初更正必须填写说明")
    if kind == "reversal" and not (description or "").strip():
        raise ValidationError("冲销凭证必须填写原因")


def _prepare_lines(
    session: Session,
    ledger: Ledger,
    kind: str,
    entries: list[EntryDraft],
    *,
    allow_inactive_dimensions: bool = False,
    allow_inactive_objects: bool = False,
) -> list[_PreparedLine]:
    """校验分录并生成待写入行（手工录入、草稿、冲销共用）。

    往来辅助核算（模式 B）硬校验：

    - customer 维度只能挂在客户往来科目（一级 1201 应收账款 / 2204 预收账款）；
    - supplier 维度只能挂在供应商往来科目（一级 1202 预付账款 / 2201 应付账款）；
    - 同一行同时挂客户与供应商维度直接拒绝；
    - 挂错科目（客户挂应付、供应商挂应收、往来维度挂银行/费用等）整笔拒绝；
    - project 及其他自定义维度不受影响。

    暂不强制“往来科目行必须有对象”：房租、期初等历史路径先兼容。
    TODO(模式 B 后续): 对 1201/1202/2201/2204 的每一行要求且仅要求一个
    对应往来维度；存量凭证先冲销/更正，再开启强制门禁。
    """
    if len(entries) < 2:
        raise ValidationError("凭证至少需要两条分录")
    lines: list[_PreparedLine] = []
    debit_total = 0
    credit_total = 0
    for index, entry in enumerate(entries, start=1):
        debit = _amount(entry.debit_minor, f"第 {index} 行借方")
        credit = _amount(entry.credit_minor, f"第 {index} 行贷方")
        if (debit > 0) == (credit > 0):
            raise ValidationError(f"第 {index} 行必须且只能借记或贷记一方")
        account = session.get(Account, entry.account_id)
        if account is None or account.ledger_id != ledger.id:
            raise ValidationError(f"第 {index} 行科目不属于本账套")
        if not account.is_leaf:
            raise ValidationError(
                f"第 {index} 行科目 {account.code} {account.name} 是汇总科目，不能直接记账"
            )
        if not account.is_active:
            raise ValidationError(
                f"第 {index} 行科目 {account.code} {account.name} 未启用，不能记账"
            )
        if kind in ("opening", "opening_correction") and account.type not in (
            OPENING_ACCOUNT_TYPES
        ):
            raise ValidationError(
                f"期初凭证只能使用资产、负债和净资产科目：{account.code}"
            )

        prepared: list[_PreparedDimension] = []
        for type_code, item_code in _normalise_dimensions(
            entry.dimensions, index
        ):
            dimension_type, item = resolve_entry_dimension(
                session,
                ledger.id,
                type_code,
                item_code,
                allow_inactive=allow_inactive_dimensions,
            )
            if item.ledger_object_id is not None:
                if type_code != "project":
                    raise ValidationError(
                        f"第 {index} 行只有项目维度可以关联台账对象：{item_code}"
                    )
                bound = _require_object_by_id(
                    session,
                    ledger,
                    item.ledger_object_id,
                    allow_inactive=allow_inactive_objects,
                )
                _assert_object_account(session, account, bound)
            prepared.append(
                _PreparedDimension(
                    type_id=dimension_type.id,
                    item_id=item.id,
                    type_code=type_code,
                    item_code=item_code,
                    ledger_object_id=item.ledger_object_id,
                )
            )

        _assert_counterparty_dimensions(account, prepared, index)

        ledger_object = _resolve_object(
            session,
            ledger,
            account,
            entry.object_code,
            allow_inactive=allow_inactive_objects,
        )
        explicit_project = next(
            (
                dimension
                for dimension in prepared
                if dimension.type_code == "project"
            ),
            None,
        )
        if ledger_object is not None:
            if explicit_project is not None:
                if explicit_project.ledger_object_id != ledger_object.id:
                    raise ValidationError(
                        f"第 {index} 行的台账对象 {ledger_object.code} "
                        "与项目维度不一致"
                    )
            else:
                item = ensure_item_for_ledger_object(
                    session, ledger.id, ledger_object, sync_state=False
                )
                if not item.active and not allow_inactive_objects:
                    raise ValidationError(
                        f"第 {index} 行维度项已停用：{item.code}"
                    )
                prepared.append(
                    _PreparedDimension(
                        type_id=item.type_id,
                        item_id=item.id,
                        type_code="project",
                        item_code=item.code,
                        ledger_object_id=item.ledger_object_id,
                    )
                )
        elif (
            explicit_project is not None
            and explicit_project.ledger_object_id is not None
        ):
            ledger_object = _require_object_by_id(
                session,
                ledger,
                explicit_project.ledger_object_id,
                allow_inactive=allow_inactive_objects,
            )

        lines.append(
            _PreparedLine(
                account=account,
                debit_minor=debit,
                credit_minor=credit,
                memo=entry.memo,
                ledger_object=ledger_object,
                dimensions=tuple(prepared),
            )
        )
        debit_total += debit
        credit_total += credit
    if debit_total != credit_total:
        raise ValidationError(
            f"借贷不平：借方 {debit_total} 分，贷方 {credit_total} 分"
        )
    if debit_total <= 0:
        raise ValidationError("凭证金额必须大于零")
    return lines


COUNTERPARTY_DIMENSION_LABELS = {
    "customer": ("客户", "1201/2204 应收账款/预收账款"),
    "supplier": ("供应商", "1202/2201 预付账款/应付账款"),
}


def _assert_counterparty_dimensions(
    account: Account,
    dimensions: list[_PreparedDimension],
    index: int,
) -> None:
    """模式 B：客户/供应商维度必须与往来科目一一对应。

    客户维度只能挂 1201/2204，供应商维度只能挂 1202/2201；同一分录
    不得同时出现两者；银行、费用等非往来科目不得挂客户/供应商。
    project 及自定义维度不在这里限制。
    """
    type_codes = {
        dimension.type_code
        for dimension in dimensions
        if dimension.type_code in COUNTERPARTY_DIMENSION_LABELS
    }
    if not type_codes:
        return
    if len(type_codes) > 1:
        raise ValidationError(
            f"第 {index} 行不能同时挂客户和供应商维度"
        )
    type_code = next(iter(type_codes))
    label, allowed = COUNTERPARTY_DIMENSION_LABELS[type_code]
    aux_type = counterparty_aux_type(account)
    if aux_type == type_code:
        return
    if aux_type is None:
        raise ValidationError(
            f"第 {index} 行{label}维度只能挂{allowed}科目，"
            f"当前科目 {account.code} {account.name} 不是往来科目"
        )
    other_label, _ = COUNTERPARTY_DIMENSION_LABELS[aux_type]
    raise ValidationError(
        f"第 {index} 行{label}维度只能挂{allowed}科目，"
        f"当前科目 {account.code} {account.name} 是{other_label}往来科目"
    )


def _normalise_dimensions(
    dimensions: tuple[tuple[str, str], ...] | None, index: int
) -> tuple[tuple[str, str], ...]:
    if dimensions is None:
        return ()
    if isinstance(dimensions, (str, bytes)):
        raise ValidationError(
            f"第 {index} 行的维度必须由（类型编码，维度项编码）组成"
        )
    try:
        pairs = list(dimensions)
    except TypeError as exc:
        raise ValidationError(
            f"第 {index} 行的维度必须由（类型编码，维度项编码）组成"
        ) from exc
    seen: set[str] = set()
    normalised: list[tuple[str, str]] = []
    for pair in pairs:
        if (
            not isinstance(pair, (tuple, list))
            or len(pair) != 2
            or not all(isinstance(part, str) for part in pair)
        ):
            raise ValidationError(
                f"第 {index} 行的维度必须由（类型编码，维度项编码）组成"
            )
        type_code = pair[0].strip()
        item_code = pair[1].strip()
        if not type_code or not item_code:
            raise ValidationError(
                f"第 {index} 行的维度必须由（类型编码，维度项编码）组成"
            )
        if type_code in seen:
            raise ValidationError(
                f"同一分录同一维度只能有一个值：{type_code}"
            )
        seen.add(type_code)
        normalised.append((type_code, item_code))
    return tuple(normalised)


def _write_line_links(
    session: Session, entry: VoucherEntry, line: _PreparedLine
) -> None:
    for dimension in line.dimensions:
        session.add(
            EntryDimension(
                entry_id=entry.id,
                type_id=dimension.type_id,
                item_id=dimension.item_id,
            )
        )
    if line.ledger_object is not None:
        session.add(
            EntryLedgerObject(
                entry_id=entry.id, object_id=line.ledger_object.id
            )
        )


def _amount(value: int, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValidationError(f"{field}必须是整数分")
    if value < 0:
        raise ValidationError(f"{field}不能为负数")
    if value > MAX_CENTS:
        raise ValidationError(f"{field}超出允许范围")
    return value


def _resolve_object(
    session: Session,
    ledger: Ledger,
    account: Account,
    code: str | None,
    *,
    allow_inactive: bool = False,
) -> LedgerObject | None:
    if not code:
        return None
    ledger_object = session.scalar(
        select(LedgerObject).where(
            LedgerObject.ledger_id == ledger.id, LedgerObject.code == code
        )
    )
    if ledger_object is None:
        raise ValidationError(f"台账对象不存在：{code}")
    if not ledger_object.is_active and not allow_inactive:
        raise ValidationError(f"台账对象已停用：{code}")
    _assert_object_account(session, account, ledger_object)
    return ledger_object


def _require_object_by_id(
    session: Session,
    ledger: Ledger,
    object_id: int,
    *,
    allow_inactive: bool = False,
) -> LedgerObject:
    ledger_object = session.get(LedgerObject, object_id)
    if ledger_object is None:
        raise ValidationError(f"台账对象不存在：{object_id}")
    if ledger_object.ledger_id != ledger.id:
        raise ValidationError("台账对象不属于本账套")
    if not ledger_object.is_active and not allow_inactive:
        raise ValidationError(f"台账对象已停用：{ledger_object.code}")
    return ledger_object


def _assert_object_account(
    session: Session, account: Account, ledger_object: LedgerObject
) -> None:
    allowed = session.scalar(
        select(LedgerObjectAccount.id).where(
            LedgerObjectAccount.object_id == ledger_object.id,
            LedgerObjectAccount.account_id == account.id,
        )
    )
    if allowed is None:
        raise ValidationError(
            f"科目 {account.code} 不在台账对象 {ledger_object.code} 的允许范围内"
        )


def _opening_posted(session: Session, ledger_id: int) -> bool:
    return (
        session.scalar(
            select(Voucher.id).where(
                Voucher.ledger_id == ledger_id,
                Voucher.kind == "opening",
                Voucher.status == "posted",
            )
        )
        is not None
    )


def _find_by_request_key(
    session: Session, ledger_id: int, request_key: str
) -> Voucher | None:
    return session.scalar(
        select(Voucher).where(
            Voucher.ledger_id == ledger_id, Voucher.request_key == request_key
        )
    )
