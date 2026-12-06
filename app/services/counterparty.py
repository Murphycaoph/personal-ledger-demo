"""模式 B 往来：采购/销售确认凭证与结算凭证服务。

业务形态（模式 B 两张凭证）：

- 现购：确认凭证（借 费用/资产，贷 应付账款）+ 结算凭证
  （借 应付账款，贷 银行/信用卡）；
- 赊购：只生成确认凭证，应付余额保留；后续 settle_payable 分次或全额结算；
- 现销/赊销与采购对称（应收 1201、收入；结算 借 银行/信用卡，贷 应收）。

约定：

- 所有凭证写入只走 ``posting.post_voucher``，本模块不直接 INSERT 凭证/分录；
- 摘要统一走 ``summary.build_summary`` / ``build_entry_memo``（全角竖线六段）；
- 两张凭证在同一 ``session.begin_nested()`` 保存点内完成，任一失败整笔回滚；
- 金额一律整数分；结算金额不得超过确认金额的未结部分（本版不做部分确认，
  但后续结算支持部分金额）；
- 台账不存余额：未结金额由 ``open_amount`` 从确认分录与核销行实时汇总。
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..models import (
    Account,
    CounterpartySettlement,
    DimensionItem,
    DimensionType,
    EntryDimension,
    EntrySource,
    Ledger,
    Voucher,
    VoucherEntry,
)
from ..money import MAX_CENTS
from .drafts import link_source
from .dimensions import counterparty_aux_type
from .errors import ConflictError, NotFoundError, ValidationError
from .posting import EntryDraft, assert_request_key_payload, post_voucher
from .summary import EMPTY, build_entry_memo, build_summary, parse_summary

#: 结算方向：应付（供应商）/ 应收（客户）
PAYABLE = "payable"
RECEIVABLE = "receivable"

#: 确认与结算凭证的业务类型（summary.BUSINESS_TYPES）
PURCHASE_TYPE = "PUR"
SALE_TYPE = "SAL"
PAYABLE_SETTLEMENT_TYPE = "SET-AP"
RECEIVABLE_SETTLEMENT_TYPE = "SET-AR"


@dataclass(frozen=True)
class BusinessVouchers:
    """一次模式 B 业务的凭证结果。

    - 现购/现销：confirmation 与 settlement 都有值；
    - 赊购/赊销：只有 confirmation，settlement 与 settlement_row 为 None；
    - settle_payable / settle_receivable：confirmation 为原确认凭证，
      settlement 为本次结算凭证，settlement_row 为核销记录。
    """

    confirmation: Voucher
    settlement: Voucher | None = None
    settlement_row: CounterpartySettlement | None = None


# ---------------------------------------------------------------------------
# 公共校验
# ---------------------------------------------------------------------------


def _require_ledger(session: Session, ledger_id: int) -> Ledger:
    ledger = session.get(Ledger, ledger_id)
    if ledger is None:
        raise NotFoundError("账套不存在")
    return ledger


def _positive_amount(value: object, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValidationError(f"{field}必须是整数分")
    if value <= 0:
        raise ValidationError(f"{field}必须大于零")
    if value > MAX_CENTS:
        raise ValidationError(f"{field}超出允许范围")
    return value


def _resolve_counterparty_item(
    session: Session,
    ledger_id: int,
    item_id: int,
    expected_type: str,
    *,
    require_active: bool = True,
) -> tuple[DimensionItem, DimensionType]:
    """定位往来维度项并校验账套、类型与启用状态。"""
    item = session.get(DimensionItem, item_id)
    if item is None:
        raise NotFoundError(f"往来对象不存在：{item_id}")
    if item.ledger_id != ledger_id:
        raise ValidationError("往来对象不属于本账套")
    dimension_type = session.get(DimensionType, item.type_id)
    if dimension_type is None or dimension_type.ledger_id != ledger_id:
        raise ValidationError("往来对象的维度类型不存在或不属于本账套")
    if dimension_type.code != expected_type:
        label = "供应商" if expected_type == "supplier" else "客户"
        raise ValidationError(f"往来对象 {item.code} 不是{label}类型")
    if require_active and (not item.active or not dimension_type.active):
        raise ValidationError(f"往来对象已停用：{item.code}")
    return item, dimension_type


def _require_posting_account(
    session: Session,
    ledger_id: int,
    account_id: int,
    *,
    prefixes: tuple[str, ...],
    label: str,
) -> Account:
    account = session.get(Account, account_id)
    if account is None or account.ledger_id != ledger_id:
        raise ValidationError(f"{label}不属于本账套")
    if not account.is_leaf:
        raise ValidationError(f"{label}必须是末级科目：{account.code} {account.name}")
    if not account.is_active:
        raise ValidationError(f"{label}未启用：{account.code} {account.name}")
    if not any(account.code.startswith(prefix) for prefix in prefixes):
        allowed = "/".join(prefixes)
        raise ValidationError(
            f"{label}必须是 {allowed} 前缀的末级科目：{account.code} {account.name}"
        )
    return account


def _require_settle_account(
    session: Session, ledger_id: int, account_id: int
) -> Account:
    account = session.get(Account, account_id)
    if account is None or account.ledger_id != ledger_id:
        raise ValidationError("结算账户不属于本账套")
    if not account.is_leaf:
        raise ValidationError("结算账户必须是末级科目")
    if not account.is_active:
        raise ValidationError(f"结算账户未启用：{account.code} {account.name}")
    if not (account.is_cash or account.code.startswith("2001")):
        raise ValidationError(
            "结算账户必须是银行/现金账户或信用卡科目："
            f"{account.code} {account.name}"
        )
    return account


def _reject_counterparty_dimensions(
    entries: list[EntryDraft], field: str
) -> None:
    """确认凭证的费用/资产、收入行不得直接挂客户/供应商维度。"""
    for index, entry in enumerate(entries, start=1):
        dimensions = entry.dimensions or ()
        if isinstance(dimensions, (str, bytes)):
            continue  # 结构错误交给 post_voucher 统一报错
        try:
            pairs = list(dimensions)
        except TypeError:
            continue
        for pair in pairs:
            if (
                isinstance(pair, (tuple, list))
                and len(pair) == 2
                and pair[0] in ("customer", "supplier")
            ):
                raise ValidationError(
                    f"{field}第 {index} 行不能直接挂客户/供应商维度；"
                    "往来维度只能挂在应收/应付行"
                )


def _net_amount(entries: list[EntryDraft], field: str) -> int:
    """按借方减贷方汇总确认金额；必须为正整数分。"""
    total = 0
    for index, entry in enumerate(entries, start=1):
        debit = entry.debit_minor
        credit = entry.credit_minor
        if isinstance(debit, bool) or not isinstance(debit, int):
            raise ValidationError(f"{field}第 {index} 行借方必须是整数分")
        if isinstance(credit, bool) or not isinstance(credit, int):
            raise ValidationError(f"{field}第 {index} 行贷方必须是整数分")
        total += debit - credit
    if total <= 0:
        raise ValidationError(f"{field}必须大于零")
    return total


def _request_key(base: str | None, suffix: str) -> str | None:
    if base is None:
        return None
    key = f"{base}:{suffix}"
    if len(key) > 64:
        raise ValidationError("幂等键过长：追加凭证后缀后超过 64 个字符")
    return key


def _counterparty_label(item: DimensionItem) -> str:
    return f"{item.code} {item.name}".strip()


def _find_entry(voucher: Voucher, *, account_id: int, side: str) -> VoucherEntry:
    amount_attr = "debit_minor" if side == "debit" else "credit_minor"
    for entry in voucher.entries:
        if entry.account_id == account_id and getattr(entry, amount_attr) > 0:
            return entry
    raise ValidationError(
        f"凭证 {voucher.number or voucher.id} 缺少{side}方向的"
        f"目标科目分录：{account_id}"
    )


def _assert_request_key_voucher(
    session: Session,
    voucher: Voucher,
    *,
    ledger_id: int,
    posting_date: date,
    entries: list[EntryDraft],
    label: str,
) -> None:
    """幂等键命中的凭证必须与本笔业务完全一致，否则视为键被占用。

    校验统一委托 posting.assert_request_key_payload（与通用过账入口同一
    实现），本函数只保留模式 B 的调用习惯与错误 label，避免第二套比对逻辑。
    """
    assert_request_key_payload(
        session,
        voucher,
        ledger_id=ledger_id,
        kind="normal",
        posting_date=posting_date,
        entries=entries,
        label=label,
    )


def _find_existing_settlement(
    session: Session,
    confirmation_entry_id: int,
    settlement_entry_id: int | None = None,
) -> CounterpartySettlement | None:
    statement = select(CounterpartySettlement).where(
        CounterpartySettlement.confirmation_entry_id == confirmation_entry_id
    )
    if settlement_entry_id is not None:
        statement = statement.where(
            CounterpartySettlement.settlement_entry_id == settlement_entry_id
        )
    return session.scalar(statement)


def _settlement_is_effective(
    session: Session,
    row: CounterpartySettlement,
    as_of: date | None,
) -> bool:
    """结算行在指定截止日是否仍有效。

    - 原结算凭证必须 posted；
    - as_of 不为空时，结算凭证记账日不得晚于 as_of；
    - 已被已记账冲销凭证冲销的，冲销日记账日 <= as_of 时失效；
    - as_of 为空（当前视图）时，任何已记账冲销都视为失效。
    """
    voucher = session.get(Voucher, row.settlement_voucher_id)
    if voucher is None or voucher.status != "posted":
        return False
    if as_of is not None and voucher.posting_date > as_of:
        return False
    reversal = session.scalar(
        select(Voucher).where(
            Voucher.reversal_of_id == voucher.id,
            Voucher.status == "posted",
        )
    )
    if reversal is not None:
        if as_of is None or reversal.posting_date <= as_of:
            return False
    return True


def _settled_amount(
    session: Session,
    confirmation_entry_id: int,
    as_of: date | None = None,
) -> int:
    """确认分录在截止日仍有效的已结算金额。"""
    rows = session.scalars(
        select(CounterpartySettlement).where(
            CounterpartySettlement.confirmation_entry_id
            == confirmation_entry_id
        )
    )
    return sum(
        row.amount_minor
        for row in rows
        if _settlement_is_effective(session, row, as_of)
    )


def _link_raw_if_absent(
    session: Session, entry_id: int, raw_transaction_id: int
) -> None:
    """绑定原始流水；同一分录已绑定同一流水时保持幂等。"""
    existing = session.scalar(
        select(EntrySource).where(EntrySource.entry_id == entry_id)
    )
    if existing is not None:
        if existing.raw_transaction_id == raw_transaction_id:
            return
        raise ConflictError("该结算分录已绑定其他原始流水")
    link_source(session, entry_id, raw_transaction_id)


# ---------------------------------------------------------------------------
# 确认分录定位与未结金额
# ---------------------------------------------------------------------------


def _require_confirmation_entry(
    session: Session, ledger_id: int, entry_id: int, direction: str
) -> tuple[VoucherEntry, Voucher, Account, DimensionItem, DimensionType, int]:
    """定位确认分录并校验方向、往来科目与往来维度。"""
    entry = session.get(VoucherEntry, entry_id)
    if entry is None:
        raise NotFoundError(f"确认分录不存在：{entry_id}")
    voucher = session.get(Voucher, entry.voucher_id)
    if voucher is None or voucher.ledger_id != ledger_id:
        raise ValidationError("确认分录不属于本账套")
    if voucher.status != "posted":
        raise ValidationError("只能结算已记账的确认分录")
    account = session.get(Account, entry.account_id)
    if account is None or account.ledger_id != ledger_id:
        raise ValidationError("确认分录科目不属于本账套")

    if direction == PAYABLE:
        prefix, label, type_code = "2201", "应付账款", "supplier"
        if entry.debit_minor:
            raise ValidationError("确认分录方向不符：应付确认应为贷方")
        confirmed_minor = entry.credit_minor
    elif direction == RECEIVABLE:
        prefix, label, type_code = "1201", "应收账款", "customer"
        if entry.credit_minor:
            raise ValidationError("确认分录方向不符：应收确认应为借方")
        confirmed_minor = entry.debit_minor
    else:
        raise ValidationError(f"未知的结算方向：{direction}")

    if not account.code.startswith(prefix):
        raise ValidationError(
            f"确认分录科目必须是 {prefix} {label}：{account.code} {account.name}"
        )
    confirmed_minor = _positive_amount(confirmed_minor, "确认分录金额")

    row = session.execute(
        select(DimensionItem, DimensionType)
        .join(EntryDimension, EntryDimension.item_id == DimensionItem.id)
        .join(DimensionType, DimensionType.id == DimensionItem.type_id)
        .where(
            EntryDimension.entry_id == entry.id,
            DimensionType.code == type_code,
            DimensionItem.ledger_id == ledger_id,
        )
    ).first()
    if row is None:
        object_label = "供应商" if type_code == "supplier" else "客户"
        raise ValidationError(f"确认分录缺少{object_label}维度，不能结算")
    item, dimension_type = row
    return entry, voucher, account, item, dimension_type, confirmed_minor


def open_amount(
    session: Session,
    confirmation_entry_id: int,
    as_of: date | None = None,
) -> int:
    """确认金额减已结算金额；供往来辅助账与后续报表复用。

    确认分录必须挂在往来科目（1201/1202/2201/2204）上。方向按科目
    余额方向取值：供应商取贷方（预付取借方），客户取借方（预收取贷方）。
    已结算金额从 ``counterparty_settlements`` 实时汇总，台账不存余额；
    as_of 不为空时只计截止日仍有效的核销（结算凭证已冲销的排除）。
    """
    entry = session.get(VoucherEntry, confirmation_entry_id)
    if entry is None:
        raise NotFoundError(f"确认分录不存在：{confirmation_entry_id}")
    account = session.get(Account, entry.account_id)
    if account is None:
        raise ValidationError("确认分录科目不存在")
    aux_type = counterparty_aux_type(account)
    if aux_type == "supplier":
        confirmed = entry.credit_minor or entry.debit_minor
    elif aux_type == "customer":
        confirmed = entry.debit_minor or entry.credit_minor
    else:
        raise ValidationError(
            f"分录科目 {account.code} 不是客户/供应商往来科目"
        )
    settled = _settled_amount(session, confirmation_entry_id, as_of)
    remaining = confirmed - settled
    if remaining < 0:
        raise ValidationError(
            f"已结算金额 {settled} 分超过确认金额 {confirmed} 分"
        )
    return remaining


# ---------------------------------------------------------------------------
# 结算凭证
# ---------------------------------------------------------------------------


def _post_settlement(
    session: Session,
    ledger: Ledger,
    *,
    direction: str,
    item: DimensionItem,
    account: Account,
    settle_account: Account,
    confirmation: Voucher,
    confirmation_entry: VoucherEntry,
    posting_date: date,
    amount_minor: int,
    item_label: str,
    period_label: str,
    source_label: str | None,
    note: str | None,
    request_key: str | None,
    evidence_attachment_ids: list[int] | None = None,
) -> tuple[Voucher, CounterpartySettlement]:
    """生成结算凭证并登记核销行；重复幂等键返回已有结果。"""
    label = _counterparty_label(item)
    if direction == PAYABLE:
        business_type = PAYABLE_SETTLEMENT_TYPE
        entries = [
            EntryDraft(
                account_id=account.id,
                debit_minor=amount_minor,
                memo=build_entry_memo(
                    business_type, counterparty=label, role="借-应付"
                ),
                dimensions=(("supplier", item.code),),
            ),
            EntryDraft(
                account_id=settle_account.id,
                credit_minor=amount_minor,
                memo=build_entry_memo(
                    business_type, counterparty=label, role="贷-结算"
                ),
            ),
        ]
        settlement_side = "debit"
    elif direction == RECEIVABLE:
        business_type = RECEIVABLE_SETTLEMENT_TYPE
        entries = [
            EntryDraft(
                account_id=settle_account.id,
                debit_minor=amount_minor,
                memo=build_entry_memo(
                    business_type, counterparty=label, role="借-结算"
                ),
            ),
            EntryDraft(
                account_id=account.id,
                credit_minor=amount_minor,
                memo=build_entry_memo(
                    business_type, counterparty=label, role="贷-应收"
                ),
                dimensions=(("customer", item.code),),
            ),
        ]
        settlement_side = "credit"
    else:
        raise ValidationError(f"未知的结算方向：{direction}")

    description = build_summary(
        business_type,
        counterparty=label,
        item=item_label,
        period=period_label,
        source=source_label,
        note=note,
    )
    settlement = post_voucher(
        session,
        ledger.id,
        kind="normal",
        posting_date=posting_date,
        entries=entries,
        description=description,
        request_key=request_key,
        evidence_attachment_ids=evidence_attachment_ids,
    )
    if request_key is not None:
        _assert_request_key_voucher(
            session,
            settlement,
            ledger_id=ledger.id,
            posting_date=posting_date,
            entries=entries,
            label="结算",
        )
    settlement_entry = _find_entry(
        settlement, account_id=account.id, side=settlement_side
    )
    existing = _find_existing_settlement(
        session, confirmation_entry.id, settlement_entry.id
    )
    if existing is not None:
        return settlement, existing
    used_entry = session.scalar(
        select(CounterpartySettlement).where(
            CounterpartySettlement.settlement_entry_id
            == settlement_entry.id
        )
    )
    if used_entry is not None:
        raise ConflictError(
            "该结算分录已用于其他确认分录的核销，不能重复使用"
        )
    row = CounterpartySettlement(
        ledger_id=ledger.id,
        counterparty_item_id=item.id,
        direction=direction,
        confirmation_voucher_id=confirmation.id,
        confirmation_entry_id=confirmation_entry.id,
        settlement_voucher_id=settlement.id,
        settlement_entry_id=settlement_entry.id,
        amount_minor=amount_minor,
    )
    session.add(row)
    session.flush()
    return settlement, row


def _settle_account_entry(
    settlement: Voucher, settle_account_id: int, *, side: str
) -> VoucherEntry:
    return _find_entry(settlement, account_id=settle_account_id, side=side)


# ---------------------------------------------------------------------------
# 采购
# ---------------------------------------------------------------------------


def post_purchase(
    session: Session,
    ledger_id: int,
    *,
    posting_date: date,
    counterparty_item_id: int,
    payable_account_id: int,
    expense_entries: list[EntryDraft],
    item_label: str,
    period_label: str,
    source_label: str | None = None,
    note: str | None = None,
    settle_account_id: int | None = None,
    settle_date: date | None = None,
    raw_transaction_id: int | None = None,
    request_key: str | None = None,
    evidence_attachment_ids: list[int] | None = None,
) -> BusinessVouchers:
    """模式 B 采购：确认应付，可立即结算。

    - 确认凭证：给定费用/资产分录 + 贷 应付账款（2201 末级）；
    - 结算账户为空：只确认，应付余额保留；
    - 结算账户非空：同一保存点内再生成结算凭证（借 应付 / 贷 银行/信用卡），
      并登记 ``CounterpartySettlement``；
    - ``raw_transaction_id`` 只能与结算账户同时提供，绑定结算分录来源。
    """
    ledger = _require_ledger(session, ledger_id)
    item, _ = _resolve_counterparty_item(
        session, ledger_id, counterparty_item_id, "supplier"
    )
    payable = _require_posting_account(
        session, ledger_id, payable_account_id,
        prefixes=("2201",), label="应付账款科目",
    )
    drafts_list = list(expense_entries)
    if not drafts_list:
        raise ValidationError("采购确认至少需要一条费用/资产分录")
    _reject_counterparty_dimensions(drafts_list, "采购费用/资产")
    amount_minor = _net_amount(drafts_list, "采购确认金额")

    settle_account: Account | None = None
    if settle_account_id is not None:
        settle_account = _require_settle_account(
            session, ledger_id, settle_account_id
        )
    if raw_transaction_id is not None and settle_account is None:
        raise ValidationError("未指定结算账户时不能绑定原始流水")
    if settle_date is not None and settle_account is None:
        raise ValidationError("未指定结算账户时不能指定结算日期")
    effective_settle_date = settle_date or posting_date
    if settle_account is not None and effective_settle_date < posting_date:
        raise ValidationError("结算日期不能早于确认日期")

    label = _counterparty_label(item)
    description = build_summary(
        PURCHASE_TYPE,
        counterparty=label,
        item=item_label,
        period=period_label,
        source=source_label,
        note=note,
    )
    entries = [
        replace(
            entry,
            memo=build_entry_memo(
                PURCHASE_TYPE, counterparty=label, role="借-费用"
            ),
        )
        for entry in drafts_list
    ]
    entries.append(
        EntryDraft(
            account_id=payable.id,
            credit_minor=amount_minor,
            memo=build_entry_memo(
                PURCHASE_TYPE, counterparty=label, role="贷-应付"
            ),
            dimensions=(("supplier", item.code),),
        )
    )

    with session.begin_nested():
        confirmation = post_voucher(
            session,
            ledger.id,
            kind="normal",
            posting_date=posting_date,
            entries=entries,
            description=description,
            request_key=_request_key(request_key, "confirm"),
            evidence_attachment_ids=evidence_attachment_ids,
        )
        if _request_key(request_key, "confirm") is not None:
            _assert_request_key_voucher(
                session,
                confirmation,
                ledger_id=ledger.id,
                posting_date=posting_date,
                entries=entries,
                label="采购确认",
            )
        confirmation_entry = _find_entry(
            confirmation, account_id=payable.id, side="credit"
        )
        if settle_account is None:
            return BusinessVouchers(confirmation)

        settlement, settlement_row = _post_settlement(
            session,
            ledger,
            direction=PAYABLE,
            item=item,
            account=payable,
            settle_account=settle_account,
            confirmation=confirmation,
            confirmation_entry=confirmation_entry,
            posting_date=effective_settle_date,
            amount_minor=amount_minor,
            item_label=item_label,
            period_label=period_label,
            source_label=source_label,
            note=note,
            request_key=_request_key(request_key, "settle"),
            evidence_attachment_ids=evidence_attachment_ids,
        )
        if raw_transaction_id is not None:
            settle_entry = _settle_account_entry(
                settlement, settle_account.id, side="credit"
            )
            _link_raw_if_absent(
                session, settle_entry.id, raw_transaction_id
            )
        return BusinessVouchers(confirmation, settlement, settlement_row)


# ---------------------------------------------------------------------------
# 销售
# ---------------------------------------------------------------------------


def post_sale(
    session: Session,
    ledger_id: int,
    *,
    posting_date: date,
    counterparty_item_id: int,
    receivable_account_id: int,
    income_entries: list[EntryDraft],
    item_label: str,
    period_label: str,
    source_label: str | None = None,
    note: str | None = None,
    settle_account_id: int | None = None,
    settle_date: date | None = None,
    raw_transaction_id: int | None = None,
    request_key: str | None = None,
    evidence_attachment_ids: list[int] | None = None,
) -> BusinessVouchers:
    """模式 B 销售：确认应收，可立即收款。与 ``post_purchase`` 对称。"""
    ledger = _require_ledger(session, ledger_id)
    item, _ = _resolve_counterparty_item(
        session, ledger_id, counterparty_item_id, "customer"
    )
    receivable = _require_posting_account(
        session, ledger_id, receivable_account_id,
        prefixes=("1201",), label="应收账款科目",
    )
    entries_in = list(income_entries)
    if not entries_in:
        raise ValidationError("销售确认至少需要一条收入分录")
    _reject_counterparty_dimensions(entries_in, "销售收入")
    amount_minor = _net_credit(entries_in, "销售确认金额")

    settle_account: Account | None = None
    if settle_account_id is not None:
        settle_account = _require_settle_account(
            session, ledger_id, settle_account_id
        )
    if raw_transaction_id is not None and settle_account is None:
        raise ValidationError("未指定结算账户时不能绑定原始流水")
    if settle_date is not None and settle_account is None:
        raise ValidationError("未指定结算账户时不能指定结算日期")
    effective_settle_date = settle_date or posting_date
    if settle_account is not None and effective_settle_date < posting_date:
        raise ValidationError("结算日期不能早于确认日期")

    label = _counterparty_label(item)
    description = build_summary(
        SALE_TYPE,
        counterparty=label,
        item=item_label,
        period=period_label,
        source=source_label,
        note=note,
    )
    entries = [
        replace(
            entry,
            memo=build_entry_memo(
                SALE_TYPE, counterparty=label, role="贷-收入"
            ),
        )
        for entry in entries_in
    ]
    entries.insert(
        0,
        EntryDraft(
            account_id=receivable.id,
            debit_minor=amount_minor,
            memo=build_entry_memo(
                SALE_TYPE, counterparty=label, role="借-应收"
            ),
            dimensions=(("customer", item.code),),
        ),
    )

    with session.begin_nested():
        confirmation = post_voucher(
            session,
            ledger.id,
            kind="normal",
            posting_date=posting_date,
            entries=entries,
            description=description,
            request_key=_request_key(request_key, "confirm"),
            evidence_attachment_ids=evidence_attachment_ids,
        )
        if _request_key(request_key, "confirm") is not None:
            _assert_request_key_voucher(
                session,
                confirmation,
                ledger_id=ledger.id,
                posting_date=posting_date,
                entries=entries,
                label="销售确认",
            )
        confirmation_entry = _find_entry(
            confirmation, account_id=receivable.id, side="debit"
        )
        if settle_account is None:
            return BusinessVouchers(confirmation)

        settlement, settlement_row = _post_settlement(
            session,
            ledger,
            direction=RECEIVABLE,
            item=item,
            account=receivable,
            settle_account=settle_account,
            confirmation=confirmation,
            confirmation_entry=confirmation_entry,
            posting_date=effective_settle_date,
            amount_minor=amount_minor,
            item_label=item_label,
            period_label=period_label,
            source_label=source_label,
            note=note,
            request_key=_request_key(request_key, "settle"),
            evidence_attachment_ids=evidence_attachment_ids,
        )
        if raw_transaction_id is not None:
            settle_entry = _settle_account_entry(
                settlement, settle_account.id, side="debit"
            )
            _link_raw_if_absent(
                session, settle_entry.id, raw_transaction_id
            )
        return BusinessVouchers(confirmation, settlement, settlement_row)


def _net_credit(entries: list[EntryDraft], field: str) -> int:
    """按贷方减借方汇总确认金额；必须为正整数分。"""
    total = 0
    for index, entry in enumerate(entries, start=1):
        debit = entry.debit_minor
        credit = entry.credit_minor
        if isinstance(debit, bool) or not isinstance(debit, int):
            raise ValidationError(f"{field}第 {index} 行借方必须是整数分")
        if isinstance(credit, bool) or not isinstance(credit, int):
            raise ValidationError(f"{field}第 {index} 行贷方必须是整数分")
        total += credit - debit
    if total <= 0:
        raise ValidationError(f"{field}必须大于零")
    return total


# ---------------------------------------------------------------------------
# 后续结算
# ---------------------------------------------------------------------------


def _settle_existing(
    session: Session,
    ledger_id: int,
    *,
    direction: str,
    confirmation_entry_id: int,
    settle_account_id: int,
    posting_date: date,
    amount_minor: int | None,
    raw_transaction_id: int | None,
    note: str | None,
    request_key: str | None,
    evidence_attachment_ids: list[int] | None = None,
) -> BusinessVouchers:
    ledger = _require_ledger(session, ledger_id)
    (
        confirmation_entry,
        confirmation,
        account,
        item,
        _,
        _confirmed_minor,
    ) = _require_confirmation_entry(
        session, ledger_id, confirmation_entry_id, direction
    )
    if posting_date < confirmation.posting_date:
        raise ValidationError(
            f"结算日期 {posting_date} 不能早于确认日期 "
            f"{confirmation.posting_date}"
        )
    settle_account = _require_settle_account(
        session, ledger_id, settle_account_id
    )
    open_minor = open_amount(session, confirmation_entry.id)
    if open_minor < 0:
        raise ValidationError(
            f"已结算金额超过确认金额：确认 {_confirmed_minor} 分，"
            f"未结 {open_minor} 分"
        )
    if open_minor == 0:
        raise ConflictError("该确认分录已全部结算，不能重复结算")
    if amount_minor is None:
        amount = open_minor
    else:
        amount = _positive_amount(amount_minor, "结算金额")
        if amount > open_minor:
            raise ValidationError(
                f"结算金额 {amount} 分超过未结金额 {open_minor} 分"
            )

    parts = parse_summary(confirmation.description or "")
    fallback_label = "应付结算" if direction == PAYABLE else "应收结算"
    item_label = parts.item if parts.item != EMPTY else fallback_label
    period_label = posting_date.isoformat()
    with session.begin_nested():
        settlement, settlement_row = _post_settlement(
            session,
            ledger,
            direction=direction,
            item=item,
            account=account,
            settle_account=settle_account,
            confirmation=confirmation,
            confirmation_entry=confirmation_entry,
            posting_date=posting_date,
            amount_minor=amount,
            item_label=item_label,
            period_label=period_label,
            source_label=parts.source if parts.source != EMPTY else None,
            note=note,
            request_key=request_key,
            evidence_attachment_ids=evidence_attachment_ids,
        )
        if raw_transaction_id is not None:
            settle_entry = _settle_account_entry(
                settlement,
                settle_account.id,
                side="credit" if direction == PAYABLE else "debit",
            )
            _link_raw_if_absent(
                session, settle_entry.id, raw_transaction_id
            )
        return BusinessVouchers(confirmation, settlement, settlement_row)


def settle_payable(
    session: Session,
    ledger_id: int,
    *,
    confirmation_entry_id: int,
    settle_account_id: int,
    posting_date: date,
    amount_minor: int | None = None,
    raw_transaction_id: int | None = None,
    note: str | None = None,
    request_key: str | None = None,
    evidence_attachment_ids: list[int] | None = None,
) -> BusinessVouchers:
    """对已有应付确认分录做后续结算（默认未结全额，可部分）。

    生成结算凭证（借 应付 / 贷 银行/信用卡）并登记核销行；
    超过未结金额、重复结算或确认分录缺供应商维度时整笔拒绝。
    """
    return _settle_existing(
        session,
        ledger_id,
        direction=PAYABLE,
        confirmation_entry_id=confirmation_entry_id,
        settle_account_id=settle_account_id,
        posting_date=posting_date,
        amount_minor=amount_minor,
        raw_transaction_id=raw_transaction_id,
        note=note,
        request_key=request_key,
        evidence_attachment_ids=evidence_attachment_ids,
    )


def settle_receivable(
    session: Session,
    ledger_id: int,
    *,
    confirmation_entry_id: int,
    settle_account_id: int,
    posting_date: date,
    amount_minor: int | None = None,
    raw_transaction_id: int | None = None,
    note: str | None = None,
    request_key: str | None = None,
    evidence_attachment_ids: list[int] | None = None,
) -> BusinessVouchers:
    """对已有应收确认分录做后续结算，与 ``settle_payable`` 对称。"""
    return _settle_existing(
        session,
        ledger_id,
        direction=RECEIVABLE,
        confirmation_entry_id=confirmation_entry_id,
        settle_account_id=settle_account_id,
        posting_date=posting_date,
        amount_minor=amount_minor,
        raw_transaction_id=raw_transaction_id,
        note=note,
        request_key=request_key,
        evidence_attachment_ids=evidence_attachment_ids,
    )

