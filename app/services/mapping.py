"""报表映射版本服务。

- 初始版本由科目类型自动生成（v1，生效于建账月），保证每个末级科目都有归属。
- 版本按生效月份解析：取 ``effective_from <= 报表月份`` 的最新 active 版本。
- 未映射科目会被校验拦截，报表不出表而不是静默丢数。
- 锁定期在关账时记录当时解析到的版本，复算沿用该版本。
"""

from __future__ import annotations

from datetime import date

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..models import (
    Account,
    AccountingPeriod,
    Ledger,
    ReportMapping,
    ReportMappingVersion,
)
from .errors import ConflictError, NotFoundError, ValidationError
from .report_layout import BASIC, row_def

#: 资产/负债/权益：一级科目 -> (资产负债表行, 符号)
BALANCE_RULES: dict[str, tuple[str, int]] = {
    "1001": ("A01", 1),  # 库存现金
    "1002": ("A01", 1),  # 银行存款
    "1003": ("A01", 1),  # 第三方支付余额
    "1101": ("A02", 1),  # 金融投资
    "1102": ("A02", 1),  # 定期存款
    "1103": ("A02", 1),  # 贵金属资产
    "1201": ("A03", 1),  # 应收账款
    "1202": ("A04", 1),  # 预付账款（1 年内）
    "1203": ("A05", 1),  # 押金及保证金
    "1301": ("A06", 1),  # 住房公积金
    "1302": ("A06", 1),  # 养老金个人账户
    "1303": ("A07", 1),  # 保险现金价值
    "1501": ("A08", 1),  # 不动产
    "1502": ("A09", 1),  # 交通工具
    "1503": ("A10", 1),  # 电子设备
    "1504": ("A10", 1),  # 家居及其他耐用资产
    "1601": ("A12", 1),  # 经营性投资
    "1801": ("A11", 1),  # 长期待摊费用
    "1901": ("A13", 1),  # 其他资产
    "2001": ("L01", 1),  # 信用卡应付款
    "2002": ("L02", 1),  # 消费信贷
    "2101": ("L03", 1),  # 短期借款
    "2201": ("L04", 1),  # 应付账款
    "2202": ("L05", 1),  # 应付利息
    "2203": ("L05", 1),  # 应付税费
    "2204": ("L10", 1),  # 预收账款
    "2301": ("L06", 1),  # 住房贷款
    "2302": ("L07", 1),  # 车辆贷款
    "2303": ("L08", 1),  # 其他长期借款
    "2901": ("L09", 1),  # 其他负债
    "3001": ("E01", 1),  # 初始净资产
    "3101": ("E06", 1),  # 本年利润（月度结转）
    "3201": ("E02", 1),  # 累计资产估值变动
    "3901": ("E03", 1),  # 净资产调整
}

#: 累计折旧是资产抵减项，按具体末级科目并入对应资产行，符号 -1
ACCUM_DEPRECIATION_RULES: dict[str, tuple[str, int]] = {
    "159101": ("A08", -1),
    "159102": ("A09", -1),
    "159103": ("A10", -1),
    "159104": ("A10", -1),
}

INCOME_RULES: dict[str, str] = {
    "6001": "R01",  # 工资薪金
    "6002": "R02",  # 奖金及绩效
    "6003": "R03",  # 劳务报酬
    "6011": "R04",  # 个人经营收益
    "6021": "R05",  # 利息收入
    "6022": "R05",  # 股息红利
    "6023": "R06",  # 租金收入
    "6024": "R05",  # 已实现投资收益
    "6031": "R07",  # 礼金及赠与
    "6032": "R07",  # 补贴及其他转移收入
    "6091": "R08",  # 其他收入
}

EXPENSE_RULES: dict[str, str] = {
    "6101": "X01",
    "6102": "X02",
    "6103": "X03",
    "6104": "X04",
    "6105": "X05",
    "6106": "X06",
    "6201": "X07",
    "6202": "X08",
    "6203": "X09",
    "6301": "X10",
    "6302": "X11",
    "6401": "X12",
    "6402": "X13",
    "6501": "X14",
    "6502": "X15",
    "6503": "X16",
    "6601": "X17",
    "6602": "X18",
    "6701": "X19",
    "6702": "X20",
    "6801": "X21",
    "6802": "X22",
    "6901": "X23",
    "6991": "X24",
}


def mapping_target(account: Account) -> tuple[str, str, int] | None:
    """返回 (报表, 行码, 符号)；无法归类时返回 None。"""
    code = account.code
    if code in ACCUM_DEPRECIATION_RULES:
        row_code, sign = ACCUM_DEPRECIATION_RULES[code]
        return "balance_sheet", row_code, sign
    prefix = code[:4]
    if account.type in ("asset", "liability", "equity"):
        target = BALANCE_RULES.get(prefix)
        if target is not None:
            return "balance_sheet", target[0], target[1]
    elif account.type == "income":
        row_code = INCOME_RULES.get(prefix)
        if row_code is not None:
            return "income_statement", row_code, 1
    elif account.type == "expense":
        row_code = EXPENSE_RULES.get(prefix)
        if row_code is not None:
            return "income_statement", row_code, 1
    return None


def ensure_initial_version(
    session: Session, ledger_id: int
) -> ReportMappingVersion:
    """账套还没有任何 active 版本时，按科目类型自动生成 v1。"""
    existing = session.scalar(
        select(ReportMappingVersion)
        .where(
            ReportMappingVersion.ledger_id == ledger_id,
            ReportMappingVersion.status == "active",
        )
        .order_by(
            ReportMappingVersion.effective_from.desc(),
            ReportMappingVersion.version.desc(),
        )
    )
    if existing is not None:
        return existing

    ledger = session.get(Ledger, ledger_id)
    if ledger is None:
        raise NotFoundError("账套不存在")

    version = ReportMappingVersion(
        ledger_id=ledger_id,
        version=1,
        effective_from=date(ledger.opening_date.year, ledger.opening_date.month, 1),
        status="active",
        note="种子自动映射",
    )
    session.add(version)
    session.flush()

    accounts = list(
        session.scalars(
            select(Account).where(
                Account.ledger_id == ledger_id, Account.is_leaf.is_(True)
            )
        )
    )
    for account in accounts:
        target = mapping_target(account)
        if target is None:
            continue
        report, row_code, sign = target
        session.add(
            ReportMapping(
                version_id=version.id,
                account_id=account.id,
                report=report,
                row_code=row_code,
                sign=sign,
            )
        )
    session.flush()
    return version


def resolve_version(
    session: Session, ledger_id: int, as_of: date
) -> ReportMappingVersion:
    """取报表结束日所在月份生效的最新 active 版本。"""
    month_start = date(as_of.year, as_of.month, 1)
    version = session.scalar(
        select(ReportMappingVersion)
        .where(
            ReportMappingVersion.ledger_id == ledger_id,
            ReportMappingVersion.status == "active",
            ReportMappingVersion.effective_from <= month_start,
        )
        .order_by(
            ReportMappingVersion.effective_from.desc(),
            ReportMappingVersion.version.desc(),
        )
    )
    if version is None:
        raise ValidationError("账套尚未配置报表映射版本，请先运行种子命令")
    return version


def resolve_version_or_none(
    session: Session, ledger_id: int, as_of: date
) -> ReportMappingVersion | None:
    try:
        return resolve_version(session, ledger_id, as_of)
    except ValidationError:
        return None


def resolve_version_for_report(
    session: Session, ledger_id: int, as_of: date
) -> ReportMappingVersion:
    """报表用版本：已关账期间优先使用关账时冻结的版本，避免新版本改写历史。"""
    period = session.scalar(
        select(AccountingPeriod).where(
            AccountingPeriod.ledger_id == ledger_id,
            AccountingPeriod.year == as_of.year,
            AccountingPeriod.month == as_of.month,
        )
    )
    if (
        period is not None
        and period.status == "closed"
        and period.mapping_version_id is not None
    ):
        frozen = session.get(ReportMappingVersion, period.mapping_version_id)
        if frozen is not None:
            return frozen
    return resolve_version(session, ledger_id, as_of)


def version_mappings(session: Session, version: ReportMappingVersion) -> list[ReportMapping]:
    return list(
        session.scalars(
            select(ReportMapping).where(ReportMapping.version_id == version.id)
        )
    )


def validate_version(session: Session, version: ReportMappingVersion) -> list[str]:
    """返回问题清单；空列表表示映射完整。"""
    errors: list[str] = []
    accounts = {
        account.id: account
        for account in session.scalars(
            select(Account).where(Account.ledger_id == version.ledger_id)
        )
    }
    mappings = version_mappings(session, version)
    covered: set[int] = set()
    for mapping in mappings:
        account = accounts.get(mapping.account_id)
        if account is None:
            errors.append(f"映射指向不存在的科目：account_id={mapping.account_id}")
            continue
        if not account.is_leaf:
            errors.append(f"汇总科目不能映射：{account.code} {account.name}")
        if account.id in covered:
            errors.append(f"科目被重复映射：{account.code} {account.name}")
        covered.add(account.id)
        row = row_def(mapping.report, mapping.row_code)
        if row is None:
            errors.append(f"未知报表行：{mapping.report}/{mapping.row_code}")
        elif row.kind != BASIC:
            errors.append(
                f"只能映射到基础行：{account.code} -> {mapping.row_code}（{row.kind}）"
            )
        if account.type in ("asset", "liability", "equity") and mapping.report != "balance_sheet":
            errors.append(f"资产/负债/权益科目应映射到资产负债表：{account.code}")
        if account.type in ("income", "expense") and mapping.report != "income_statement":
            errors.append(f"收入/费用科目应映射到利润表：{account.code}")

    missing = [
        account.code
        for account in accounts.values()
        if account.is_leaf and account.id not in covered
    ]
    if missing:
        errors.append(
            f"未映射末级科目 {len(missing)} 个：{', '.join(sorted(missing)[:10])}"
            + (" 等" if len(missing) > 10 else "")
        )
    return errors


def clone_version(
    session: Session,
    source: ReportMappingVersion,
    effective_from: date,
    note: str | None = None,
) -> ReportMappingVersion:
    """复制一个版本为草稿；生效月份必须晚于源版本。"""
    if effective_from <= source.effective_from:
        raise ConflictError("新版本生效月份必须晚于源版本")
    latest = session.scalar(
        select(func.max(ReportMappingVersion.version)).where(
            ReportMappingVersion.ledger_id == source.ledger_id
        )
    )
    version = ReportMappingVersion(
        ledger_id=source.ledger_id,
        version=int(latest or 0) + 1,
        effective_from=effective_from,
        status="draft",
        note=note or f"复制自 v{source.version}",
    )
    session.add(version)
    session.flush()
    for mapping in version_mappings(session, source):
        session.add(
            ReportMapping(
                version_id=version.id,
                account_id=mapping.account_id,
                report=mapping.report,
                row_code=mapping.row_code,
                sign=mapping.sign,
            )
        )
    session.flush()
    return version


def publish_version(
    session: Session, version: ReportMappingVersion
) -> ReportMappingVersion:
    if version.status != "draft":
        raise ValidationError("只有草稿版本可以发布")
    errors = validate_version(session, version)
    if errors:
        raise ValidationError("映射校验未通过：" + "；".join(errors[:3]))
    latest_active = session.scalar(
        select(ReportMappingVersion)
        .where(
            ReportMappingVersion.ledger_id == version.ledger_id,
            ReportMappingVersion.status == "active",
        )
        .order_by(ReportMappingVersion.effective_from.desc())
    )
    if latest_active is not None and version.effective_from <= latest_active.effective_from:
        raise ConflictError("新版本生效月份必须晚于最新 active 版本")
    version.status = "active"
    # autoflush=False：立刻 flush，保证同会话内后续 resolve 能看到新版本
    session.flush()
    return version
