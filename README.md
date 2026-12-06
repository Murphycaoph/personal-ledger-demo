# Personal Ledger · 合成季度演示

本地运行的个人账簿，把人生台账、报告和自然语言提案放在同一个合成季度里。应用代码来自冻结版本 `v6-ops-2026-12-05.1`（`f719a64`）。示例中的姓名、合同、交易、凭证和金额均为合成内容。

## 从哪里看

1. **[2026 Q1 模拟报告](demo/Q1-2026.md)** 展示净收益和现金变化如何勾稽。
2. **`/life/learning`** 查看学习与资格时间线，培训事项链接到 2 月的费用凭证，取得证书有单独的非财务记录。
3. **`/ledgers/rent`** 查看半年房租合同、1 月付款和逐月摊销。
4. **`/ledgers`** 查看设备卡片及折旧。**`/reports/archive/1`** 查看定稿报告，**`/reports/v2/income-statement?period=2026-Q1`** 查看可下钻的季度利润表。
5. **`agent ai-show --proposal 1`** 查看已确认的自然语言工资提案及凭证结果。演示采用离线解析。

## 在独立目录复现

在该副本根目录运行。使用 Python 3.14。

```powershell
python -m venv .venv
.\.venv\Scripts\python -m pip install -e .
.\.venv\Scripts\python scripts/build_demo.py
$env:PERSONAL_LEDGER_DATABASE_URL = "sqlite:///" + ((Join-Path (Get-Location) 'instance/personal_ledger.db') -replace '\\', '/')
.\.venv\Scripts\python -m flask --app app run --host 127.0.0.1 --port 5088
```

脚本要求新数据库路径。已生成过演示账套时，可以直接启动，或用 `--db instance/second-demo.db --output demo/second-demo` 在同一副本里独立重建。生成过程从空库迁移开始，通过现有服务导入 [模拟银行 CSV](demo/sample-bank-2026-q1.csv)、复核和过账、按月对账关账，最后定稿季度报告，并校验关键金额。演示数据全部可以重建，数据库位于 Git 忽略目录。



## 2025 全年演示 · 林予衡

[人设与七份报告](demo/2025/README.md) · [年度报告](demo/2025/2025-FY.md)

```powershell
.\.venv\Scripts\python scripts/build_demo_2025.py
$env:PERSONAL_LEDGER_DATABASE_URL = "sqlite:///" + ((Join-Path (Get-Location) 'instance/lin-2025-complete.db') -replace '\\', '/')
.\.venv\Scripts\python -m flask --app app run --host 127.0.0.1 --port 5089
```

脚本从空库生成一套完整的年度示例，包含 2024–2025 共 24 个月关账和 7 份带上期的定稿报告。如果年度数据库已存在，可省略生成命令直接启动。若需要验证可复现性，可另传 `--db instance/lin-2025-rebuild.db --output demo/2025-rebuild`。

