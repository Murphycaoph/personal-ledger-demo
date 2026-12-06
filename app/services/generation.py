"""台账月度生成：折旧、摊销、借款利息。

- 只生成**草稿**，人工复核后走 `post_drafts`；同对象同期间用
  `gen:{rule}:{object_code}:{YYYY-MM}` 幂等，重跑不重复。
- 生成前先算「应计 − 已计（已过账） = 差额」：已足额不发新草稿，
  少计只对正差生成，超计记为异常交给人工。
- 取数带日期截止：折旧成本、借款本金只统计到目标期间末，回算历史期间
  不会读入后续购入或还款。
- 折旧新政策（ledgers.depreciation_policy_start_date）：生效月及以后处置
  当月仍提、2,000 元以下费用化、残值率 0（不再使用卡片残值）；首次应提月落在
  生效月及之后的资产次月起提，生效前已开始计提的存量资产沿用原起提月，不重置、
  不重复。处置月成本取数截止到处置日前一天，避免处置凭证冲减原值后漏提。
  生效前月份不补提、不追溯；无政策（NULL）的账套保持旧口径：可使用当月起提、
  处置当月停提、成本减残值。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..models import (
    Account,
    AssetCard,
    EntryLedgerObject,
    GenerationRun,
    Ledger,
    LedgerObject,
    LedgerObjectAccount,
    LoanCard,
    PrepaidCard,
    Voucher,
    VoucherEntry,
)
from .drafts import create_draft
from .errors import NotFoundError, ValidationError
from .periods import month_bounds
from .posting import EntryDraft

RULES = ("depreciation", "amortization", "loan_interest")

#: 新折旧政策：成本低于 2,000 元（200,000 分）的资产费用化，不再计提折旧。
ASSET_EXPENSE_THRESHOLD_MINOR = 200_000


@dataclass(frozen=True)
class GenerationPlan:
    expected_minor: int
    debit_account_id: int
    credit_account_id: int
    debit_memo: str
    credit_memo: str
    description: str


def month_index(start: date, year: int, month: int) -> int:
    return (year - start.year) * 12 + (month - start.month) + 1


def _next_month_date(day: date) -> date:
    """返回给定日期下一个自然月的同一天（超出月末时取月末）。"""
    import calendar

    year, month = (day.year + 1, 1) if day.month == 12 else (day.year, day.month + 1)
    last = calendar.monthrange(year, month)[1]
    return date(year, month, min(day.day, last))


def generate_month(
    session: Session,
    ledger_id: int,
    year: int,
    month: int,
    *,
    rules: tuple[str, ...] | None = None,
) -> list[GenerationRun]:
    ledger = session.get(Ledger, ledger_id)
    if ledger is None:
        raise NotFoundError("账套不存在")
    if not 1 <= month <= 12:
        raise ValidationError("月份必须在 1–12 之间")
    selected = rules or RULES
    for rule in selected:
        if rule not in RULES:
            raise ValidationError(f"不支持的生成规则：{rule}")

    objects = list(
        session.scalars(
            select(LedgerObject)
            .where(
                LedgerObject.ledger_id == ledger_id,
                LedgerObject.is_active.is_(True),
            )
            .order_by(LedgerObject.code)
        )
    )
    runs: list[GenerationRun] = []
    for ledger_object in objects:
        builders = []
        if "depreciation" in selected and session.get(AssetCard, ledger_object.id):
            builders.append(("depreciation", _plan_depreciation))
        if "amortization" in selected and session.get(PrepaidCard, ledger_object.id):
            builders.append(("amortization", _plan_amortization))
        if "loan_interest" in selected and session.get(LoanCard, ledger_object.id):
            builders.append(("loan_interest", _plan_loan_interest))
        for rule, builder in builders:
            run = _ensure_run(
                session, ledger_id, ledger_object, rule, year, month, builder
            )
            if run is not None:
                runs.append(run)
    return runs


def validate_generation_draft(session: Session, voucher: Voucher) -> None:
    """过账前复核：计提草稿是否仍与同对象、同期间的应计/已计一致。

    场景：生成 100 元草稿后，人工又过账了同月 100 元（或部分金额），
    旧草稿再直接过账会造成重复计提。这里按当前已过账金额重新计算剩余额度，
    金额或科目不符即拒绝；用户可修改草稿金额后重试，或废弃重生成。
    """
    run = session.scalar(
        select(GenerationRun).where(
            GenerationRun.voucher_id == voucher.id,
            GenerationRun.status == "draft",
        )
    )
    if run is None:
        return
    ledger_object = session.get(LedgerObject, run.object_id)
    if ledger_object is None:
        raise ValidationError("计提草稿关联的台账对象不存在，请废弃后重新生成")
    builder = {
        "depreciation": _plan_depreciation,
        "amortization": _plan_amortization,
        "loan_interest": _plan_loan_interest,
    }.get(run.rule)
    plan = (
        builder(session, ledger_object, run.period_year, run.period_month)
        if builder is not None
        else None
    )
    if plan is None:
        raise ValidationError("计提草稿已失效：当前期间没有可计提计划，请废弃后重新生成")

    start, end = month_bounds(run.period_year, run.period_month)
    if (voucher.posting_date.year, voucher.posting_date.month) != (
        run.period_year,
        run.period_month,
    ):
        raise ValidationError(
            "计提草稿的记账日期已被改到生成期间之外，请废弃后重新生成"
        )
    for entry in voucher.entries:
        links = list(
            session.scalars(
                select(EntryLedgerObject).where(
                    EntryLedgerObject.entry_id == entry.id
                )
            )
        )
        if len(links) != 1 or links[0].object_id != run.object_id:
            raise ValidationError(
                "计提草稿的台账对象与生成计划不一致，请废弃后重新生成"
            )
    posted = _posted_for_object(
        session, ledger_object.id, plan.debit_account_id, start, end
    )
    remaining = plan.expected_minor - posted
    debit_entries = [entry for entry in voucher.entries if entry.debit_minor]
    credit_entries = [entry for entry in voucher.entries if entry.credit_minor]
    draft_amount = sum(entry.debit_minor for entry in debit_entries)
    if (
        len(debit_entries) != 1
        or len(credit_entries) != 1
        or debit_entries[0].account_id != plan.debit_account_id
        or credit_entries[0].account_id != plan.credit_account_id
    ):
        raise ValidationError("计提草稿的分录与生成计划不一致，请废弃后重新生成")
    if remaining <= 0 or draft_amount != remaining:
        raise ValidationError(
            f"计提草稿已失效：应计 {plan.expected_minor / 100:.2f} 元，"
            f"已计 {posted / 100:.2f} 元，剩余 {max(remaining, 0) / 100:.2f} 元，"
            f"草稿 {draft_amount / 100:.2f} 元；"
            "请修改草稿金额或废弃后重新生成"
        )


def _ensure_run(
    session: Session,
    ledger_id: int,
    ledger_object: LedgerObject,
    rule: str,
    year: int,
    month: int,
    builder,
) -> GenerationRun | None:
    request_key = f"gen:{rule}:{ledger_object.code}:{year:04d}-{month:02d}"
    existing = session.scalar(
        select(GenerationRun).where(
            GenerationRun.ledger_id == ledger_id,
            GenerationRun.request_key == request_key,
        )
    )
    if existing is not None:
        return None

    plan = builder(session, ledger_object, year, month)
    if plan is None:
        return None

    start, end = month_bounds(year, month)
    posted = _posted_for_object(
        session, ledger_object.id, plan.debit_account_id, start, end
    )
    difference = plan.expected_minor - posted

    if difference == 0:
        run = GenerationRun(
            ledger_id=ledger_id,
            object_id=ledger_object.id,
            rule=rule,
            period_year=year,
            period_month=month,
            request_key=request_key,
            status="skipped",
            message=(
                f"已足额计提：应计 {plan.expected_minor}，已计 {posted}"
            ),
        )
        session.add(run)
        session.flush()
        return run

    if difference < 0:
        run = GenerationRun(
            ledger_id=ledger_id,
            object_id=ledger_object.id,
            rule=rule,
            period_year=year,
            period_month=month,
            request_key=request_key,
            status="failed",
            message=(
                f"已计超过应计：应计 {plan.expected_minor}，已计 {posted}，"
                f"差额 {difference}，请人工检查"
            ),
        )
        session.add(run)
        session.flush()
        return run

    entries = [
        EntryDraft(
            account_id=plan.debit_account_id,
            debit_minor=difference,
            memo=plan.debit_memo,
            object_code=ledger_object.code,
        ),
        EntryDraft(
            account_id=plan.credit_account_id,
            credit_minor=difference,
            memo=plan.credit_memo,
            object_code=ledger_object.code,
        ),
    ]
    try:
        draft = create_draft(
            session,
            ledger_id,
            kind="normal",
            posting_date=end,
            entries=entries,
            description=plan.description,
        )
        run = GenerationRun(
            ledger_id=ledger_id,
            object_id=ledger_object.id,
            rule=rule,
            period_year=year,
            period_month=month,
            request_key=request_key,
            status="draft",
            voucher_id=draft.id,
            message=(
                f"应计 {plan.expected_minor}，已计 {posted}，差额 {difference}"
            ),
        )
    except (ValidationError, NotFoundError) as exc:
        run = GenerationRun(
            ledger_id=ledger_id,
            object_id=ledger_object.id,
            rule=rule,
            period_year=year,
            period_month=month,
            request_key=request_key,
            status="failed",
            message=str(exc)[:255],
        )
    session.add(run)
    session.flush()
    return run


def _purpose_account(
    session: Session, object_id: int, purpose: str
) -> Account | None:
    return session.scalar(
        select(Account)
        .join(
            LedgerObjectAccount,
            LedgerObjectAccount.account_id == Account.id,
        )
        .where(
            LedgerObjectAccount.object_id == object_id,
            LedgerObjectAccount.purpose == purpose,
        )
    )


def _purpose_balance(
    session: Session,
    object_id: int,
    purpose: str,
    *,
    credit_positive: bool,
    as_of: date | None = None,
) -> int:
    account_ids = [
        account_id
        for account_id in session.scalars(
            select(LedgerObjectAccount.account_id).where(
                LedgerObjectAccount.object_id == object_id,
                LedgerObjectAccount.purpose == purpose,
            )
        )
    ]
    if not account_ids:
        return 0
    statement = (
        select(
            func.coalesce(func.sum(VoucherEntry.debit_minor), 0),
            func.coalesce(func.sum(VoucherEntry.credit_minor), 0),
        )
        .select_from(VoucherEntry)
        .join(Voucher, Voucher.id == VoucherEntry.voucher_id)
        .join(EntryLedgerObject, EntryLedgerObject.entry_id == VoucherEntry.id)
        .where(
            Voucher.status == "posted",
            EntryLedgerObject.object_id == object_id,
            VoucherEntry.account_id.in_(account_ids),
        )
    )
    if as_of is not None:
        statement = statement.where(Voucher.posting_date <= as_of)
    debit_total, credit_total = session.execute(statement).one()
    debit = int(debit_total or 0)
    credit = int(credit_total or 0)
    return credit - debit if credit_positive else debit - credit


def _posted_for_object(
    session: Session,
    object_id: int,
    account_id: int,
    start: date,
    end: date,
) -> int:
    """目标期间内已过账的借方金额（折旧/摊销/利息费用）。"""
    return int(
        session.scalar(
            select(func.coalesce(func.sum(VoucherEntry.debit_minor), 0))
            .select_from(VoucherEntry)
            .join(Voucher, Voucher.id == VoucherEntry.voucher_id)
            .join(EntryLedgerObject, EntryLedgerObject.entry_id == VoucherEntry.id)
            .where(
                Voucher.status == "posted",
                EntryLedgerObject.object_id == object_id,
                VoucherEntry.account_id == account_id,
                Voucher.posting_date >= start,
                Voucher.posting_date <= end,
            )
        )
        or 0
    )


def _plan_depreciation(
    session: Session, ledger_object: LedgerObject, year: int, month: int
) -> GenerationPlan | None:
    if ledger_object.in_service_date is None or not ledger_object.useful_life_months:
        return None
    card = session.get(AssetCard, ledger_object.id)
    ledger = session.get(Ledger, ledger_object.ledger_id)
    policy_start = (
        ledger.depreciation_policy_start_date if ledger is not None else None
    )
    disposed = card.disposed_date if card is not None else None

    months = ledger_object.useful_life_months
    if policy_start is not None and (year, month) < (
        policy_start.year,
        policy_start.month,
    ):
        # 政策生效前的月份不补提、不追溯：历史样账保持原样。
        return None
    policy_active = policy_start is not None
    if policy_active:
        # 新政策：处置当月仍计提，次月停止。
        if disposed is not None and (year, month) > (
            disposed.year,
            disposed.month,
        ):
            return None
        in_service = ledger_object.in_service_date
        policy_month_start = date(policy_start.year, policy_start.month, 1)
        # 判定存量资产是否已开始计提：政策生效月前一日的累计折旧。
        # 已计提的沿用原起提月，不重置、不重复；从未计提过的资产才按
        # “次月起提”，且首期不早于政策生效月，避免少提一期永远补不平。
        prior_accumulated = _purpose_balance(
            session,
            ledger_object.id,
            "accum_depreciation",
            credit_positive=True,
            as_of=policy_month_start - timedelta(days=1),
        )
        if prior_accumulated > 0:
            index = month_index(in_service, year, month)
        else:
            first = _next_month_date(in_service)
            if (first.year, first.month) < (
                policy_start.year,
                policy_start.month,
            ):
                first = policy_month_start
            index = month_index(first, year, month)
    else:
        # 旧政策：可使用当月起提，处置当月停提（历史样账口径，保持兼容）。
        if disposed is not None:
            return None
        index = month_index(ledger_object.in_service_date, year, month)
    if index < 1 or index > months:
        return None

    _, month_end = month_bounds(year, month)
    # 政策生效后处置当月仍要计提，但处置凭证通常在处置日冲减原值；按月末取数
    # 会取到已经被冲减的成本而漏提当月折旧。成本取数截止到处置日前一天；
    # 未处置或处置月之后的月份等价于取月末（之后月份已在上方返回 None）。
    cost_as_of = month_end
    if policy_active and disposed is not None:
        cost_as_of = min(month_end, disposed - timedelta(days=1))
    cost = _purpose_balance(
        session, ledger_object.id, "cost", credit_positive=False, as_of=cost_as_of
    )
    if policy_active and cost < ASSET_EXPENSE_THRESHOLD_MINOR:
        # 2,000 元以下由数据侧费用化；生成侧不再计提，也不产生负差异常。
        return None
    # 新政策残值为 0，直接以处置前成本为基数；旧政策（NULL）仍按成本减残值，
    # 历史样账口径保持不变。
    residual = 0 if policy_active else (ledger_object.residual_minor or 0)
    base = cost - residual
    if base <= 0:
        return None
    monthly = base // months
    expected = base - monthly * (months - 1) if index == months else monthly
    if expected <= 0:
        return None

    expense = _purpose_account(session, ledger_object.id, "depreciation_expense")
    accumulated = _purpose_account(session, ledger_object.id, "accum_depreciation")
    if expense is None or accumulated is None:
        return None
    return GenerationPlan(
        expected_minor=expected,
        debit_account_id=expense.id,
        credit_account_id=accumulated.id,
        debit_memo=f"{ledger_object.name}折旧",
        credit_memo=f"{ledger_object.name}累计折旧",
        description=f"{ledger_object.name} {year}-{month:02d} 折旧",
    )


def _plan_amortization(
    session: Session, ledger_object: LedgerObject, year: int, month: int
) -> GenerationPlan | None:
    card = session.get(PrepaidCard, ledger_object.id)
    if card is None:
        return None
    months = card.benefit_months
    index = month_index(card.benefit_start, year, month)
    if index < 1 or index > months:
        return None

    monthly = card.total_minor // months
    expected = (
        card.total_minor - monthly * (months - 1)
        if index == months
        else monthly
    )
    if expected <= 0:
        return None

    expense = _purpose_account(session, ledger_object.id, "amortization_expense")
    prepaid = _purpose_account(session, ledger_object.id, "prepaid")
    if expense is None or prepaid is None:
        return None
    return GenerationPlan(
        expected_minor=expected,
        debit_account_id=expense.id,
        credit_account_id=prepaid.id,
        debit_memo=f"{ledger_object.name}摊销",
        credit_memo=f"{ledger_object.name}冲减预付",
        description=f"{ledger_object.name} {year}-{month:02d} 摊销",
    )


def _plan_loan_interest(
    session: Session, ledger_object: LedgerObject, year: int, month: int
) -> GenerationPlan | None:
    card = session.get(LoanCard, ledger_object.id)
    if card is None or card.repayment_mode == "manual" or card.annual_rate_bp <= 0:
        return None

    _, end = month_bounds(year, month)
    remaining = _purpose_balance(
        session, ledger_object.id, "principal", credit_positive=True, as_of=end
    )
    if remaining <= 0:
        return None
    interest = remaining * card.annual_rate_bp // (10000 * 12)
    if interest <= 0:
        return None

    expense = _purpose_account(session, ledger_object.id, "interest")
    payable = _purpose_account(session, ledger_object.id, "interest_payable")
    if expense is None or payable is None:
        return None
    return GenerationPlan(
        expected_minor=interest,
        debit_account_id=expense.id,
        credit_account_id=payable.id,
        debit_memo=f"{ledger_object.name}利息",
        credit_memo=f"{ledger_object.name}应付利息",
        description=f"{ledger_object.name} {year}-{month:02d} 计提利息",
    )
