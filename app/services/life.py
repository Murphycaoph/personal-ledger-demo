"""人生台账 V2：领域台账 + 事项记录。

对应 docs/UI_V2_AND_PERSONAL_REPORTING_DESIGN.md 第 7 节：

- 非财务内容用「领域台账 + 事项记录」，不为一次性事件新建表或新领域。
- 只有长期重复的领域才通过对话新建 ``LifeLedger``；一次性事件由调用方
  归到 ``major_event``（见 :data:`MAJOR_EVENT_DOMAIN`），本服务不自动建领域。
- 非财务默认领域目录（健康/学习/职业/旅行/家庭/重大事件）由
  :data:`DEFAULT_NON_FINANCIAL_DOMAINS` 提供；页面在没有任何
  ``LifeLedger`` 行时也据此展示入口，本服务仍不写库。
- 事项记录中的金额只是记录性金额，可空；``linked_object_id`` /
  ``linked_voucher_id`` 只引用财务项目或凭证，不重复入账、不生成凭证。
- 非财务记录不生成凭证；本模块从不写 ``vouchers`` / ``voucher_entries``。
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import (
    Attachment,
    Ledger,
    LedgerObject,
    LifeLedger,
    LifeRecord,
    Voucher,
)
from .errors import ConflictError, NotFoundError, ValidationError

#: 台账类型：财务台账可承载余额/凭证入口，非财务台账只承载时间线。
KINDS = ("financial", "non_financial")
#: 隐私级别；报告定稿时只有 shareable 的内容可进入可分享版本。
PRIVACY_LEVELS = ("private", "shareable")
#: 记录来源：AI 草稿必须由用户确认后才算用户录入。
SOURCES = ("ai", "user")
#: 一次性事件的归属领域；调用方直接使用该 domain，不自动建新领域。
MAJOR_EVENT_DOMAIN = "major_event"


@dataclass(frozen=True)
class DefaultLifeDomain:
    """非财务默认领域目录项。

    ``/life`` 即使还没有对应的 ``LifeLedger`` 行也展示这些领域；点击进入
    时渲染空时间线，不自动建表、不自动建领域。
    """

    domain: str
    name: str
    description: str


#: 非财务默认领域目录，按界面展示顺序排列。
DEFAULT_NON_FINANCIAL_DOMAINS: tuple[DefaultLifeDomain, ...] = (
    DefaultLifeDomain("health", "健康", "体检、就医、运动与身心状态。"),
    DefaultLifeDomain("learning", "学习", "课程、阅读、证书与技能训练。"),
    DefaultLifeDomain("career", "职业", "工作变动、项目与职业规划。"),
    DefaultLifeDomain("travel", "旅行", "行程、见闻与旅行花费记录。"),
    DefaultLifeDomain("family", "家庭/关系", "家人、伴侣、朋友与重要关系。"),
    DefaultLifeDomain(
        MAJOR_EVENT_DOMAIN,
        "重大事件",
        "搬家、结婚、生育、重大购置等一次性事件。",
    ),
)

#: 默认领域按 domain 索引，供页面合并实际 LifeLedger 行时查名称和说明。
DEFAULT_NON_FINANCIAL_DOMAIN_MAP: dict[str, DefaultLifeDomain] = {
    item.domain: item for item in DEFAULT_NON_FINANCIAL_DOMAINS
}

_DOMAIN_PATTERN = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
_UNSET = object()


def _require_ledger(session: Session, ledger_id: int) -> Ledger:
    ledger = session.get(Ledger, ledger_id)
    if ledger is None:
        raise NotFoundError("账套不存在")
    return ledger


def _require_life_ledger(
    session: Session, ledger_id: int, life_ledger_id: int
) -> LifeLedger:
    life_ledger = session.get(LifeLedger, life_ledger_id)
    if life_ledger is None or life_ledger.ledger_id != ledger_id:
        raise NotFoundError("领域台账不存在")
    return life_ledger


def _clean_domain(domain: str) -> str:
    if not isinstance(domain, str):
        raise ValidationError("领域编码必须是文本")
    value = domain.strip()
    if not value:
        raise ValidationError("领域编码不能为空")
    if not _DOMAIN_PATTERN.match(value):
        raise ValidationError(
            "领域编码只能由小写字母、数字和下划线组成，且以字母开头（最长 32 位）"
        )
    return value


def _clean_name(name: str, *, label: str, max_length: int) -> str:
    if not isinstance(name, str):
        raise ValidationError(f"{label}必须是文本")
    value = name.strip()
    if not value:
        raise ValidationError(f"{label}不能为空")
    if len(value) > max_length:
        raise ValidationError(f"{label}不能超过 {max_length} 个字符")
    return value


def _clean_optional_text(
    value: str | None, *, label: str, max_length: int | None = None
) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValidationError(f"{label}必须是文本")
    text = value.strip()
    if not text:
        return None
    if max_length is not None and len(text) > max_length:
        raise ValidationError(f"{label}不能超过 {max_length} 个字符")
    return text


def _clean_kind(kind: str) -> str:
    if kind not in KINDS:
        raise ValidationError(f"台账类型不合法：{kind}；只能是 {'/'.join(KINDS)}")
    return kind


def _clean_sort_order(sort_order: int) -> int:
    if isinstance(sort_order, bool) or not isinstance(sort_order, int):
        raise ValidationError("排序号必须是整数")
    return sort_order


def _clean_active(active: bool) -> bool:
    if not isinstance(active, bool):
        raise ValidationError("启用状态必须是布尔值")
    return active


def _clean_choice(value: str, allowed: tuple[str, ...], label: str) -> str:
    if value not in allowed:
        raise ValidationError(f"{label}不合法：{value}；只能是 {'/'.join(allowed)}")
    return value


def _clean_occurred_on(value: date) -> date:
    # datetime 是 date 的子类：统一落成纯日期，避免 SQLite 存出时间部分。
    if isinstance(value, datetime):
        return value.date()
    if not isinstance(value, date):
        raise ValidationError("发生日期必须是 date 类型")
    return value


def _clean_amount(value: int | None) -> int | None:
    """记录性金额，可为空；只校验整数分，不改变正负号语义。"""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValidationError("记录金额必须是整数分或留空")
    return value


def _clean_attachment_ids(value: Iterable[int] | str | None) -> str | None:
    """把附件 ID 列表编码为 JSON 文本；空列表表示清空并返回 None。"""
    if value is None:
        return None
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError as exc:
            raise ValidationError("附件 ID 必须是 JSON 整数数组") from exc
    if (
        isinstance(value, (bytes, bytearray, dict))
        or not isinstance(value, Iterable)
    ):
        raise ValidationError("附件 ID 必须是整数列表或 JSON 数组")
    ids: list[int] = []
    for attachment_id in value:
        if (
            isinstance(attachment_id, bool)
            or not isinstance(attachment_id, int)
            or attachment_id <= 0
        ):
            raise ValidationError("附件 ID 必须是正整数")
        if attachment_id not in ids:
            ids.append(attachment_id)
    return json.dumps(ids) if ids else None


def _decode_attachment_ids(raw: str | None) -> tuple[list[int], bool]:
    """解析 attachment_ids JSON，返回 (ID 列表, 是否损坏)。

    损坏不等于空：旧 JSON 的坏格式必须能被运维清单看见，不能静默丢弃。
    """
    if not raw:
        return [], False
    try:
        value = json.loads(raw)
    except (TypeError, json.JSONDecodeError):
        return [], True
    if not isinstance(value, list):
        return [], True
    ids: list[int] = []
    malformed = False
    for item in value:
        if isinstance(item, bool) or not isinstance(item, int):
            malformed = True
            continue
        ids.append(item)
    return ids, malformed


def parse_attachment_ids(record: LifeRecord) -> list[int]:
    """读取事项记录的附件 ID 列表；字段为空或损坏时返回空列表。"""
    return _decode_attachment_ids(record.attachment_ids)[0]


def _validate_attachments(
    session: Session, ledger_id: int, encoded: str | None
) -> None:
    """批量校验附件存在且属于同一账套；纯非财务事项同样适用。

    与关联财务项目/凭证一致：不存在用 NotFoundError，跨账套用
    ValidationError。整批校验通过才落库，不做“合法项先写一半”。
    """
    if not encoded:
        return
    ids, _ = _decode_attachment_ids(encoded)
    if not ids:
        return
    rows = session.execute(
        select(Attachment.id, Attachment.ledger_id).where(
            Attachment.id.in_(ids)
        )
    ).all()
    found = {attachment_id: owner_id for attachment_id, owner_id in rows}
    missing = [item for item in ids if item not in found]
    if missing:
        listed = "、".join(str(item) for item in missing)
        raise NotFoundError(f"附件不存在：{listed}")
    foreign = [item for item in ids if found[item] != ledger_id]
    if foreign:
        listed = "、".join(str(item) for item in foreign)
        raise ValidationError(f"附件不属于同一账套：{listed}")


def _validate_linked_object(
    session: Session, ledger_id: int, object_id: int | None
) -> None:
    if object_id is None:
        return
    if isinstance(object_id, bool) or not isinstance(object_id, int):
        raise ValidationError("关联财务项目 ID 必须是整数")
    ledger_object = session.get(LedgerObject, object_id)
    if ledger_object is None:
        raise NotFoundError(f"关联财务项目不存在：{object_id}")
    if ledger_object.ledger_id != ledger_id:
        raise ValidationError("关联财务项目不属于同一账套")


def _validate_linked_voucher(
    session: Session, ledger_id: int, voucher_id: int | None
) -> None:
    if voucher_id is None:
        return
    if isinstance(voucher_id, bool) or not isinstance(voucher_id, int):
        raise ValidationError("关联凭证 ID 必须是整数")
    voucher = session.get(Voucher, voucher_id)
    if voucher is None:
        raise NotFoundError(f"关联凭证不存在：{voucher_id}")
    if voucher.ledger_id != ledger_id:
        raise ValidationError("关联凭证不属于同一账套")


def _validate_range(start: date, end: date) -> tuple[date, date]:
    start = _clean_occurred_on(start)
    end = _clean_occurred_on(end)
    if start > end:
        raise ValidationError("期间开始日期不能晚于结束日期")
    return start, end


def create_life_ledger(
    session: Session,
    ledger_id: int,
    *,
    domain: str,
    name: str,
    kind: str = "non_financial",
    sort_order: int = 0,
    active: bool = True,
) -> LifeLedger:
    """新建领域台账；同一账套内 domain 唯一。"""
    _require_ledger(session, ledger_id)
    domain = _clean_domain(domain)
    name = _clean_name(name, label="领域名称", max_length=120)
    kind = _clean_kind(kind)
    sort_order = _clean_sort_order(sort_order)
    active = _clean_active(active)

    existing = session.scalar(
        select(LifeLedger.id).where(
            LifeLedger.ledger_id == ledger_id, LifeLedger.domain == domain
        )
    )
    if existing is not None:
        raise ConflictError(f"领域台账已存在：{domain}")

    life_ledger = LifeLedger(
        ledger_id=ledger_id,
        domain=domain,
        name=name,
        kind=kind,
        sort_order=sort_order,
        active=active,
    )
    session.add(life_ledger)
    session.flush()
    return life_ledger


def get_life_ledger_by_domain(
    session: Session, ledger_id: int, domain: str
) -> LifeLedger | None:
    return session.scalar(
        select(LifeLedger).where(
            LifeLedger.ledger_id == ledger_id,
            LifeLedger.domain == _clean_domain(domain),
        )
    )


def list_life_ledgers(
    session: Session,
    ledger_id: int,
    *,
    include_inactive: bool = False,
    kind: str | None = None,
) -> list[LifeLedger]:
    """按 sort_order、id 列出领域台账；默认只列启用中的。"""
    _require_ledger(session, ledger_id)
    if kind is not None:
        kind = _clean_kind(kind)
    statement = select(LifeLedger).where(LifeLedger.ledger_id == ledger_id)
    if not include_inactive:
        statement = statement.where(LifeLedger.active.is_(True))
    if kind is not None:
        statement = statement.where(LifeLedger.kind == kind)
    statement = statement.order_by(LifeLedger.sort_order, LifeLedger.id)
    return list(session.scalars(statement))


def update_life_ledger(
    session: Session,
    ledger_id: int,
    life_ledger_id: int,
    *,
    name: str | object = _UNSET,
    kind: str | object = _UNSET,
    sort_order: int | object = _UNSET,
    active: bool | object = _UNSET,
) -> LifeLedger:
    """更新领域台账；domain 是稳定标识，不支持修改。"""
    life_ledger = _require_life_ledger(session, ledger_id, life_ledger_id)

    # 先完成全部校验，再落字段，避免校验失败留下半更新状态。
    if name is not _UNSET:
        name = _clean_name(name, label="领域名称", max_length=120)  # type: ignore[arg-type]
    if kind is not _UNSET:
        kind = _clean_kind(kind)  # type: ignore[arg-type]
    if sort_order is not _UNSET:
        sort_order = _clean_sort_order(sort_order)  # type: ignore[arg-type]
    if active is not _UNSET:
        active = _clean_active(active)  # type: ignore[arg-type]

    if name is not _UNSET:
        life_ledger.name = name  # type: ignore[assignment]
    if kind is not _UNSET:
        life_ledger.kind = kind  # type: ignore[assignment]
    if sort_order is not _UNSET:
        life_ledger.sort_order = sort_order  # type: ignore[assignment]
    if active is not _UNSET:
        life_ledger.active = active  # type: ignore[assignment]
    session.flush()
    return life_ledger


def add_life_record(
    session: Session,
    ledger_id: int,
    life_ledger_id: int,
    *,
    occurred_on: date,
    title: str,
    category: str | None = None,
    narrative: str | None = None,
    amount_minor: int | None = None,
    linked_object_id: int | None = None,
    linked_voucher_id: int | None = None,
    attachment_ids: Iterable[int] | str | None = None,
    privacy: str = "private",
    source: str = "user",
) -> LifeRecord:
    """新增事项记录；只落记录，不生成凭证、不写分录。"""
    _require_ledger(session, ledger_id)
    life_ledger = _require_life_ledger(session, ledger_id, life_ledger_id)
    if not life_ledger.active:
        raise ValidationError("领域台账已停用，不能新增事项记录")

    occurred_on = _clean_occurred_on(occurred_on)
    title = _clean_name(title, label="事项标题", max_length=200)
    category = _clean_optional_text(category, label="事项分类", max_length=64)
    narrative = _clean_optional_text(narrative, label="事项叙述")
    amount_minor = _clean_amount(amount_minor)
    _validate_linked_object(session, ledger_id, linked_object_id)
    _validate_linked_voucher(session, ledger_id, linked_voucher_id)
    attachment_ids = _clean_attachment_ids(attachment_ids)
    _validate_attachments(session, ledger_id, attachment_ids)
    privacy = _clean_choice(privacy, PRIVACY_LEVELS, "隐私级别")
    source = _clean_choice(source, SOURCES, "记录来源")

    record = LifeRecord(
        life_ledger_id=life_ledger_id,
        occurred_on=occurred_on,
        title=title,
        category=category,
        narrative=narrative,
        amount_minor=amount_minor,
        linked_object_id=linked_object_id,
        linked_voucher_id=linked_voucher_id,
        attachment_ids=attachment_ids,
        privacy=privacy,
        source=source,
    )
    session.add(record)
    session.flush()
    return record


def _require_record(
    session: Session, ledger_id: int, record_id: int
) -> LifeRecord:
    record = session.scalar(
        select(LifeRecord)
        .join(LifeLedger, LifeLedger.id == LifeRecord.life_ledger_id)
        .where(
            LifeRecord.id == record_id,
            LifeLedger.ledger_id == ledger_id,
        )
    )
    if record is None:
        raise NotFoundError("事项记录不存在")
    return record


def update_life_record(
    session: Session,
    ledger_id: int,
    record_id: int,
    *,
    occurred_on: date | object = _UNSET,
    title: str | object = _UNSET,
    category: str | None | object = _UNSET,
    narrative: str | None | object = _UNSET,
    amount_minor: int | None | object = _UNSET,
    linked_object_id: int | None | object = _UNSET,
    linked_voucher_id: int | None | object = _UNSET,
    attachment_ids: Iterable[int] | str | None | object = _UNSET,
    privacy: str | object = _UNSET,
    source: str | object = _UNSET,
) -> LifeRecord:
    """按字段更新事项记录；显式的 None/空列表用于清空可空字段。"""
    _require_ledger(session, ledger_id)
    record = _require_record(session, ledger_id, record_id)

    # 先完成全部校验，再落字段，避免校验失败留下半更新状态。
    if title is not _UNSET:
        title = _clean_name(title, label="事项标题", max_length=200)  # type: ignore[arg-type]
    if occurred_on is not _UNSET:
        occurred_on = _clean_occurred_on(occurred_on)  # type: ignore[arg-type]
    if category is not _UNSET:
        category = _clean_optional_text(
            category, label="事项分类", max_length=64  # type: ignore[arg-type]
        )
    if narrative is not _UNSET:
        narrative = _clean_optional_text(
            narrative, label="事项叙述"  # type: ignore[arg-type]
        )
    if amount_minor is not _UNSET:
        amount_minor = _clean_amount(amount_minor)  # type: ignore[arg-type]
    if linked_object_id is not _UNSET:
        _validate_linked_object(session, ledger_id, linked_object_id)  # type: ignore[arg-type]
    if linked_voucher_id is not _UNSET:
        _validate_linked_voucher(session, ledger_id, linked_voucher_id)  # type: ignore[arg-type]
    if attachment_ids is not _UNSET:
        attachment_ids = _clean_attachment_ids(attachment_ids)  # type: ignore[arg-type]
        _validate_attachments(session, ledger_id, attachment_ids)
    if privacy is not _UNSET:
        privacy = _clean_choice(privacy, PRIVACY_LEVELS, "隐私级别")  # type: ignore[arg-type]
    if source is not _UNSET:
        source = _clean_choice(source, SOURCES, "记录来源")  # type: ignore[arg-type]

    if title is not _UNSET:
        record.title = title  # type: ignore[assignment]
    if occurred_on is not _UNSET:
        record.occurred_on = occurred_on  # type: ignore[assignment]
    if category is not _UNSET:
        record.category = category  # type: ignore[assignment]
    if narrative is not _UNSET:
        record.narrative = narrative  # type: ignore[assignment]
    if amount_minor is not _UNSET:
        record.amount_minor = amount_minor  # type: ignore[assignment]
    if linked_object_id is not _UNSET:
        record.linked_object_id = linked_object_id  # type: ignore[assignment]
    if linked_voucher_id is not _UNSET:
        record.linked_voucher_id = linked_voucher_id  # type: ignore[assignment]
    if attachment_ids is not _UNSET:
        record.attachment_ids = attachment_ids  # type: ignore[assignment]
    if privacy is not _UNSET:
        record.privacy = privacy  # type: ignore[assignment]
    if source is not _UNSET:
        record.source = source  # type: ignore[assignment]
    session.flush()
    return record


def list_life_records(
    session: Session,
    ledger_id: int,
    life_ledger_id: int,
    *,
    start: date | None = None,
    end: date | None = None,
) -> list[LifeRecord]:
    """按发生日期倒序列出台账事项，供时间线页面使用。"""
    _require_life_ledger(session, ledger_id, life_ledger_id)
    if (start is None) != (end is None):
        raise ValidationError("开始日期和结束日期必须同时提供")
    statement = select(LifeRecord).where(
        LifeRecord.life_ledger_id == life_ledger_id
    )
    if start is not None and end is not None:
        start, end = _validate_range(start, end)
        statement = statement.where(
            LifeRecord.occurred_on >= start, LifeRecord.occurred_on <= end
        )
    statement = statement.order_by(
        LifeRecord.occurred_on.desc(), LifeRecord.id.desc()
    )
    return list(session.scalars(statement))


def records_for_period(
    session: Session,
    ledger_id: int,
    start: date,
    end: date,
    *,
    life_ledger_id: int | None = None,
    kind: str | None = None,
) -> list[LifeRecord]:
    """取某账套在 [start, end] 内的事项记录，供季度/半年/年度报告使用。

    默认跨全部领域（含已停用领域的历史记录），按发生日期升序。
    """
    _require_ledger(session, ledger_id)
    start, end = _validate_range(start, end)
    if life_ledger_id is not None:
        _require_life_ledger(session, ledger_id, life_ledger_id)
    if kind is not None:
        kind = _clean_kind(kind)

    statement = (
        select(LifeRecord)
        .join(LifeLedger, LifeLedger.id == LifeRecord.life_ledger_id)
        .where(
            LifeLedger.ledger_id == ledger_id,
            LifeRecord.occurred_on >= start,
            LifeRecord.occurred_on <= end,
        )
    )
    if life_ledger_id is not None:
        statement = statement.where(LifeRecord.life_ledger_id == life_ledger_id)
    if kind is not None:
        statement = statement.where(LifeLedger.kind == kind)
    statement = statement.order_by(LifeRecord.occurred_on, LifeRecord.id)
    return list(session.scalars(statement))


# ---------------------------------------------------------------------------
# 旧 attachment_ids JSON 的悬空引用清单（只读，不自动改数据）
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class DanglingAttachmentReference:
    """事项记录 JSON 中已失效的附件引用。

    只用于运营清单：本服务不改记录、不删引用、不补附件。“缺失”表示附件行
    已不存在；“跨账套”表示附件属于其他账套（旧数据绕过校验才会出现）；
    “JSON 损坏”表示旧字段不是合法的整数 ID 数组。
    """

    ledger_id: int
    life_ledger_id: int
    domain: str
    record_id: int
    occurred_on: date
    title: str
    attachment_ids: tuple[int, ...]
    missing_attachment_ids: tuple[int, ...]
    foreign_attachment_ids: tuple[int, ...]
    invalid_json: bool = False

    @property
    def reason(self) -> str:
        reasons: list[str] = []
        if self.invalid_json:
            reasons.append("invalid_json")
        if self.missing_attachment_ids:
            reasons.append("missing_attachment")
        if self.foreign_attachment_ids:
            reasons.append("foreign_attachment")
        return ",".join(reasons)

    def to_dict(self) -> dict[str, object]:
        return {
            "ledger_id": self.ledger_id,
            "life_ledger_id": self.life_ledger_id,
            "domain": self.domain,
            "record_id": self.record_id,
            "occurred_on": self.occurred_on.isoformat(),
            "title": self.title,
            "attachment_ids": list(self.attachment_ids),
            "missing_attachment_ids": list(self.missing_attachment_ids),
            "foreign_attachment_ids": list(self.foreign_attachment_ids),
            "invalid_json": self.invalid_json,
            "reason": self.reason,
        }


def _attachment_ledger_map(
    session: Session, attachment_ids: Iterable[int]
) -> dict[int, int]:
    """批量取附件所属账套；分块查询避免 SQLite 变量数上限。"""
    found: dict[int, int] = {}
    ordered = sorted(attachment_ids)
    for start in range(0, len(ordered), 500):
        chunk = ordered[start : start + 500]
        for attachment_id, owner_id in session.execute(
            select(Attachment.id, Attachment.ledger_id).where(
                Attachment.id.in_(chunk)
            )
        ):
            found[int(attachment_id)] = int(owner_id)
    return found


def list_dangling_attachment_references(
    session: Session, ledger_id: int | None = None
) -> list[DanglingAttachmentReference]:
    """只读列出旧 JSON 中悬空或跨账套的附件引用。

    ledger_id 为空时跨全部账套列出，供 scripts/check_life_attachments.py
    使用。函数只做查询：不修改任何 LifeRecord，也不删除或补建附件。
    """
    if ledger_id is not None:
        _require_ledger(session, ledger_id)
    statement = (
        select(LifeRecord, LifeLedger)
        .join(LifeLedger, LifeLedger.id == LifeRecord.life_ledger_id)
        .order_by(LifeLedger.ledger_id, LifeRecord.occurred_on, LifeRecord.id)
    )
    if ledger_id is not None:
        statement = statement.where(LifeLedger.ledger_id == ledger_id)
    rows = list(session.execute(statement))

    decoded: dict[int, tuple[list[int], bool]] = {}
    referenced: set[int] = set()
    for record, _life_ledger in rows:
        ids, invalid = _decode_attachment_ids(record.attachment_ids)
        decoded[record.id] = (ids, invalid)
        referenced.update(ids)
    owner_by_attachment = _attachment_ledger_map(session, referenced)

    references: list[DanglingAttachmentReference] = []
    for record, life_ledger in rows:
        ids, invalid = decoded[record.id]
        missing = tuple(
            item for item in ids if item not in owner_by_attachment
        )
        foreign = tuple(
            item
            for item in ids
            if item in owner_by_attachment
            and owner_by_attachment[item] != life_ledger.ledger_id
        )
        if not invalid and not missing and not foreign:
            continue
        references.append(
            DanglingAttachmentReference(
                ledger_id=life_ledger.ledger_id,
                life_ledger_id=life_ledger.id,
                domain=life_ledger.domain,
                record_id=record.id,
                occurred_on=record.occurred_on,
                title=record.title,
                attachment_ids=tuple(ids),
                missing_attachment_ids=missing,
                foreign_attachment_ids=foreign,
                invalid_json=invalid,
            )
        )
    return references
