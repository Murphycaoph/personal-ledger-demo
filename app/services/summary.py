"""统一凭证摘要与分录摘要。

格式（全角竖线分隔，字段位置固定）：

    业务类型｜往来对象｜业务事项｜期间/日期｜来源单号｜备注

- 业务类型使用固定代码（见 BUSINESS_TYPES），便于按前缀筛选；
- 往来对象优先写固定编码（CUS/SUP/PRJ/AST 等），再写名称；
- 空字段统一写 EMPTY（全角破折号），保证位置稳定；
- 字段内不允许出现全角竖线，出现时替换为 /；
- 凭证 description 用完整六段；分录 memo 用短三段：
  业务类型｜往来对象｜行角色。
"""

from __future__ import annotations

from dataclasses import dataclass

SEP = "｜"
EMPTY = "—"
MAX_DESCRIPTION_LENGTH = 255
MAX_ENTRY_MEMO_LENGTH = 200

#: 固定业务类型代码；后续只增不改。
BUSINESS_TYPES: dict[str, str] = {
    "PUR": "采购/费用确认",
    "SAL": "销售/收入确认",
    "SET-AP": "应付结算",
    "SET-AR": "应收结算",
    "RENT": "房租",
    "CARD": "信用卡",
    "LOAN": "借款",
    "ACC": "计提/折旧/摊销",
    "CLS": "结转",
    "TRF": "内部转账",
    "ADJ": "调整/冲销",
}


@dataclass(frozen=True)
class SummaryParts:
    business_type: str
    counterparty: str
    item: str
    period: str
    source: str
    note: str

    def as_text(self) -> str:
        return SEP.join(
            (
                self.business_type,
                self.counterparty,
                self.item,
                self.period,
                self.source,
                self.note,
            )
        )


def _clean(value: object, *, empty: str = EMPTY) -> str:
    text = "" if value is None else str(value).strip()
    if not text:
        return empty
    return text.replace(SEP, "/").replace("|", "/")


def _fit(text: str, limit: int, field: str) -> str:
    if len(text) <= limit:
        return text
    raise ValueError(f"{field}超过 {limit} 个字符：{text!r}")


def build_summary(
    business_type: str,
    *,
    counterparty: object = None,
    item: object = None,
    period: object = None,
    source: object = None,
    note: object = None,
) -> str:
    """构造凭证完整摘要（六段，固定顺序）。"""
    parts = SummaryParts(
        business_type=_clean(business_type),
        counterparty=_clean(counterparty),
        item=_clean(item),
        period=_clean(period),
        source=_clean(source),
        note=_clean(note),
    )
    return _fit(parts.as_text(), MAX_DESCRIPTION_LENGTH, "凭证摘要")


def build_entry_memo(
    business_type: str,
    *,
    counterparty: object = None,
    role: object = None,
) -> str:
    """构造分录短摘要（业务类型｜对象｜行角色）。"""
    text = SEP.join(
        (
            _clean(business_type),
            _clean(counterparty),
            _clean(role),
        )
    )
    return _fit(text, MAX_ENTRY_MEMO_LENGTH, "分录摘要")


def parse_summary(text: str) -> SummaryParts:
    """解析完整摘要；不足六段时补 EMPTY，多余段并入备注。"""
    fields = (text or "").split(SEP)
    if len(fields) > 6:
        fields = fields[:5] + [SEP.join(fields[5:])]
    while len(fields) < 6:
        fields.append(EMPTY)
    return SummaryParts(*(field or EMPTY for field in fields))


def business_type_label(code: str) -> str:
    return BUSINESS_TYPES.get(code, code)
