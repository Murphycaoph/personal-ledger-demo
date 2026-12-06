"""Generate an independent, fictional 2025 ledger and seven finalized reports."""

from __future__ import annotations

import argparse
import calendar
import csv
import io
import sys
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory

from alembic import command
from alembic.config import Config
from sqlalchemy import select

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import create_app
from app.config import DEFAULT_LEDGER_NAME
from app.db import get_session
from app.models import Account, EventVoucher, LedgerObject, RawTransaction, Voucher
from app.services import ai_entry
from app.services.bank import post_event_drafts
from app.services.card_reconciliation import create_statement, settle_statement
from app.services.card_transactions import create_card_transaction
from app.services.cashflow import AllocationPart, allocate
from app.services.closing import close_month
from app.services.contracts import create_rent_contract
from app.services.drafts import link_source, post_draft
from app.services.generation import generate_month
from app.services.imports import import_file
from app.services.installments import allocate_payment, create_installment_plan, remaining_principal
from app.services.payment_forecast import build_payment_forecast
from app.services.ledgers import create_asset, create_prepaid, set_account_profile
from app.services.life import add_life_record, create_life_ledger
from app.services.parsers import BANK_COLUMNS
from app.services.personal_report import build_report_snapshot, finalize_report, report_sections
from app.services.posting import EntryDraft, post_voucher
from app.services.reconciliation import account_balance, reconcile_period
from app.services.rent import accrue_month, match_rent_payment
from app.services.seed import seed_ledger
from app.services.reports import balance_sheet
from demo_2025_life_review import markdown_life_review, resolve_life_review
from demo_2025_review import EDITORIAL, highlights, voucher_descriptions, write_variance_reasons

YEAR = 2025
PRIOR_YEAR = YEAR - 1
BANK = "1002010101"
CARD = "2001010101"
WEALTH = "11010302"
DEPOSIT = "12030101"
SESSION = "demo-2025-lin"
CAR_COST = "15020101"
CAR_ACCUM = "159102"
CAR_LOAN = "230201"
CAR_PRICE = 13_600_000
CAR_DOWN_PAYMENT = 4_600_000
CAR_PRINCIPAL = 9_000_000
CAR_MONTHLY_PRINCIPAL = 250_000
CAR_MONTHLY_INTEREST = 24_000
CAR_TERM = 36
CAR_FIRST_MONTH = 8
CAR_ACQUIRED = date(PRIOR_YEAR, 7, 6)
PLATE_COST = 720_000
BASE_OPENING = {BANK: 17_800_000, WEALTH: 6_200_000, DEPOSIT: 480_000}
DEVICE_PURCHASES = (
    (date(2024, 3, 16), "购入 2024 手机", "DEMO24-PHONE", "2024 通讯手机", "15030201", 480_000, 36),
    (date(2024, 9, 16), "购入 2024 工作电脑", "DEMO24-LAPTOP", "2024 工作电脑", "15030101", 720_000, 48),
    (date(2025, 2, 16), "购入 2025 手机", "DEMO25-PHONE", "2025 通讯手机", "15030201", 520_000, 36),
    (date(2025, 5, 16), "购入学习用笔记本电脑", "DEMO25-LAPTOP", "学习用笔记本电脑", "15030101", 780_000, 24),
    (date(2025, 9, 16), "购入阅读平板", "DEMO25-TABLET", "阅读平板", "15030103", 260_000, 36),
)
PERIODS = {
    "Q1": ("第一季度", 1, 3, "续租、健身年卡和换手机集中在一季度付款，去年购入的通勤车继续按月还贷和计提折旧。"),
    "Q2": ("第二季度", 4, 6, "开始数据分析训练营，购入电脑，两笔社交垫款中，一笔在本季度收回，另一笔到 7 月收回。"),
    "Q3": ("第三季度", 7, 9, "完成训练营并取得证书。8 月短途旅行刷卡，9 月归入账单并核销。"),
    "Q4": ("第四季度", 10, 12, "绩效奖金到账，增加理财配置，年底仍有一笔未出账的旅行卡消费。"),
    "H1": ("上半年", 1, 6, "上半年现金主要用于车贷月供、房租、学习和电子设备。车辆继续折旧，车贷余额随还本下降。"),
    "H2": ("下半年", 7, 12, "学习完成，旅行和社交支出有季节波动，奖金和理财调仓拉动资产构成变化。"),
    "FY": ("全年", 1, 12, "工资和绩效奖金支撑全年收入。2024 年购车改变资产结构，2025 年整年承担车辆折旧和用车费用，并持续偿还本金。两年都购置了电子设备，可跟踪其新增与折旧。"),
}
PERSONA = (
    "林予衡，31 岁，2025 年在北京海淀独居，在虚构互联网公司负责用户增长运营。"
    "有约 8 年工作经验、在北京租房，2024 年中分期购入通勤车，每周保持力量训练，喜欢聚餐、打球和学习数据分析。"
)


@dataclass(frozen=True)
class Movement:
    when: date
    amount: int
    memo: str
    activity: str
    lines: tuple[tuple[str, int], ...] = ()


def money(minor: int) -> str:
    whole, cents = divmod(abs(minor), 100)
    return f"{'-' if minor < 0 else ''}{whole:,}.{cents:02d}"


def car_payment(year, month):
    return Movement(
        date(year, month, 15), -(CAR_MONTHLY_PRINCIPAL + CAR_MONTHLY_INTEREST),
        "通勤车月供", "F02",
        ((CAR_LOAN, CAR_MONTHLY_PRINCIPAL), ("670102", CAR_MONTHLY_INTEREST)),
    )


def equipment_movements(year):
    return [Movement(when, -amount, memo, "I05", ((account, amount),))
            for when, memo, _, _, account, amount, _ in DEVICE_PURCHASES if when.year == year]


def year_movements() -> list[Movement]:
    items = []
    for month in range(1, 13):
        def spend(day, yuan, text, code, activity):
            items.append(Movement(date(YEAR, month, day), -yuan * 100, text, activity, ((code, yuan * 100),)))

        items.append(Movement(date(YEAR, month, 5), 1_600_000, "工资实收", "D01"))
        if month in (1, 4, 7, 10):
            items.append(Movement(date(YEAR, month, 1), -1_440_000, "季度房租预付", "D06-02"))
        for day in (6, 13, 20, 27):
            spend(day, 430 + (month * 37 + day * 11) % 150, "买菜和日常餐食", "6101010101", "D06-01")
        spend(8, 550 + month % 4 * 45, "通勤加油", "6104030101", "D06-04")
        spend(10, 450, "通勤停车", "61040302", "D06-04")
        items.append(car_payment(YEAR, month))
        if month in (6, 11):
            spend(24, 650 if month == 6 else 850, "通勤车保养", "61040304", "D06-04")
        spend(11, 135 + (month * 19) % 140, "居住水电", "61030102", "D06-03")
        spend(15, 109, "手机和网络", "61050101", "D06-05")
        for day in (9, 19):
            spend(day, 260 + (month * 41 + day * 7) % 240, "朋友聚餐", "6101020102", "D06-01")
        spend(22, 100 + month % 4 * 35, "球场和运动", "63020103", "D06-11")
        if month in (2, 5, 8, 11):
            spend(17, 180 + month * 21, "朋友生日和节日礼物", "65030202", "D06-16")
        if month in (2, 5, 8, 11):
            spend(25, 5_000, "定期转入银行理财", WEALTH, "I01")
        if month == 7:
            spend(7, PLATE_COST // 100, "预付一年京牌租用相关费用（模拟）", "12020502", "D06-04")
            spend(7, 4_200, "年度车辆保险", "12020502", "D09")
        if month == 1:
            spend(8, 3_600, "支付健身年卡", "12020502", "D06-11")
            spend(18, 3_200, "归还期初信用卡账款", CARD, "F02")
        if month == 3:
            spend(23, 650, "购买训练鞋", "63020201", "D06-11")
        if month == 4:
            items.append(Movement(date(YEAR, 4, 26), -80_000, "聚餐垫付，个人承担 200 元", "D06-01",
                                  (("6101020102", 20_000), ("12010402", 60_000))))
        if month == 5:
            items.append(Movement(date(YEAR, 5, 7), 60_000, "收回朋友代垫款", "D06-01", (("12010402", -60_000),)))
            spend(9, 4_800, "支付数据分析训练营", "12020402", "D06-07")
        if month == 6:
            items.append(Movement(date(YEAR, 6, 28), -54_000, "球友聚餐垫付，个人承担 180 元", "D06-01",
                                  (("6101020102", 18_000), ("12010402", 36_000))))
        if month == 7:
            items.append(Movement(date(YEAR, 7, 3), 36_000, "收回球友代垫款", "D06-01", (("12010402", -36_000),)))
        if month == 9:
            spend(18, 2_100, "结清 8 月旅行账单", CARD, "D06-13")
        if month == 12:
            items.append(Movement(date(YEAR, 12, 18), 2_400_000, "绩效奖金实收", "D01",
                                  (("690101", 600_000), ("60020201", -3_000_000))))
            spend(22, 15_000, "将部分绩效奖金转入理财", WEALTH, "I01")
    return sorted(items + equipment_movements(YEAR), key=lambda item: item.when)


def make_statement(movements: list[Movement], opening: int, year: int) -> str:
    output = io.StringIO(newline="")
    writer = csv.writer(output)
    writer.writerow(BANK_COLUMNS)
    running = opening
    for index, item in enumerate(movements, start=1):
        running += item.amount
        writer.writerow((
            item.when.isoformat(), "", "转账", "合成往来对象", item.memo,
            money(item.amount) if item.amount > 0 else "",
            money(-item.amount) if item.amount < 0 else "",
            money(running), f"DEMO{year % 100:02d}-{index:03d}",
        ))
    return output.getvalue()


def prior_movements() -> list[Movement]:
    """2024 is a separately posted comparative year with its own income and spending."""
    entries = []
    for month in range(1, 13):
        entries.append(Movement(date(PRIOR_YEAR, month, 5), 1_450_000, "2024 工资实收", "D01",
                                (("690101", 165_000), ("66020102", 185_000), ("60010101", -1_800_000))))
        if month in (1, 4, 7, 10):
            entries.append(Movement(date(PRIOR_YEAR, month, 1), -1_350_000, "2024 季度房租预付", "D06-02"))
        for day in (7, 14, 21, 28):
            amount = (415 + (month * 34 + day * 9) % 170) * 100
            entries.append(Movement(date(PRIOR_YEAR, month, day), -amount, "2024 日常用餐", "D06-01",
                                    (("6101010101", amount),)))
        for day, yuan, label, code, activity in (
            (11, 160 + month % 4 * 30, "2024 水电", "61030102", "D06-03"),
            (15, 109, "2024 通讯", "61050101", "D06-05"),
            (19, 420 + month % 3 * 70, "2024 朋友聚餐", "6101020102", "D06-01"),
            (22, 260, "2024 按次训练及打球", "63020103", "D06-11"),
        ):
            minor = yuan * 100
            entries.append(Movement(date(PRIOR_YEAR, month, day), -minor, label, activity, ((code, minor),)))
        if month in (2, 5, 8, 11):
            entries.append(Movement(date(PRIOR_YEAR, month, 25), -500_000, "2024 转入理财", "I01", ((WEALTH, 500_000),)))
        if month < 7:
            entries.append(Movement(date(PRIOR_YEAR, month, 8), -25_000, "2024 地铁通勤", "D06-04",
                                    (("61040101", 25_000),)))
        else:
            fuel = (520 + month % 4 * 40) * 100
            entries.append(Movement(date(PRIOR_YEAR, month, 8), -fuel, "通勤加油", "D06-04",
                                    (("6104030101", fuel),)))
            entries.append(Movement(date(PRIOR_YEAR, month, 10), -45_000, "通勤停车", "D06-04",
                                    (("61040302", 45_000),)))
        if month == 7:
            entries.extend([
                Movement(CAR_ACQUIRED, -CAR_DOWN_PAYMENT, "购入通勤车并支付首付", "I05",
                         ((CAR_COST, CAR_PRICE), (CAR_LOAN, -CAR_PRINCIPAL))),
                Movement(date(PRIOR_YEAR, 7, 7), -PLATE_COST, "预付一年京牌租用相关费用（模拟）", "D06-04",
                         (("12020502", PLATE_COST),)),
                Movement(date(PRIOR_YEAR, 7, 7), -420_000, "年度车辆保险", "D09",
                         (("12020502", 420_000),)),
            ])
        if month >= CAR_FIRST_MONTH:
            entries.append(car_payment(PRIOR_YEAR, month))
        if month == 11:
            entries.append(Movement(date(PRIOR_YEAR, month, 24), -58_000, "通勤车保养", "D06-04",
                                    (("61040304", 58_000),)))
        if month == 12:
            entries.append(Movement(date(PRIOR_YEAR, month, 18), 1_600_000, "2024 绩效奖金实收", "D01",
                                    (("690101", 400_000), ("60020201", -2_000_000))))
    return sorted(entries + equipment_movements(PRIOR_YEAR), key=lambda item: item.when)


def post_prior_year(session, ledger, accounts, movements, opening_cash, csv_text, purchase_objects, car_financing, life):
    bank, card = accounts[BANK], accounts[CARD]

    def post(when, title, lines, kind="normal"):
        return post_voucher(
            session, ledger.id, kind=kind, posting_date=when, description=title,
            entries=[EntryDraft(accounts[code].id, debit_minor=max(signed, 0), credit_minor=max(-signed, 0),
                                object_code=purchase_objects.get((when.year, title, code)))
                     for code, signed in lines],
        )

    def post_rent(voucher_id):
        event = session.scalar(select(EventVoucher.event_id).where(EventVoucher.voucher_id == voucher_id))
        return post_event_drafts(
            session, [event], actor="演示用户", session_ref=SESSION, text="确认 2024 合成房租",
        )[0]

    balance = opening_cash
    post(date(PRIOR_YEAR, 1, 1), "2024 年初合成余额", [
        *BASE_OPENING.items(), ("3001", -sum(BASE_OPENING.values())),
    ], "opening")
    import_file(session, ledger.id, bank.id, source_kind="bank", file_name="sample-bank-2024.csv",
                data=csv_text.encode("utf-8-sig"))
    raw_ids = {r.external_id: r.id for r in session.scalars(select(RawTransaction).where(RawTransaction.ledger_id == ledger.id))}
    lease = create_rent_contract(
        session, ledger.id, title="海淀一居室 · 2024 合成租约", property_address="北京海淀 · 虚构地址",
        monthly_rent_minor=450_000, payment_cycle="quarterly", due_day=1,
        start_date=date(PRIOR_YEAR, 1, 1), end_date=date(PRIOR_YEAR, 12, 31),
    )
    for month in range(1, 13):
        opening = balance
        end = date(PRIOR_YEAR, month, calendar.monthrange(PRIOR_YEAR, month)[1])
        for index, item in enumerate(movements, start=1):
            if item.when.month != month:
                continue
            raw_id = raw_ids[f"DEMO24-{index:03d}"]
            if item.lines:
                voucher = post(item.when, item.memo, [*item.lines, (BANK, item.amount)])
            else:
                schedule_ids = [line.id for line in lease.schedules if line.kind == "rent" and line.due_date.month == month]
                voucher = post_rent(match_rent_payment(session, raw_id, lease.id, schedule_ids).id)
            cash_line = next(line for line in voucher.entries if line.account_id == bank.id)
            if item.lines:
                link_source(session, cash_line.id, raw_id)
            allocate_cash_movement(session, item, voucher, cash_line, accounts, car_financing)
            if item.memo in ("购入 2024 手机", "购入 2024 工作电脑", "购入通勤车并支付首付"):
                asset_entry = next(line for line in voucher.entries if line.account_id == accounts[item.lines[0][0]].id)
                asset_code = purchase_objects[(PRIOR_YEAR, item.memo, item.lines[0][0])]
                obj = session.scalar(select(LedgerObject).where(
                    LedgerObject.ledger_id == ledger.id, LedgerObject.code == asset_code
                ))
                domain = "commute" if item.lines[0][0] == CAR_COST else "learning"
                notes = {
                    "购入通勤车并支付首付": "从下半年改为驾车通勤，保留停车入口及备用线路信息。",
                    "购入 2024 手机": "换机后完成工作联络和常用应用迁移。",
                    "购入 2024 工作电脑": "用于日常数据整理和基础的报表分析。",
                }
                add_life_record(
                    session, ledger.id, life[domain].id, occurred_on=item.when,
                    title=item.memo, narrative=notes[item.memo], linked_object_id=obj.id,
                    linked_voucher_id=voucher.id, amount_minor=asset_entry.debit_minor, privacy="shareable",
                )
            balance += item.amount
        if month == 12:
            date_charged = date(PRIOR_YEAR, 12, 26)
            post(date_charged, "年末旅行 · 信用卡未出账", [("64020103", 320_000), (CARD, -320_000)])
            create_card_transaction(
                session, ledger.id, card_account_id=card.id, transaction_date=date_charged,
                merchant="虚构旅行服务商", signed_minor=-320_000, category="旅游",
            )
        for item in accrue_month(session, ledger.id, PRIOR_YEAR, month, contract_id=lease.id):
            if not item["skipped"]:
                post_rent(item["voucher"].id)
        reconciliation = reconcile_period(
            session, ledger.id, bank.id, date(PRIOR_YEAR, month, 1), end, balance, statement_opening_minor=opening,
        )
        if reconciliation.status != "matched":
            raise RuntimeError(f"2024-{month:02d} 对账失败：{reconciliation.note}")
        for run in generate_month(session, ledger.id, PRIOR_YEAR, month):
            if run.status == "draft":
                post_draft(session, run.voucher_id)
        if month >= CAR_ACQUIRED.month:
            assert_loan_balance(session, ledger.id, accounts, car_financing, end)
        close_month(session, ledger.id, PRIOR_YEAR, month)
    return balance


MONTHLY_LOG = (
    ("深蹲动作测试", "记录 60 公斤三组，每组 5 次，录像留作动作对照。", "搭建 SQL 练习库", "导入订单样本并查询七日活跃用户。", "和大学室友约球", "周六在海淀打双打，约了下次场地。", "参加新用户漏斗评审", "会上确认把注册至首单拆成三个观察节点。"),
    ("首次组间心率记录", "训练结束时记录心率，并对照恢复时间。", "完成留存率练习", "用同一份样本分别计算次日留存和七日留存。", "约朋友看春节档电影", "和三位朋友看完电影后一起吃饭。", "提交春节活动复盘数据", "给活动组提交了去重后的参与名单。"),
    ("测试卧推握距", "分别试窄握和常规握距，训练日志记录肩部感受。", "标记 SQL 错题", "把窗口函数和分组聚合的三道错题放进复习清单。", "参加周末桌游局", "和五位朋友组桌，登记下次轮值。", "评审新客礼包实验", "和产品确认分组条件及实验观察期。"),
    ("首次参加团体拉伸课", "课程结束后记录髋部拉伸动作。", "试听数据分析训练营", "完成课前问卷，比较课程安排和自己的空闲时间。", "聚餐后核对 AA 名单", "和三位朋友确认各自餐费份额。", "访谈两位流失用户", "记录他们在注册流程里遇到的困难。"),
    ("更换硬拉训练计划", "报名教练公开课，记下起杠姿势的调整点。", "在新电脑配置分析环境", "安装 Python 和数据库客户端并跑通第一份作业。", "参加社区咖啡分享会", "和两位朋友交换下次活动日期。", "上线分层召回文案", "发出第一轮测试，记录不同用户组的点击率。"),
    ("测试动作恢复时间", "训练结束后保存四组动作及组间休息时间。", "提交 A/B 测试作业", "用训练营样本计算转化差异和置信区间。", "组织球友聚餐", "订位置并汇总桌上订单，饭后确认名单。", "对齐大促看板指标", "与数据同学确认退款订单是否计入转化。"),
    ("尝试室外间歇跑", "按四组往返训练记录了完成时间。", "提交结业项目演示", "用留存曲线展示新用户首周行为差异。", "和朋友去奥森徒步", "沿北园环线步行并约定下次早出发。", "补充首周留存分组", "为新用户报告加上首个功能使用分组。"),
    ("出行前完成短训练", "把原定长训练改为三组自重动作。", "练习把分析结论做成图", "选取三组样本试做小倍数对比图。", "约朋友制定周末行程", "确认出发时间，并将两处备选地点发给同行朋友。", "整理活动投放渠道清单", "移除重复渠道标签，发给项目同事复核。"),
    ("练习台阶单腿训练", "记录左右腿各三组的完成次数。", "重做留存分析作业", "补上渠道分层，并记录两处数据缺失。", "参加朋友生日饭局", "协助预订餐厅并确认到场人数。", "完成新用户问卷试发", "收回第一批问卷，标记理解有歧义的选项。"),
    ("测试深蹲训练重量", "试做 70 公斤三组，训练中记录动作稳定性。", "阅读实验设计案例", "写下实验提前终止会产生的判断偏差。", "参加秋日城市骑行", "和朋友选定集合点并核对安全装备。", "评估双十一触达名单", "剔除过去一周已领取权益的用户。"),
    ("参加羽毛球双打练习", "记录四局比分和发球失误。", "练习写一页分析结论", "把一份长分析压成一个问题和三个证据。", "确认朋友球局场地", "把周日场地和出发时间发给报名的朋友。", "更新大促转化看板", "核查活动页到结算页的两个数据断点。"),
    ("测试冬季训练热身", "在常规负重前补做两组热身并记录肩部感受。", "整理学习项目资料", "保存课程作业、数据字典和结业项目运行说明。", "和朋友交换下一次聚会地点", "三人投票选出两处备选餐厅。", "提交年度绩效材料", "附上增长实验启动记录和每次结论链接。"),
)


def record_monthly_activity(session, ledger_id, life):
    for month, source in enumerate(MONTHLY_LOG, start=1):
        for offset, (domain, category, day) in enumerate((
            ("health", "训练", 7), ("learning", "学习", 13),
            ("major_event", "社交", 21), ("career", "工作", 26),
        )):
            add_life_record(
                session, ledger_id, life[domain].id, occurred_on=date(YEAR, month, day),
                title=source[offset * 2], narrative=source[offset * 2 + 1],
                category=category, privacy="shareable",
            )


def allocate_cash_movement(session, item, voucher, bank_line, accounts, car_financing):
    if item.memo != "通勤车月供":
        allocate(session, bank_line.id, [AllocationPart(item.activity, item.amount)])
        return
    principal_line = next(line for line in voucher.entries if line.account_id == accounts[CAR_LOAN].id)
    period_no = (item.when.year - PRIOR_YEAR) * 12 + item.when.month - CAR_FIRST_MONTH + 1
    allocate_payment(session, car_financing.id, period_no, principal_line.id)
    allocate(session, bank_line.id, [
        AllocationPart("F02", -CAR_MONTHLY_PRINCIPAL),
        AllocationPart("F03", -CAR_MONTHLY_INTEREST),
    ])


def assert_loan_balance(session, ledger_id, accounts, plan, date_to):
    gl = account_balance(session, ledger_id, accounts[CAR_LOAN].id, date_to)
    if gl != remaining_principal(session, plan.id, as_of=date_to):
        raise RuntimeError(f"{date_to} 车贷与分期台账不平")


def prepare_durable_assets(session, ledger_id, accounts):
    car = create_asset(
        session, ledger_id, code="DEMO24-CAR", name="家用通勤车",
        cost_account_code=CAR_COST, accum_depreciation_account_code=CAR_ACCUM,
        depreciation_expense_account_code="680102", acquired_date=CAR_ACQUIRED,
        in_service_date=CAR_ACQUIRED, useful_life_months=60,
    )
    financing = create_installment_plan(
        session, ledger_id, creditor_account_id=accounts[CAR_LOAN].id, name="通勤车 · 36 期",
        total_principal_minor=CAR_PRINCIPAL, periods=CAR_TERM, monthly_principal_minor=CAR_MONTHLY_PRINCIPAL,
        monthly_interest_minor=CAR_MONTHLY_INTEREST, start_year=PRIOR_YEAR, start_month=CAR_FIRST_MONTH,
        asset_object_id=car.id, note="演示合同。固定月本金 2,500 元，固定模拟利息 240 元。",
    )
    assets = {(PRIOR_YEAR, "购入通勤车并支付首付", CAR_COST): car}
    for when, memo, code, name, account, _, months in DEVICE_PURCHASES:
        assets[(when.year, memo, account)] = create_asset(
            session, ledger_id, code=code, name=name, cost_account_code=account,
            accum_depreciation_account_code="159103", depreciation_expense_account_code="680103",
            acquired_date=when, in_service_date=when, useful_life_months=months,
        )
    for year in (PRIOR_YEAR, YEAR):
        for code, name, memo, expense, amount in (
            ("PLATE", "京牌租用相关费用（模拟）", "预付一年京牌租用相关费用（模拟）", "61040303", PLATE_COST),
            ("CAR-INS", "通勤车年度保险", "年度车辆保险", "66010201", 420_000),
        ):
            assets[(year, memo, "12020502")] = create_prepaid(
                session, ledger_id, code=f"{code}-{year}", name=f"{year} {name}",
                prepaid_account_code="12020502", expense_account_code=expense, total_minor=amount,
                benefit_start=date(year, 7, 1), benefit_months=12,
            )
    return car, financing, assets


def build_ledger(session, movements: list[Movement], statement_text: str, prior, prior_opening, prior_csv):
    ledger = seed_ledger(session, name=DEFAULT_LEDGER_NAME, opening_date=date(PRIOR_YEAR, 1, 1)).ledger
    ledger.depreciation_policy_start_date = date(PRIOR_YEAR, 1, 1)
    accounts = {a.code: a for a in session.scalars(select(Account).where(Account.ledger_id == ledger.id))}
    scope = {
        *BASE_OPENING, CARD, "3001", "690101", "66020102", "60010101", "12020301", "61020101",
        "159103", "680103", "63020101", "62010102", "64020103", CAR_ACCUM, "680102", "66010201",
        *(code for movement in movements + prior for code, _ in movement.lines),
    }
    for code in scope:
        accounts[code].is_active = True
    accounts[BANK].reconcile_required = True
    session.flush()
    set_account_profile(session, ledger.id, account_code=CARD, institution="样例银行", bill_day=12, due_day=25)
    bank = accounts[BANK]
    card = accounts[CARD]
    car, car_financing, assets = prepare_durable_assets(session, ledger.id, accounts)
    purchase_objects = {key: obj.code for key, obj in assets.items()}
    life = {
        key: create_life_ledger(session, ledger.id, domain=key, name=name)
        for key, name in (
            ("commute", "通勤与车辆"), ("health", "健身与健康"), ("learning", "学习与资格"), ("career", "职业与成长"),
            ("travel", "旅行"), ("major_event", "生活与社交"),
        )
    }

    opening_cash = post_prior_year(session, ledger, accounts, prior, prior_opening, prior_csv, purchase_objects, car_financing, life)
    import_file(
        session, ledger.id, bank.id, source_kind="bank", file_name="sample-bank-2025.csv",
        data=statement_text.encode("utf-8-sig"),
    )
    raw_by_id = {
        raw.external_id: raw for raw in session.scalars(
            select(RawTransaction).where(RawTransaction.ledger_id == ledger.id, RawTransaction.external_id.like("DEMO25-%"))
        )
    }
    if len(raw_by_id) != len(movements):
        raise RuntimeError("模拟银行流水导入行数不一致")
    rent = create_rent_contract(
        session, ledger.id, title="海淀一居室 · 2025 合成租约", property_address="北京海淀 · 虚构地址",
        monthly_rent_minor=480_000, payment_cycle="quarterly", due_day=1,
        start_date=date(YEAR, 1, 1), end_date=date(YEAR, 12, 31),
    )
    gym = create_prepaid(
        session, ledger.id, code="DEMO25-GYM", name="力量训练年卡",
        prepaid_account_code="12020502", expense_account_code="63020101",
        total_minor=360_000, benefit_start=date(YEAR, 1, 1), benefit_months=12,
    )
    course = create_prepaid(
        session, ledger.id, code="DEMO25-COURSE", name="数据分析训练营",
        prepaid_account_code="12020402", expense_account_code="62010102",
        total_minor=480_000, benefit_start=date(YEAR, 5, 1), benefit_months=3,
    )
    purchase_objects[(YEAR, "支付健身年卡", "12020502")] = gym.code
    purchase_objects[(YEAR, "支付数据分析训练营", "12020402")] = course.code

    def entry(code, signed, memo):
        return EntryDraft(
            accounts[code].id, debit_minor=max(signed, 0), credit_minor=max(-signed, 0),
            object_code=purchase_objects.get((YEAR, memo, code)),
        )

    def post(when, memo, lines, *, kind="normal"):
        return post_voucher(
            session, ledger.id, kind=kind, posting_date=when, description=memo,
            entries=[entry(code, signed, memo) for code, signed in lines],
        )

    def post_rent(voucher_id):
        event_id = session.scalar(select(EventVoucher.event_id).where(EventVoucher.voucher_id == voucher_id))
        return post_event_drafts(
            session, [event_id], actor="演示用户", session_ref=SESSION, text="确认合成房租",
        )[0]


    def life_record(domain, when, title, narrative, *, voucher=None, obj=None, amount=None):
        add_life_record(
            session, ledger.id, life[domain].id, occurred_on=when, title=title, narrative=narrative,
            linked_voucher_id=voucher.id if voucher else None,
            linked_object_id=obj.id if obj else None, amount_minor=amount, privacy="shareable",
        )

    record_monthly_activity(session, ledger.id, life)
    balance = opening_cash
    expected_balances = {}
    for month in range(1, 13):
        opening = balance
        end = date(YEAR, month, calendar.monthrange(YEAR, month)[1])
        commute_facts = (
            ("试走工作日驾车路线", "选择两条备选线路，记下办公区停车入口。"),
            ("记录车位等待", "在两次早高峰到达后记下排队和步行衔接时间。"),
            ("对照错峰通勤路线", "比较提前出门和按原时间出门时的到岗时间。"),
            ("雨天试用备用线路", "遇高峰拥堵时改走备用线路，确认出口和停车点。"),
            ("把训练与返程安排在同一路线", "试着先回到住处附近再去训练，记录等待时间。"),
            ("完成车辆第一次保养", "把据点和预约时段记下来，下次安排在非工作日。"),
            ("高温天检查停车条件", "记录地下停车点，备好饮水和遮阳用品。"),
            ("短途出行前核对行李和路线", "出发前记下停车、返程和同伴集合安排。"),
            ("复核雨天通勤耗时", "比较两次下雨天的实际通勤时间，保留可替代路线。"),
            ("尝试把锻炼放在错峰后", "两次晚归前调整训练安排，记下通勤和训练衔接。"),
            ("入冬复查车况", "记录计划保养项目及实际完成项目。"),
            ("预排次年通勤停车安排", "核实停车入口和上班时间变化，记下待确认项。"),
        )
        title, observation = commute_facts[month - 1]
        life_record("commute", date(YEAR, month, 23), title, observation, obj=car)
        for index, item in enumerate(movements, start=1):
            if item.when.month != month:
                continue
            raw = raw_by_id[f"DEMO25-{index:03d}"]
            if not item.lines and item.amount > 0:
                proposal = ai_entry.propose(
                    session, ledger.id, source_kind="text",
                    source_text=f"2025 年 {month} 月 5 日工资到账 16000 元到工资卡",
                    default_date=item.when, request_key=f"demo25-salary-{month}",
                )
                ai_entry.confirm_proposal(session, proposal.id, session_ref=SESSION, confirmation_text="确认模拟工资实收")
                result = ai_entry.post_proposal(session, proposal.id)
                voucher = session.get(Voucher, result["voucher_ids"][0])
                post(item.when, "模拟工资代扣补记", [
                    ("690101", 200_000), ("66020102", 200_000), ("60010101", -400_000),
                ])
            elif not item.lines:
                schedules = [line.id for line in rent.schedules if line.kind == "rent" and line.due_date.month == month]
                voucher = post_rent(match_rent_payment(session, raw.id, rent.id, schedules).id)
            else:
                voucher = post(item.when, item.memo, [*item.lines, (BANK, item.amount)])
            bank_line = next(line for line in voucher.entries if line.account_id == bank.id)
            if item.lines or item.amount > 0:
                link_source(session, bank_line.id, raw.id)
            allocate_cash_movement(session, item, voucher, bank_line, accounts, car_financing)
            balance += item.amount
            if item.memo == "支付健身年卡":
                life_record("health", item.when, "开始全年力量训练计划", "设定每周力量训练三次。", voucher=voucher, obj=gym, amount=-item.amount)
            elif item.memo == "支付数据分析训练营":
                life_record("learning", item.when, "报名数据分析训练营", "5–7 月学习 SQL、实验分析和留存建模。", voucher=voucher, obj=course, amount=-item.amount)
            elif item.memo in ("购入学习用笔记本电脑", "购入 2025 手机", "购入阅读平板"):
                account_code = item.lines[0][0]
                obj = assets[(YEAR, item.memo, account_code)]
                title = "购入学习设备" if account_code == "15030101" else item.memo
                purpose = {"15030101": "用于课程作业和实验分析。", "15030201": "换机后把通勤与工作常用工具迁到新设备。", "15030103": "用于通勤间隙阅读和批注课程材料。"}[account_code]
                life_record("learning", item.when, title, purpose, voucher=voucher, obj=obj, amount=-item.amount)
            elif item.memo == "绩效奖金实收":
                life_record("career", item.when, "年度绩效奖金到账", "完成用户激活与留存项目，部分实收转入理财。", voucher=voucher, amount=item.amount)
            elif item.memo == "归还期初信用卡账款":
                card_bill = create_statement(session, ledger.id, card.id, date(YEAR, 1, 12), date(YEAR, 1, 25))
                settle_statement(session, card_bill.id, voucher.id)
            elif item.memo == "结清 8 月旅行账单":
                card_bill = create_statement(session, ledger.id, card.id, date(YEAR, 9, 12), date(YEAR, 9, 25))
                settle_statement(session, card_bill.id, voucher.id)

        if month in (8, 12):
            amount = 210_000 if month == 8 else 120_000
            when = date(YEAR, month, 28 if month == 8 else 22)
            title = "周末短途旅行" if month == 8 else "冬季周末出游"
            voucher = post(when, title, [("64020103", amount), (CARD, -amount)])
            create_card_transaction(
                session, ledger.id, card_account_id=card.id, transaction_date=when,
                merchant="虚构旅行服务商", signed_minor=-amount, category="旅游",
            )
            life_record("travel", when, title, "信用卡支付，按消费所属期确认费用。", voucher=voucher, amount=amount)
        if month == 3:
            life_record("health", date(YEAR, 3, 30), "连续训练满十二周", "季度训练习惯达成。")
        if month == 7:
            life_record("learning", date(YEAR, 7, 25), "取得数据分析结业证书", "完成留存分析项目，结业事项不增加费用。")
        if month == 11:
            life_record("major_event", date(YEAR, 11, 24), "组织朋友羽毛球局", "和老朋友延续每月一次的活动。")
        for item in accrue_month(session, ledger.id, YEAR, month):
            if not item["skipped"]:
                post_rent(item["voucher"].id)
        for run in generate_month(session, ledger.id, YEAR, month):
            if run.status == "draft":
                post_draft(session, run.voucher_id)
        reconciliation = reconcile_period(
            session, ledger.id, bank.id, date(YEAR, month, 1), end, balance,
            statement_opening_minor=opening,
        )
        if reconciliation.status != "matched":
            raise RuntimeError(f"{month} 月对账失败：{reconciliation.note}")
        assert_loan_balance(session, ledger.id, accounts, car_financing, end)
        close_month(session, ledger.id, YEAR, month)
        expected_balances[month] = balance

    return ledger, accounts, expected_balances, opening_cash


def row_amounts(snapshot, field="current_minor"):
    return {
        (statement["section"], row["code"]): row[field]
        for statement in report_sections(snapshot)[0]["statements"] for row in statement["rows"]
    }


def assemble_reports(session, ledger, accounts, expected_balances, opening_cash):
    docs = {}
    numbers = {}
    descriptions = voucher_descriptions(session, ledger.id)
    opening_net = balance_sheet(session, ledger.id, date(PRIOR_YEAR, 12, 31)).amount("E90")
    for key, (label, start, end, storyline) in PERIODS.items():
        period_key = f"{YEAR}-{key}"
        editorial = EDITORIAL[key]
        notes = write_variance_reasons(session, ledger.id, period_key, money, descriptions)
        life_review = resolve_life_review(
            session, ledger.id, date(YEAR, start, 1), date(YEAR, end, calendar.monthrange(YEAR, end)[1]), key,
        )
        snapshot = build_report_snapshot(
            session, ledger.id, period_key, review_summary=storyline,
            life_review=life_review, future_actions=editorial.plans,
        )
        finalize_report(session, ledger.id, snapshot.id)
        rows = row_amounts(snapshot)
        prior_rows = row_amounts(snapshot, "prior_minor")
        statements = report_sections(snapshot)[0]["statements"]
        prior_period = statements[0]["prior_period"]
        expected_prior = {
            "Q1": "2024-Q4", "Q2": "2025-Q1", "Q3": "2025-Q2", "Q4": "2025-Q3",
            "H1": "2024-H2", "H2": "2025-H1", "FY": "2024-FY",
        }[key]
        if any(statement["prior_period"] != expected_prior for statement in statements):
            raise RuntimeError(f"{key} 没有正确的比较期")
        comparisons = [
            ("收入", "income_statement", "R90"), ("费用", "income_statement", "X90"),
            ("净收益", "income_statement", "N01"), ("现金净变动", "cash_flow", "CNET"),
            ("期末现金", "cash_flow", "CCLOSE"), ("期末净资产", "balance_sheet", "E90"),
        ]
        comparison_text = "\n".join(
            f"| {name} | {money(rows[section, code])} | {money(prior_rows[section, code])} | "
            f"{money(rows[section, code] - prior_rows[section, code])} |"
            for name, section, code in comparisons
        )
        amount = {
            "收入": rows["income_statement", "R90"], "费用": rows["income_statement", "X90"],
            "净收益": rows["income_statement", "N01"], "期初现金": rows["cash_flow", "COPEN"],
            "期末现金": rows["cash_flow", "CCLOSE"], "现金净变动": rows["cash_flow", "CNET"],
            "期末资产": rows["balance_sheet", "A90"], "期末负债": rows["balance_sheet", "L90"],
            "期末净资产": rows["balance_sheet", "E90"],
        }
        preceding_balance = expected_balances[start - 1] if start > 1 else opening_cash
        if not (amount["收入"] - amount["费用"] == amount["净收益"]
                and amount["期末现金"] == expected_balances[end]
                and amount["期初现金"] == preceding_balance
                and amount["期初现金"] + amount["现金净变动"] == amount["期末现金"]
                and amount["期末资产"] - amount["期末负债"] == amount["期末净资产"]):
            raise RuntimeError(f"{key} 报告勾稽失败")
        cutoff = date(YEAR, end, calendar.monthrange(YEAR, end)[1])
        for name, code in (("银行理财", WEALTH), ("租房押金", DEPOSIT), ("信用卡负债", CARD)):
            amount[name] = account_balance(session, ledger.id, accounts[code].id, cutoff)
        asset_cost = sum(account_balance(session, ledger.id, accounts[code].id, cutoff)
                         for code in {item[4] for item in DEVICE_PURCHASES})
        depreciation = account_balance(session, ledger.id, accounts["159103"].id, cutoff)
        amount["设备净值"] = asset_cost - abs(depreciation)
        car_cost = account_balance(session, ledger.id, accounts[CAR_COST].id, cutoff)
        car_accum = account_balance(session, ledger.id, accounts[CAR_ACCUM].id, cutoff)
        amount["车辆账面净值"] = car_cost - abs(car_accum)
        amount["车贷未偿本金"] = account_balance(session, ledger.id, accounts[CAR_LOAN].id, cutoff)
        stats = "\n".join(f"| {name} | {money(value)} |" for name, value in amount.items())
        reasons = "\n".join(f"- **{name}** · {reason}" for name, reason in highlights(key, notes))
        plans = "\n".join(f"- {item}" for item in editorial.plans)
        net_delta = rows["income_statement", "N01"] - prior_rows["income_statement", "N01"]
        cash_delta = rows["cash_flow", "CNET"] - prior_rows["cash_flow", "CNET"]
        financial_review = (
            f"净收益较上期{'增加' if net_delta >= 0 else '减少'} {money(abs(net_delta))} 元，"
            f"现金净变动较上期{'改善' if cash_delta >= 0 else '减少'} {money(abs(cash_delta))} 元。"
        )
        docs[f"2025-{key}.md"] = f"""# 林予衡 · 2025 年{label}报告

{PERSONA} 本报告使用合成数据，已从正式过账的模拟账套生成并定稿。

## 期间总结

{storyline}

## 两期对比

本期 {YEAR}-{key}，上期 {prior_period}，金额单位为元。

| 指标 | 本期 | 上期 | 变动 |
| --- | ---: | ---: | ---: |
{comparison_text}

### 主要变动原因

{financial_review}

{reasons}

其余已达重要性门槛的报表行及分录来源见应用归档。

## 本期账面数据

| 指标 | 金额（元） |
| --- | ---: |
{stats}

## 非财务总结

{markdown_life_review(life_review)}

逐月原始记录在[人生台账](http://127.0.0.1:5089/life)中查看。

## 未来计划

{plans}

## 应用内报表

查看 [定稿归档](http://127.0.0.1:5089/reports/archive/{snapshot.id})，或打开[期间利润表](http://127.0.0.1:5089/reports/v2/income-statement?period=2025-{key})下钻到凭证。
"""
        numbers[key] = amount
    for total, members in (("FY", ("Q1", "Q2", "Q3", "Q4")), ("H1", ("Q1", "Q2")), ("H2", ("Q3", "Q4"))):
        for field in ("收入", "费用", "净收益", "现金净变动"):
            if numbers[total][field] != sum(numbers[key][field] for key in members):
                raise RuntimeError(f"{total} 与分季报告不一致：{field}")
    annual = numbers["FY"]
    if not (annual["收入"] == 27_000_000 and annual["期末净资产"] == opening_net + annual["净收益"]
            and annual["银行理财"] == 11_700_000
            and annual["车辆账面净值"] == 9_746_678
            and annual["车贷未偿本金"] == 4_750_000
            and annual["期末负债"] == 4_870_000):
        raise RuntimeError(f"年度独立校验失败：{annual!r}")
    forecast = build_payment_forecast(session, ledger.id, date(YEAR, 12, 31))
    future = [item.amount_minor for month in forecast.months for item in month.items if item.source == "installment"]
    if len(future) != 19 or any(amount != 274_000 for amount in future):
        raise RuntimeError("车辆分期预测应余 19 期，每期 2,740 元")
    table = "\n".join(
        f"| [{PERIODS[key][0]}](2025-{key}.md) | {money(report['收入'])} | {money(report['费用'])} | {money(report['净收益'])} | {money(report['期末现金'])} | {money(report['期末净资产'])} |"
        for key, report in numbers.items()
    )
    docs["README.md"] = f"""# 林予衡 · 2025 个人财务样账

{PERSONA}

2024 年期初净资产 **{money(sum(BASE_OPENING.values()))} 元**，包括存款 178,000 元、理财 62,000 元和租房押金 4,800 元。2025 年期初净资产 **{money(opening_net)} 元**，与 2024 年期末衔接。2025 年税前月薪 20,000 元，模拟实收 16,000 元，12 月另有 30,000 元绩效奖金，模拟实收 24,000 元。人物、雇主、交易和合同均为虚构。

2024 年 7 月购入 136,000 元通勤车，首付 46,000 元，贷款 90,000 元分 36 期，8 月起每月本金 2,500 元、模拟利息 240 元。2025 年底余 19 期，未偿本金 47,500 元。虚构车牌租用支出按实际模拟受益期间摊销。2024 年上半年仍有地铁费，2025 年通勤以开车为主。

2024 年新增 4,800 元手机和 7,200 元电脑。2025 年新增 5,200 元手机、7,800 元笔记本及 2,600 元平板。均按资产卡分别归集与折旧。

[打开 2025 年演示](http://127.0.0.1:5089/?expense_month=2025-12) · [应用报告归档](http://127.0.0.1:5089/reports/archive) · [模拟银行账单 CSV](sample-bank-2025.csv)

| 报告 | 收入 | 费用 | 净收益 | 期末现金 | 期末净资产 |
| --- | ---: | ---: | ---: | ---: | ---: |
{table}

2024 和 2025 共 24 个月的银行流水逐月对账并关账。2024 年末余额完整接入 2025 年期初。季报和半年报按前一等长期间环比，年报与 2024 全年比较。2025 年的健身、学习、社交和职业台账逐月记录；总结写在报告中。

[2024 上期模拟银行账单](sample-bank-2024.csv) · [学习台账时间线](http://127.0.0.1:5089/life/learning?year=2025)
"""
    return docs


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=ROOT / "instance" / "lin-2025-complete.db")
    parser.add_argument("--output", type=Path, default=ROOT / "demo" / "2025")
    args = parser.parse_args()
    db, output = args.db.resolve(), args.output.resolve()
    if not all(path.is_relative_to(ROOT) for path in (db, output)):
        parser.error("生成路径必须在演示副本内")
    if db.exists():
        parser.error("目标数据库已经存在，请用另一个 --db 路径")
    db.parent.mkdir(parents=True, exist_ok=True)
    movements = year_movements()
    previous = prior_movements()
    previous_opening = BASE_OPENING[BANK]
    prior_csv = make_statement(previous, previous_opening, PRIOR_YEAR)
    statement_text = make_statement(movements, previous_opening + sum(item.amount for item in previous), YEAR)
    with TemporaryDirectory(prefix="lin2025-", dir=db.parent) as temporary:
        stage = Path(temporary) / "year.db"
        url = f"sqlite:///{stage.as_posix()}"
        config = Config(str(ROOT / "alembic.ini"))
        config.set_main_option("sqlalchemy.url", url)
        command.upgrade(config, "head")
        app = create_app({"DATABASE_URL": url, "DEEPSEEK_API_KEY": ""})
        try:
            with app.app_context():
                session = get_session()
                ledger, accounts, balances, opening = build_ledger(session, movements, statement_text, previous, previous_opening, prior_csv)
                documents = assemble_reports(session, ledger, accounts, balances, opening)
                session.commit()
        finally:
            app.extensions["db_engine"].dispose()
        stage.rename(db)
    output.mkdir(parents=True, exist_ok=True)
    for name, markdown in documents.items():
        (output / name).write_text(markdown, encoding="utf-8")
    (output / "sample-bank-2025.csv").write_text(statement_text, encoding="utf-8-sig", newline="")
    (output / "sample-bank-2024.csv").write_text(prior_csv, encoding="utf-8-sig", newline="")
    print(f"Built {len(previous)} prior and {len(movements)} current bank movements, 24 closed months and 7 finalized reports.")
    print(f"Database: {db}\nReports: {output}")


if __name__ == "__main__":
    main()

