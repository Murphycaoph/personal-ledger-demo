"""账户（科目）启停维护：最小界面用。

种子里的示例金融账户默认停用，首次使用时需要改成自己的账户名与脱敏标识，
启用后才能出现在凭证录入的科目下拉里。目前没有独立的账户服务，这里只做
最小的字段维护和"有记账历史不能停用"保护；事务边界由视图的 session_scope
控制，校验失败不落库。
"""

from __future__ import annotations

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..models import Account, VoucherEntry
from ..services.errors import ConflictError, NotFoundError, ValidationError

#: 与 models.Account 的列长度保持一致
MAX_NAME_LEN = 100
MAX_MASKED_REF_LEN = 40


def enable_account(
    session: Session,
    ledger_id: int,
    account_id: int,
    *,
    name: str | None = None,
    masked_ref: str | None = None,
) -> Account:
    """启用账户；名称/脱敏标识非空时一并写入，空值保留原值。"""
    account = _require_account(session, ledger_id, account_id)
    if name:
        if len(name) > MAX_NAME_LEN:
            raise ValidationError(f"账户名称不能超过 {MAX_NAME_LEN} 个字符")
        account.name = name
    if masked_ref:
        if len(masked_ref) > MAX_MASKED_REF_LEN:
            raise ValidationError(
                f"脱敏标识不能超过 {MAX_MASKED_REF_LEN} 个字符"
            )
        account.masked_ref = masked_ref
    account.is_active = True
    return account


def disable_account(
    session: Session, ledger_id: int, account_id: int
) -> Account:
    """停用账户；已有记账历史时拒绝，避免历史分录的科目被隐藏。"""
    account = _require_account(session, ledger_id, account_id)
    entries = session.scalar(
        select(func.count())
        .select_from(VoucherEntry)
        .where(VoucherEntry.account_id == account.id)
    ) or 0
    if entries:
        raise ConflictError("该科目已有记账历史，不能停用")
    account.is_active = False
    return account


def _require_account(
    session: Session, ledger_id: int, account_id: int
) -> Account:
    account = session.get(Account, account_id)
    if account is None or account.ledger_id != ledger_id:
        raise NotFoundError("科目不存在")
    return account
