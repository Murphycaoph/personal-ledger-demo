"""AI 自然语言记账入口：统一提案 → 用户确认 → 统一过账（A10+A11）。

生命周期
========
::

    propose() ──> proposed ──confirm_proposal()──> confirmed ──post_proposal()──> posted
                      │                                  │
                      └──reject_proposal()──> rejected   └──(过账失败)──> failed（可重试）

1. 提案只生成结构化建议并保存原文/证据，**不写任何凭证**：

   - text：离线用 ai.parse_voucher_text + 账套科目/供应商/账户上下文；
     只有配置了 DEEPSEEK_API_KEY 才调用 ai.DeepSeekClient；
   - image：原图先经 attachments.save_attachment 落盘并挂 attachment_id；
     未配置 key 时返回缺字段提案并在 notes/memo 说明原因，不联网、不崩溃；
   - raw_transaction：日期/金额/方向/对方以 RawTransaction 为权威，提案不能
     修改金额方向，post_proposal 会再次核对。

2. 用户在 proposed 状态可以修改载荷（update_proposal，变更写操作日志）、
   拒绝（reject_proposal）或确认（confirm_proposal）。确认必须同时有非空
   session_ref 与用户确认语（与 CLI _require_user_confirmation 同口径），
   并且载荷没有缺失字段。

3. post_proposal 硬校验 status == confirmed 且 confirmed_at 非空：
   posted 幂等返回原结果，proposed/rejected 直接拒绝。成功回写
   voucher_ids_json 与 status=posted；失败写 error/failed 后重抛，由调用方
   回滚事务（回滚后仍是 confirmed，可重试）。

直接收入（income）与模式 B 销售（sale）的区别
==============================================
- income：工资/奖金/利息/分红/报销到账等，不涉及客户与应收。载荷用
  settle_account_code（收款项账户）+ credit_account_code（收入科目），
  过账是一张凭证：借结算账户 / 贷收入科目，不挂客户/供应商维度；
- sale：经营销售，涉及客户与应收。载荷用 customer_code +
  receivable_account_code + credit_account_code + settle_account_code，
  过账走 counterparty.post_sale，确认与结算两张凭证。
原话里出现“客户/应收/销售/货款/服务款”等经营销售线索时判为 sale；
出现“工资/奖金/利息/分红/报销/到账/收入”等线索且无销售线索时判为
income；建议科目是收入类但没有线索时也按 income 处理。

载荷 schema（payload_json）
==========================
规范化 JSON 对象，字段固定，金额一律整数分::

    business_kind              expense/income/purchase/sale/prepaid/advance/installment/life_record
    posting_date               "YYYY-MM-DD" 或 null
    amount_minor               整数分或 null（纯事项可为空）
    counterparty_name          对方名称（展示用）
    debit_account_code         借方业务科目（费用/资产/预付/债权）
    credit_account_code        贷方业务科目（收入/预收）
    settle_account_code        银行/现金/信用卡结算科目
    payable_account_code       2201 应付控制科目（采购确认）
    receivable_account_code    1201 应收控制科目（销售确认）
    supplier_code/customer_code 往来维度项编码（SUP-/CUS-）
    raw_transaction_id         来源银行流水 ID（有值时金额方向以流水为准）
    evidence_attachment_ids    证据附件 ID 列表
    memo                       摘要（原文/对方/用途）
    item_label                 业务事项（模式 B 确认凭证的“业务事项”段）
    period_label               期间/日期段（缺省用 posting_date 年月）
    plan_id/period_nos         分期计划与期次（installment）
    life_domain/life_title/life_category/narrative  纯事项（life_record）
    settle_required            原话含支付/收款方式时结算科目必填
    confidence                 0-100，模型自评，仅提示，不参与过账
    missing_fields             缺字段短名（amount/posting_date/...），确认前必须为空
    notes                      补充说明（未配置模型、来源等）
    life_record_id             过账后回填的事项 ID（life_record）

幂等
====
- request_key 在同一账套唯一；同键 propose 返回原提案，不重复创建；
- 同一提案重复 post 返回 voucher_ids_json 里的原凭证；
- 凭证级幂等键为 ai-entry:{request_key}（模式 B 追加 :confirm / :settle）；
  载荷不一致由 posting.assert_request_key_payload 抛 ConflictError，本模块不吞。

约束
====
- 凭证写入只走 posting.post_voucher / counterparty.post_purchase /
  counterparty.post_sale / installments.allocate_payment；本模块不 INSERT
  凭证或分录。
- 金额整数分；提案不计算余额、不出报表；证据、期间、科目与维度校验沿用
  统一过账服务，不绕过。
"""

from __future__ import annotations

import json
import re
from datetime import date, datetime
from hashlib import sha256
from pathlib import Path
from typing import Any
from uuid import uuid4

from flask import current_app, has_app_context
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import (
    Account,
    AiEntryProposal,
    Attachment,
    DimensionItem,
    DimensionType,
    InstallmentPlan,
    InstallmentPeriod,
    Ledger,
    LifeLedger,
    RawTransaction,
    TransactionEvidence,
    Voucher,
    VoucherEntry,
)
from ..models.ledger import utcnow
from . import ai, installments
from .attachments import DEFAULT_ATTACHMENTS_DIR, save_attachment
from .audit import log_operation
from .counterparty import post_purchase, post_sale
from .errors import ConflictError, NotFoundError, ValidationError
from .life import add_life_record, get_life_ledger_by_domain
from .posting import EntryDraft, post_voucher

#: 提案状态机。
PROPOSAL_STATUSES = ("proposed", "confirmed", "posted", "rejected", "failed")
#: 提案来源。
SOURCE_KINDS = ("text", "image", "raw_transaction")

#: 载荷字段（顺序即规范化 JSON 的键顺序）。
PAYLOAD_KEYS: tuple[str, ...] = (
    "business_kind",
    "posting_date",
    "amount_minor",
    "counterparty_name",
    "debit_account_code",
    "credit_account_code",
    "settle_account_code",
    "payable_account_code",
    "receivable_account_code",
    "supplier_code",
    "customer_code",
    "raw_transaction_id",
    "evidence_attachment_ids",
    "memo",
    "item_label",
    "period_label",
    "plan_id",
    "period_nos",
    "life_domain",
    "life_title",
    "life_category",
    "narrative",
    "settle_required",
    "confidence",
    "missing_fields",
    "notes",
    "life_record_id",
)

#: 可修改的字段（business_kind 是列，其余是载荷）；缺失字段与过账回填的
#: life_record_id 由服务计算，不接受人工修改。
UPDATABLE_KEYS: frozenset[str] = (
    frozenset(PAYLOAD_KEYS) - {"missing_fields", "life_record_id"}
) | {"business_kind"}

#: 流出/流入方向允许的业务类型（income 是直接收入，不挂往来对象）。
OUTFLOW_KINDS = ("expense", "purchase", "prepaid", "installment", "life_record")
INFLOW_KINDS = ("income", "sale", "advance")

#: 追加 ai-entry 前缀与模式 B 的 :confirm/:settle 后缀后仍不超过
#: vouchers.request_key(64) 的提案键长度上限。
MAX_REQUEST_KEY_LENGTH = 47
_VOUCHER_KEY_PREFIX = "ai-entry:"
_REQUEST_KEY_RE = re.compile(r"^[A-Za-z0-9_.:-]+$")

_IMAGE_SUFFIXES = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/webp": ".webp",
    "image/gif": ".gif",
}


# ---------------------------------------------------------------------------
# 配置与基础工具
# ---------------------------------------------------------------------------


def _config() -> dict[str, Any]:
    if has_app_context():
        return dict(current_app.config)
    from ..config import build_config

    return build_config()


def ai_client() -> ai.DeepSeekClient:
    """按当前应用配置构造 DeepSeek 客户端；未配置 key 时客户端不可用。"""
    config = _config()
    return ai.DeepSeekClient(
        api_key=str(config.get("DEEPSEEK_API_KEY") or ""),
        base_url=str(config.get("DEEPSEEK_BASE_URL") or "https://api.deepseek.com"),
        model=str(config.get("DEEPSEEK_MODEL") or "deepseek-chat"),
        vision_model=str(config.get("DEEPSEEK_VISION_MODEL") or "deepseek-vl2"),
        timeout=float(config.get("DEEPSEEK_TIMEOUT") or 20),
    )


def _attachments_dir(override: Path | str | None) -> Path:
    if override is not None:
        return Path(override)
    configured = _config().get("ATTACHMENTS_DIR")
    if configured:
        return Path(configured)
    return DEFAULT_ATTACHMENTS_DIR


def _require_ledger(session: Session, ledger_id: int) -> Ledger:
    ledger = session.get(Ledger, ledger_id)
    if ledger is None:
        raise NotFoundError("账套不存在")
    return ledger


def _require_proposal(session: Session, proposal_id: int) -> AiEntryProposal:
    proposal = session.get(AiEntryProposal, proposal_id)
    if proposal is None:
        raise NotFoundError(f"提案不存在：{proposal_id}")
    return proposal


def _canonical_json(payload: dict[str, Any]) -> str:
    return json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )


def _payload_digest(payload: dict[str, Any]) -> str:
    return sha256(_canonical_json(payload).encode("utf-8")).hexdigest()


def _payload_of(proposal: AiEntryProposal) -> dict[str, Any]:
    try:
        payload = json.loads(proposal.payload_json or "{}")
    except (TypeError, ValueError) as exc:
        raise ValidationError("提案载荷不是合法 JSON") from exc
    if not isinstance(payload, dict):
        raise ValidationError("提案载荷必须是 JSON 对象")
    return payload


def _iso(value: datetime | date | None) -> str | None:
    return value.isoformat() if value is not None else None


def _clean_request_key(value: str | None) -> str:
    key = (value or "").strip()
    if not key:
        raise ValidationError("request_key 不能为空")
    if len(key) > MAX_REQUEST_KEY_LENGTH:
        raise ValidationError(
            f"request_key 过长（最多 {MAX_REQUEST_KEY_LENGTH} 个字符）：{key}"
        )
    if not _REQUEST_KEY_RE.fullmatch(key):
        raise ValidationError("request_key 只能包含字母、数字、-、_、.、:")
    return key


def _generate_request_key(source_kind: str) -> str:
    prefix = {"text": "AIT", "image": "AII", "raw_transaction": "AIR"}[source_kind]
    stamp = datetime.now().strftime("%Y%m%d%H%M%S")
    return f"{prefix}-{stamp}-{uuid4().hex[:8]}"


def _voucher_request_key(
    proposal: AiEntryProposal, suffix: str | None = None
) -> str:
    key = f"{_VOUCHER_KEY_PREFIX}{proposal.request_key}"
    if suffix:
        key = f"{key}:{suffix}"
    if len(key) > 64:
        raise ValidationError(
            f"凭证幂等键过长（{len(key)} > 64）：{key}，请缩短 request_key"
        )
    return key


# ---------------------------------------------------------------------------
# 载荷规范化与缺字段
# ---------------------------------------------------------------------------


def _text_or_none(value: object, field: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValidationError(f"{field} 必须是字符串")
    cleaned = value.strip()
    return cleaned or None


def _int_or_none(
    value: object, field: str, *, minimum: int = 1
) -> int | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        raise ValidationError(f"{field} 必须是整数")
    if isinstance(value, int):
        number = value
    elif isinstance(value, str) and value.strip().lstrip("-").isdigit():
        number = int(value.strip())
    else:
        raise ValidationError(f"{field} 必须是整数")
    if number < minimum:
        raise ValidationError(f"{field} 必须大于等于 {minimum}")
    return number


def _normalise_date(value: object) -> str | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, str):
        try:
            return date.fromisoformat(value.strip()).isoformat()
        except ValueError as exc:
            raise ValidationError(
                f"posting_date 格式不合法：{value}（应为 YYYY-MM-DD）"
            ) from exc
    raise ValidationError("posting_date 必须是日期或 YYYY-MM-DD 字符串")


def _normalise_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """把任意来源的载荷规范成固定 schema；未知字段与非法类型直接拒绝。"""
    if not isinstance(payload, dict):
        raise ValidationError("提案载荷必须是 JSON 对象")
    unknown = sorted(set(payload) - set(PAYLOAD_KEYS))
    if unknown:
        raise ValidationError("提案载荷含未知字段：" + "、".join(unknown))

    result: dict[str, Any] = {key: payload.get(key) for key in PAYLOAD_KEYS}
    kind = result["business_kind"]
    if kind not in ai.BUSINESS_KINDS:
        raise ValidationError(
            "business_kind 必须是：" + "、".join(ai.BUSINESS_KINDS)
        )
    result["posting_date"] = _normalise_date(result["posting_date"])
    if result["amount_minor"] in (None, ""):
        result["amount_minor"] = None
    else:
        result["amount_minor"] = _int_or_none(
            result["amount_minor"], "amount_minor"
        )
    for field in (
        "counterparty_name",
        "debit_account_code",
        "credit_account_code",
        "settle_account_code",
        "payable_account_code",
        "receivable_account_code",
        "supplier_code",
        "customer_code",
        "memo",
        "item_label",
        "period_label",
        "life_domain",
        "life_title",
        "life_category",
        "narrative",
        "notes",
    ):
        result[field] = _text_or_none(result[field], field)
    result["raw_transaction_id"] = _int_or_none(
        result["raw_transaction_id"], "raw_transaction_id"
    )
    result["plan_id"] = _int_or_none(result["plan_id"], "plan_id")
    result["life_record_id"] = _int_or_none(
        result["life_record_id"], "life_record_id"
    )

    evidence = result["evidence_attachment_ids"] or []
    if not isinstance(evidence, (list, tuple)):
        raise ValidationError("evidence_attachment_ids 必须是数组")
    normalised_evidence: list[int] = []
    for item in evidence:
        number = _int_or_none(item, "evidence_attachment_ids")
        if number is not None and number not in normalised_evidence:
            normalised_evidence.append(number)
    result["evidence_attachment_ids"] = normalised_evidence

    periods = result["period_nos"] or []
    if not isinstance(periods, (list, tuple)):
        raise ValidationError("period_nos 必须是数组")
    normalised_periods: list[int] = []
    for item in periods:
        number = _int_or_none(item, "period_nos")
        if number is not None and number not in normalised_periods:
            normalised_periods.append(number)
    result["period_nos"] = normalised_periods

    result["settle_required"] = bool(result["settle_required"])
    result["confidence"] = (
        _int_or_none(result["confidence"], "confidence", minimum=0) or 0
    )
    if result["confidence"] > 100:
        raise ValidationError("confidence 必须在 0-100 之间")
    result["missing_fields"] = _compute_missing(result)
    return result


def _compute_missing(payload: dict[str, Any]) -> list[str]:
    """按业务类型计算缺失字段（短名，供 confirm 硬校验）。"""
    kind = payload.get("business_kind")
    missing: list[str] = []
    if not payload.get("posting_date"):
        missing.append("posting_date")
    if kind == "life_record":
        if not (payload.get("life_title") or payload.get("memo")):
            missing.append("life_title")
        if not payload.get("life_domain"):
            missing.append("life_domain")
        return missing
    if not payload.get("amount_minor"):
        missing.append("amount")
    if kind == "expense":
        if not payload.get("debit_account_code"):
            missing.append("debit_account_code")
        if not (
            payload.get("settle_account_code")
            or payload.get("credit_account_code")
        ):
            missing.append("settle_account_code")
    elif kind == "income":
        if not payload.get("credit_account_code"):
            missing.append("credit_account_code")
        if not payload.get("settle_account_code"):
            missing.append("settle_account_code")
    elif kind == "purchase":
        if not payload.get("debit_account_code"):
            missing.append("debit_account_code")
        if not payload.get("supplier_code"):
            missing.append("supplier_code")
        if not payload.get("payable_account_code"):
            missing.append("payable_account_code")
        if payload.get("settle_required") and not payload.get(
            "settle_account_code"
        ):
            missing.append("settle_account_code")
    elif kind == "sale":
        if not payload.get("credit_account_code"):
            missing.append("credit_account_code")
        if not payload.get("customer_code"):
            missing.append("customer_code")
        if not payload.get("receivable_account_code"):
            missing.append("receivable_account_code")
        if payload.get("settle_required") and not payload.get(
            "settle_account_code"
        ):
            missing.append("settle_account_code")
    elif kind == "prepaid":
        if not payload.get("debit_account_code"):
            missing.append("debit_account_code")
        if not payload.get("supplier_code"):
            missing.append("supplier_code")
        if not payload.get("settle_account_code"):
            missing.append("settle_account_code")
    elif kind == "advance":
        if not payload.get("credit_account_code"):
            missing.append("credit_account_code")
        if not payload.get("customer_code"):
            missing.append("customer_code")
        if not payload.get("settle_account_code"):
            missing.append("settle_account_code")
    elif kind == "installment":
        if not payload.get("plan_id"):
            missing.append("plan_id")
        if not payload.get("settle_account_code"):
            missing.append("settle_account_code")
    return missing


# ---------------------------------------------------------------------------
# 提案创建
# ---------------------------------------------------------------------------


def _raw_text(raw: RawTransaction, source_text: str | None) -> str:
    parts = [source_text or "", raw.counterparty or "", raw.memo or ""]
    return " ".join(part.strip() for part in parts if part and part.strip())


def _raw_evidence_ids(session: Session, raw_transaction_id: int) -> list[int]:
    return sorted(
        set(
            session.scalars(
                select(TransactionEvidence.attachment_id).where(
                    TransactionEvidence.raw_transaction_id
                    == raw_transaction_id
                )
            )
        )
    )


def _payload_from_raw(
    session: Session,
    ledger_id: int,
    raw: RawTransaction,
    source_text: str | None,
) -> dict[str, Any]:
    if raw.ledger_id != ledger_id:
        raise ValidationError("原始流水不属于本账套")
    if raw.signed_minor == 0:
        raise ValidationError("原始流水金额为零，不能生成提案")
    if raw.match_status == "duplicate" or raw.status == "duplicate":
        raise ValidationError("该流水被标记为重复行，不能生成提案")

    text = _raw_text(raw, source_text) or "银行流水"
    suggestion = ai.suggest_entry(
        session, ledger_id, text, default_date=raw.transaction_date
    )
    kind = suggestion["business_kind"]
    if raw.signed_minor > 0:
        # 银行流入默认是直接收入（工资/利息/退款）；经营销售需原话/人工
        # 明确为客户或应收，否则不擅自挂往来对象。
        if kind not in INFLOW_KINDS:
            kind = "income"
    elif kind in INFLOW_KINDS:
        kind = "expense"
    payload = dict(suggestion)
    payload["business_kind"] = kind
    day = raw.posting_date or raw.transaction_date
    payload["posting_date"] = day.isoformat()
    payload["period_label"] = day.strftime("%Y-%m")
    payload["amount_minor"] = abs(raw.signed_minor)
    payload["raw_transaction_id"] = raw.id
    payload["settle_required"] = True
    account = session.get(Account, raw.account_id)
    if account is not None and account.ledger_id == ledger_id:
        payload["settle_account_code"] = account.code
    payload["evidence_attachment_ids"] = _raw_evidence_ids(session, raw.id)
    payload["memo"] = (raw.memo or text)[:200] or None
    if raw.counterparty:
        payload["counterparty_name"] = (
            payload["counterparty_name"] or raw.counterparty
        )
    payload["notes"] = "金额/日期/方向/对方以原始流水为准，提案不能修改"
    return payload


def _payload_from_image_offline(
    session: Session,
    ledger_id: int,
    *,
    attachment_id: int,
    source_text: str | None,
    default_date: date | None,
) -> dict[str, Any]:
    memo = (source_text or "图片账单").strip()[:200]
    payload = ai.build_payload(
        session,
        ledger_id,
        text="",
        posting_date=default_date,
        amount_minor=None,
        confidence=0,
        memo=memo,
        notes=(
            "未配置 DEEPSEEK_API_KEY，图片内容未识别；"
            "请人工补齐日期、金额、科目与结算账户后再确认"
        ),
    )
    payload["evidence_attachment_ids"] = [attachment_id]
    return payload


def _assert_same_source(
    session: Session,
    proposal: AiEntryProposal,
    *,
    source_kind: str,
    source_text: str | None,
    image_bytes: bytes | None,
    raw_transaction_id: int | None,
) -> None:
    """同 request_key 命中时，必须确认来源身份一致，不能静默返回别的业务。

    与过账幂等键同一原则（A07）：相同输入重试返回原提案，输入不同则冲突。
    """
    mismatch = (
        proposal.source_kind != source_kind
        or (proposal.source_text or "") != (source_text or "").strip()
        or (
            proposal.raw_transaction_id
            if source_kind == "raw_transaction"
            else None
        )
        != (raw_transaction_id if source_kind == "raw_transaction" else None)
    )
    if not mismatch and source_kind == "image":
        attachment = (
            session.get(Attachment, proposal.attachment_id)
            if proposal.attachment_id is not None
            else None
        )
        mismatch = (
            attachment is None
            or attachment.sha256 != sha256(image_bytes or b"").hexdigest()
        )
    if mismatch:
        raise ConflictError(
            f"request_key 已被另一条提案占用：{proposal.id}；"
            "请更换 request_key 或核对原提案"
        )


def propose(
    session: Session,
    ledger_id: int,
    *,
    source_kind: str,
    source_text: str | None = None,
    image_bytes: bytes | None = None,
    image_mime: str | None = None,
    raw_transaction_id: int | None = None,
    request_key: str | None = None,
    default_date: date | None = None,
    attachment_base_dir: Path | str | None = None,
) -> AiEntryProposal:
    """生成一条 proposed 提案；同 request_key 幂等返回原提案。

    参数约束：

    - source_kind="text"：必须给 source_text；
    - source_kind="image"：必须给 image_bytes 与受支持的 image_mime；
    - source_kind="raw_transaction"：必须给 raw_transaction_id。

    不联网条件：没有配置 DEEPSEEK_API_KEY 时 text 走离线规则、image 返回
    缺字段提案；配置了 key 但调用失败会抛 AIError（不静默降级）。
    """
    _require_ledger(session, ledger_id)
    if source_kind not in SOURCE_KINDS:
        raise ValidationError("source_kind 必须是：" + "、".join(SOURCE_KINDS))
    if default_date is not None and not isinstance(default_date, date):
        raise ValidationError("default_date 必须是日期")

    if source_kind == "text":
        if not (source_text or "").strip():
            raise ValidationError("text 提案必须提供 source_text（用户原话）")
        if image_bytes is not None or raw_transaction_id is not None:
            raise ValidationError("text 提案不能同时提供图片或原始流水")
    elif source_kind == "image":
        if not image_bytes:
            raise ValidationError("图片内容为空")
        if raw_transaction_id is not None:
            raise ValidationError("图片提案不能同时提供原始流水")
        if image_mime not in _IMAGE_SUFFIXES:
            raise ValidationError(
                "不支持的图片类型：" + str(image_mime or "（空）")
            )
        if len(image_bytes) > ai.MAX_IMAGE_BYTES:
            raise ValidationError("图片超过 10MB，请先压缩再上传")
    else:
        if raw_transaction_id is None:
            raise ValidationError("流水提案必须提供 raw_transaction_id")
        if image_bytes is not None:
            raise ValidationError("流水提案不能同时提供图片")

    key = (
        _clean_request_key(request_key)
        if request_key
        else _generate_request_key(source_kind)
    )
    existing = session.scalar(
        select(AiEntryProposal).where(
            AiEntryProposal.ledger_id == ledger_id,
            AiEntryProposal.request_key == key,
        )
    )
    if existing is not None:
        _assert_same_source(
            session,
            existing,
            source_kind=source_kind,
            source_text=source_text,
            image_bytes=image_bytes,
            raw_transaction_id=raw_transaction_id,
        )
        return existing

    attachment_id: int | None = None
    raw_id: int | None = None
    client = ai_client()
    if source_kind == "text":
        text = (source_text or "").strip()
        if client.configured:
            data = client.propose_voucher(
                text, _model_context(session, ledger_id)
            )
            payload = ai.payload_from_model_json(
                session,
                ledger_id,
                data,
                text=text,
                default_date=default_date,
            )
        else:
            payload = ai.suggest_entry(
                session, ledger_id, text, default_date=default_date
            )
    elif source_kind == "image":
        mime = image_mime or "application/octet-stream"
        suffix = _IMAGE_SUFFIXES.get(mime, ".bin")
        attachment = save_attachment(
            session,
            ledger_id,
            file_name=f"ai-entry-{uuid4().hex[:12]}{suffix}",
            data=image_bytes or b"",
            base_dir=_attachments_dir(attachment_base_dir),
        )
        attachment_id = attachment.id
        if client.configured:
            data = client.propose_receipt(
                image_bytes or b"",
                mime,
                _model_context(session, ledger_id),
            )
            payload = ai.payload_from_model_json(
                session,
                ledger_id,
                data,
                text=source_text or "",
                default_date=default_date,
            )
            payload["evidence_attachment_ids"] = [attachment.id]
        else:
            payload = _payload_from_image_offline(
                session,
                ledger_id,
                attachment_id=attachment.id,
                source_text=source_text,
                default_date=default_date,
            )
    else:
        raw = session.get(RawTransaction, raw_transaction_id)
        if raw is None:
            raise NotFoundError(f"原始流水不存在：{raw_transaction_id}")
        payload = _payload_from_raw(session, ledger_id, raw, source_text)
        raw_id = raw.id

    normalised = _normalise_payload(payload)
    proposal = AiEntryProposal(
        ledger_id=ledger_id,
        request_key=key,
        source_kind=source_kind,
        source_text=(source_text or "").strip() or None,
        attachment_id=attachment_id,
        raw_transaction_id=raw_id,
        payload_json=_canonical_json(normalised),
        business_kind=normalised["business_kind"],
        confidence=normalised["confidence"],
        status="proposed",
    )
    session.add(proposal)
    session.flush()
    return proposal


def _model_context(session: Session, ledger_id: int) -> dict[str, Any]:
    """给远程模型的账套上下文：只暴露科目编码/名称与往来对象。"""
    accounts = list(
        session.scalars(
            select(Account)
            .where(
                Account.ledger_id == ledger_id,
                Account.is_leaf.is_(True),
                Account.is_active.is_(True),
            )
            .order_by(Account.code)
            .limit(400)
        )
    )
    items = list(
        session.execute(
            select(DimensionItem)
            .join(DimensionType, DimensionType.id == DimensionItem.type_id)
            .where(
                DimensionItem.ledger_id == ledger_id,
                DimensionType.ledger_id == ledger_id,
                DimensionItem.active.is_(True),
            )
            .order_by(DimensionItem.id)
            .limit(200)
        ).scalars()
    )
    return {
        "accounts": [
            {"code": account.code, "name": account.name, "type": account.type}
            for account in accounts
        ],
        "counterparties": [
            {"code": item.code, "name": item.name} for item in items
        ],
        "rules": "只输出 JSON；金额为整数分；借贷必须相等；不确定的字段放进 missing。",
    }


# ---------------------------------------------------------------------------
# 查询与修改
# ---------------------------------------------------------------------------


def get_proposal(session: Session, proposal_id: int) -> AiEntryProposal:
    """按 ID 取提案；不存在抛 NotFoundError。"""
    return _require_proposal(session, proposal_id)


def list_proposals(
    session: Session,
    ledger_id: int,
    *,
    status: str | None = None,
    limit: int = 100,
) -> list[AiEntryProposal]:
    """按账套列出提案（新的在前）；status 可为空或五态之一。"""
    if status is not None and status not in PROPOSAL_STATUSES:
        raise ValidationError("status 必须是：" + "、".join(PROPOSAL_STATUSES))
    if limit <= 0 or limit > 500:
        raise ValidationError("limit 必须在 1-500 之间")
    statement = select(AiEntryProposal).where(
        AiEntryProposal.ledger_id == ledger_id
    )
    if status is not None:
        statement = statement.where(AiEntryProposal.status == status)
    statement = statement.order_by(
        AiEntryProposal.created_at.desc(), AiEntryProposal.id.desc()
    ).limit(limit)
    return list(session.scalars(statement))


def update_proposal(
    session: Session,
    proposal_id: int,
    *,
    patch: dict[str, Any],
    actor: str = "agent",
) -> AiEntryProposal:
    """修改 proposed 提案的载荷；变更记入操作日志（不新增表字段）。"""
    proposal = _require_proposal(session, proposal_id)
    if proposal.status != "proposed":
        raise ValidationError(
            f"提案状态为 {proposal.status}，只有 proposed 可以修改"
        )
    if not isinstance(patch, dict):
        raise ValidationError("patch 必须是 JSON 对象")
    unknown = sorted(set(patch) - UPDATABLE_KEYS - {"amount"})
    if unknown:
        raise ValidationError("不支持修改的字段：" + "、".join(unknown))
    if proposal.source_kind == "raw_transaction" and (
        "amount_minor" in patch
        or "amount" in patch
        or "raw_transaction_id" in patch
    ):
        raise ValidationError(
            "来源流水的金额与流水身份由原始流水决定，提案不能修改"
        )

    before = _payload_of(proposal)
    merged = dict(before)
    kind = patch.get("business_kind", before.get("business_kind"))
    for field, value in patch.items():
        if field == "business_kind":
            continue
        target = "amount_minor" if field == "amount" else field
        merged[target] = value
    merged["business_kind"] = kind
    after = _normalise_payload(merged)

    changed = sorted(
        key for key in PAYLOAD_KEYS if before.get(key) != after.get(key)
    )
    if before.get("business_kind") != after.get("business_kind"):
        if "business_kind" not in changed:
            changed.append("business_kind")

    proposal.payload_json = _canonical_json(after)
    proposal.business_kind = after["business_kind"]
    proposal.confidence = after["confidence"]
    session.flush()
    log_operation(
        session,
        proposal.ledger_id,
        actor=actor,
        session_ref=None,
        action="ai_entry.update",
        target_type="ai_entry_proposal",
        target_id=proposal.id,
        detail={
            "changed_fields": changed,
            "before_digest": _payload_digest(before),
            "after_digest": _payload_digest(after),
            "before": before,
            "after": after,
        },
    )
    return proposal


# ---------------------------------------------------------------------------
# 确认 / 拒绝
# ---------------------------------------------------------------------------


def confirm_proposal(
    session: Session,
    proposal_id: int,
    *,
    session_ref: str,
    confirmation_text: str,
    actor: str = "agent",
) -> AiEntryProposal:
    """记录用户确认；必须同时有 session_ref 与确认语，缺字段一律拒绝。"""
    proposal = _require_proposal(session, proposal_id)
    if not (session_ref or "").strip():
        raise ValidationError("确认必须提供 session_ref（对话/会话引用）")
    if not (confirmation_text or "").strip():
        raise ValidationError("确认必须包含用户确认语（confirmation_text）")
    if proposal.status == "confirmed":
        return proposal
    if proposal.status != "proposed":
        raise ValidationError(f"提案状态为 {proposal.status}，不能确认")

    payload = _normalise_payload(_payload_of(proposal))
    missing = payload["missing_fields"]
    if missing:
        raise ValidationError(
            "提案缺少必填字段：" + "、".join(missing) + "，不能确认"
        )

    now = utcnow()
    confirmation = {
        "actor": actor,
        "confirmed_at": _iso(now),
        "session_ref": session_ref.strip(),
        "confirmation_text": confirmation_text.strip(),
        "business_kind": payload["business_kind"],
        "amount_minor": payload["amount_minor"],
        "posting_date": payload["posting_date"],
        "payload_digest": _payload_digest(payload),
        "missing_fields": [],
    }
    proposal.payload_json = _canonical_json(payload)
    proposal.business_kind = payload["business_kind"]
    proposal.confidence = payload["confidence"]
    proposal.confirmation_json = json.dumps(confirmation, ensure_ascii=False)
    proposal.confirmed_at = now
    proposal.status = "confirmed"
    session.flush()
    return proposal


def reject_proposal(
    session: Session,
    proposal_id: int,
    *,
    reason: str,
    actor: str = "agent",
) -> AiEntryProposal:
    """用户拒绝：proposed/confirmed → rejected，记录原因与时间。"""
    proposal = _require_proposal(session, proposal_id)
    if proposal.status == "rejected":
        return proposal
    if proposal.status == "posted":
        raise ValidationError(
            "提案已过账，不能拒绝；如需更正请在开放期间冲销凭证"
        )
    if not (reason or "").strip():
        raise ValidationError("拒绝必须说明原因（reason）")
    proposal.status = "rejected"
    proposal.rejected_at = utcnow()
    proposal.rejection_reason = reason.strip()
    session.flush()
    return proposal


# ---------------------------------------------------------------------------
# 过账编排
# ---------------------------------------------------------------------------


def _account(
    session: Session, ledger_id: int, code: str | None, label: str
) -> Account:
    if not code:
        raise ValidationError(f"缺少{label}")
    account = session.scalar(
        select(Account).where(
            Account.ledger_id == ledger_id, Account.code == code
        )
    )
    if account is None:
        raise ValidationError(f"{label}不存在：{code}")
    return account


def _dimension_item(
    session: Session, ledger_id: int, code: str | None, type_code: str
) -> DimensionItem:
    label = "供应商" if type_code == "supplier" else "客户"
    if not code:
        raise ValidationError(f"缺少{label}编码（{type_code}_code）")
    row = session.execute(
        select(DimensionItem, DimensionType)
        .join(DimensionType, DimensionType.id == DimensionItem.type_id)
        .where(
            DimensionItem.ledger_id == ledger_id,
            DimensionItem.code == code,
        )
    ).first()
    if row is None:
        raise ValidationError(f"{label}不存在：{code}")
    item, dimension_type = row
    if dimension_type.code != type_code:
        raise ValidationError(f"维度项 {code} 不是{label}类型")
    if not item.active or not dimension_type.active:
        raise ValidationError(f"{label}已停用：{code}")
    return item


def _memo(payload: dict[str, Any], fallback: str) -> str:
    text = payload.get("memo") or payload.get("counterparty_name") or fallback
    return str(text)[:200]


def _evidence(payload: dict[str, Any]) -> list[int]:
    return list(payload.get("evidence_attachment_ids") or [])


def _dispatch_post(
    session: Session,
    proposal: AiEntryProposal,
    payload: dict[str, Any],
    *,
    actor: str,
) -> list[int]:
    """按业务类型调用统一过账服务；返回凭证 ID 列表（纯事项为空）。"""
    ledger_id = proposal.ledger_id
    kind = payload["business_kind"]
    posting_date = date.fromisoformat(payload["posting_date"])
    amount_value = payload.get("amount_minor")
    # 纯事项允许无金额；其余业务类型在 post_proposal 的缺字段校验里已拦截。
    amount = int(amount_value) if amount_value else 0
    memo = _memo(payload, kind)
    evidence = _evidence(payload)

    if kind == "expense":
        debit = _account(
            session, ledger_id, payload["debit_account_code"], "借方科目"
        )
        credit_code = payload.get("settle_account_code") or payload.get(
            "credit_account_code"
        )
        credit = _account(session, ledger_id, credit_code, "贷方/结算科目")
        if debit.id == credit.id:
            raise ValidationError("借方科目与贷方/结算科目不能相同")
        voucher = post_voucher(
            session,
            ledger_id,
            kind="normal",
            posting_date=posting_date,
            entries=[
                EntryDraft(account_id=debit.id, debit_minor=amount, memo=memo),
                EntryDraft(account_id=credit.id, credit_minor=amount, memo=memo),
            ],
            description=memo,
            request_key=_voucher_request_key(proposal),
            evidence_attachment_ids=evidence,
        )
        return [voucher.id]

    if kind == "income":
        settle = _account(
            session, ledger_id, payload["settle_account_code"], "收款结算账户"
        )
        credit = _account(
            session, ledger_id, payload["credit_account_code"], "收入科目"
        )
        if settle.id == credit.id:
            raise ValidationError("收款结算账户与收入科目不能相同")
        voucher = post_voucher(
            session,
            ledger_id,
            kind="normal",
            posting_date=posting_date,
            entries=[
                EntryDraft(
                    account_id=settle.id, debit_minor=amount, memo=memo
                ),
                EntryDraft(
                    account_id=credit.id, credit_minor=amount, memo=memo
                ),
            ],
            description=memo,
            request_key=_voucher_request_key(proposal),
            evidence_attachment_ids=evidence,
        )
        return [voucher.id]

    if kind == "purchase":
        supplier = _dimension_item(
            session, ledger_id, payload["supplier_code"], "supplier"
        )
        payable = _account(
            session, ledger_id, payload["payable_account_code"], "应付账款科目"
        )
        expense = _account(
            session,
            ledger_id,
            payload["debit_account_code"],
            "采购费用/资产科目",
        )
        settle = None
        if payload.get("settle_account_code"):
            settle = _account(
                session,
                ledger_id,
                payload["settle_account_code"],
                "结算账户",
            )
        business = post_purchase(
            session,
            ledger_id,
            posting_date=posting_date,
            counterparty_item_id=supplier.id,
            payable_account_id=payable.id,
            expense_entries=[
                EntryDraft(account_id=expense.id, debit_minor=amount, memo=memo)
            ],
            item_label=payload.get("item_label") or memo,
            period_label=payload.get("period_label")
            or posting_date.strftime("%Y-%m"),
            note=memo,
            settle_account_id=settle.id if settle is not None else None,
            settle_date=posting_date if settle is not None else None,
            raw_transaction_id=payload.get("raw_transaction_id"),
            request_key=_voucher_request_key(proposal),
            evidence_attachment_ids=evidence,
        )
        return _business_ids(business)

    if kind == "sale":
        customer = _dimension_item(
            session, ledger_id, payload["customer_code"], "customer"
        )
        receivable = _account(
            session,
            ledger_id,
            payload["receivable_account_code"],
            "应收账款科目",
        )
        income = _account(
            session, ledger_id, payload["credit_account_code"], "收入科目"
        )
        settle = None
        if payload.get("settle_account_code"):
            settle = _account(
                session,
                ledger_id,
                payload["settle_account_code"],
                "结算账户",
            )
        business = post_sale(
            session,
            ledger_id,
            posting_date=posting_date,
            counterparty_item_id=customer.id,
            receivable_account_id=receivable.id,
            income_entries=[
                EntryDraft(account_id=income.id, credit_minor=amount, memo=memo)
            ],
            item_label=payload.get("item_label") or memo,
            period_label=payload.get("period_label")
            or posting_date.strftime("%Y-%m"),
            note=memo,
            settle_account_id=settle.id if settle is not None else None,
            settle_date=posting_date if settle is not None else None,
            raw_transaction_id=payload.get("raw_transaction_id"),
            request_key=_voucher_request_key(proposal),
            evidence_attachment_ids=evidence,
        )
        return _business_ids(business)

    if kind == "prepaid":
        supplier = _dimension_item(
            session, ledger_id, payload["supplier_code"], "supplier"
        )
        prepaid = _account(
            session, ledger_id, payload["debit_account_code"], "预付账款科目"
        )
        settle = _account(
            session, ledger_id, payload["settle_account_code"], "结算账户"
        )
        voucher = post_voucher(
            session,
            ledger_id,
            kind="normal",
            posting_date=posting_date,
            entries=[
                EntryDraft(
                    account_id=prepaid.id,
                    debit_minor=amount,
                    memo=memo,
                    dimensions=(("supplier", supplier.code),),
                ),
                EntryDraft(
                    account_id=settle.id, credit_minor=amount, memo=memo
                ),
            ],
            description=memo,
            request_key=_voucher_request_key(proposal),
            evidence_attachment_ids=evidence,
        )
        return [voucher.id]

    if kind == "advance":
        customer = _dimension_item(
            session, ledger_id, payload["customer_code"], "customer"
        )
        advance = _account(
            session, ledger_id, payload["credit_account_code"], "预收账款科目"
        )
        settle = _account(
            session, ledger_id, payload["settle_account_code"], "结算账户"
        )
        voucher = post_voucher(
            session,
            ledger_id,
            kind="normal",
            posting_date=posting_date,
            entries=[
                EntryDraft(
                    account_id=settle.id, debit_minor=amount, memo=memo
                ),
                EntryDraft(
                    account_id=advance.id,
                    credit_minor=amount,
                    memo=memo,
                    dimensions=(("customer", customer.code),),
                ),
            ],
            description=memo,
            request_key=_voucher_request_key(proposal),
            evidence_attachment_ids=evidence,
        )
        return [voucher.id]

    if kind == "installment":
        plan = session.get(InstallmentPlan, payload.get("plan_id"))
        if plan is None or plan.ledger_id != ledger_id:
            raise ValidationError("分期计划不存在或不属于本账套")
        if plan.status == "void":
            raise ValidationError("分期计划已作废，不能过账")
        creditor = session.get(Account, plan.creditor_account_id)
        if creditor is None:
            raise ValidationError("分期计划的债权人科目不存在")
        settle = _account(
            session, ledger_id, payload["settle_account_code"], "结算账户"
        )
        voucher = post_voucher(
            session,
            ledger_id,
            kind="normal",
            posting_date=posting_date,
            entries=[
                EntryDraft(
                    account_id=creditor.id, debit_minor=amount, memo=memo
                ),
                EntryDraft(
                    account_id=settle.id, credit_minor=amount, memo=memo
                ),
            ],
            description=memo,
            request_key=_voucher_request_key(proposal),
            evidence_attachment_ids=evidence,
        )
        entry = _payment_entry(voucher, creditor.id)
        _allocate_installment(session, plan, entry, payload)
        return [voucher.id]

    if kind == "life_record":
        life = _life_ledger(session, ledger_id, payload.get("life_domain"))
        record = add_life_record(
            session,
            ledger_id,
            life.id,
            occurred_on=posting_date,
            title=payload.get("life_title") or memo,
            category=payload.get("life_category"),
            narrative=payload.get("narrative") or payload.get("memo"),
            amount_minor=amount or None,
            attachment_ids=payload.get("evidence_attachment_ids") or None,
            source="ai",
        )
        payload["life_record_id"] = record.id
        proposal.payload_json = _canonical_json(payload)
        session.flush()
        return []

    raise ValidationError(f"不支持过账的业务类型：{kind}")


def _business_ids(business) -> list[int]:
    ids = [business.confirmation.id]
    if business.settlement is not None:
        ids.append(business.settlement.id)
    return ids


def _payment_entry(
    voucher: Voucher, creditor_account_id: int
) -> VoucherEntry:
    for entry in voucher.entries:
        if entry.account_id == creditor_account_id and entry.debit_minor > 0:
            return entry
    raise ValidationError("付款凭证缺少冲减债权人负债的借方分录")


def _life_ledger(
    session: Session, ledger_id: int, domain: str | None
) -> LifeLedger:
    if domain:
        life = get_life_ledger_by_domain(session, ledger_id, domain)
        if life is None:
            raise ValidationError(f"领域台账不存在：{domain}")
        if not life.active:
            raise ValidationError(f"领域台账已停用：{domain}")
        return life
    rows = list(
        session.scalars(
            select(LifeLedger).where(
                LifeLedger.ledger_id == ledger_id,
                LifeLedger.active.is_(True),
            )
        )
    )
    if len(rows) == 1:
        return rows[0]
    raise ValidationError("纯事项需要指定 life_domain（领域台账）")


def _allocate_installment(
    session: Session,
    plan: InstallmentPlan,
    payment_entry: VoucherEntry,
    payload: dict[str, Any],
) -> list[int]:
    """把付款分录按未还本金分配到指定/后续期次；返回分配到的期次号。"""
    period_nos = list(payload.get("period_nos") or [])
    if period_nos:
        periods: list[InstallmentPeriod] = []
        for period_no in period_nos:
            period = session.scalar(
                select(InstallmentPeriod).where(
                    InstallmentPeriod.plan_id == plan.id,
                    InstallmentPeriod.period_no == period_no,
                )
            )
            if period is None:
                raise ValidationError(f"分期期次不存在：{period_no}")
            if period.status == "void":
                raise ValidationError(f"分期期次已作废：{period_no}")
            periods.append(period)
    else:
        periods = list(
            session.scalars(
                select(InstallmentPeriod)
                .where(
                    InstallmentPeriod.plan_id == plan.id,
                    InstallmentPeriod.status != "void",
                )
                .order_by(InstallmentPeriod.period_no)
            )
        )
    remaining = payment_entry.debit_minor
    allocated: list[int] = []
    for period in periods:
        if remaining <= 0:
            break
        outstanding = installments.outstanding_minor(session, period.id)
        if outstanding <= 0:
            continue
        amount = min(remaining, outstanding)
        installments.allocate_payment(
            session,
            plan.id,
            period.period_no,
            payment_entry.id,
            amount_minor=amount,
            note=payload.get("memo"),
        )
        remaining -= amount
        allocated.append(period.period_no)
    if remaining > 0:
        raise ValidationError(
            f"付款金额超过可核销的未还本金，剩余 {remaining} 分无法分配；"
            "请检查分期计划或期次"
        )
    if not allocated:
        raise ValidationError("付款金额没有可核销的未还期次")
    return allocated


def _assert_raw_consistent(
    session: Session, proposal: AiEntryProposal, payload: dict[str, Any]
) -> None:
    raw_id = payload.get("raw_transaction_id")
    if raw_id is None:
        return
    raw = session.get(RawTransaction, raw_id)
    if raw is None or raw.ledger_id != proposal.ledger_id:
        raise ValidationError("原始流水不存在或不属于本账套")
    if abs(raw.signed_minor) != payload.get("amount_minor"):
        raise ValidationError(
            "金额必须与原始流水一致，提案不能修改流水金额或方向"
        )
    kind = payload["business_kind"]
    allowed = INFLOW_KINDS if raw.signed_minor > 0 else OUTFLOW_KINDS
    if kind not in allowed:
        raise ValidationError(
            "业务类型与原始流水方向不符："
            f"流水 {raw.signed_minor} 分，提案 {kind}"
        )
    settle_code = payload.get("settle_account_code")
    if settle_code:
        account = session.scalar(
            select(Account).where(
                Account.ledger_id == proposal.ledger_id,
                Account.code == settle_code,
            )
        )
        if account is None:
            raise ValidationError(f"结算科目不存在：{settle_code}")
        if account.id != raw.account_id:
            raise ValidationError("结算科目必须与原始流水账户一致")


def _account_label(
    session: Session, ledger_id: int, code: str | None
) -> str | None:
    if not code:
        return None
    account = session.scalar(
        select(Account).where(
            Account.ledger_id == ledger_id, Account.code == code
        )
    )
    if account is None:
        return code
    return f"{account.code} {account.name}"


def _objects(
    session: Session, ledger_id: int, payload: dict[str, Any]
) -> list[str]:
    """结果里的“对象”：往来对象、分期计划或科目组合（去重保序）。"""
    kind = payload.get("business_kind")
    result: list[str] = []
    for field in ("supplier_code", "customer_code"):
        code = payload.get(field)
        if not code:
            continue
        row = session.execute(
            select(DimensionItem, DimensionType)
            .join(DimensionType, DimensionType.id == DimensionItem.type_id)
            .where(
                DimensionItem.ledger_id == ledger_id,
                DimensionItem.code == code,
            )
        ).first()
        if row is not None:
            item, _ = row
            result.append(f"{item.code} {item.name}".strip())
        else:
            result.append(code)
    if kind == "installment" and payload.get("plan_id"):
        plan = session.get(InstallmentPlan, payload["plan_id"])
        if plan is not None:
            result.append(f"分期计划 {plan.name}")
    if kind in ("expense", "income", "prepaid", "advance"):
        for field in (
            "debit_account_code",
            "credit_account_code",
            "settle_account_code",
        ):
            label = _account_label(session, ledger_id, payload.get(field))
            if label and label not in result:
                result.append(label)
    if kind == "life_record":
        domain = payload.get("life_domain")
        if domain:
            life = get_life_ledger_by_domain(session, ledger_id, domain)
            result.append(f"人生台账 {life.name if life else domain}")
    return result


def _voucher_ids(proposal: AiEntryProposal) -> list[int]:
    try:
        values = json.loads(proposal.voucher_ids_json or "[]")
    except (TypeError, ValueError):
        return []
    if not isinstance(values, list):
        return []
    return [int(value) for value in values if isinstance(value, int)]


def _post_result(
    session: Session, proposal: AiEntryProposal
) -> dict[str, Any]:
    """统一的过账结果：凭证号、期间、对象、金额（CLI/Agent 直接输出）。"""
    payload = _payload_of(proposal)
    ids = _voucher_ids(proposal)
    vouchers = [session.get(Voucher, voucher_id) for voucher_id in ids]
    existing = [voucher for voucher in vouchers if voucher is not None]
    periods = sorted(
        {voucher.posting_date.strftime("%Y-%m") for voucher in existing}
    )
    return {
        "proposal_id": proposal.id,
        "request_key": proposal.request_key,
        "status": proposal.status,
        "business_kind": proposal.business_kind,
        "voucher_ids": ids,
        "voucher_numbers": [
            voucher.number for voucher in existing if voucher.number
        ],
        "periods": periods,
        "amount_minor": payload.get("amount_minor"),
        #: 整数分别名，方便只认 amount 字段的 Agent/脚本；与 amount_minor 同值。
        "amount": payload.get("amount_minor"),
        "posting_date": payload.get("posting_date"),
        "objects": _objects(session, proposal.ledger_id, payload),
        "counterparty": payload.get("counterparty_name"),
        "life_record_id": payload.get("life_record_id"),
        "confirmed_at": _iso(proposal.confirmed_at),
        "error": proposal.error,
    }


def post_proposal(
    session: Session, proposal_id: int, *, actor: str = "agent"
) -> dict[str, Any]:
    """按业务类型过账；未确认不得过账，重复过账返回原结果。"""
    proposal = _require_proposal(session, proposal_id)
    if proposal.status == "posted":
        return _post_result(session, proposal)
    if proposal.status == "rejected":
        raise ValidationError("提案已被用户拒绝，不能过账")
    if proposal.status == "proposed":
        raise ValidationError("提案尚未经用户确认，不能过账")
    if proposal.confirmed_at is None:
        raise ValidationError(
            "提案尚未经用户确认（缺少 confirmed_at），不能过账"
        )

    payload = _normalise_payload(_payload_of(proposal))
    if payload["missing_fields"]:
        raise ValidationError(
            "提案缺少必填字段："
            + "、".join(payload["missing_fields"])
            + "，不能过账"
        )
    if proposal.business_kind != payload["business_kind"]:
        proposal.business_kind = payload["business_kind"]
    if (
        proposal.raw_transaction_id is not None
        and payload.get("raw_transaction_id") != proposal.raw_transaction_id
    ):
        raise ValidationError("提案载荷的来源流水与提案记录不一致")
    _assert_raw_consistent(session, proposal, payload)

    try:
        with session.begin_nested():
            voucher_ids = _dispatch_post(
                session, proposal, payload, actor=actor
            )
    except Exception as exc:  # 记录失败原因后重抛，由调用方回滚事务
        proposal.status = "failed"
        proposal.error = f"{type(exc).__name__}: {exc}"[:500]
        session.flush()
        raise

    proposal.payload_json = _canonical_json(payload)
    proposal.voucher_ids_json = json.dumps(voucher_ids, ensure_ascii=False)
    proposal.error = None
    proposal.status = "posted"
    session.flush()
    return _post_result(session, proposal)


# ---------------------------------------------------------------------------
# 序列化（CLI / Agent 统一 JSON）
# ---------------------------------------------------------------------------


def proposal_dict(
    session: Session, proposal: AiEntryProposal
) -> dict[str, Any]:
    """提案的完整可读表示；已过账时附凭证号/期间/对象。"""
    try:
        payload = _payload_of(proposal)
    except ValidationError:
        payload = {}
    try:
        confirmation = (
            json.loads(proposal.confirmation_json)
            if proposal.confirmation_json
            else None
        )
    except (TypeError, ValueError):
        confirmation = None
    result: dict[str, Any] = {
        "proposal_id": proposal.id,
        "ledger_id": proposal.ledger_id,
        "request_key": proposal.request_key,
        "status": proposal.status,
        "source_kind": proposal.source_kind,
        "source_text": proposal.source_text,
        "attachment_id": proposal.attachment_id,
        "raw_transaction_id": proposal.raw_transaction_id,
        "business_kind": proposal.business_kind,
        "confidence": proposal.confidence,
        "payload": payload,
        "missing_fields": payload.get("missing_fields") or [],
        "confirmation": confirmation,
        "confirmed_at": _iso(proposal.confirmed_at),
        "rejected_at": _iso(proposal.rejected_at),
        "rejection_reason": proposal.rejection_reason,
        "voucher_ids": _voucher_ids(proposal),
        "error": proposal.error,
        "created_at": _iso(proposal.created_at),
    }
    if proposal.status == "posted":
        posted = _post_result(session, proposal)
        result.update(
            {
                "voucher_numbers": posted["voucher_numbers"],
                "periods": posted["periods"],
                "objects": posted["objects"],
                "amount_minor": posted["amount_minor"],
                "amount": posted["amount_minor"],
                "life_record_id": posted["life_record_id"],
            }
        )
    return result
