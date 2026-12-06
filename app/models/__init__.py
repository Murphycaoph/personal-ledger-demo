"""ORM 模型集中导入。Alembic 的 target_metadata 依赖这里的注册副作用。"""

from .account import Account
from .ai_entry import AiEntryProposal
from .contracts import Contract, ObligationSchedule, RentContractTerms
from .confirmations import VoucherConfirmation
from .counterparty_settlements import CounterpartySettlement
from .card_statements import CardSettlement, CardStatement
from .card_transactions import CardTransaction
from .dimensions import DimensionItem, DimensionType, EntryDimension
from .events import (
    EconomicEvent,
    EventEntry,
    EventSchedule,
    EventSource,
    EventVoucher,
)
from .evidence import AttachmentLink
from .importing import (
    Attachment,
    EntrySource,
    ImportBatch,
    RawTransaction,
    TransactionEvidence,
)
from .installments import (
    InstallmentAllocation,
    InstallmentPeriod,
    InstallmentPlan,
)
from .pending_leads import PendingLead
from .operation_logs import OperationLog
from .ledger import Ledger
from .ledger_cards import (
    AccountProfile,
    AssetCard,
    GenerationRun,
    LedgerObjectRevision,
    LoanCard,
    PrepaidCard,
    ReceivableCard,
)
from .period import AccountingPeriod
from .reconciliation import Reconciliation
from .reporting import (
    CashflowAllocation,
    CashflowItem,
    ReportMapping,
    ReportMappingVersion,
)
from .reporting_v2 import (
    LifeLedger,
    LifeRecord,
    ReportSnapshot,
    VarianceNote,
)
from .subledger import EntryLedgerObject, LedgerObject, LedgerObjectAccount
from .voucher import Voucher, VoucherEntry

__all__ = [
    "Account",
    "AiEntryProposal",
    "AccountingPeriod",
    "AccountProfile",
    "AssetCard",
    "Attachment",
    "AttachmentLink",
    "CashflowAllocation",
    "CashflowItem",
    "CardSettlement",
    "CardStatement",
    "CardTransaction",
    "Contract",
    "CounterpartySettlement",
    "DimensionItem",
    "DimensionType",
    "EconomicEvent",
    "EntryDimension",
    "EntryLedgerObject",
    "EntrySource",
    "EventEntry",
    "EventSchedule",
    "EventSource",
    "EventVoucher",
    "GenerationRun",
    "ImportBatch",
    "InstallmentAllocation",
    "InstallmentPeriod",
    "InstallmentPlan",
    "Ledger",
    "LedgerObject",
    "LedgerObjectAccount",
    "LedgerObjectRevision",
    "LifeLedger",
    "LifeRecord",
    "LoanCard",
    "ObligationSchedule",
    "OperationLog",
    "PendingLead",
    "PrepaidCard",
    "RawTransaction",
    "ReceivableCard",
    "ReportMapping",
    "ReportMappingVersion",
    "ReportSnapshot",
    "Reconciliation",
    "RentContractTerms",
    "ReportMapping",
    "ReportMappingVersion",
    "TransactionEvidence",
    "VarianceNote",
    "Voucher",
    "VoucherConfirmation",
    "VoucherEntry",
]