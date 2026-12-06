"""信用卡账单与核销。

口径（Phase 6 冻结，docs/DIMENSION_PIVOT_AND_CLOSEOUT_PLAN.md 第 7 节）：

- 账单日固定每月 12 日；账单窗口 = (上一个 12 日, 本月 12 日]。
- 账单金额 = 窗口内信用卡流水的有符号金额之和取负：消费为负 -> 应还正数，
  退款/贷项为正 -> 冲减应还；净退款时账单金额可为负。
- 账单必须 matched 才可关账；未到期未出账交易只列为“未出账负债”，不阻断。
- 核销只接受同账套、同卡账户、已过账的还款凭证；一张账单同时最多一条
  有效核销。有效核销 = confirmed 且还款凭证仍 posted、未被已记账冲销。
- 还款凭证冲销后有效核销失效：refresh 后账单回到 open/variance，门禁重新阻断。
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from ..models import (
    Account,
    AccountProfile,
    Attachment,
    CardSettlement,
    CardStatement,
    CardTransaction,
    Ledger,
    Voucher,
    VoucherEntry,
)
from ..money import format_cents
from .errors import ConflictError, NotFoundError, ValidationError

BILL_DAY = 12
CARD_ACCOUNT_PREFIX = "2001"
RECONCILIATION_ENTRY = "/ledgers/reconciliation"

STATEMENT_STATUS_LABELS = {
    "open": "未清",
    "matched": "已核销",
    "variance": "差异待核对",
}


# ---------------------------------------------------------------------------
# 12 日账单窗口
# ---------------------------------------------------------------------------


def _require_date(value: date, field: str) -> date:
    if not isinstance(value, date) or isinstance(value, datetime):
        raise ValidationError(f"{field}必须是日期")
    return value


def statement_window(statement_date: date) -> tuple[date, date]:
    """返回账单窗口 (period_start, period_end)：首日不含、末日含。"""
    _require_date(statement_date, "账单日")
    if statement_date.day != BILL_DAY:
        raise ValidationError(
            f"账单日必须是每月 {BILL_DAY} 日：{statement_date.isoformat()}"
        )
    if statement_date.month == 1:
        period_start = date(statement_date.year - 1, 12, BILL_DAY)
    else:
        period_start = date(
            statement_date.year, statement_date.month - 1, BILL_DAY
        )
    return period_start, statement_date


def statement_date_for(transaction_date: date) -> date:
    """交易日归属的第一张账单日（>= 交易日）。

    每月 12 日（含）及以前的交易归本月 12 日账单；13 日起归下月 12 日账单。
    """
    _require_date(transaction_date, "交易日")
    if transaction_date.day <= BILL_DAY:
        return date(
            transaction_date.year, transaction_date.month, BILL_DAY
        )
    if transaction_date.month == 12:
        return date(transaction_date.year + 1, 1, BILL_DAY)
    return date(
        transaction_date.year, transaction_date.month + 1, BILL_DAY
    )


# ---------------------------------------------------------------------------
# 账户范围与窗口金额
# ---------------------------------------------------------------------------


def _window_clause(
    ledger_id: int,
    card_account_id: int,
    period_start: date,
    period_end: date,
):
    return (
        CardTransaction.ledger_id == ledger_id,
        CardTransaction.card_account_id == card_account_id,
        CardTransaction.transaction_date > period_start,
        CardTransaction.transaction_date <= period_end,
        # void 是已作废流水，不计金额、不参与分配
        CardTransaction.statement_status != "void",
    )


def _window_transactions(
    session: Session, statement: CardStatement
) -> list[CardTransaction]:
    return list(
        session.scalars(
            select(CardTransaction)
            .where(
                *_window_clause(
                    statement.ledger_id,
                    statement.card_account_id,
                    statement.period_start,
                    statement.period_end,
                )
            )
            .order_by(
                CardTransaction.transaction_date, CardTransaction.id
            )
        )
    )


def statement_amount(session: Session, statement: CardStatement) -> int:
    """账单应还 = 窗口流水有符号金额之和取负；净退款时可为负。"""
    total = session.scalar(
        select(func.coalesce(func.sum(CardTransaction.signed_minor), 0)).where(
            *_window_clause(
                statement.ledger_id,
                statement.card_account_id,
                statement.period_start,
                statement.period_end,
            )
        )
    )
    return -int(total or 0)


def _require_card_account(
    session: Session, ledger_id: int, card_account_id: int
) -> Account:
    account = session.get(Account, card_account_id)
    if account is None or account.ledger_id != ledger_id:
        raise ValidationError("信用卡账户不存在或不属于本账套")
    if not account.code.startswith(CARD_ACCOUNT_PREFIX):
        raise ValidationError("信用卡账单必须挂在 2001 信用卡科目")
    return account


def _card_accounts(session: Session, ledger_id: int) -> list[Account]:
    """纳入对账的卡账户（2001 科目）。

    只要满足任一"有账可对"的证据就纳入：已配置 AccountProfile.bill_day、
    已建任意 CardStatement、或已有任意非 void 的 CardTransaction。仅有总账
    卡分录（无 profile/无账单/无卡流水）的账户不纳入，避免把尚未启用卡流水
    的既有账户强行纳入；一旦有卡流水，缺配置/缺账单必须显式阻断而不是静默
    跳过。
    """
    statement_accounts = (
        select(CardStatement.card_account_id)
        .where(CardStatement.ledger_id == ledger_id)
        .scalar_subquery()
    )
    transaction_accounts = (
        select(CardTransaction.card_account_id)
        .where(
            CardTransaction.ledger_id == ledger_id,
            CardTransaction.statement_status != "void",
        )
        .scalar_subquery()
    )
    rows = session.scalars(
        select(Account)
        .outerjoin(AccountProfile, AccountProfile.account_id == Account.id)
        .where(
            Account.ledger_id == ledger_id,
            Account.code.like(f"{CARD_ACCOUNT_PREFIX}%"),
            or_(
                AccountProfile.bill_day.is_not(None),
                Account.id.in_(statement_accounts),
                Account.id.in_(transaction_accounts),
            ),
        )
        .order_by(Account.code)
    )
    return list(rows)


# ---------------------------------------------------------------------------
# 建账单与分配
# ---------------------------------------------------------------------------


def assign_transactions(
    session: Session, statement: CardStatement
) -> list[CardTransaction]:
    """把窗口内尚未分配的流水归入账单，标记 billed。

    已归属其他账单的流水不会被静默改账，直接报错；已归属本账单的保持幂等。
    """
    window = _window_transactions(session, statement)
    conflict = next(
        (
            transaction
            for transaction in window
            if transaction.statement_id not in (None, statement.id)
        ),
        None,
    )
    if conflict is not None:
        raise ValidationError(
            f"流水 {conflict.id} 已归属其他信用卡账单，不能重复分配"
        )
    assigned: list[CardTransaction] = []
    for transaction in window:
        if transaction.statement_id is None:
            transaction.statement_id = statement.id
            assigned.append(transaction)
        if transaction.statement_status != "billed":
            transaction.statement_status = "billed"
    session.flush()
    return assigned


def create_statement(
    session: Session,
    ledger_id: int,
    card_account_id: int,
    statement_date: date,
    due_date: date | None = None,
    attachment_id: int | None = None,
) -> CardStatement:
    """建一张账单；同账户同 statement_date 幂等返回已有账单。"""
    ledger = session.get(Ledger, ledger_id)
    if ledger is None:
        raise NotFoundError("账套不存在")
    account = _require_card_account(session, ledger_id, card_account_id)
    period_start, period_end = statement_window(statement_date)
    if due_date is not None:
        _require_date(due_date, "到期日")
    if attachment_id is not None:
        attachment = session.get(Attachment, attachment_id)
        if attachment is None or attachment.ledger_id != ledger_id:
            raise ValidationError("账单附件不存在或不属于本账套")

    existing = session.scalar(
        select(CardStatement).where(
            CardStatement.ledger_id == ledger_id,
            CardStatement.card_account_id == account.id,
            CardStatement.statement_date == statement_date,
        )
    )
    if existing is not None:
        return existing

    window = list(
        session.scalars(
            select(CardTransaction)
            .where(
                *_window_clause(
                    ledger_id, account.id, period_start, period_end
                )
            )
            .order_by(
                CardTransaction.transaction_date, CardTransaction.id
            )
        )
    )
    conflict = next(
        (
            transaction
            for transaction in window
            if transaction.statement_id is not None
        ),
        None,
    )
    if conflict is not None:
        raise ValidationError(
            f"窗口内流水 {conflict.id} 已归属其他信用卡账单，不能静默改账"
        )
    amount = -sum(transaction.signed_minor for transaction in window)

    statement = CardStatement(
        ledger_id=ledger_id,
        card_account_id=account.id,
        period_start=period_start,
        period_end=period_end,
        statement_date=statement_date,
        due_date=due_date,
        amount_minor=amount,
        # 零/负金额账单（净退款或贷项）无需还款，直接视为已核销；
        # 负余额留待后续消费抵扣，不虚假生成还款凭证。
        status="matched" if amount <= 0 else "open",
        attachment_id=attachment_id,
    )
    session.add(statement)
    session.flush()
    assign_transactions(session, statement)
    session.flush()
    return statement


def unbilled_transactions(
    session: Session,
    ledger_id: int,
    card_account_id: int,
    end_date: date,
) -> list[CardTransaction]:
    """截至 end_date 尚未归入任何账单的信用卡流水（不含 void）。"""
    _require_date(end_date, "截止日")
    _require_card_account(session, ledger_id, card_account_id)
    return list(
        session.scalars(
            select(CardTransaction)
            .where(
                CardTransaction.ledger_id == ledger_id,
                CardTransaction.card_account_id == card_account_id,
                CardTransaction.transaction_date <= end_date,
                CardTransaction.statement_id.is_(None),
                CardTransaction.statement_status != "void",
            )
            .order_by(
                CardTransaction.transaction_date, CardTransaction.id
            )
        )
    )


# ---------------------------------------------------------------------------
# 有效核销
# ---------------------------------------------------------------------------


def effective_repayment_voucher_ids(
    session: Session,
    voucher_ids: Iterable[int | None],
    as_of: date | None = None,
) -> set[int]:
    """仍 posted 且未被已记账冲销的还款凭证 id 集合。

    as_of 非空时只认 posting_date <= as_of 的还款凭证与冲销凭证：
    期末后才记的还款不能提前计入期末门禁，期末后才记的冲销也不能倒推
    否定期末已成立的有效核销。as_of 为空表示不限日期。
    """
    if as_of is not None:
        _require_date(as_of, "核销截止日")
    wanted = {
        int(voucher_id)
        for voucher_id in voucher_ids
        if voucher_id is not None
    }
    if not wanted:
        return set()
    posted_conditions = [Voucher.id.in_(wanted), Voucher.status == "posted"]
    if as_of is not None:
        posted_conditions.append(Voucher.posting_date <= as_of)
    posted = set(session.scalars(select(Voucher.id).where(*posted_conditions)))
    if not posted:
        return set()
    reversed_conditions = [
        Voucher.reversal_of_id.in_(posted),
        Voucher.status == "posted",
    ]
    if as_of is not None:
        reversed_conditions.append(Voucher.posting_date <= as_of)
    reversed_ids = set(
        session.scalars(
            select(Voucher.reversal_of_id).where(*reversed_conditions)
        )
    )
    return posted - reversed_ids


def _confirmed_settlements(
    session: Session, statement: CardStatement
) -> list[CardSettlement]:
    return list(
        session.scalars(
            select(CardSettlement)
            .where(
                CardSettlement.statement_id == statement.id,
                CardSettlement.status == "confirmed",
            )
            .order_by(CardSettlement.id)
        )
    )


def effective_settlement_minor(
    session: Session | CardStatement,
    statement: CardStatement | None = None,
    as_of: date | None = None,
) -> int:
    """只计还款凭证仍 posted 且未被已记账冲销的 confirmed 核销。

    as_of 非空时按该截止日判定还款与冲销（门禁传期末日，期后还款不提前
    放行）。兼容 effective_settlement_minor(statement) 的单参数只读调用
    （从 ORM 对象取当前会话）；服务内部统一传 (session, statement)。
    """
    if statement is None:
        if not isinstance(session, CardStatement):
            raise ValidationError("必须传账单对象或（会话, 账单）")
        statement = session
        bound_session = Session.object_session(statement)
        if bound_session is None:
            raise ValidationError("账单不在当前会话中，无法计算有效核销")
        session = bound_session
    settlements = _confirmed_settlements(session, statement)
    effective_ids = effective_repayment_voucher_ids(
        session,
        (settlement.repayment_voucher_id for settlement in settlements),
        as_of=as_of,
    )
    return sum(
        settlement.matched_amount_minor
        for settlement in settlements
        if settlement.repayment_voucher_id in effective_ids
    )


def _derive_status(
    amount_minor: int,
    effective_minor: int,
    *,
    stored_status: str | None = None,
) -> str:
    """按应还和有效核销推导状态；已标记 variance 的账单保持待核对。"""
    if stored_status == "variance":
        return "variance"
    if amount_minor <= 0:
        # 净退款/贷项账单无需还款；若出现有效核销则标记差异待核对。
        return "matched" if effective_minor == 0 else "variance"
    if effective_minor == amount_minor:
        return "matched"
    if effective_minor == 0:
        return "open"
    return "variance"


def refresh_statement_status(
    session: Session, statement: CardStatement
) -> CardStatement:
    """按有效核销重算账单状态，并同步窗口流水的 settled_voucher_id。

    - confirmed 但还款凭证已冲销的核销降为 variance，释放部分唯一索引；
    - 有效核销覆盖应还 -> matched；无有效核销 -> open；部分/超额 -> variance。
    """
    amount = statement_amount(session, statement)
    statement.amount_minor = amount

    settlements = _confirmed_settlements(session, statement)
    effective_ids = effective_repayment_voucher_ids(
        session,
        (settlement.repayment_voucher_id for settlement in settlements),
    )
    for settlement in settlements:
        if settlement.repayment_voucher_id not in effective_ids:
            settlement.status = "variance"
            if not settlement.resolved_note:
                settlement.resolved_note = "原还款凭证已冲销，核销失效"
    session.flush()

    settlements = _confirmed_settlements(session, statement)
    effective_ids = effective_repayment_voucher_ids(
        session,
        (settlement.repayment_voucher_id for settlement in settlements),
    )
    effective = sum(
        settlement.matched_amount_minor
        for settlement in settlements
        if settlement.repayment_voucher_id in effective_ids
    )
    statement.status = _derive_status(amount, effective)

    settled_voucher_id: int | None = None
    if statement.status == "matched":
        for settlement in settlements:
            if settlement.repayment_voucher_id in effective_ids:
                settled_voucher_id = settlement.repayment_voucher_id
                break
    for transaction in _window_transactions(session, statement):
        transaction.settled_voucher_id = settled_voucher_id
    session.flush()
    return statement


def settle_statement(
    session: Session,
    statement_id: int,
    repayment_voucher_id: int | None = None,
    *,
    matched_amount_minor: int | None = None,
) -> CardSettlement | None:
    """用同账套、同卡账户、已过账的还款凭证核销账单。

    本版不支持部分还款：显式 matched_amount_minor 必须等于账单应还。
    金额 0 的账单无需核销，刷新后直接 matched。
    """
    statement = session.get(CardStatement, statement_id)
    if statement is None:
        raise NotFoundError("信用卡账单不存在")
    _require_card_account(
        session, statement.ledger_id, statement.card_account_id
    )

    amount = statement_amount(session, statement)
    if amount <= 0:
        if repayment_voucher_id is not None:
            raise ValidationError(
                "零/负金额账单无需核销，不应指定还款凭证"
            )
        refresh_statement_status(session, statement)
        return None
    if repayment_voucher_id is None:
        raise ValidationError(
            f"账单应还 {format_cents(amount)}，必须指定还款凭证"
        )
    if matched_amount_minor is not None and matched_amount_minor != amount:
        raise ValidationError(
            f"核销金额必须等于账单应还 {format_cents(amount)}，"
            "本版不支持部分还款"
        )

    voucher = session.get(Voucher, repayment_voucher_id)
    if voucher is None or voucher.ledger_id != statement.ledger_id:
        raise ValidationError("还款凭证不存在或不属于本账套")
    if voucher.status != "posted":
        raise ValidationError("还款凭证尚未过账，不能核销")
    effective_ids = effective_repayment_voucher_ids(session, {voucher.id})
    if voucher.id not in effective_ids:
        raise ValidationError("还款凭证已被冲销，不能用于核销")

    card_debit = session.scalar(
        select(func.coalesce(func.sum(VoucherEntry.debit_minor), 0)).where(
            VoucherEntry.voucher_id == voucher.id,
            VoucherEntry.account_id == statement.card_account_id,
        )
    )
    card_debit = int(card_debit or 0)
    if card_debit <= 0:
        raise ValidationError("还款凭证未借记账单卡账户，方向不符")
    if card_debit != amount:
        raise ValidationError(
            f"还款金额 {format_cents(card_debit)} 与账单应还 "
            f"{format_cents(amount)} 不一致"
        )

    existing = session.scalar(
        select(CardSettlement).where(
            CardSettlement.statement_id == statement.id,
            CardSettlement.repayment_voucher_id == voucher.id,
        )
    )
    if existing is not None:
        raise ConflictError("该还款凭证已用于本账单核销")
    # 同一还款凭证不得核销第二张账单；数据库再用部分唯一索引兜底。
    other_statement = session.scalar(
        select(CardSettlement).where(
            CardSettlement.repayment_voucher_id == voucher.id,
            CardSettlement.statement_id != statement.id,
            CardSettlement.status == "confirmed",
        )
    )
    if other_statement is not None:
        raise ConflictError(
            f"该还款凭证已核销其他账单（账单 id "
            f"{other_statement.statement_id}），不能重复核销"
        )
    effective = effective_settlement_minor(session, statement)
    if effective > 0:
        raise ConflictError(
            f"该账单已有有效核销 {format_cents(effective)}，不能重复核销"
        )

    conflict = next(
        (
            transaction
            for transaction in _window_transactions(session, statement)
            if transaction.statement_id not in (None, statement.id)
        ),
        None,
    )
    if conflict is not None:
        raise ValidationError(
            f"流水 {conflict.id} 已归属其他信用卡账单，不能核销本账单"
        )

    # 旧 confirmed 核销若已随还款冲销失效，降为 variance，释放部分唯一索引
    for old in _confirmed_settlements(session, statement):
        if old.repayment_voucher_id not in effective_repayment_voucher_ids(
            session, {old.repayment_voucher_id}
        ):
            old.status = "variance"
            if not old.resolved_note:
                old.resolved_note = "原还款凭证已冲销，核销失效"
    session.flush()

    assign_transactions(session, statement)
    statement.amount_minor = amount
    settlement = CardSettlement(
        statement_id=statement.id,
        repayment_voucher_id=voucher.id,
        matched_amount_minor=amount,
        status="confirmed",
    )
    session.add(settlement)
    session.flush()
    statement.status = "matched"
    for transaction in _window_transactions(session, statement):
        transaction.settled_voucher_id = voucher.id
    session.flush()
    return settlement


# ---------------------------------------------------------------------------
# 对账结果与关账门禁
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CardStatementCheck:
    """账单级展示/门禁结果；difference_minor = 应还 - 有效核销。"""

    statement_id: int
    card_account_id: int
    card_account_code: str
    card_account_name: str
    period_start: date
    period_end: date
    statement_date: date
    due_date: date | None
    amount_minor: int
    effective_minor: int
    status: str
    settlement_voucher_id: int | None = None
    settlement_voucher_number: str | None = None

    @property
    def difference_minor(self) -> int:
        return self.amount_minor - self.effective_minor


@dataclass(frozen=True)
class CardReconciliationResult:
    """信用卡对账结果：账单级状态 + 未出账负债 + 阻断原因。"""

    ledger_id: int
    end_date: date
    account_count: int
    checks: tuple[CardStatementCheck, ...]
    unbilled_minor: int
    unbilled_count: int
    missing_statement_dates: tuple[date, ...] = ()
    problems: tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        return not self.problems


def build_card_reconciliation(
    session: Session, ledger_id: int, end_date: date
) -> CardReconciliationResult:
    """只读汇总：应到账单是否齐全、是否全部有效核销、未出账负债。"""
    _require_date(end_date, "截止日")
    ledger = session.get(Ledger, ledger_id)
    if ledger is None:
        raise NotFoundError("账套不存在")
    policy_start = ledger.card_reconciliation_start_date
    if policy_start is not None and end_date < policy_start:
        # 政策生效前月份不追溯卡账单门禁；v6 重建 2026-11 时由该字段放行，
        # 从 2026-12 起才要求账单/核销。
        return CardReconciliationResult(
            ledger_id=ledger_id,
            end_date=end_date,
            account_count=0,
            checks=(),
            unbilled_minor=0,
            unbilled_count=0,
        )

    accounts = _card_accounts(session, ledger_id)
    checks: list[CardStatementCheck] = []
    problems: list[str] = []
    missing_dates: list[date] = []
    unbilled_minor = 0
    unbilled_count = 0
    month_start = end_date.replace(day=1)

    for account in accounts:
        statements = list(
            session.scalars(
                select(CardStatement)
                .where(
                    CardStatement.ledger_id == ledger_id,
                    CardStatement.card_account_id == account.id,
                )
                .order_by(
                    CardStatement.statement_date, CardStatement.id
                )
            )
        )
        profile = session.get(AccountProfile, account.id)
        bill_day = profile.bill_day if profile is not None else None
        if bill_day is None and not statements:
            # 因卡流水纳入的账户既没 profile 也没账单：必须显式阻断，不能
            # 因为没配置就从门禁里静默消失。
            problems.append(
                f"信用卡账户 {account.code} {account.name} 已按卡流水纳入对账，"
                "但未配置账单日/未建账单；请先配置账单日并创建账单，"
                "或清理误录的卡流水"
            )

        detail_count = int(
            session.scalar(
                select(func.count())
                .select_from(CardTransaction)
                .where(
                    CardTransaction.ledger_id == ledger_id,
                    CardTransaction.card_account_id == account.id,
                    CardTransaction.transaction_date >= month_start,
                    CardTransaction.transaction_date <= end_date,
                    CardTransaction.statement_status != "void",
                )
            )
            or 0
        )
        # 总账有卡消费（贷记卡账户）却整月没有卡明细：不能只凭总账通过。
        # 期初/期初更正不算消费活动，避免把建账存量误判为缺明细。
        gl_charge = int(
            session.scalar(
                select(func.coalesce(func.sum(VoucherEntry.credit_minor), 0))
                .join(Voucher, Voucher.id == VoucherEntry.voucher_id)
                .where(
                    Voucher.ledger_id == ledger_id,
                    Voucher.status == "posted",
                    Voucher.kind.in_(("normal", "reversal")),
                    Voucher.posting_date >= month_start,
                    Voucher.posting_date <= end_date,
                    VoucherEntry.account_id == account.id,
                    VoucherEntry.credit_minor > 0,
                )
            )
            or 0
        )
        if gl_charge > 0 and detail_count == 0:
            problems.append(
                f"卡明细缺失：{account.code} {account.name} 在 "
                f"{month_start.isoformat()} 至 {end_date.isoformat()} "
                f"有总账卡消费 {format_cents(gl_charge)}，"
                "但没有任何信用卡流水明细，不能只凭总账通过；"
                "请到 /ledgers/card-transactions 补录卡明细"
            )

        due_by_date = {
            statement.statement_date: statement
            for statement in statements
            if statement.statement_date <= end_date
        }

        transactions = list(
            session.scalars(
                select(CardTransaction)
                .where(
                    CardTransaction.ledger_id == ledger_id,
                    CardTransaction.card_account_id == account.id,
                    CardTransaction.transaction_date <= end_date,
                    CardTransaction.statement_status != "void",
                )
                .order_by(
                    CardTransaction.transaction_date,
                    CardTransaction.id,
                )
            )
        )
        statement_by_id = {
            statement.id: statement for statement in statements
        }
        unassigned_due: dict[date, list[CardTransaction]] = {}
        for transaction in transactions:
            expected_date = statement_date_for(transaction.transaction_date)
            if transaction.statement_id is not None:
                assigned = statement_by_id.get(transaction.statement_id)
                if (
                    assigned is None
                    or assigned.statement_date != expected_date
                ):
                    problems.append(
                        f"流水 {transaction.id}"
                        f"（{transaction.transaction_date.isoformat()}）"
                        f"应归属账单日 {expected_date.isoformat()}，"
                        "当前归属与账单日不符；"
                        f"请到 {RECONCILIATION_ENTRY} 重新分配"
                    )
                continue
            if expected_date <= end_date:
                unassigned_due.setdefault(expected_date, []).append(
                    transaction
                )
            else:
                # 未到期未出账：列为未出账负债，放行关账
                unbilled_minor += -transaction.signed_minor
                unbilled_count += 1

        for target in sorted(unassigned_due):
            group = unassigned_due[target]
            expected = -sum(transaction.signed_minor for transaction in group)
            if target in due_by_date:
                problems.append(
                    f"{account.code} {account.name} 的 {target.isoformat()} "
                    f"账单未包含窗口内 {len(group)} 笔流水"
                    f"（应还合计 {format_cents(expected)}）；"
                    f"请到 {RECONCILIATION_ENTRY} 重新分配或重建账单"
                )
            else:
                missing_dates.append(target)
                problems.append(
                    f"缺信用卡账单：{account.code} {account.name} 在账单日 "
                    f"{target.isoformat()} 的窗口有 {len(group)} 笔流水、"
                    f"应还 {format_cents(expected)}，但没有账单；"
                    f"请到 {RECONCILIATION_ENTRY} 补账单"
                )

        for statement in statements:
            amount = statement_amount(session, statement)
            settlements = _confirmed_settlements(session, statement)
            effective_ids = effective_repayment_voucher_ids(
                session,
                (
                    settlement.repayment_voucher_id
                    for settlement in settlements
                ),
                as_of=end_date,
            )
            effective = sum(
                settlement.matched_amount_minor
                for settlement in settlements
                if settlement.repayment_voucher_id in effective_ids
            )
            status = _derive_status(
                amount, effective, stored_status=statement.status
            )
            settlement = next(
                (
                    item
                    for item in settlements
                    if item.repayment_voucher_id in effective_ids
                ),
                None,
            )
            voucher = (
                session.get(Voucher, settlement.repayment_voucher_id)
                if settlement is not None
                else None
            )
            checks.append(
                CardStatementCheck(
                    statement_id=statement.id,
                    card_account_id=account.id,
                    card_account_code=account.code,
                    card_account_name=account.name,
                    period_start=statement.period_start,
                    period_end=statement.period_end,
                    statement_date=statement.statement_date,
                    due_date=statement.due_date,
                    amount_minor=amount,
                    effective_minor=effective,
                    status=status,
                    settlement_voucher_id=(
                        voucher.id if voucher is not None else None
                    ),
                    settlement_voucher_number=(
                        voucher.number if voucher is not None else None
                    ),
                )
            )
            due_date = (
                statement.due_date
                if statement.due_date is not None
                else statement.statement_date
            )
            # 前期遗留账单无论 due_date 均须核销；本期账单按到期日判断，
            # 已出账但尚未到期（due_date > end_date）只展示、不阻断。
            prior_statement = statement.statement_date < month_start
            if (prior_statement or due_date <= end_date) and status != "matched":
                problems.append(
                    f"{account.code} {account.name} 的 "
                    f"{statement.statement_date.isoformat()} 账单"
                    f"应还 {format_cents(amount)}、"
                    f"有效核销 {format_cents(effective)}、"
                    f"差异 {format_cents(amount - effective)}"
                    f"（{STATEMENT_STATUS_LABELS.get(status, status)}）；"
                    f"请到 {RECONCILIATION_ENTRY} 核销/更正"
                )

    return CardReconciliationResult(
        ledger_id=ledger_id,
        end_date=end_date,
        account_count=len(accounts),
        checks=tuple(checks),
        unbilled_minor=unbilled_minor,
        unbilled_count=unbilled_count,
        missing_statement_dates=tuple(dict.fromkeys(missing_dates)),
        problems=tuple(problems),
    )


def assert_card_reconciled(
    session: Session, ledger_id: int, end_date: date
) -> CardReconciliationResult:
    """关账门禁：账单缺失、未清、差异均阻断；未出账负债放行并回传。"""
    result = build_card_reconciliation(session, ledger_id, end_date)
    if result.problems:
        lines = "\n".join(f"- {problem}" for problem in result.problems)
        message = f"信用卡账单未对平，不能关账：\n{lines}"
        if result.unbilled_count:
            message += (
                f"\n未出账负债 {format_cents(result.unbilled_minor)}"
                f"（{result.unbilled_count} 笔）不阻断关账"
            )
        raise ValidationError(message)
    return result
