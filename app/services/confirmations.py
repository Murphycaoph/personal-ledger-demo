"""草稿确认与确认过账。

确认绑定草稿的完整指纹：账套、凭证、记账日、业务日、类型、结转标志、摘要、
分录、台账对象 ID/编码、事项、证据（附件 ID + SHA + role + target）和来源流水。
任一字段变化都会使既有确认失效，必须重新确认。

建议（本批不改模型/迁移）：给 ``voucher_confirmations`` 增加部分唯一索引
``(voucher_id, draft_hash) WHERE status = 'confirmed'``，把“同一草稿同一指纹
最多一条有效确认”从代码约束升级为数据库约束。迁移落地前，本模块在写入新
确认前显式把旧的 ``confirmed`` 记录标为 ``revoked``，并在重放时复用已有确认。
"""

from __future__ import annotations

import hashlib
import json

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import (
    Attachment,
    AttachmentLink,
    DimensionItem,
    DimensionType,
    EntryDimension,
    EntryLedgerObject,
    EntrySource,
    EventVoucher,
    Ledger,
    LedgerObject,
    Voucher,
    VoucherConfirmation,
    VoucherEntry,
)
from ..models.ledger import utcnow
from .drafts import post_draft, post_drafts
from .errors import NotFoundError, ValidationError
from .evidence_policy import assert_posting_evidence, evidence_attachment_ids


def draft_hash(session: Session, voucher: Voucher) -> str:
    """计算草稿/凭证的完整确认指纹。

    指纹覆盖确认后会影响会计事实的全部字段；证据细节同时带 SHA、role 和
    target，任何附件内容、角色或挂链变化都会导致哈希变化。
    """
    evidence_ids = sorted(evidence_attachment_ids(session, voucher))
    source_ids = sorted(
        set(
            session.scalars(
                select(EntrySource.raw_transaction_id)
                .join(VoucherEntry, VoucherEntry.id == EntrySource.entry_id)
                .where(VoucherEntry.voucher_id == voucher.id)
            )
        )
    )
    event_ids = sorted(
        set(
            session.scalars(
                select(EventVoucher.event_id).where(
                    EventVoucher.voucher_id == voucher.id
                )
            )
        )
    )
    # 一条分录最多挂一个台账对象；同时取 ID 与稳定编码，改对象即改指纹。
    object_by_entry = {
        entry_id: {"object_id": object_id, "object_code": code}
        for entry_id, object_id, code in session.execute(
            select(
                EntryLedgerObject.entry_id,
                EntryLedgerObject.object_id,
                LedgerObject.code,
            )
            .join(LedgerObject, LedgerObject.id == EntryLedgerObject.object_id)
            .join(VoucherEntry, VoucherEntry.id == EntryLedgerObject.entry_id)
            .where(VoucherEntry.voucher_id == voucher.id)
        )
    }
    # 维度按 type_code 稳定排序；item_code 发放后不可改，足以代表归属。
    dimensions_by_entry: dict[int, list[list[str]]] = {}
    for entry_id, type_code, item_code in session.execute(
        select(EntryDimension.entry_id, DimensionType.code, DimensionItem.code)
        .join(DimensionType, DimensionType.id == EntryDimension.type_id)
        .join(DimensionItem, DimensionItem.id == EntryDimension.item_id)
        .join(VoucherEntry, VoucherEntry.id == EntryDimension.entry_id)
        .where(VoucherEntry.voucher_id == voucher.id)
    ):
        dimensions_by_entry.setdefault(entry_id, []).append(
            [type_code, item_code]
        )
    for dimension_values in dimensions_by_entry.values():
        dimension_values.sort()

    links_by_attachment: dict[int, list[tuple[str, str, int]]] = {}
    attachment_sha: dict[int, str] = {}
    if evidence_ids:
        for attachment_id, sha256 in session.execute(
            select(Attachment.id, Attachment.sha256).where(
                Attachment.id.in_(evidence_ids)
            )
        ):
            attachment_sha[attachment_id] = sha256
        for attachment_id, role, target_type, target_id in session.execute(
            select(
                AttachmentLink.attachment_id,
                AttachmentLink.role,
                AttachmentLink.target_type,
                AttachmentLink.target_id,
            )
            .where(AttachmentLink.attachment_id.in_(evidence_ids))
            .order_by(
                AttachmentLink.attachment_id,
                AttachmentLink.target_type,
                AttachmentLink.target_id,
                AttachmentLink.role,
            )
        ):
            links_by_attachment.setdefault(attachment_id, []).append(
                (role, target_type, target_id)
            )

    evidence_details: list[dict] = []
    for attachment_id in evidence_ids:
        links = links_by_attachment.get(attachment_id)
        if not links:
            # 证据集合里的附件若没有 AttachmentLink（例如原始流水证据），
            # 至少把 SHA 纳入指纹；role/target 缺失也作为指纹的一部分。
            evidence_details.append(
                {
                    "attachment_id": attachment_id,
                    "sha256": attachment_sha.get(attachment_id),
                    "role": None,
                    "target_type": None,
                    "target_id": None,
                }
            )
            continue
        for role, target_type, target_id in links:
            evidence_details.append(
                {
                    "attachment_id": attachment_id,
                    "sha256": attachment_sha.get(attachment_id),
                    "role": role,
                    "target_type": target_type,
                    "target_id": target_id,
                }
            )

    payload = {
        "ledger_id": voucher.ledger_id,
        "voucher_id": voucher.id,
        "posting_date": voucher.posting_date.isoformat(),
        "transaction_date": voucher.transaction_date.isoformat()
        if voucher.transaction_date
        else None,
        "kind": voucher.kind,
        "is_closing": bool(voucher.is_closing),
        "description": voucher.description or "",
        "entries": [
            {
                "line_no": entry.line_no,
                "account_id": entry.account_id,
                "debit": entry.debit_minor,
                "credit": entry.credit_minor,
                "memo": entry.memo or "",
                "object_id": object_by_entry.get(entry.id, {}).get("object_id"),
                "object_code": object_by_entry.get(entry.id, {}).get("object_code"),
                "dimensions": dimensions_by_entry.get(entry.id, []),
            }
            for entry in sorted(voucher.entries, key=lambda item: item.line_no)
        ],
        "evidence_ids": evidence_ids,
        "evidence_details": evidence_details,
        "source_raw_ids": source_ids,
        "event_ids": event_ids,
    }
    return hashlib.sha256(
        json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()


def _confirmed_for_hash(
    session: Session, voucher_id: int, digest: str
) -> VoucherConfirmation | None:
    return session.scalar(
        select(VoucherConfirmation)
        .where(
            VoucherConfirmation.voucher_id == voucher_id,
            VoucherConfirmation.draft_hash == digest,
            VoucherConfirmation.status == "confirmed",
        )
        .order_by(VoucherConfirmation.id.desc())
    )


def _latest_consumed(
    session: Session, voucher_id: int
) -> VoucherConfirmation | None:
    return session.scalar(
        select(VoucherConfirmation)
        .where(
            VoucherConfirmation.voucher_id == voucher_id,
            VoucherConfirmation.status == "consumed",
        )
        .order_by(VoucherConfirmation.id.desc())
    )


def _revoke_confirmed(session: Session, voucher_id: int) -> int:
    """把同一凭证上仍有效的旧确认标为 revoked；返回撤销条数。"""
    rows = list(
        session.scalars(
            select(VoucherConfirmation).where(
                VoucherConfirmation.voucher_id == voucher_id,
                VoucherConfirmation.status == "confirmed",
            )
        )
    )
    for row in rows:
        row.status = "revoked"
    if rows:
        # 先落旧确认的撤销，未来加部分唯一索引时也不会与新确认插入相撞。
        session.flush()
    return len(rows)


def _consume(confirmation: VoucherConfirmation, voucher: Voucher) -> None:
    """消费确认；消费时间必须等于凭证过账时间。"""
    confirmation.status = "consumed"
    confirmation.consumed_at = voucher.posted_at or utcnow()


def confirm_draft(
    session: Session,
    ledger_id: int,
    voucher_id: int,
    *,
    actor: str = "agent",
    session_ref: str | None = None,
    text: str | None = None,
    expected_hash: str | None = None,
) -> VoucherConfirmation:
    """确认一张草稿；同一指纹重复确认返回原确认（幂等）。

    已过账草稿视为已消费：返回原消费确认，供 confirm-batch/post-batch 重放。
    草稿内容变化后再次确认会生成新确认，并把旧的 confirmed 标为 revoked。
    """
    voucher = session.get(Voucher, voucher_id)
    if voucher is None or voucher.ledger_id != ledger_id:
        raise NotFoundError("草稿不存在")
    if voucher.status == "posted":
        consumed = _latest_consumed(session, voucher.id)
        if consumed is not None:
            return consumed
        raise ValidationError("草稿已过账，但没有可重放的已消费确认")
    if voucher.status != "draft":
        raise ValidationError("只有草稿可以确认")

    digest = draft_hash(session, voucher)
    if expected_hash is not None and digest != expected_hash:
        raise ValidationError("草稿在预览后发生变化，请重新查看并确认")
    existing = _confirmed_for_hash(session, voucher.id, digest)
    if existing is not None:
        return existing

    _revoke_confirmed(session, voucher.id)
    confirmation = VoucherConfirmation(
        ledger_id=ledger_id,
        voucher_id=voucher.id,
        draft_hash=digest,
        actor=actor,
        session_ref=session_ref,
        confirmation_text=text,
        status="confirmed",
    )
    session.add(confirmation)
    session.flush()
    return confirmation


def post_with_confirmation(
    session: Session,
    ledger_id: int,
    voucher_id: int,
    confirmation_id: int,
) -> Voucher:
    """凭确认过账；已消费重试返回原凭证，不重复入账。"""
    confirmation = session.get(VoucherConfirmation, confirmation_id)
    if confirmation is None or confirmation.ledger_id != ledger_id:
        raise NotFoundError("确认记录不存在")
    voucher = session.get(Voucher, voucher_id)
    if voucher is None or voucher.ledger_id != ledger_id:
        raise NotFoundError("草稿不存在")
    if confirmation.voucher_id != voucher.id:
        raise ValidationError("确认记录与草稿不匹配")

    if confirmation.status == "consumed":
        if voucher.status != "posted":
            raise ValidationError("确认记录已消费，但草稿尚未过账，数据不一致")
        _consume(confirmation, voucher)
        session.flush()
        return voucher
    if confirmation.status == "revoked":
        raise ValidationError("确认记录已失效")
    if confirmation.status != "confirmed":
        raise ValidationError(f"确认记录状态异常：{confirmation.status}")

    current = draft_hash(session, voucher)
    if current != confirmation.draft_hash:
        raise ValidationError("草稿在确认后发生变化，请重新确认")

    if voucher.status == "posted":
        # 过账已发生但确认未消费（中断/并行路径）：核验指纹后补记消费并返回原凭证。
        _consume(confirmation, voucher)
        session.flush()
        return voucher
    if voucher.status != "draft":
        raise ValidationError("只有草稿可以确认过账")

    posted = post_draft(session, voucher.id)
    _consume(confirmation, posted)
    session.flush()
    return posted


def confirm_drafts(
    session: Session,
    ledger_id: int,
    voucher_ids: list[int],
    *,
    actor: str = "agent",
    session_ref: str | None = None,
    text: str | None = None,
    expected_hashes: list[str] | None = None,
) -> list[VoucherConfirmation]:
    """批量确认；先全量校验，再逐张确认。已过账草稿返回原消费确认。"""
    if not voucher_ids:
        raise ValidationError("没有选择草稿")
    if len(set(voucher_ids)) != len(voucher_ids):
        raise ValidationError("同一草稿不能重复确认")
    if expected_hashes is not None and len(expected_hashes) != len(voucher_ids):
        raise ValidationError("草稿哈希数量与草稿数量不一致")

    # 全量预检：任何一张不合格都不进入写确认阶段。
    for index, voucher_id in enumerate(voucher_ids):
        voucher = session.get(Voucher, voucher_id)
        if voucher is None or voucher.ledger_id != ledger_id:
            raise NotFoundError(f"草稿不存在：{voucher_id}")
        if voucher.status == "posted":
            if _latest_consumed(session, voucher.id) is None:
                raise ValidationError(
                    f"草稿 {voucher_id} 已过账，但没有可重放的已消费确认"
                )
        elif voucher.status != "draft":
            raise ValidationError("批量确认只能处理草稿")
        if (
            expected_hashes is not None
            and voucher.status == "draft"
            and draft_hash(session, voucher) != expected_hashes[index]
        ):
            raise ValidationError(
                f"草稿 {voucher_id} 在预览后发生变化，请重新查看并确认"
            )

    return [
        confirm_draft(
            session,
            ledger_id,
            voucher_id,
            actor=actor,
            session_ref=session_ref,
            text=text,
            expected_hash=(
                expected_hashes[index]
                if expected_hashes is not None
                else None
            ),
        )
        for index, voucher_id in enumerate(voucher_ids)
    ]


def _load_pair(
    session: Session,
    ledger_id: int,
    draft_id: int,
    confirmation_id: int,
) -> tuple[Voucher, VoucherConfirmation]:
    confirmation = session.get(VoucherConfirmation, confirmation_id)
    if confirmation is None or confirmation.ledger_id != ledger_id:
        raise NotFoundError(f"确认记录不存在：{confirmation_id}")
    voucher = session.get(Voucher, draft_id)
    if voucher is None or voucher.ledger_id != ledger_id:
        raise NotFoundError(f"草稿不存在：{draft_id}")
    if confirmation.voucher_id != voucher.id:
        raise ValidationError(
            f"确认记录 {confirmation_id} 与草稿 {draft_id} 不匹配"
        )
    return voucher, confirmation


def post_batch_with_confirmations(
    session: Session,
    ledger_id: int,
    pairs: list[tuple[int, int]],
) -> list[Voucher]:
    """批量正式过账：先全量校验，再整批过账；任一失败整批回滚。

    - 空列表、重复草稿、错配、失效确认都有明确错误；
    - 混合「已过账/待过账」时已过账项返回原凭证；
    - 待过账项在同一事务内过账，失败时整批回滚；
    - ``consumed_at`` 取对应凭证的 ``posted_at``。
    """
    if not pairs:
        raise ValidationError("没有选择草稿")
    draft_ids = [draft_id for draft_id, _ in pairs]
    if len(set(draft_ids)) != len(draft_ids):
        raise ValidationError("同一草稿不能重复过账")

    ledger = session.get(Ledger, ledger_id)
    if ledger is None:
        raise NotFoundError("账套不存在")

    # 第一轮：只读校验，不做任何状态变更。
    review: list[tuple[Voucher, VoucherConfirmation, str]] = []
    for draft_id, confirmation_id in pairs:
        voucher, confirmation = _load_pair(
            session, ledger_id, draft_id, confirmation_id
        )
        if confirmation.status == "consumed":
            if voucher.status != "posted":
                raise ValidationError(
                    f"确认记录 {confirmation_id} 已消费，但草稿 {draft_id} 未过账"
                )
            review.append((voucher, confirmation, "posted"))
            continue
        if confirmation.status != "confirmed":
            raise ValidationError(f"确认记录 {confirmation_id} 已失效")
        current = draft_hash(session, voucher)
        if current != confirmation.draft_hash:
            raise ValidationError(
                f"草稿 {draft_id} 在确认后发生变化，请重新确认"
            )
        if voucher.status == "posted":
            # 过账已发生但确认未消费：稍后补记消费，不重复过账。
            review.append((voucher, confirmation, "consume"))
            continue
        if voucher.status != "draft":
            raise ValidationError(f"草稿 {draft_id} 状态不允许过账")
        # 全量证据预检：所有待过账草稿在写第一笔前就完成门禁检查。
        assert_posting_evidence(
            session,
            ledger,
            voucher,
            posting_date=voucher.posting_date,
            kind=voucher.kind,
            is_closing=voucher.is_closing,
            entered_on=voucher.created_at.date(),
        )
        review.append((voucher, confirmation, "pending"))

    pending = [
        voucher for voucher, _, kind in review if kind == "pending"
    ]
    try:
        if pending:
            post_drafts(session, ledger_id, [voucher.id for voucher in pending])
        for voucher, confirmation, _ in review:
            _consume(confirmation, voucher)
        session.flush()
    except Exception:
        # post_drafts 内部已回滚一次；这里兜底确保确认状态与过账状态同生共死。
        session.rollback()
        raise
    return [voucher for voucher, _, _ in review]
