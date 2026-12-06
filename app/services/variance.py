"""两期变动原因库：重要性判定、原因记录、确认与未解释项。

口径见 docs/UI_V2_AND_PERSONAL_REPORTING_DESIGN.md 第 5 节：

- 金额一律整数分；``ratio_bp`` 为基点整数（500 = 5.00%）。
- 重要：``|变动| >= 50000 分（500 元）``，或上期不为 0 且
  ``|变动| / |上期| >= 500 bp``。
- 上期为 0 时比例不参与（``ratio_bp`` 为 None，页面显示“—”），只看金额门槛。
- 没有原因：``unresolved``。本服务不生成任何占位原因或编造解释；
  AI 只能以 ``proposed`` 提交待确认原因，用户确认后才变 ``confirmed``。
- 用户明确不解释：``waived``，报告写“未解释”。

写入口径：``delta_minor`` / ``ratio_bp`` 永远由本期、上期金额推导，
不接受调用方直接写入，避免原因库与报表数字脱节。
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import Ledger, VarianceNote
from .errors import ConflictError, NotFoundError, ValidationError

# 重要性门槛：500 元、5%。设计文档明确这是暂行配置项。
MATERIALITY_AMOUNT_MINOR = 50_000
MATERIALITY_RATIO_BP = 500

NOTE_STATUSES = ("proposed", "confirmed", "unresolved", "waived")
NOTE_SOURCES = ("ai", "user", "rule")
SCOPE_TYPES = ("statement_row", "account", "project")

REASON_SHORT_MAX_LEN = 255

_PERIOD_KEY_PATTERN = re.compile(
    r"^\d{4}-(?:M(?:0[1-9]|1[0-2])|Q[1-4]|H[12]|FY)$"
)


@dataclass(frozen=True)
class VarianceRow:
    """月度生成输入的一行：某期间、某范围的本期/上期金额。

    ``voucher_ids`` 为可追溯凭证 ID；生成时只写入已给出的 ID，
    不会为了让原因“看起来完整”而补造来源。
    """

    scope_type: str
    scope_code: str
    current_minor: int
    prior_minor: int
    voucher_ids: tuple[int, ...] = ()


def _require_int(value: int, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValidationError(f"{label}必须是整数分")
    return value


def _delta_and_ratio(current_minor: int, prior_minor: int) -> tuple[int, int | None]:
    """返回 (变动额, 变动率基点)。

    变动率 = 变动 / |上期|，符号跟随变动方向；上期为 0 时返回 None。
    基点按绝对值向下取整，保证 ``ratio_bp >= 500`` 与“真实比例 >= 5%”一致，
    不会因为四舍五入把 4.996% 显示成 500 bp 并误触发门槛。
    """
    delta = current_minor - prior_minor
    if prior_minor == 0:
        return delta, None
    magnitude_bp = abs(delta) * 10_000 // abs(prior_minor)
    ratio_bp = magnitude_bp if delta >= 0 else -magnitude_bp
    return delta, ratio_bp


def is_material(
    current_minor: int,
    prior_minor: int,
    *,
    amount_threshold_minor: int = MATERIALITY_AMOUNT_MINOR,
    ratio_threshold_bp: int = MATERIALITY_RATIO_BP,
) -> tuple[bool, int | None]:
    """判断两期变动是否达到重要性门槛，并返回变动率基点。

    Returns:
        ``(是否重要, ratio_bp)``。``ratio_bp`` 在上期为 0 时为 None。

    金额门槛与比例门槛可用关键字参数覆盖，供后续配置化；
    默认值即设计文档的 500 元 / 5%。
    """
    current_minor = _require_int(current_minor, "本期金额")
    prior_minor = _require_int(prior_minor, "上期金额")
    amount_threshold_minor = _require_int(
        amount_threshold_minor, "金额重要性门槛"
    )
    ratio_threshold_bp = _require_int(ratio_threshold_bp, "比例重要性门槛")
    if amount_threshold_minor < 0 or ratio_threshold_bp < 0:
        raise ValidationError("重要性门槛不能为负数")

    delta, ratio_bp = _delta_and_ratio(current_minor, prior_minor)
    material = abs(delta) >= amount_threshold_minor
    if prior_minor != 0 and ratio_bp is not None:
        material = material or abs(ratio_bp) >= ratio_threshold_bp
    return material, ratio_bp


def _require_ledger(session: Session, ledger_id: int) -> None:
    if session.get(Ledger, ledger_id) is None:
        raise NotFoundError("账套不存在")


def _validate_period_key(period_key: str) -> str:
    if not isinstance(period_key, str):
        raise ValidationError("period_key 必须是文本")
    text = period_key.strip()
    if not _PERIOD_KEY_PATTERN.fullmatch(text):
        raise ValidationError(
            "period_key 必须是 2027-M04 / 2027-Q1 / 2027-H1 / 2027-FY 形式"
        )
    return text


def _validate_scope_type(scope_type: str) -> str:
    if scope_type not in SCOPE_TYPES:
        raise ValidationError(
            "范围类型必须是 statement_row / account / project"
        )
    return scope_type


def _validate_scope_code(scope_code: str) -> str:
    if not isinstance(scope_code, str):
        raise ValidationError("范围代码必须是文本")
    text = scope_code.strip()
    if not text:
        raise ValidationError("范围代码不能为空")
    if len(text) > 64:
        raise ValidationError("范围代码不能超过 64 个字符")
    return text


def _clean_reason_short(value: str | None) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValidationError("原因短句必须是文本")
    text = value.strip()
    if not text:
        return None
    if len(text) > REASON_SHORT_MAX_LEN:
        raise ValidationError(
            f"原因短句不能超过 {REASON_SHORT_MAX_LEN} 个字符"
        )
    return text


def _clean_reason_detail(value: str | None) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValidationError("原因详情必须是文本")
    text = value.strip()
    return text or None


def _validate_status(status: str, *, reason_short: str | None) -> str:
    if status not in NOTE_STATUSES:
        raise ValidationError(
            "状态必须是 proposed / confirmed / unresolved / waived"
        )
    if status in ("proposed", "confirmed") and not reason_short:
        raise ValidationError(f"{status} 状态必须提供原因短句")
    if status == "unresolved" and reason_short:
        raise ValidationError(
            "unresolved 状态不能带原因短句；有原因时请用 proposed"
        )
    return status


def _validate_source(source: str) -> str:
    if source not in NOTE_SOURCES:
        raise ValidationError("来源必须是 ai / user / rule")
    return source


def _normalize_voucher_ids(
    value: Iterable[int] | str | int | None,
) -> str | None:
    """把凭证 ID 规范成升序逗号分隔文本；无有效 ID 时存 None。"""
    if value is None:
        return None
    if isinstance(value, str):
        parts = [part.strip() for part in value.split(",")]
        parts = [part for part in parts if part]
        if not parts:
            return None
        ids: list[int] = []
        for part in parts:
            if not part.isdigit():
                raise ValidationError("凭证 ID 必须是正整数")
            ids.append(int(part))
    elif isinstance(value, int) and not isinstance(value, bool):
        ids = [value]
    else:
        try:
            raw_items = list(value)
        except TypeError as exc:  # pragma: no cover - 防御调用方传错类型
            raise ValidationError("凭证 ID 必须是整数或整数序列") from exc
        ids = []
        for item in raw_items:
            if isinstance(item, bool) or not isinstance(item, int):
                raise ValidationError("凭证 ID 必须是正整数")
            ids.append(item)
    for voucher_id in ids:
        if voucher_id <= 0:
            raise ValidationError("凭证 ID 必须是正整数")
    if not ids:
        return None
    return ",".join(str(voucher_id) for voucher_id in sorted(set(ids)))


def voucher_ids_list(note: VarianceNote) -> tuple[int, ...]:
    """解析原因记录上的凭证 ID 文本，供页面/报告生成凭证链接。"""
    if not note.voucher_ids:
        return ()
    values: list[int] = []
    for part in note.voucher_ids.split(","):
        text = part.strip()
        if not text:
            continue
        if not text.isdigit():
            raise ValueError(f"差异原因记录 {note.id} 的凭证 ID 非法：{text}")
        values.append(int(text))
    return tuple(values)


def get_variance_note(session: Session, note_id: int) -> VarianceNote:
    note = session.get(VarianceNote, note_id)
    if note is None:
        raise NotFoundError("差异原因记录不存在")
    return note


def find_variance_note(
    session: Session,
    ledger_id: int,
    *,
    period_key: str,
    scope_type: str = "statement_row",
    scope_code: str,
) -> VarianceNote | None:
    """按账套 + 期间 + 范围唯一定位原因记录；不存在返回 None。"""
    period_key = _validate_period_key(period_key)
    scope_type = _validate_scope_type(scope_type)
    scope_code = _validate_scope_code(scope_code)
    return session.scalar(
        select(VarianceNote)
        .where(
            VarianceNote.ledger_id == ledger_id,
            VarianceNote.period_key == period_key,
            VarianceNote.scope_type == scope_type,
            VarianceNote.scope_code == scope_code,
        )
        .order_by(VarianceNote.id)
        .limit(1)
    )


def create_variance_note(
    session: Session,
    ledger_id: int,
    *,
    period_key: str,
    scope_type: str = "statement_row",
    scope_code: str,
    current_minor: int,
    prior_minor: int,
    reason_short: str | None = None,
    reason_detail: str | None = None,
    status: str | None = None,
    source: str = "ai",
    voucher_ids: Iterable[int] | str | int | None = None,
) -> VarianceNote:
    """新建一条差异原因记录。

    未给状态时：有原因短句 -> ``proposed``；没有原因 -> ``unresolved``。
    显式传 ``proposed`` / ``confirmed`` 但没有原因短句会拒绝，
    不会生成“未识别/待补充”之类的占位原因冒充解释。
    """
    _require_ledger(session, ledger_id)
    period_key = _validate_period_key(period_key)
    scope_type = _validate_scope_type(scope_type)
    scope_code = _validate_scope_code(scope_code)
    current_minor = _require_int(current_minor, "本期金额")
    prior_minor = _require_int(prior_minor, "上期金额")
    reason_short = _clean_reason_short(reason_short)
    reason_detail = _clean_reason_detail(reason_detail)
    if status is None:
        status = "proposed" if reason_short else "unresolved"
    status = _validate_status(status, reason_short=reason_short)
    source = _validate_source(source)
    voucher_text = _normalize_voucher_ids(voucher_ids)

    if (
        find_variance_note(
            session,
            ledger_id,
            period_key=period_key,
            scope_type=scope_type,
            scope_code=scope_code,
        )
        is not None
    ):
        raise ConflictError(
            f"{period_key} {scope_type}:{scope_code} 已存在差异原因记录"
        )

    delta_minor, ratio_bp = _delta_and_ratio(current_minor, prior_minor)
    note = VarianceNote(
        ledger_id=ledger_id,
        period_key=period_key,
        scope_type=scope_type,
        scope_code=scope_code,
        current_minor=current_minor,
        prior_minor=prior_minor,
        delta_minor=delta_minor,
        ratio_bp=ratio_bp,
        reason_short=reason_short,
        reason_detail=reason_detail,
        status=status,
        source=source,
        voucher_ids=voucher_text,
    )
    session.add(note)
    session.flush()
    return note


_UNSET = object()


def update_variance_note(
    session: Session,
    note_id: int,
    *,
    reason_short: str | None | object = _UNSET,
    reason_detail: str | None | object = _UNSET,
    current_minor: int | object = _UNSET,
    prior_minor: int | object = _UNSET,
    voucher_ids: Iterable[int] | str | int | None | object = _UNSET,
    source: str | object = _UNSET,
) -> VarianceNote:
    """更新原因或两期金额；金额变化时同步重算 delta/ratio。

    状态自动保持一致，但不由本函数直接指定：
    ``unresolved`` 补上原因短句 -> ``proposed``；
    ``proposed`` 清空原因短句 -> ``unresolved``；
    ``confirmed`` 可以修改原因，但不允许清空（不能空原因确认）；
    ``waived`` 是用户的明确决定，更新不会自动解除。
    """
    note = get_variance_note(session, note_id)

    new_current = (
        note.current_minor
        if current_minor is _UNSET
        else _require_int(current_minor, "本期金额")  # type: ignore[arg-type]
    )
    new_prior = (
        note.prior_minor
        if prior_minor is _UNSET
        else _require_int(prior_minor, "上期金额")  # type: ignore[arg-type]
    )
    new_short = (
        note.reason_short
        if reason_short is _UNSET
        else _clean_reason_short(reason_short)  # type: ignore[arg-type]
    )
    new_detail = (
        note.reason_detail
        if reason_detail is _UNSET
        else _clean_reason_detail(reason_detail)  # type: ignore[arg-type]
    )
    new_voucher_text = (
        note.voucher_ids
        if voucher_ids is _UNSET
        else _normalize_voucher_ids(voucher_ids)  # type: ignore[arg-type]
    )
    new_source = (
        note.source if source is _UNSET else _validate_source(source)  # type: ignore[arg-type]
    )
    if note.status == "confirmed" and not new_short:
        # 先校验再落字段，拒绝的操作不在 session 里留下半截修改。
        raise ValidationError("已确认的差异原因不能清空；如需撤销请改用 waive")
    new_status = note.status
    if new_status == "unresolved" and new_short:
        new_status = "proposed"
    elif new_status in ("proposed", "confirmed") and not new_short:
        new_status = "unresolved"

    delta_minor, ratio_bp = _delta_and_ratio(new_current, new_prior)
    note.current_minor = new_current
    note.prior_minor = new_prior
    note.delta_minor = delta_minor
    note.ratio_bp = ratio_bp
    note.reason_short = new_short
    note.reason_detail = new_detail
    note.status = new_status
    note.source = new_source
    note.voucher_ids = new_voucher_text
    session.flush()
    return note


def confirm_variance_note(
    session: Session,
    note_id: int,
    *,
    reason_short: str | None = None,
    reason_detail: str | None = None,
    source: str = "user",
) -> VarianceNote:
    """确认原因；未给原因短句且记录本身也没有原因时拒绝。

    已确认记录重复调用直接返回原记录（不改时间、不覆盖已有原因），
    保证重试/双击幂等。``waived`` 是终态，不能被确认覆盖。
    """
    note = get_variance_note(session, note_id)
    if note.status == "confirmed":
        return note
    if note.status == "waived":
        raise ValidationError("该差异已标记为不解释，不能确认")
    new_short = (
        note.reason_short
        if reason_short is None
        else _clean_reason_short(reason_short)
    )
    new_detail = (
        note.reason_detail
        if reason_detail is None
        else _clean_reason_detail(reason_detail)
    )
    if not new_short:
        raise ValidationError("确认差异原因前必须填写原因短句")
    source = _validate_source(source)

    note.reason_short = new_short
    note.reason_detail = new_detail
    note.status = "confirmed"
    note.source = source
    session.flush()
    return note


def waive_variance_note(
    session: Session,
    note_id: int,
    *,
    reason_short: str | None = None,
    reason_detail: str | None = None,
    source: str = "user",
) -> VarianceNote:
    """标记为“用户明确不解释”；可附说明，但不强制，也不编造原因。

    已 waived 重复调用直接返回（幂等）；报告据此写“未解释”。
    """
    note = get_variance_note(session, note_id)
    if note.status == "waived":
        return note
    # 先完成全部校验，再落字段，避免非法输入留下半更新状态。
    new_short = (
        note.reason_short
        if reason_short is None
        else _clean_reason_short(reason_short)
    )
    new_detail = (
        note.reason_detail
        if reason_detail is None
        else _clean_reason_detail(reason_detail)
    )
    source = _validate_source(source)
    note.reason_short = new_short
    note.reason_detail = new_detail
    note.status = "waived"
    note.source = source
    session.flush()
    return note


def list_variance_notes(
    session: Session,
    ledger_id: int,
    *,
    period_key: str | None = None,
    scope_type: str | None = None,
    scope_code: str | None = None,
    status: str | None = None,
) -> list[VarianceNote]:
    """按期间/范围/状态查询原因记录；参数为 None 表示不限制。"""
    statement = select(VarianceNote).where(VarianceNote.ledger_id == ledger_id)
    if period_key is not None:
        statement = statement.where(
            VarianceNote.period_key == _validate_period_key(period_key)
        )
    if scope_type is not None:
        statement = statement.where(
            VarianceNote.scope_type == _validate_scope_type(scope_type)
        )
    if scope_code is not None:
        statement = statement.where(
            VarianceNote.scope_code == _validate_scope_code(scope_code)
        )
    if status is not None:
        if status not in NOTE_STATUSES:
            raise ValidationError(
                "状态必须是 proposed / confirmed / unresolved / waived"
            )
        statement = statement.where(VarianceNote.status == status)
    return list(
        session.scalars(
            statement.order_by(
                VarianceNote.period_key,
                VarianceNote.scope_type,
                VarianceNote.scope_code,
                VarianceNote.id,
            )
        )
    )


def list_unresolved_notes(
    session: Session,
    ledger_id: int,
    *,
    period_key: str | None = None,
    scope_type: str | None = None,
    scope_code: str | None = None,
) -> list[VarianceNote]:
    """未解释列表：只含 ``unresolved``，不含 AI 已提出待确认的原因。"""
    return list_variance_notes(
        session,
        ledger_id,
        period_key=period_key,
        scope_type=scope_type,
        scope_code=scope_code,
        status="unresolved",
    )


def generate_variance_notes(
    session: Session,
    ledger_id: int,
    period_key: str,
    rows: Iterable[VarianceRow],
    *,
    source: str = "rule",
) -> list[VarianceNote]:
    """按重要性门槛生成/刷新月度原因记录。

    - 不重要的行直接跳过，由报告合并为“其他零星变动”，不逐行追问。
    - 新记录没有原因，状态为 ``unresolved``，来源默认 ``rule``。
    - 已存在的记录只刷新金额/比例，保留用户原因与 confirmed/waived 状态，
      避免月度重跑把人工确认覆盖掉。
    - 同一批重复的 scope 只按第一次出现处理，不会产生重复记录。
    """
    _require_ledger(session, ledger_id)
    period_key = _validate_period_key(period_key)
    source = _validate_source(source)

    # 先完成全部校验，再落库：后续行非法时不能留下前面几行已写入的记录。
    prepared: list[tuple[str, str, int, int, str | None]] = []
    handled: set[tuple[str, str]] = set()
    for row in rows:
        if not isinstance(row, VarianceRow):
            raise ValidationError("差异生成输入必须是 VarianceRow")
        scope_type = _validate_scope_type(row.scope_type)
        scope_code = _validate_scope_code(row.scope_code)
        current_minor = _require_int(row.current_minor, "本期金额")
        prior_minor = _require_int(row.prior_minor, "上期金额")
        voucher_text = _normalize_voucher_ids(row.voucher_ids)
        material, _ = is_material(current_minor, prior_minor)
        if not material:
            continue
        scope_key = (scope_type, scope_code)
        if scope_key in handled:
            continue
        handled.add(scope_key)
        prepared.append(
            (scope_type, scope_code, current_minor, prior_minor, voucher_text)
        )

    generated: list[VarianceNote] = []
    for scope_type, scope_code, current_minor, prior_minor, voucher_text in prepared:
        existing = find_variance_note(
            session,
            ledger_id,
            period_key=period_key,
            scope_type=scope_type,
            scope_code=scope_code,
        )
        if existing is not None:
            delta_minor, ratio_bp = _delta_and_ratio(current_minor, prior_minor)
            existing.current_minor = current_minor
            existing.prior_minor = prior_minor
            existing.delta_minor = delta_minor
            existing.ratio_bp = ratio_bp
            if voucher_text is not None:
                existing.voucher_ids = voucher_text
            session.flush()
            generated.append(existing)
            continue
        generated.append(
            create_variance_note(
                session,
                ledger_id,
                period_key=period_key,
                scope_type=scope_type,
                scope_code=scope_code,
                current_minor=current_minor,
                prior_minor=prior_minor,
                status="unresolved",
                source=source,
                voucher_ids=voucher_text,
            )
        )
    return generated
