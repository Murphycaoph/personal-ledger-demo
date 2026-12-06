"""本地附件：按内容哈希存储、与原始流水关联。

附件放在 Git 之外的本地目录（默认 local-data/attachments），数据库只存相对路径与摘要。
"""

from __future__ import annotations

import mimetypes
from hashlib import sha256
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import BASE_DIR
from ..models import Attachment, RawTransaction, TransactionEvidence
from .errors import NotFoundError, ValidationError

DEFAULT_ATTACHMENTS_DIR = BASE_DIR / "local-data" / "attachments"


def save_attachment(
    session: Session,
    ledger_id: int,
    *,
    file_name: str,
    data: bytes,
    base_dir: Path | None = None,
) -> Attachment:
    """保存附件；同账套同内容只存一份（按 SHA-256 去重）。"""
    if not data:
        raise ValidationError("附件内容为空")
    digest = sha256(data).hexdigest()
    existing = session.scalar(
        select(Attachment).where(
            Attachment.ledger_id == ledger_id, Attachment.sha256 == digest
        )
    )
    if existing is not None:
        return existing

    root = Path(base_dir) if base_dir is not None else DEFAULT_ATTACHMENTS_DIR
    suffix = Path(file_name).suffix.lower()
    relative = f"{digest[:2]}/{digest}{suffix}"
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        path.write_bytes(data)

    mime, _ = mimetypes.guess_type(file_name)
    attachment = Attachment(
        ledger_id=ledger_id,
        file_name=file_name,
        relative_path=relative,
        sha256=digest,
        mime=mime,
        size_bytes=len(data),
    )
    session.add(attachment)
    session.flush()
    return attachment


def link_evidence(
    session: Session,
    raw_transaction_id: int,
    attachment_id: int,
    *,
    note: str | None = None,
) -> TransactionEvidence:
    raw = session.get(RawTransaction, raw_transaction_id)
    if raw is None:
        raise NotFoundError("原始流水不存在")
    attachment = session.get(Attachment, attachment_id)
    if attachment is None:
        raise NotFoundError("附件不存在")
    if raw.ledger_id != attachment.ledger_id:
        raise ValidationError("附件与原始流水不属于同一账套")

    existing = session.scalar(
        select(TransactionEvidence).where(
            TransactionEvidence.raw_transaction_id == raw.id,
            TransactionEvidence.attachment_id == attachment.id,
        )
    )
    if existing is not None:
        return existing

    evidence = TransactionEvidence(
        raw_transaction_id=raw.id,
        attachment_id=attachment.id,
        note=note,
    )
    session.add(evidence)
    session.flush()
    return evidence
