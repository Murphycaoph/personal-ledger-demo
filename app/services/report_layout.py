"""四张报表的固定行骨架。

行码与 docs/MILESTONE2_REPORTS_DESIGN.md 一致；科目只能映射到 ``basic`` 行，
``aggregate``（汇总）与 ``calculated``（计算）行由报表服务求和/推导。

现金流表的 ``D06`` 是两级行树的例子：一级汇总 + 17 个性质子行，
页面用 ``<details>`` 折叠，展开只影响展示，不改变取数。
"""

from __future__ import annotations

from dataclasses import dataclass

SECTION_LABELS = {
    "balance_sheet": "资产负债表",
    "income_statement": "个人利润表",
    "cash_flow": "现金流量表",
    "net_assets": "净资产变动表",
}

BASIC = "basic"
AGGREGATE = "aggregate"
CALCULATED = "calculated"


@dataclass(frozen=True)
class ReportRow:
    code: str
    label: str
    kind: str = BASIC
    level: int = 1
    parent: str | None = None
    #: 现金流专用：daily / investing / financing
    activity: str | None = None


BALANCE_SHEET: tuple[ReportRow, ...] = (
    ReportRow("A01", "现金及等价物"),
    ReportRow("A02", "金融投资"),
    ReportRow("A03", "应收账款"),
    ReportRow("A04", "预付账款"),
    ReportRow("A05", "押金及保证金"),
    ReportRow("A06", "公积金及养老金"),
    ReportRow("A07", "保险现金价值"),
    ReportRow("A08", "不动产"),
    ReportRow("A09", "交通工具"),
    ReportRow("A10", "电子设备及家居"),
    ReportRow("A11", "长期待摊费用"),
    ReportRow("A12", "经营性投资"),
    ReportRow("A13", "其他资产"),
    ReportRow("A90", "资产合计", AGGREGATE),
    ReportRow("L01", "信用卡应付款"),
    ReportRow("L02", "消费信贷"),
    ReportRow("L03", "短期借款"),
    ReportRow("L04", "应付账款"),
    ReportRow("L05", "应付利息及税费"),
    ReportRow("L06", "住房贷款"),
    ReportRow("L07", "车辆贷款"),
    ReportRow("L08", "其他长期借款"),
    ReportRow("L09", "其他负债"),
    ReportRow("L10", "预收账款"),
    ReportRow("L90", "负债合计", AGGREGATE),
    ReportRow("E01", "初始净资产"),
    ReportRow("E02", "累计估值变动"),
    ReportRow("E03", "直接净资产调整"),
    ReportRow("E04", "以前年度累计收益", CALCULATED),
    ReportRow("E05", "本年未结转净收益", CALCULATED),
    ReportRow("E06", "本年利润（已结转）"),
    ReportRow("E90", "净资产合计", AGGREGATE),
    ReportRow("Z99", "负债及净资产合计", AGGREGATE),
)

INCOME_STATEMENT: tuple[ReportRow, ...] = (
    ReportRow("R01", "工资薪金"),
    ReportRow("R02", "奖金及绩效"),
    ReportRow("R03", "劳务报酬"),
    ReportRow("R04", "个人经营收益"),
    ReportRow("R05", "利息及投资收益"),
    ReportRow("R06", "租金收入"),
    ReportRow("R07", "礼金及转移收入"),
    ReportRow("R08", "其他收入"),
    ReportRow("R90", "收入合计", AGGREGATE),
    ReportRow("X01", "食品及餐饮"),
    ReportRow("X02", "居住费用"),
    ReportRow("X03", "水电燃气及物业"),
    ReportRow("X04", "交通出行"),
    ReportRow("X05", "通信及网络"),
    ReportRow("X06", "服装及日用品"),
    ReportRow("X07", "教育及培训"),
    ReportRow("X08", "软件及数字服务"),
    ReportRow("X09", "书籍及知识服务"),
    ReportRow("X10", "医疗及药品"),
    ReportRow("X11", "体育及健身"),
    ReportRow("X12", "娱乐及游戏"),
    ReportRow("X13", "旅游及休闲"),
    ReportRow("X14", "家庭赡养"),
    ReportRow("X15", "子女养育"),
    ReportRow("X16", "人情往来"),
    ReportRow("X17", "保险费用"),
    ReportRow("X18", "社会保障费用"),
    ReportRow("X19", "利息支出"),
    ReportRow("X20", "手续费"),
    ReportRow("X21", "折旧费用"),
    ReportRow("X22", "资产处置损失"),
    ReportRow("X23", "个人所得税"),
    ReportRow("X24", "其他费用"),
    ReportRow("X90", "费用合计", AGGREGATE),
    ReportRow("N01", "净收益", CALCULATED),
)

CASH_FLOW: tuple[ReportRow, ...] = (
    ReportRow("D01", "工资收款", activity="daily"),
    ReportRow("D02", "经营及劳务收款", activity="daily"),
    ReportRow("D03", "利息及分红收现", activity="daily"),
    ReportRow("D04", "租金收现", activity="daily"),
    ReportRow("D05", "其他收入收现", activity="daily"),
    ReportRow("D06", "生活支出", AGGREGATE, activity="daily"),
    ReportRow("D06-01", "食品及餐饮", activity="daily", level=2, parent="D06"),
    ReportRow("D06-02", "居住费用", activity="daily", level=2, parent="D06"),
    ReportRow("D06-03", "水电燃气及物业", activity="daily", level=2, parent="D06"),
    ReportRow("D06-04", "交通出行", activity="daily", level=2, parent="D06"),
    ReportRow("D06-05", "通信及网络", activity="daily", level=2, parent="D06"),
    ReportRow("D06-06", "服装及日用品", activity="daily", level=2, parent="D06"),
    ReportRow("D06-07", "教育及培训", activity="daily", level=2, parent="D06"),
    ReportRow("D06-08", "软件及数字服务", activity="daily", level=2, parent="D06"),
    ReportRow("D06-09", "书籍及知识服务", activity="daily", level=2, parent="D06"),
    ReportRow("D06-10", "医疗及药品", activity="daily", level=2, parent="D06"),
    ReportRow("D06-11", "体育及健身", activity="daily", level=2, parent="D06"),
    ReportRow("D06-12", "娱乐及游戏", activity="daily", level=2, parent="D06"),
    ReportRow("D06-13", "旅游及休闲", activity="daily", level=2, parent="D06"),
    ReportRow("D06-14", "家庭赡养", activity="daily", level=2, parent="D06"),
    ReportRow("D06-15", "子女养育", activity="daily", level=2, parent="D06"),
    ReportRow("D06-16", "人情往来", activity="daily", level=2, parent="D06"),
    ReportRow("D06-17", "其他费用", activity="daily", level=2, parent="D06"),
    ReportRow("D07", "手续费", activity="daily"),
    ReportRow("D08", "税费", activity="daily"),
    ReportRow("D09", "保险费", activity="daily"),
    ReportRow("D10", "其他日常支出", activity="daily"),
    ReportRow("I01", "投资买入", activity="investing"),
    ReportRow("I02", "投资卖出", activity="investing"),
    ReportRow("I03", "定期存款存入", activity="investing"),
    ReportRow("I04", "定期存款支取", activity="investing"),
    ReportRow("I05", "购置设备及不动产", activity="investing"),
    ReportRow("I06", "处置资产", activity="investing"),
    ReportRow("F01", "借入", activity="financing"),
    ReportRow("F02", "还本", activity="financing"),
    ReportRow("F03", "利息支出", activity="financing"),
    ReportRow("F04", "其他筹资", activity="financing"),
    ReportRow("DAILY", "日常活动净额", AGGREGATE, activity="daily"),
    ReportRow("INVEST", "投资活动净额", AGGREGATE, activity="investing"),
    ReportRow("FINANCE", "筹资活动净额", AGGREGATE, activity="financing"),
    ReportRow("UNCLS", "待分类净额", CALCULATED),
    ReportRow("CNET", "现金净变动", CALCULATED),
    ReportRow("COPEN", "期初现金", CALCULATED),
    ReportRow("CCLOSE", "期末现金", CALCULATED),
)

NET_ASSETS: tuple[ReportRow, ...] = (
    ReportRow("N01", "期初净资产"),
    ReportRow("N02", "本年净收益"),
    ReportRow("N03", "估值调整"),
    ReportRow("N04", "直接净资产调整"),
    ReportRow("N05", "期末净资产", CALCULATED),
)

LAYOUTS: dict[str, tuple[ReportRow, ...]] = {
    "balance_sheet": BALANCE_SHEET,
    "income_statement": INCOME_STATEMENT,
    "cash_flow": CASH_FLOW,
    "net_assets": NET_ASSETS,
}


def rows_for(section: str) -> tuple[ReportRow, ...]:
    try:
        return LAYOUTS[section]
    except KeyError as exc:
        raise KeyError(f"未知报表：{section}") from exc


def row_def(section: str, code: str) -> ReportRow | None:
    for row in rows_for(section):
        if row.code == code:
            return row
    return None


def basic_codes(section: str) -> set[str]:
    return {row.code for row in rows_for(section) if row.kind == BASIC}


def children_of(section: str, code: str) -> tuple[ReportRow, ...]:
    return tuple(row for row in rows_for(section) if row.parent == code)
