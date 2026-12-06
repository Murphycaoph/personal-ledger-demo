"""DeepSeek 接入边界：AI 只产结构化提案，不写账、不过账。

- 未配置 `PERSONAL_LEDGER_DEEPSEEK_API_KEY` 时走**本地关键词规则**，界面可以先跑通；
- 配置后同一接口切换为远程模型调用，返回 JSON 由服务端校验后落草稿；
- 无论哪种模式，AI 的输出都必须经过 `drafts.create_draft` 的统一校验，
  最终过账仍由人确认；
- 自然语言/图片 → 结构化提案字段（日期、金额、对方、业务类型、科目、
  结算账户、缺字段）由本模块提供，提案 → 确认 → 过账的生命周期与硬校验在
  `app/services/ai_entry.py`，本模块不写凭证。
"""

from __future__ import annotations

import base64
import json
import re
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import Account, DimensionItem, DimensionType, Ledger, LifeLedger
from .errors import LedgerError, NotFoundError, ValidationError
from ..money import MoneyError, parse_yuan


class AIError(LedgerError):
    """AI 调用或解析失败；调用方应保留原始材料并允许重试。"""


class AIConfigurationError(AIError):
    """未配置 API key 或模型地址。"""


@dataclass(frozen=True)
class AccountSuggestion:
    code: str
    name: str
    score: int


@dataclass(frozen=True)
class DraftLine:
    account_code: str
    debit_minor: int = 0
    credit_minor: int = 0
    memo: str | None = None


@dataclass(frozen=True)
class VoucherProposal:
    posting_date: date | None
    description: str
    lines: tuple[DraftLine, ...]
    confidence: float
    missing: tuple[str, ...]
    evidence: str
    suggested_accounts: tuple[AccountSuggestion, ...] = ()
    source: str = "offline"


#: 常见词 → 科目名片段
KEYWORDS: dict[str, str] = {
    "咖啡": "咖啡茶饮",
    "星巴克": "咖啡茶饮",
    "奶茶": "咖啡茶饮",
    "外卖": "外卖",
    "午餐": "工作餐",
    "晚饭": "家庭聚餐",
    "房租": "住宅租金",
    "物业": "物业费",
    "水费": "水费",
    "电费": "电费",
    "燃气": "燃气费",
    "话费": "手机套餐",
    "宽带": "家庭宽带",
    "打车": "网约车",
    "地铁": "公交地铁",
    "火车": "铁路",
    "机票": "航空",
    "电影": "影视会员",
    "会员": "内容会员",
    "工资": "基本工资",
    "奖金": "月度绩效",
    "利息": "利息支出",
    "保险": "医疗险",
    "药": "非处方药",
    "门诊": "门诊",
    "健身": "健身会员",
    "超市": "蔬菜水果",
    "买菜": "蔬菜水果",
    "菜市场": "蔬菜水果",
    "生鲜": "蔬菜水果",
    "日用品": "日用品",
}

DATE_RE = re.compile(
    r"(\d{4})\s*[-/年]\s*(\d{1,2})\s*[-/月]\s*(\d{1,2})\s*日?"
)
AMOUNT_RE = re.compile(
    r"(?:¥|￥)\s*(\d[\d,]*(?:\.\d{1,2})?)|(\d[\d,]*(?:\.\d{1,2})?)\s*(?:元|块)"
)

CLASSIFY_TYPES = ("income", "expense", "asset", "liability")

IMAGE_MIMES = ("image/png", "image/jpeg", "image/webp", "image/gif")
MAX_IMAGE_BYTES = 10 * 1024 * 1024


def image_data_url(image_bytes: bytes, mime: str) -> str:
    """把图片转成模型可读的 data URL。"""
    if mime not in IMAGE_MIMES:
        raise ValidationError(f"不支持的图片类型：{mime}")
    encoded = base64.b64encode(image_bytes).decode("ascii")
    return f"data:{mime};base64,{encoded}"


def is_configured(config: dict[str, Any]) -> bool:
    return bool((config.get("DEEPSEEK_API_KEY") or "").strip())


def suggest_accounts(
    session: Session,
    ledger_id: int,
    text: str,
    *,
    limit: int = 5,
) -> list[AccountSuggestion]:
    """按关键词与名称片段给末级科目打分（离线模式也用它）。"""
    accounts = list(
        session.scalars(
            select(Account).where(
                Account.ledger_id == ledger_id,
                Account.is_leaf.is_(True),
                Account.is_active.is_(True),
            )
        )
    )
    scores: list[AccountSuggestion] = []
    for account in accounts:
        if account.type not in CLASSIFY_TYPES:
            continue
        score = 0
        for keyword, target in KEYWORDS.items():
            if keyword in text and target in account.name:
                score += 10
        if len(account.name) >= 2 and account.name in text:
            score += 8
        for index in range(len(account.name) - 1):
            token = account.name[index : index + 2]
            if token in text and not token.isascii():
                score += 2
        if score:
            scores.append(AccountSuggestion(account.code, account.name, score))
    scores.sort(key=lambda item: (-item.score, item.code))
    return scores[:limit]


def parse_voucher_text(
    session: Session,
    ledger_id: int,
    text: str,
    *,
    default_date: date | None = None,
) -> VoucherProposal:
    """离线规则：从一句自然语言里抽取日期、金额、科目与方向。"""
    if session.get(Ledger, ledger_id) is None:
        raise NotFoundError("账套不存在")
    cleaned = (text or "").strip()
    if not cleaned:
        raise ValidationError("输入为空")

    missing: list[str] = []
    date_match = DATE_RE.search(cleaned)
    posting_date: date | None = None
    if date_match:
        try:
            posting_date = date(
                int(date_match.group(1)),
                int(date_match.group(2)),
                int(date_match.group(3)),
            )
        except ValueError:
            missing.append("posting_date")
    elif default_date is not None:
        posting_date = default_date
    else:
        missing.append("posting_date")

    amount_minor: int | None = None
    for match in AMOUNT_RE.finditer(cleaned):
        raw = match.group(1) or match.group(2)
        try:
            cents = parse_yuan(raw)
        except MoneyError:
            continue
        if cents > 0:
            amount_minor = cents
            break
    if amount_minor is None:
        missing.append("amount")

    suggestions = suggest_accounts(session, ledger_id, cleaned)
    account = suggestions[0] if suggestions else None
    if account is None:
        missing.append("account")

    cash = _suggest_cash_account(session, ledger_id, cleaned)
    if cash is None:
        missing.append("cash_account")

    lines: list[DraftLine] = []
    if amount_minor and account and cash:
        account_row = session.scalar(
            select(Account).where(
                Account.ledger_id == ledger_id, Account.code == account.code
            )
        )
        if account_row is not None:
            if account_row.type == "expense":
                lines = [
                    DraftLine(account.code, debit_minor=amount_minor, memo=cleaned[:40]),
                    DraftLine(cash.code, credit_minor=amount_minor),
                ]
            elif account_row.type == "income":
                lines = [
                    DraftLine(cash.code, debit_minor=amount_minor),
                    DraftLine(account.code, credit_minor=amount_minor, memo=cleaned[:40]),
                ]
            else:
                missing.append("direction")

    confidence = 0.2
    if posting_date is not None:
        confidence += 0.3
    if amount_minor is not None:
        confidence += 0.25
    if account is not None:
        confidence += 0.25
    if not lines:
        confidence = min(confidence, 0.4)

    return VoucherProposal(
        posting_date=posting_date,
        description=cleaned[:200],
        lines=tuple(lines),
        confidence=round(min(confidence, 0.95), 2),
        missing=tuple(missing),
        evidence=cleaned[:500],
        suggested_accounts=tuple(suggestions),
        source="offline",
    )


def create_draft_from_proposal(
    session: Session,
    ledger_id: int,
    proposal: VoucherProposal,
):
    """把提案落成草稿凭证；不满足条件时拒绝（AI 永不过账）。"""
    from .drafts import create_draft
    from .posting import EntryDraft

    if proposal.posting_date is None:
        raise ValidationError("提案缺少记账日期")
    if not proposal.lines:
        raise ValidationError("提案没有可用的分录")
    codes = {line.account_code for line in proposal.lines}
    accounts = {
        account.code: account
        for account in session.scalars(
            select(Account).where(
                Account.ledger_id == ledger_id, Account.code.in_(codes)
            )
        )
    }
    missing = codes - set(accounts)
    if missing:
        raise ValidationError("提案科目不存在：" + "、".join(sorted(missing)))

    entries = [
        EntryDraft(
            account_id=accounts[line.account_code].id,
            debit_minor=line.debit_minor,
            credit_minor=line.credit_minor,
            memo=line.memo,
        )
        for line in proposal.lines
    ]
    return create_draft(
        session,
        ledger_id,
        kind="normal",
        posting_date=proposal.posting_date,
        entries=entries,
        description=proposal.description,
    )


class DeepSeekClient:
    """可选的远程调用；没有 key 时抛 AIConfigurationError，不静默降级。"""

    def __init__(
        self,
        *,
        api_key: str,
        base_url: str = "https://api.deepseek.com",
        model: str = "deepseek-chat",
        vision_model: str = "deepseek-vl2",
        timeout: float = 20.0,
    ) -> None:
        self.api_key = (api_key or "").strip()
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.vision_model = vision_model
        self.timeout = timeout

    @property
    def configured(self) -> bool:
        return bool(self.api_key)

    def propose_voucher(self, text: str, context: dict[str, Any]) -> dict[str, Any]:
        if not self.configured:
            raise AIConfigurationError("未配置 PERSONAL_LEDGER_DEEPSEEK_API_KEY")
        payload = {
            "model": self.model,
            "temperature": 0,
            "response_format": {"type": "json_object"},
            "messages": [
                {
                    "role": "system",
                    "content": (
                        "你是个人复式记账助手。只输出 JSON："
                        '{"posting_date":"YYYY-MM-DD 或 null",'
                        '"description":"摘要",'
                        '"lines":[{"account_code":"科目编码","debit_minor":整数分,'
                        '"credit_minor":整数分}],'
                        '"confidence":0 到 1,'
                        '"missing":["缺字段"],'
                        '"evidence":"原文片段"}。'
                        "金额必须是整数分，借贷必须相等；只能使用给定科目列表里的编码；"
                        "无法确定时把字段放进 missing，不要猜。"
                    ),
                },
                {
                    "role": "user",
                    "content": json.dumps(
                        {"text": text, "context": context}, ensure_ascii=False
                    ),
                },
            ],
        }
        return self._post(payload)

    def propose_receipt(
        self,
        image_bytes: bytes,
        mime: str,
        context: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """从账单/收据截图提取交易提案；需要支持读图的模型。"""
        if not self.configured:
            raise AIConfigurationError("未配置 PERSONAL_LEDGER_DEEPSEEK_API_KEY")
        if not image_bytes:
            raise ValidationError("截图内容为空")
        if mime not in IMAGE_MIMES:
            raise ValidationError(f"不支持的图片类型：{mime}")
        if len(image_bytes) > MAX_IMAGE_BYTES:
            raise ValidationError("截图超过 10MB，请先压缩再上传")

        payload = {
            "model": self.vision_model,
            "temperature": 0,
            "response_format": {"type": "json_object"},
            "messages": [
                {
                    "role": "system",
                    "content": (
                        "你是个人复式记账助手，从账单或收据截图中提取一笔交易。"
                        "只输出 JSON：posting_date、description、lines（account_code、"
                        "debit_minor、credit_minor）、confidence、missing、evidence。"
                        "金额必须是整数分且借贷相等；只能使用给定科目编码；"
                        "看不清或不确定的字段放进 missing，不要猜。"
                    ),
                },
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "text",
                            "text": json.dumps(
                                {"context": context or {}}, ensure_ascii=False
                            ),
                        },
                        {
                            "type": "image_url",
                            "image_url": {
                                "url": image_data_url(image_bytes, mime)
                            },
                        },
                    ],
                },
            ],
        }
        return self._post(payload)

    def _post(self, payload: dict[str, Any]) -> dict[str, Any]:
        request = urllib.request.Request(
            f"{self.base_url}/chat/completions",
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {self.api_key}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                body = json.loads(response.read().decode("utf-8"))
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
            raise AIError(f"DeepSeek 调用失败：{exc}") from exc

        try:
            content = body["choices"][0]["message"]["content"]
            return _extract_json(content)
        except (KeyError, IndexError, TypeError) as exc:
            raise AIError("DeepSeek 返回结构异常") from exc


def _extract_json(content: str) -> dict[str, Any]:
    text = content.strip()
    if text.startswith("```"):
        text = text.strip("`")
        if text.startswith("json"):
            text = text[4:]
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise AIError("DeepSeek 返回的不是合法 JSON") from exc


def _suggest_cash_account(
    session: Session, ledger_id: int, text: str
) -> Account | None:
    candidates = list(
        session.scalars(
            select(Account)
            .where(
                Account.ledger_id == ledger_id,
                Account.is_leaf.is_(True),
                Account.is_active.is_(True),
                Account.is_cash.is_(True),
            )
            .order_by(Account.code)
        )
    )
    if not candidates:
        return None
    best: Account | None = None
    best_score = -1
    for account in candidates:
        name = account.name.replace("[示例]", "")
        score = 0
        if name and name in text:
            score += 5
        for hint in ("现金", "卡", "余额", "零钱", "支付宝", "微信"):
            if hint in text and hint in name:
                score += 1
        if score > best_score:
            best, best_score = account, score
    return best


# ---------------------------------------------------------------------------
# 记账入口（A11）：自然语言 / 图片解析结果 → 结构化提案字段
# ---------------------------------------------------------------------------
#
# 本节只做“自然语言/模型输出 → 结构化字段”，不落库、不写凭证；
# 提案的生命周期、确认与过账编排在 app.services.ai_entry。

#: 提案支持的业务类型；与 AiEntryProposal.business_kind、ai_entry 服务一致。
BUSINESS_KINDS: tuple[str, ...] = (
    "expense",
    "income",
    "purchase",
    "sale",
    "prepaid",
    "advance",
    "installment",
    "life_record",
)

#: 日常小额采购线索：命中后按模式 B 采购提案（确认 + 结算两张凭证）。
PURCHASE_HINTS: tuple[str, ...] = (
    "超市",
    "买菜",
    "采购",
    "购物",
    "便利店",
    "菜市场",
    "生鲜",
    "日用品",
    "商场",
    "网购",
)

#: 经营销售线索：命中后按模式 B 销售提案（客户/应收，确认 + 结算两张凭证）。
#: 与“直接收入”（工资/利息等）互斥，优先于 INCOME_HINTS 判断。
SALE_HINTS: tuple[str, ...] = (
    "销售",
    "卖出",
    "出售",
    "客户",
    "应收",
    "货款",
    "服务款",
    "经营",
)

#: 直接收入线索（非模式 B）：工资/奖金/利息/分红/报销到账/收入等。
#: 只生成一张凭证（借收款项账户 / 贷收入科目），不挂客户/供应商维度。
INCOME_HINTS: tuple[str, ...] = (
    "工资",
    "薪",
    "奖金",
    "绩效",
    "利息",
    "分红",
    "股利",
    "报销",
    "到账",
    "收入",
    "补贴",
    "津贴",
    "退款",
    "公积金",
)

#: 直接收入的展示标签（用于 counterparty_name，不创建往来对象）。
INCOME_LABELS: tuple[str, ...] = (
    "工资",
    "奖金",
    "薪",
    "利息",
    "分红",
    "股利",
    "报销",
    "补贴",
    "津贴",
    "退款",
    "公积金",
    "到账",
)

#: 纯事项线索：只进人生台账，不生成凭证。
LIFE_HINTS: tuple[str, ...] = ("仅记录", "纯事项", "记录事项", "事项记录", "不记账")
#: 预付（借 1202 挂供应商）。
PREPAID_HINTS: tuple[str, ...] = ("预付",)
#: 预收（贷 2204 挂客户）。
ADVANCE_HINTS: tuple[str, ...] = ("预收",)
#: 分期付款（先过付款凭证，再分配到期次）。
INSTALLMENT_HINTS: tuple[str, ...] = ("分期",)
#: 原话里“钱已经动了”的线索：命中后结算科目必填。
PAYMENT_HINTS: tuple[str, ...] = (
    "支付",
    "付款",
    "刷卡",
    "转账",
    "现金",
    "微信",
    "支付宝",
    "余额",
    "卡",
    "付了",
    "花了",
    "已付",
    "到账",
    "还款",
    "汇出",
    "汇入",
)

#: 常见银行简称 → 账户名称片段，用于挑选结算账户。
BANK_ALIASES: dict[str, str] = {
    "招行": "招商",
    "工行": "工商",
    "建行": "建设",
    "中行": "中国银行",
    "农行": "农业",
    "交行": "交通",
}

#: 账户名称里的结算线索。
SETTLE_NAME_HINTS: tuple[str, ...] = (
    "现金",
    "银行",
    "储蓄",
    "信用卡",
    "微信",
    "支付宝",
    "余额",
    "零钱",
    "卡",
)

#: 默认供应商归集对象（dimensions.ensure_default_counterparties 的 group）。
DAILY_SUPPLIER_GROUP = "daily_micro_purchase"


def has_hint(text: str, hints: tuple[str, ...]) -> bool:
    """原话是否命中任一关键词。"""
    cleaned = text or ""
    return any(hint in cleaned for hint in hints)


def classify_business_kind(text: str, *, account_type: str | None = None) -> str:
    """离线业务类型判断（只按原话线索与建议科目类型，不猜未给出的字段）。"""
    cleaned = text or ""
    if has_hint(cleaned, LIFE_HINTS):
        return "life_record"
    if has_hint(cleaned, PREPAID_HINTS):
        return "prepaid"
    if has_hint(cleaned, ADVANCE_HINTS):
        return "advance"
    if has_hint(cleaned, INSTALLMENT_HINTS):
        return "installment"
    if has_hint(cleaned, SALE_HINTS):
        return "sale"
    if has_hint(cleaned, INCOME_HINTS):
        return "income"
    if account_type == "income":
        return "income"
    if has_hint(cleaned, PURCHASE_HINTS):
        return "purchase"
    return "expense"


def extract_amount_minor(text: str) -> int | None:
    """从原话里取第一笔正金额（整数分）；取不到返回 None。"""
    for match in AMOUNT_RE.finditer(text or ""):
        raw = match.group(1) or match.group(2)
        try:
            cents = parse_yuan(raw)
        except MoneyError:
            continue
        if cents > 0:
            return cents
    return None


def _example_name(name: str | None) -> str:
    return (name or "").replace("[示例]", "").strip()


def _income_label(text: str) -> str | None:
    """直接收入的展示标签（工资/利息等），只用于摘要，不创建往来对象。"""
    cleaned = text or ""
    for token in INCOME_LABELS:
        if token in cleaned:
            return token
    return None


def _account_by_code(
    session: Session, ledger_id: int, code: str | None
) -> Account | None:
    if not code:
        return None
    return session.scalar(
        select(Account).where(
            Account.ledger_id == ledger_id, Account.code == code
        )
    )


def _active_leaf_accounts(session: Session, ledger_id: int) -> list[Account]:
    return list(
        session.scalars(
            select(Account)
            .where(
                Account.ledger_id == ledger_id,
                Account.is_leaf.is_(True),
                Account.is_active.is_(True),
            )
            .order_by(Account.code)
        )
    )


def suggest_settle_account(
    session: Session, ledger_id: int, text: str
) -> Account | None:
    """按原话挑选银行/现金/信用卡结算科目；只考虑启用中的末级科目。"""
    cleaned = text or ""
    best: Account | None = None
    best_score = 0
    for account in _active_leaf_accounts(session, ledger_id):
        if not (account.is_cash or account.code.startswith("2001")):
            continue
        name = _example_name(account.name)
        score = 0
        if name and name in cleaned:
            score += 10
        if account.masked_ref and account.masked_ref in cleaned:
            score += 8
        for hint in SETTLE_NAME_HINTS:
            if hint in cleaned and hint in name:
                score += 3
        for alias, target in BANK_ALIASES.items():
            if alias in cleaned and target in name:
                score += 6
        if score > best_score:
            best, best_score = account, score
    return best


def _dimension_group(item: DimensionItem) -> str | None:
    try:
        payload = json.loads(item.metadata_json or "{}")
    except (TypeError, ValueError):
        return None
    group = payload.get("group") if isinstance(payload, dict) else None
    return group if isinstance(group, str) and group else None


def suggest_counterparty(
    session: Session,
    ledger_id: int,
    type_code: str,
    text: str,
    *,
    prefer_group: str | None = None,
) -> DimensionItem | None:
    """按原话/默认归集对象挑选客户或供应商维度项。"""
    cleaned = text or ""
    rows = list(
        session.execute(
            select(DimensionItem)
            .join(DimensionType, DimensionType.id == DimensionItem.type_id)
            .where(
                DimensionItem.ledger_id == ledger_id,
                DimensionType.ledger_id == ledger_id,
                DimensionType.code == type_code,
                DimensionType.active.is_(True),
                DimensionItem.active.is_(True),
            )
            .order_by(DimensionItem.id)
        ).scalars()
    )
    for item in rows:
        if item.code and item.code in cleaned:
            return item
    for item in rows:
        name = (item.name or "").strip()
        if len(name) >= 2 and name in cleaned:
            return item
    if prefer_group:
        for item in rows:
            if _dimension_group(item) == prefer_group:
                return item
    return None


def suggest_control_account(
    session: Session,
    ledger_id: int,
    prefixes: tuple[str, ...],
    *,
    preferred_names: tuple[str, ...] = (),
    text: str = "",
) -> Account | None:
    """按前缀挑选往来控制科目的末级明细（如 2201 应付、1202 预付）。"""
    cleaned = text or ""
    rows = [
        account
        for account in _active_leaf_accounts(session, ledger_id)
        if account.code.startswith(tuple(prefixes))
    ]
    if not rows:
        return None
    for account in rows:
        name = _example_name(account.name)
        if len(name) >= 2 and name in cleaned:
            return account
    for token in preferred_names:
        if not token:
            continue
        for account in rows:
            if token in (account.name or ""):
                return account
    return rows[0]


def _single_life_domain(session: Session, ledger_id: int) -> str | None:
    """账套只有唯一启用领域台账时自动落到该领域，否则留给用户指定。"""
    rows = list(
        session.scalars(
            select(LifeLedger)
            .where(
                LifeLedger.ledger_id == ledger_id,
                LifeLedger.active.is_(True),
            )
            .order_by(LifeLedger.id)
        )
    )
    if len(rows) == 1:
        return rows[0].domain
    return None


def _iso_day(value: date | datetime | str | None) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    text = str(value).strip()
    if not text:
        return None
    try:
        return date.fromisoformat(text).isoformat()
    except ValueError as exc:
        raise AIError(f"日期格式不合法：{text}（应为 YYYY-MM-DD）") from exc


def _model_confidence(value: object) -> int:
    """模型自评置信度：兼容 0-1 小数与 0-100 整数，统一成 0-100。"""
    if value is None:
        return 0
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0
    if number <= 1 and not isinstance(value, int):
        number *= 100
    return max(0, min(100, int(round(number))))


def build_payload(
    session: Session,
    ledger_id: int,
    *,
    text: str = "",
    posting_date: date | datetime | str | None = None,
    amount_minor: int | None = None,
    category_code: str | None = None,
    settle_code: str | None = None,
    confidence: int = 0,
    memo: str | None = None,
    notes: str | None = None,
) -> dict[str, Any]:
    """把已抽出的日期/金额/科目整理成提案载荷（不做缺字段判断）。

    缺字段由 app.services.ai_entry 的统一 schema 计算，避免两套口径。
    """
    cleaned = (text or "").strip()
    category = _account_by_code(session, ledger_id, category_code)
    settle = _account_by_code(session, ledger_id, settle_code)
    account_type = category.type if category is not None else None
    kind = classify_business_kind(cleaned, account_type=account_type)
    payment_hint = has_hint(cleaned, PAYMENT_HINTS)

    day = _iso_day(posting_date)
    payload: dict[str, Any] = {
        "business_kind": kind,
        "posting_date": day,
        "amount_minor": amount_minor,
        "counterparty_name": None,
        "debit_account_code": None,
        "credit_account_code": None,
        "settle_account_code": settle.code if settle is not None else None,
        "payable_account_code": None,
        "receivable_account_code": None,
        "supplier_code": None,
        "customer_code": None,
        "raw_transaction_id": None,
        "evidence_attachment_ids": [],
        "memo": (memo or cleaned)[:200] or None,
        "item_label": _example_name(category.name) if category else None,
        "period_label": day[:7] if day else None,
        "plan_id": None,
        "period_nos": [],
        "life_domain": None,
        "life_title": None,
        "life_category": None,
        "narrative": None,
        "settle_required": payment_hint,
        "confidence": max(0, min(100, int(confidence))),
        "missing_fields": [],
        "notes": notes,
        "life_record_id": None,
    }

    if category is not None and account_type in ("expense", "asset"):
        payload["debit_account_code"] = category.code
    elif category is not None and account_type == "income":
        payload["credit_account_code"] = category.code
    elif category is not None and (
        category.is_cash or category.code.startswith("2001")
    ):
        payload["settle_account_code"] = (
            payload["settle_account_code"] or category.code
        )

    if kind == "purchase":
        supplier = suggest_counterparty(
            session,
            ledger_id,
            "supplier",
            cleaned,
            prefer_group=DAILY_SUPPLIER_GROUP,
        )
        if supplier is not None:
            payload["supplier_code"] = supplier.code
            payload["counterparty_name"] = supplier.name
        payable = suggest_control_account(
            session,
            ledger_id,
            ("2201",),
            preferred_names=("日常采购", "采购", "未付消费"),
            text=cleaned,
        )
        if payable is not None:
            payload["payable_account_code"] = payable.code
        payload["settle_required"] = payment_hint
    elif kind == "sale":
        customer = suggest_counterparty(session, ledger_id, "customer", cleaned)
        if customer is not None:
            payload["customer_code"] = customer.code
            payload["counterparty_name"] = customer.name
        receivable = suggest_control_account(
            session,
            ledger_id,
            ("1201",),
            preferred_names=("服务款", "货款", "其他应收"),
            text=cleaned,
        )
        if receivable is not None:
            payload["receivable_account_code"] = receivable.code
        payload["settle_required"] = payment_hint
    elif kind == "prepaid":
        supplier = suggest_counterparty(
            session,
            ledger_id,
            "supplier",
            cleaned,
            prefer_group=DAILY_SUPPLIER_GROUP,
        )
        if supplier is not None:
            payload["supplier_code"] = supplier.code
            payload["counterparty_name"] = supplier.name
        prepaid = suggest_control_account(
            session,
            ledger_id,
            ("1202",),
            preferred_names=("采购预付", "设备预付", "服务预付"),
            text=cleaned,
        )
        if prepaid is not None:
            payload["debit_account_code"] = prepaid.code
            payload["item_label"] = _example_name(prepaid.name)
        payload["settle_required"] = True
    elif kind == "advance":
        customer = suggest_counterparty(session, ledger_id, "customer", cleaned)
        if customer is not None:
            payload["customer_code"] = customer.code
            payload["counterparty_name"] = customer.name
        advance = suggest_control_account(
            session,
            ledger_id,
            ("2204",),
            preferred_names=("其他预收", "服务预收", "货款预收"),
            text=cleaned,
        )
        if advance is not None:
            payload["credit_account_code"] = advance.code
            payload["item_label"] = _example_name(advance.name)
        payload["settle_required"] = True
    elif kind == "installment":
        # 分期计划必须由用户指定（plan_id），这里只固定结算账户。
        payload["settle_required"] = True
    elif kind == "life_record":
        payload["life_title"] = (cleaned[:120] or (memo or "")[:120] or "事项记录")
        payload["life_domain"] = _single_life_domain(session, ledger_id)
        payload["narrative"] = cleaned or None
        payload["settle_required"] = False
    elif kind == "income":
        # 直接收入：借结算账户 / 贷收入科目，单张凭证，不挂往来维度。
        payload["settle_required"] = True
        payload["counterparty_name"] = (
            payload.get("counterparty_name") or _income_label(cleaned)
        )
    else:  # expense
        payload["settle_required"] = True

    return payload


def suggest_entry(
    session: Session,
    ledger_id: int,
    text: str,
    *,
    default_date: date | None = None,
) -> dict[str, Any]:
    """离线把一句自然语言整理成提案载荷（不联网、不落库）。"""
    cleaned = (text or "").strip()
    if not cleaned:
        raise ValidationError("输入为空")
    parsed = parse_voucher_text(
        session, ledger_id, cleaned, default_date=default_date
    )
    amount_minor = extract_amount_minor(cleaned)
    if amount_minor is None and parsed.lines:
        amount_minor = sum(line.debit_minor for line in parsed.lines) or None
    category_code = (
        parsed.suggested_accounts[0].code if parsed.suggested_accounts else None
    )
    settle = suggest_settle_account(session, ledger_id, cleaned)
    return build_payload(
        session,
        ledger_id,
        text=cleaned,
        posting_date=parsed.posting_date,
        amount_minor=amount_minor,
        category_code=category_code,
        settle_code=settle.code if settle is not None else None,
        confidence=int(round(parsed.confidence * 100)),
        memo=cleaned[:200],
        notes="离线规则解析（未配置 DEEPSEEK_API_KEY）",
    )


def payload_from_model_json(
    session: Session,
    ledger_id: int,
    data: dict[str, Any],
    *,
    text: str = "",
    default_date: date | None = None,
) -> dict[str, Any]:
    """把模型返回的 JSON 规范成提案载荷；结构异常抛 AIError，不静默降级。"""
    if not isinstance(data, dict):
        raise AIError("模型返回不是 JSON 对象")
    description = str(data.get("description") or text or "").strip()
    posting_date = _iso_day(data.get("posting_date")) or _iso_day(default_date)
    lines = data.get("lines") or []
    if not isinstance(lines, list):
        raise AIError("模型返回的 lines 不是数组")

    debit_total = 0
    credit_total = 0
    category_code: str | None = None
    settle_code: str | None = None
    for line in lines:
        if not isinstance(line, dict):
            raise AIError("模型返回的分录不是对象")
        code = str(line.get("account_code") or "").strip()
        account = _account_by_code(session, ledger_id, code)
        if account is None:
            raise AIError(f"模型返回了不存在的科目编码：{code or '（空）'}")
        debit = line.get("debit_minor") or 0
        credit = line.get("credit_minor") or 0
        if isinstance(debit, bool) or not isinstance(debit, int):
            raise AIError("模型返回的借方金额不是整数分")
        if isinstance(credit, bool) or not isinstance(credit, int):
            raise AIError("模型返回的贷方金额不是整数分")
        if debit < 0 or credit < 0:
            raise AIError("模型返回的金额不能为负")
        debit_total += debit
        credit_total += credit
        if account.is_cash or account.code.startswith("2001"):
            settle_code = account.code
        elif account.type in ("expense", "asset") and debit > 0:
            category_code = account.code
        elif account.type == "income" and credit > 0:
            category_code = account.code
    if debit_total != credit_total:
        raise AIError(
            f"模型返回的借贷不相等：借方 {debit_total} 分，贷方 {credit_total} 分"
        )
    amount_minor = debit_total or None
    if amount_minor is None:
        raise AIError("模型返回的分录金额为零")

    return build_payload(
        session,
        ledger_id,
        text=description,
        posting_date=posting_date,
        amount_minor=amount_minor,
        category_code=category_code,
        settle_code=settle_code,
        confidence=_model_confidence(data.get("confidence")),
        memo=description[:200] or None,
        notes=str(data.get("evidence") or "")[:200] or None,
    )
