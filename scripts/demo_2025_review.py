"""Editorial review and evidence-backed comparisons for the fictional 2025 reports."""
from collections import defaultdict
from dataclasses import dataclass
import re

from sqlalchemy import select

from app.models import Voucher
from app.services.periods import require_available_report_period
from app.services.report_comparison import STATEMENT_LABELS
from app.services.report_layout import row_def
from app.services.reports import report_drilldown
from app.services.variance import confirm_variance_note, update_variance_note
from app.services.variance_report import generate_period_variance


@dataclass(frozen=True)
class Editorial:
    plans: tuple[str, ...]


EDITORIAL = {
    "Q1": Editorial(
        ("四月预留季度房租 14,400 元和二季度三笔车贷月供共 8,220 元，再单列课程及设备预算。",
         "先试听数据分析训练营，确定上课时间，再安排电脑采购。",
         "继续记录训练重量和动作感受，下一季据此调整负重。"),
    ),
    "Q2": Editorial(
        ("七月核对球友聚餐尚未收回的 360 元，并把收回款归回原来的代垫记录。",
         "预留下一季度房租 14,400 元和三笔车贷月供共 8,220 元，七月确认最后一期训练营费用。",
         "完成训练营结业项目，把留存分析方法用到首周用户运营。"),
    ),
    "Q3": Editorial(
        ("十月先预留季度房租 14,400 元、四季度三笔车贷月供共 8,220 元，并安排入冬后的保养。",
         "保留旅行刷卡和还款凭证，复盘旅行总花费时以消费发生期为准。",
         "把结业分析整理成一页说明，选一个实际用户群做后续验证。"),
    ),
    "Q4": Editorial(
        ("一月安排 2,740 元车贷月供和 1,200 元年底旅行卡款，账单出来后复核。",
         "确认下一年续租条件并预留首季房租；待核实健身卡续费后再确定一季度预算。",
         "把分析项目做成一个可复用模板，继续用实际工作结果检验。"),
    ),
    "H1": Editorial(
        ("在下半年预留两次季度房租共 28,800 元及六笔车贷月供共 16,440 元，七月跟进 360 元代垫。",
         "完成训练营并交付留存分析项目，保留作业和结业记录。",
         "把旅行和社交预算分开记，给计划中的短途出行单独留余量。"),
    ),
    "H2": Editorial(
        ("先安排 1,200 元年底旅行卡款及车贷月供，再确认下一年度房租、停车及年卡预算。",
         "按现金结余而非奖金总额安排下一轮理财，保留日常和整季房租准备金。",
         "将结业项目整理成工作样例，下一年度选两次真正落地的增长实验复盘。"),
    ),
    "FY": Editorial(
        ("2026 年初先备一季度三笔车贷共 8,220 元及 1,200 元旅行卡款，核实续租和车辆保险及健身卡费用。",
         "以年末现金和理财的实际构成为起点，保留季度房租准备金及生活备用金，给后续投资设上限。",
         "维持每周三次训练，用结业项目形成一份可复用的留存分析模板，并在上半年复盘实际应用。"),
    ),
}

DESCRIPTION_ALIASES = {
    "工资实收": "工资", "工资": "工资", "模拟工资代扣补记": "工资代扣模拟补记",
    "绩效奖金实收": "绩效奖金", "买菜和日常餐食": "日常用餐", "日常用餐": "日常用餐",
    "定期转入银行理财": "定期转入理财", "转入理财": "定期转入理财",
}
FEATURED = {
    "Q1": ("R02", "I05", "L07", "F02", "D06-04", "A01"),
    "Q2": ("X07", "I05", "A04", "A03", "X11"),
    "Q3": ("X13", "D06-13", "I05", "A04", "A01"),
    "Q4": ("R02", "I01", "L01", "X13", "A01"),
    "H1": ("R01", "R02", "I05", "X07", "A04", "A01"),
    "H2": ("R02", "X13", "I01", "I05", "A04", "A01"),
    "FY": ("R01", "R02", "D06-04", "X21", "I05", "L07", "F02", "F03"),
}


def driver_label(section, code, description, account_name):
    label = (description or "").removeprefix("2024 ").strip()
    if section == "income_statement" and code == "R01":
        return "税前固定工资"
    if label.startswith("2025 年") and "工资" in label:
        return "工资到账"
    if label.endswith("房租付款"):
        return "季度房租付款"
    if "租约" in label and "房租" in label:
        return "房租计提及摊销"
    if label.startswith("数据分析训练营") and "摊销" in label:
        return "训练营学费分月摊销"
    if label.startswith("力量训练年卡") and "摊销" in label:
        return "健身年卡分月摊销"
    if "折旧" in label:
        return re.sub(r"\s+20\d{2}-\d{2}(?=\s)", "", label)
    return DESCRIPTION_ALIASES.get(label, label) or account_name


def describe_change(session, ledger_id, note, period, prior, descriptions, money):
    section, code = note.scope_code.split(":", 1)
    driver_amounts = defaultdict(int)
    driver_vouchers = defaultdict(set)
    for window, sign, amount in ((period, 1, note.current_minor), (prior, -1, note.prior_minor)):
        drilldown = report_drilldown(
            session, ledger_id, section, code, end_date=window.window[1],
            start_date=None if section == "balance_sheet" else window.window[0],
        )
        if drilldown.total_minor != amount or sum(line.signed_minor for line in drilldown.lines) != amount:
            raise RuntimeError(f"{period.key} {window.key} {note.scope_code} 下钻 {drilldown.total_minor} 与金额 {amount} 不一致")
        for line in drilldown.lines:
            if not line.signed_minor:
                continue
            driver = driver_label(section, code, descriptions[line.voucher_id], line.account_name)
            driver_amounts[driver] += sign * line.signed_minor
            driver_vouchers[driver].add(line.voucher_id)
    if sum(driver_amounts.values()) != note.delta_minor:
        raise RuntimeError(f"{period.key} {note.scope_code} 变动没有勾稽")
    sources = sorted(
        ((label, amount) for label, amount in driver_amounts.items() if amount),
        key=lambda item: (-abs(item[1]), item[0]),
    )
    major = sources[:3]
    is_outflow = (
        section == "cash_flow" and note.current_minor <= 0 and note.prior_minor <= 0
        and code.startswith(("D06-", "D07", "D08", "D09", "D10", "I01", "I03", "I05", "F02", "F03"))
    )

    def movement(amount):
        if is_outflow:
            return "净流出多" if amount < 0 else "净流出少"
        return "增加" if amount > 0 else "减少"

    drivers = [f"「{label}」{movement(amount)} {money(abs(amount))} 元" for label, amount in major]
    remaining = note.delta_minor - sum(amount for _, amount in major)
    if remaining:
        drivers.append(f"其余分录合计{movement(remaining)} {money(abs(remaining))} 元")
    ids = sorted({voucher_id for label, _ in sources for voucher_id in driver_vouchers[label]})
    if section == "income_statement" and code == "R01" and prior.window[1].year < period.window[1].year:
        return f"税前固定月薪由 18,000 元升至 20,000 元，带动本期工资收入增加 {money(note.delta_minor)} 元。", ids
    return "，".join(drivers) + "。", ids


def write_variance_reasons(session, ledger_id, period_key, money, descriptions):
    period = require_available_report_period(session, ledger_id, period_key)
    prior = require_available_report_period(session, ledger_id, period.prior_key)
    notes = generate_period_variance(session, ledger_id, period_key)
    for note in notes:
        reason, voucher_ids = describe_change(session, ledger_id, note, period, prior, descriptions, money)
        update_variance_note(
            session, note.id, reason_short=reason, source="rule", voucher_ids=voucher_ids,
        )
        confirm_variance_note(session, note.id, source="rule")
    return notes


def voucher_descriptions(session, ledger_id):
    return dict(session.execute(
        select(Voucher.id, Voucher.description).where(Voucher.ledger_id == ledger_id)
    ).all())


def highlights(key, notes):
    results = []
    for code in FEATURED[key]:
        note = next((item for item in notes if item.scope_code.endswith(f":{code}")), None)
        if note is not None:
            section, row = note.scope_code.split(":", 1)
            name = row_def(section, row).label
            name = f"{name}（{STATEMENT_LABELS[section]}）"
            results.append((name, note.reason_short))
    return results

