"""查询结果的类型化契约。

写在这里是为了让查询实现、Web 视图和测试共用同一份结构，
避免各写各的 dict 键名。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date


@dataclass(frozen=True)
class TrialBalanceRow:
    """科目余额表一行。金额均为整数分，正数为借方余额。"""

    account_id: int
    code: str
    name: str
    type: str
    normal_side: str
    level: int
    is_leaf: bool
    opening_signed: int
    period_debit: int
    period_credit: int
    closing_signed: int


@dataclass(frozen=True)
class JournalLine:
    """序时账一行（已记账凭证的单条分录）。"""

    entry_id: int
    voucher_id: int
    number: str | None
    kind: str
    posting_date: date
    description: str | None
    line_no: int
    account_id: int
    account_code: str
    account_name: str
    debit_minor: int
    credit_minor: int
    memo: str | None
    object_code: str | None = None


@dataclass(frozen=True)
class AccountLedgerRow:
    """科目明细账一行，running_signed 为截至本行的余额（借正贷负）。"""

    entry_id: int
    voucher_id: int
    number: str | None
    kind: str
    posting_date: date
    description: str | None
    line_no: int
    debit_minor: int
    credit_minor: int
    memo: str | None
    running_signed: int


@dataclass(frozen=True)
class AccountLedger:
    account_id: int
    code: str
    name: str
    opening_signed: int
    rows: tuple[AccountLedgerRow, ...] = field(default_factory=tuple)
    period_debit: int = 0
    period_credit: int = 0
    closing_signed: int = 0


@dataclass(frozen=True)
class ObjectBalance:
    """台账对象在某报告日的汇总。

    记账口径按用途的有符号金额求和：
    资产成本=借-贷，累计折旧=贷-借，折旧费用=借-贷，
    负债本金/利息=贷-借。资产净值=原值-累计折旧。
    """

    object_id: int
    code: str
    name: str
    object_type: str
    original_cost_minor: int = 0
    accum_depreciation_minor: int = 0
    depreciation_expense_minor: int = 0
    principal_minor: int = 0
    interest_minor: int = 0

    @property
    def net_amount_minor(self) -> int:
        return self.original_cost_minor - self.accum_depreciation_minor


@dataclass(frozen=True)
class ObjectCoverageRow:
    """纳入台账管理的科目在某报告日的覆盖情况。

    total_signed = 该科目同口径总账余额（正常方向）；
    assigned_signed = 已关联台账对象的分录合计；
    unassigned_signed = total − assigned（必须显式单列，不得静默丢弃）。
    """

    account_id: int
    code: str
    name: str
    total_signed: int
    assigned_signed: int
    unassigned_signed: int
