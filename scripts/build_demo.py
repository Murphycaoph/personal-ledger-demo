"""Build a standalone, fictional Q1 demonstration using the ledger services."""

from __future__ import annotations

import argparse
import calendar
import csv
import io
import sys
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
from app.models import Account, EventVoucher, RawTransaction, Voucher
from app.services import ai_entry
from app.services.bank import post_event_drafts
from app.services.cashflow import AllocationPart, allocate
from app.services.closing import close_month
from app.services.contracts import create_rent_contract
from app.services.counterparty import post_purchase, settle_payable
from app.services.dimensions import create_dimension_item
from app.services.drafts import link_source, post_draft
from app.services.generation import generate_month
from app.services.imports import import_file
from app.services.ledgers import create_asset
from app.services.life import add_life_record, create_life_ledger
from app.services.parsers import BANK_COLUMNS
from app.services.payment_forecast import build_payment_forecast
from app.services.personal_report import build_report_snapshot, finalize_report, report_sections
from app.services.posting import EntryDraft, post_voucher
from app.services.reconciliation import reconcile_period
from app.services.rent import accrue_month, match_rent_payment
from app.services.seed import seed_ledger

YEAR = 2026
BANK = "1002010101"
SESSION = "synthetic-demo-q1"
CASH_MOVEMENTS = (
    ("salary-1", date(YEAR, 1, 1), 1_100_000, "样例雇主", "工资"),
    ("rent-1", date(YEAR, 1, 1), -720_000, "样例出租方", "预付半年房租"),
    ("asset-1", date(YEAR, 1, 8), -300_000, "样例设备店", "购置演示笔记本"),
    ("salary-2", date(YEAR, 2, 5), 500_000, "样例雇主", "工资"),
    ("salary-3", date(YEAR, 3, 5), 800_000, "样例雇主", "工资"),
    ("course-pay", date(YEAR, 3, 12), -60_000, "样例培训方", "培训款结算"),
)
MONTHLY_BALANCES = ((0, 80_000), (80_000, 580_000), (580_000, 1_320_000))


def yuan(minor: int) -> str:
    sign = "-" if minor < 0 else ""
    whole, fractional = divmod(abs(minor), 100)
    return f"{sign}{whole:,}.{fractional:02d}"


def csv_contents() -> str:
    output = io.StringIO(newline="")
    writer = csv.writer(output)
    writer.writerow(BANK_COLUMNS)
    balance = 0
    for reference, when, amount, party, memo in CASH_MOVEMENTS:
        balance += amount
        writer.writerow([
            when.isoformat(), "", "转账", party, memo,
            yuan(amount) if amount > 0 else "",
            yuan(-amount) if amount < 0 else "",
            yuan(balance), f"DEMO-{reference}",
        ])
    return output.getvalue()


def bank_line(voucher: Voucher, bank_account_id: int):
    return next(line for line in voucher.entries if line.account_id == bank_account_id)


def post_rent_event(session, event_id: int) -> Voucher:
    return post_event_drafts(
        session, [event_id], actor="演示用户", session_ref=SESSION, text="确认模拟房租",
    )[0]


def build_quarter(session, contents: str):
    ledger = seed_ledger(session, name=DEFAULT_LEDGER_NAME, opening_date=date(YEAR, 1, 1)).ledger
    ledger.depreciation_policy_start_date = date(YEAR, 1, 1)
    accounts = {a.code: a for a in session.scalars(select(Account).where(Account.ledger_id == ledger.id))}
    bank = accounts[BANK]
    bank.name = "[示例]工资储蓄卡"
    bank.is_active = True
    bank.reconcile_required = True
    for code in ("15030101", "159103", "680103", "62010102", "22010303", "12020301", "61020101"):
        accounts[code].is_active = True
    session.flush()
    import_file(
        session, ledger.id, bank.id, source_kind="bank",
        file_name="sample-bank-2026-q1.csv", data=contents.encode("utf-8-sig"),
    )
    raws = {r.external_id: r for r in session.scalars(select(RawTransaction).where(RawTransaction.ledger_id == ledger.id))}
    rental = create_rent_contract(
        session, ledger.id, title="合成租约 · 半年预付", property_address="虚构样例街 1 号",
        monthly_rent_minor=120_000, payment_cycle="semi_annual", due_day=1,
        start_date=date(YEAR, 1, 1), end_date=date(YEAR, 6, 30),
    )
    asset = create_asset(
        session, ledger.id, code="DEMO-FA-0001", name="演示笔记本",
        cost_account_code="15030101", accum_depreciation_account_code="159103",
        depreciation_expense_account_code="680103", acquired_date=date(YEAR, 1, 8),
        in_service_date=date(YEAR, 1, 8), useful_life_months=12,
    )
    supplier = create_dimension_item(session, ledger.id, type_code="supplier", name="样例培训方")
    life = create_life_ledger(session, ledger.id, domain="learning", name="学习与资格")
    course = None
    example_proposal_id = None
    for month, (opening, ending) in enumerate(MONTHLY_BALANCES, start=1):
        raw_salary = raws[f"DEMO-salary-{month}"]
        proposal = ai_entry.propose(
            session, ledger.id, source_kind="text",
            source_text=f"2026 年 {month} 月 {raw_salary.transaction_date.day} 日工资到账 {raw_salary.signed_minor // 100} 元到工资卡",
            default_date=raw_salary.transaction_date, request_key=f"demo-salary-{month}",
        )
        ai_entry.confirm_proposal(session, proposal.id, session_ref=SESSION, confirmation_text="确认模拟工资")
        result = ai_entry.post_proposal(session, proposal.id)
        salary = session.get(Voucher, result["voucher_ids"][0])
        salary_line = bank_line(salary, bank.id)
        link_source(session, salary_line.id, raw_salary.id)
        allocate(session, salary_line.id, [AllocationPart("D01", raw_salary.signed_minor)])
        if month == 1:
            example_proposal_id = proposal.id
            draft = match_rent_payment(
                session, raws["DEMO-rent-1"].id, rental.id,
                [plan.id for plan in rental.schedules if plan.kind == "rent"],
            )
            event_id = session.scalar(select(EventVoucher.event_id).where(EventVoucher.voucher_id == draft.id))
            rent_voucher = post_rent_event(session, event_id)
            allocate(session, bank_line(rent_voucher, bank.id).id, [AllocationPart("D06-02", -720_000)])
            asset_voucher = post_voucher(
                session, ledger.id, kind="normal", posting_date=date(YEAR, 1, 8),
                entries=[
                    EntryDraft(accounts["15030101"].id, debit_minor=300_000, object_code=asset.code),
                    EntryDraft(bank.id, credit_minor=300_000),
                ],
                description="购置演示笔记本",
            )
            asset_bank_line = bank_line(asset_voucher, bank.id)
            link_source(session, asset_bank_line.id, raws["DEMO-asset-1"].id)
            allocate(session, asset_bank_line.id, [AllocationPart("I05", -300_000)])
        elif month == 2:
            purchase = post_purchase(
                session, ledger.id, posting_date=date(YEAR, 2, 16),
                counterparty_item_id=supplier.id, payable_account_id=accounts["22010303"].id,
                expense_entries=[EntryDraft(accounts["62010102"].id, debit_minor=60_000)],
                item_label="完成合成资格培训", period_label="2026-02",
            )
            course = purchase.confirmation
            add_life_record(
                session, ledger.id, life.id, occurred_on=date(YEAR, 2, 16),
                title="完成合成资格培训", category="学习", amount_minor=60_000,
                linked_voucher_id=course.id, narrative="2 月确认费用，3 月付款。", privacy="shareable",
            )
        else:
            confirmation = next(entry for entry in course.entries if entry.account_id == accounts["22010303"].id)
            result = settle_payable(
                session, ledger.id, confirmation_entry_id=confirmation.id,
                settle_account_id=bank.id, posting_date=date(YEAR, 3, 12),
                amount_minor=60_000, raw_transaction_id=raws["DEMO-course-pay"].id,
            )
            allocate(session, bank_line(result.settlement, bank.id).id, [AllocationPart("D06-07", -60_000)])
            add_life_record(
                session, ledger.id, life.id, occurred_on=date(YEAR, 3, 19),
                title="取得演示资格证书", category="资格", narrative="纯事项，不产生会计凭证。",
                privacy="shareable",
            )
        for item in accrue_month(session, ledger.id, YEAR, month):
            if not item["skipped"]:
                post_rent_event(session, item["event"].id)
        for run in generate_month(session, ledger.id, YEAR, month):
            if run.status == "draft":
                post_draft(session, run.voucher_id)
        end = date(YEAR, month, calendar.monthrange(YEAR, month)[1])
        reconciliation = reconcile_period(
            session, ledger.id, bank.id, date(YEAR, month, 1), end, ending,
            statement_opening_minor=opening,
        )
        if reconciliation.status != "matched":
            raise RuntimeError(f"模拟对账未对平：{reconciliation.note}")
        close_month(session, ledger.id, YEAR, month)

    report = build_report_snapshot(session, ledger.id, "2026-Q1")
    finalize_report(session, ledger.id, report.id)
    sections = report_sections(report)
    rows = {
        (statement["section"], row["code"]): row["current_minor"]
        for statement in sections[0]["statements"] for row in statement["rows"]
    }
    expected = {
        ("income_statement", "R90"): 2_400_000,
        ("income_statement", "X90"): 470_000,
        ("income_statement", "N01"): 1_930_000,
        ("cash_flow", "CCLOSE"): 1_320_000,
        ("balance_sheet", "A04"): 360_000,
        ("balance_sheet", "E90"): 1_930_000,
        ("balance_sheet", "L90"): 0,
    }
    observed = {key: rows[key] for key in expected}
    if observed != expected:
        raise RuntimeError(f"季度金额不勾稽：{observed!r}")
    asset_net = 300_000 - sum(
        line.credit_minor - line.debit_minor
        for voucher in session.scalars(select(Voucher).where(Voucher.ledger_id == ledger.id, Voucher.status == "posted"))
        for line in voucher.entries if line.account_id == accounts["159103"].id
    )
    if asset_net != 250_000:
        raise RuntimeError("设备净值与预期不一致")
    forecast = build_payment_forecast(session, ledger.id, date(YEAR, 3, 31))
    if any(item.source_id == rental.id and item.source == "rent" for month in forecast.months for item in month.items):
        raise RuntimeError("房租已付，付款预测不应重复列示")
    return report.id, example_proposal_id, observed, asset_net


def render_summary(report_id, proposal_id, amounts, asset_net) -> str:
    return f"""# Personal Ledger · 2026 年第一季度

全套合同、人物和交易均为虚构。数字来自已关账的合成样账和已定稿报告。

| 指标 | 人民币元 |
| --- | ---: |
| 收入 | {yuan(amounts[("income_statement", "R90")])} |
| 费用 | {yuan(amounts[("income_statement", "X90")])} |
| 净收益 | {yuan(amounts[("income_statement", "N01")])} |
| 期末现金 | {yuan(amounts[("cash_flow", "CCLOSE")])} |
| 待摊房租 | {yuan(amounts[("balance_sheet", "A04")])} |
| 设备净值 | {yuan(asset_net)} |
| 期末负债 | {yuan(amounts[("balance_sheet", "L90")])} |
| 期末净资产 | {yuan(amounts[("balance_sheet", "E90")])} |

- **居住** · 1 月实付房租 7,200 元，1–3 月确认费用 3,600 元，4–6 月待摊 3,600 元。既有租约已付清，未来付款不重复计入。
- **设备** · 1 月支付 3,000 元购入笔记本，2–3 月折旧共 500 元。
- **学习与资格** · 2 月确认培训费用 600 元，3 月付款。取得证书是一项无凭证的人生记录。
- **核对** · 13,200 元现金 + 3,600 元待摊 + 2,500 元设备净值 = 19,300 元净资产。季度收入减费用同为 19,300 元。

应用内定稿报告为 `/reports/archive/{report_id}`。离线自然语言工资提案编号为 `{proposal_id}`，可通过 `flask --app app agent ai-show --proposal {proposal_id}` 查询。
"""


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=ROOT / "instance" / "personal_ledger.db")
    parser.add_argument("--output", type=Path, default=ROOT / "demo")
    args = parser.parse_args()
    db = args.db.resolve()
    output = args.output.resolve()
    for path in (db, output):
        if not path.is_relative_to(ROOT):
            parser.error("数据库和报告目录必须位于演示副本内")
    if db.exists():
        parser.error("目标数据库已经存在，请使用另一个 --db 路径")
    db.parent.mkdir(parents=True, exist_ok=True)
    contents = csv_contents()
    with TemporaryDirectory(prefix="ledger-demo-", dir=db.parent) as temporary:
        staging = Path(temporary) / "quarter.db"
        url = f"sqlite:///{staging.as_posix()}"
        config = Config(str(ROOT / "alembic.ini"))
        config.set_main_option("script_location", str(ROOT / "migrations"))
        config.set_main_option("sqlalchemy.url", url)
        command.upgrade(config, "head")
        app = create_app({"DATABASE_URL": url, "DEEPSEEK_API_KEY": ""})
        try:
            with app.app_context():
                session = get_session()
                summary = render_summary(*build_quarter(session, contents))
                session.commit()
        finally:
            app.extensions["db_engine"].dispose()
        staging.rename(db)
    output.mkdir(parents=True, exist_ok=True)
    (output / "sample-bank-2026-q1.csv").write_text(contents, encoding="utf-8-sig", newline="")
    (output / "Q1-2026.md").write_text(summary, encoding="utf-8")
    print(f"Demo database: {db}\nQuarterly report: {output / 'Q1-2026.md'}")


if __name__ == "__main__":
    main()

