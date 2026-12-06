"""合约服务：目前先落地房租合同与义务计划。

合同条款是预期义务来源；计划只存金额与日期，不存已提/已付余额。

付款月份口径（A05，与首页付款预测共用 iter_contract_payment_months）：
- 月份从合同起始日所在月开始，到合同结束日所在月结束；
- 每月应付日 = min(条款 due_day, 当月最后一天)；
- 只有应付日 <= 合同结束日才计入该月：合同在月中结束且应付日晚于结束日时，
  终止月不列整月（例：2027-05-19 到期、due_day=20，不列 2027-05）；
- 起始月一律计入，即使该月应付日早于起租日或已经过去（首期付款发生在起租月）；
- 付款按整月列示，不做按天折算。
"""

from __future__ import annotations

import calendar
from dataclasses import dataclass
from datetime import date, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import Contract, Ledger, ObligationSchedule, RentContractTerms
from ..models.ledger import utcnow
from .errors import NotFoundError, ValidationError

CYCLES = {
    "monthly": 1,
    "quarterly": 3,
    "semi_annual": 6,
    "annual": 12,
}


def _month_end(year: int, month: int) -> date:
    return date(year, month, calendar.monthrange(year, month)[1])


def _add_months(year: int, month: int, offset: int) -> tuple[int, int]:
    index = (year * 12 + month - 1) + offset
    return index // 12, index % 12 + 1


def _months_between(start: date, end: date) -> list[tuple[int, int]]:
    months: list[tuple[int, int]] = []
    year, month = start.year, start.month
    while (year, month) <= (end.year, end.month):
        months.append((year, month))
        year, month = _add_months(year, month, 1)
    return months


def _due_date(year: int, month: int, day: int) -> date:
    last = calendar.monthrange(year, month)[1]
    return date(year, month, min(day, last))


@dataclass(frozen=True)
class ContractPaymentMonth:
    """合同月度付款：自然月首日与该月应付日。"""

    month: date
    due_date: date


def _payment_falls_within_contract(contract: Contract, due_date: date) -> bool:
    """应付日不得晚于合同结束日；未写结束日的合同由调用方限定月份。"""
    return contract.end_date is None or due_date <= contract.end_date


def iter_contract_payment_months(
    contract: Contract,
    terms: RentContractTerms,
    *,
    start: date | None = None,
    end: date | None = None,
) -> list[ContractPaymentMonth]:
    """按合同边界逐月生成应付款月份；付款预测与义务计划共用此口径（A05）。

    口径：
    - 起始月 = max(合同起始日所在月, start 所在月)；起始月一律计入，
      即使该月应付日早于起租日或已经过去（首期付款发生在起租月）；
    - 结束月 = min(合同结束日所在月, end 所在月)；
    - 每月应付日 = min(条款 due_day, 当月最后一天)；只有应付日
      <= 合同结束日才计入该月。合同在月中结束且应付日晚于结束日时，
      终止月不列整月（例：2027-05-19 到期、due_day=20 不列 2027-05）；
    - 计划按整月列示，不做按天折算；起止日只筛选月份，不切分期次。
    """
    first = contract.start_date
    if start is not None:
        first = max(first, start)
    last = contract.end_date
    if last is None:
        last = end
    elif end is not None:
        last = min(last, end)
    if last is None:
        return []
    if (first.year, first.month) > (last.year, last.month):
        return []

    due_day = terms.due_day or 1
    months: list[ContractPaymentMonth] = []
    year, month = first.year, first.month
    while (year, month) <= (last.year, last.month):
        due = _due_date(year, month, due_day)
        if _payment_falls_within_contract(contract, due):
            months.append(ContractPaymentMonth(date(year, month, 1), due))
        year, month = _add_months(year, month, 1)
    return months


def create_rent_contract(
    session: Session,
    ledger_id: int,
    *,
    title: str,
    property_address: str,
    monthly_rent_minor: int,
    deposit_minor: int = 0,
    payment_cycle: str = "monthly",
    due_day: int = 1,
    start_date: date,
    end_date: date,
    term_months: int | None = None,
    counterparty: str | None = None,
    includes_property_fee: bool = False,
    property_fee_minor: int = 0,
    escalation_note: str | None = None,
    idempotency_key: str | None = None,
    status: str = "active",
) -> Contract:
    if session.get(Ledger, ledger_id) is None:
        raise NotFoundError("账套不存在")
    if not title.strip() or not property_address.strip():
        raise ValidationError("合同名称与标的不能为空")
    if monthly_rent_minor <= 0:
        raise ValidationError("月租金必须大于零")
    if deposit_minor < 0 or property_fee_minor < 0:
        raise ValidationError("押金和物业费不能为负")
    if payment_cycle not in CYCLES:
        raise ValidationError(f"不支持的付款周期：{payment_cycle}")
    if not 1 <= due_day <= 31:
        raise ValidationError("应付日必须在 1–31 之间")
    if end_date < start_date:
        raise ValidationError("合同结束日不能早于开始日")
    if term_months is not None and term_months <= 0:
        raise ValidationError("租期月数必须大于零")
    if status not in ("draft", "active", "ended", "void"):
        raise ValidationError("不支持的合同状态")

    if idempotency_key:
        existing = session.scalar(
            select(Contract).where(
                Contract.ledger_id == ledger_id,
                Contract.idempotency_key == idempotency_key,
            )
        )
        if existing is not None:
            return existing

    contract = Contract(
        ledger_id=ledger_id,
        domain="rent",
        title=title.strip(),
        counterparty=counterparty,
        start_date=start_date,
        end_date=end_date,
        status=status,
        idempotency_key=idempotency_key,
        created_at=utcnow(),
    )
    session.add(contract)
    session.flush()
    terms = RentContractTerms(
        contract_id=contract.id,
        property_address=property_address.strip(),
        monthly_rent_minor=monthly_rent_minor,
        deposit_minor=deposit_minor,
        payment_cycle=payment_cycle,
        due_day=due_day,
        includes_property_fee=includes_property_fee,
        property_fee_minor=property_fee_minor,
        escalation_note=escalation_note,
    )
    session.add(terms)
    session.flush()
    _generate_schedules(session, contract, terms, term_months=term_months)
    session.flush()
    return contract


def _generate_schedules(
    session: Session,
    contract: Contract,
    terms: RentContractTerms,
    *,
    term_months: int | None = None,
) -> None:
    """按合同边界生成 rent 与附带义务计划，与付款预测共用终止规则。

    term_months 为空时按自然月生成（月份集合来自
    iter_contract_payment_months）；给出时按起租日锚定的连续期次生成。
    两种模式都只保留应付日 <= 合同结束日的月份/期次，应付日晚于结束日
    的终止月不生成整月计划（A05）。
    """
    cycle = CYCLES[terms.payment_cycle]
    entries: list[tuple[date, date, date]] = []
    if term_months:
        for index in range(term_months):
            period_start = _add_months_date(contract.start_date, index)
            if contract.end_date is not None and period_start > contract.end_date:
                break
            period_end = (
                _add_months_date(contract.start_date, index + 1)
                - timedelta(days=1)
            )
            if contract.end_date is not None:
                period_end = min(period_end, contract.end_date)
            anchor = _add_months_date(
                contract.start_date, (index // cycle) * cycle
            )
            due = _due_date(anchor.year, anchor.month, terms.due_day)
            if not _payment_falls_within_contract(contract, due):
                continue
            entries.append((period_start, period_end, due))
    else:
        allowed = {
            item.month
            for item in iter_contract_payment_months(contract, terms)
        }
        start_index = (
            contract.start_date.year * 12 + contract.start_date.month - 1
        )
        for year, month in _months_between(
            contract.start_date, contract.end_date
        ):
            month_start = date(year, month, 1)
            if month_start not in allowed:
                continue
            cycle_start = (
                ((year * 12 + month - 1) - start_index) // cycle
            ) * cycle
            due_year, due_month = _add_months(
                contract.start_date.year,
                contract.start_date.month,
                cycle_start,
            )
            due = _due_date(due_year, due_month, terms.due_day)
            entries.append((month_start, _month_end(year, month), due))

    for period_start, period_end, due in entries:
        session.add(
            ObligationSchedule(
                contract_id=contract.id,
                kind="rent",
                period_start=period_start,
                period_end=period_end,
                due_date=due,
                amount_minor=terms.monthly_rent_minor,
                status="planned",
            )
        )
        if terms.includes_property_fee and terms.property_fee_minor > 0:
            session.add(
                ObligationSchedule(
                    contract_id=contract.id,
                    kind="property_fee",
                    period_start=period_start,
                    period_end=period_end,
                    due_date=period_start,
                    amount_minor=terms.property_fee_minor,
                    status="planned",
                )
            )
    if terms.deposit_minor > 0:
        session.add(
            ObligationSchedule(
                contract_id=contract.id,
                kind="deposit",
                period_start=None,
                period_end=None,
                due_date=contract.start_date,
                amount_minor=terms.deposit_minor,
                status="planned",
                note="押金一次性支付",
            )
        )


def ensure_rent_schedules(
    session: Session,
    contract_id: int,
    *,
    start_date: date,
    end_date: date,
    due_date: date | None = None,
) -> list[ObligationSchedule]:
    """补齐房租合同缺失的自然月 rent 义务计划（只补缺，不改已有计划）。

    口径（docs/DIMENSION_PIVOT_AND_CLOSEOUT_PLAN.md 第 8.1 节，A05 起与
    付款预测共用 iter_contract_payment_months）：
    - 只处理 domain=rent 且 active/ended 的合同；
    - 逐自然月检查，缺失月份补建 period_start=月首、period_end=月末、
      amount=合同月租、status=planned 的计划；
    - 覆盖判定：任一现有 rent 计划的 [period_start, period_end] 与目标自然月
      相交即视为该月已覆盖，不再补月初计划（兼容 20 日起算等非月首计划）；
    - 月份边界与付款预测一致：从 max(start_date, 合同起始日) 所在月到
      min(end_date, 合同结束日) 所在月；每月应付日 = min(due_day, 月末)，
      只有应付日 <= 合同结束日才补。因此合同在月中结束且应付日晚于结束日时，
      终止月不补整月（例：2027-05-19 到期、due_day=25 只补到 2027-04），
      也不会越过结束日所在月生成 2027-06 及以后计划；
    - due_date 显式传入时统一采用；否则采用共享边界算出的该月应付日
      （超出当月天数时取月末）；
    - 幂等：已覆盖月份不重复补建，不修改任何已有计划。

    返回本次新建的计划列表；重复执行返回空列表。
    """
    if end_date < start_date:
        raise ValidationError("补齐计划的开始日期不能晚于结束日期")
    contract = session.get(Contract, contract_id)
    if contract is None:
        raise NotFoundError("合同不存在")
    if contract.domain != "rent" or contract.status not in ("active", "ended"):
        raise ValidationError("只能为生效中或已结束的房租合同补齐计划")
    terms = session.get(RentContractTerms, contract.id)
    if terms is None:
        raise ValidationError("房租合同缺少租金条款")
    if terms.monthly_rent_minor <= 0:
        raise ValidationError("合同月租必须大于零")

    first = max(start_date, contract.start_date)
    last = end_date
    if contract.end_date is not None:
        last = min(last, contract.end_date)
    if last < first:
        return []

    # 覆盖区间：现有 rent 计划可能不是月首（例如真实合同 20 日起租），
    # 只看 period_start==月首 会把交叠月份误判为缺失并补出重复计划。
    covered_intervals = [
        (interval_start, interval_end or interval_start)
        for interval_start, interval_end in session.execute(
            select(
                ObligationSchedule.period_start,
                ObligationSchedule.period_end,
            ).where(
                ObligationSchedule.contract_id == contract.id,
                ObligationSchedule.kind == "rent",
                ObligationSchedule.period_start.is_not(None),
            )
        )
    ]
    created: list[ObligationSchedule] = []
    for item in iter_contract_payment_months(
        contract, terms, start=first, end=last
    ):
        period_start = item.month
        period_end = _month_end(period_start.year, period_start.month)
        covered = any(
            interval_start <= period_end and interval_end >= period_start
            for interval_start, interval_end in covered_intervals
        )
        if covered:
            continue
        schedule = ObligationSchedule(
            contract_id=contract.id,
            kind="rent",
            period_start=period_start,
            period_end=period_end,
            due_date=due_date if due_date is not None else item.due_date,
            amount_minor=terms.monthly_rent_minor,
            status="planned",
        )
        session.add(schedule)
        created.append(schedule)
    session.flush()
    return created


def _add_months_date(start: date, offset: int) -> date:
    year, month = _add_months(start.year, start.month, offset)
    last = calendar.monthrange(year, month)[1]
    return date(year, month, min(start.day, last))


def list_contracts(
    session: Session, ledger_id: int, *, domain: str | None = None
) -> list[Contract]:
    statement = select(Contract).where(Contract.ledger_id == ledger_id)
    if domain:
        statement = statement.where(Contract.domain == domain)
    return list(session.scalars(statement.order_by(Contract.start_date, Contract.id)))
