"""界面用的中文标签。

模板通过 ``app.web.init_app`` 注册成 Jinja 全局变量，视图与模板共用一份，
避免同一个枚举在多个模板里各写一套中文。
"""

from __future__ import annotations

VOUCHER_KIND_LABELS = {
    "normal": "普通",
    "opening": "期初",
    "opening_correction": "期初更正",
    "reversal": "冲销",
}

PERIOD_STATUS_LABELS = {
    "open": "开放",
    "closed": "已关账",
}

ACCOUNT_TYPE_LABELS = {
    "asset": "资产",
    "liability": "负债",
    "equity": "净资产",
    "income": "收入",
    "expense": "费用",
}

OBJECT_TYPE_LABELS = {
    "asset": "资产",
    "loan": "债务",
}

#: 台账卡片类型（按子表判定，见 services.ledgers.ledger_kind）
LEDGER_KIND_LABELS = {
    "asset": "资产卡",
    "loan": "债务卡",
    "prepaid": "预付/待摊",
    "receivable": "应收/应付",
}

#: 台账对象的科目用途
PURPOSE_LABELS = {
    "cost": "原值",
    "accum_depreciation": "累计折旧",
    "depreciation_expense": "折旧费用",
    "prepaid": "预付/待摊",
    "amortization_expense": "摊销费用",
    "principal": "本金",
    "interest": "利息",
    "interest_payable": "应付利息",
    "receivable": "应收",
    "payable": "应付",
    "settlement": "结算",
}

REPAYMENT_MODE_LABELS = {
    "equal_installment": "等额本息",
    "equal_principal": "等额本金",
    "interest_only": "先息后本",
    "manual": "手工",
}

DIRECTION_LABELS = {
    "receivable": "应收",
    "payable": "应付",
}

#: 分期计划状态（由有效付款分配推导）
INSTALLMENT_STATUS_LABELS = {
    "active": "还款中",
    "paid_off": "已结清",
    "void": "已作废",
}

GENERATION_RULE_LABELS = {
    "depreciation": "折旧",
    "amortization": "摊销",
    "loan_interest": "借款利息",
    "installment": "分期",
}

GENERATION_STATUS_LABELS = {
    "draft": "草稿",
    "posted": "已过账",
    "skipped": "跳过",
    "failed": "失败",
    "reversed": "已冲销",
}

IMPORT_SOURCE_LABELS = {
    "bank": "银行",
    "credit": "信用卡",
}

IMPORT_STATUS_LABELS = {
    "parsed": "已解析",
    "pending_review": "待复核",
    "posted": "已过账",
    "failed": "解析失败",
    "duplicate": "重复文件",
}

RAW_STATUS_LABELS = {
    "new": "待处理",
    "review": "待复核",
    "matched": "已匹配",
    "posted": "已过账",
    "ignored": "已忽略",
    "duplicate": "重复",
    "error": "错误",
}

RECONCILIATION_STATUS_LABELS = {
    "matched": "一致",
    "variance": "有差异",
}
