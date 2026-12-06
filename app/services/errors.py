"""业务错误。

调用方据此区分"用户输入/规则不满足"（400）与"与当前状态冲突"（409），
不要把业务拒绝变成 500。
"""

from __future__ import annotations


class LedgerError(Exception):
    """业务规则错误基类。"""


class ValidationError(LedgerError):
    """输入或会计规则不满足，本次操作被拒绝，库内不应留下任何写入。"""


class NotFoundError(LedgerError):
    """账套、科目、凭证或台账对象不存在。"""


class ConflictError(LedgerError):
    """与已有状态冲突：重复冲销、重复期初、并发同键提交等。"""
