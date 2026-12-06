# 用自己的 AI 助手记一笔账

用 Codex 打开克隆后的项目目录，或者使用能够在本机调用命令的其他助手。助手通过 Personal Ledger 的 CLI 创建和查询提案，你核对后，它再调用账套命令完成过账。模型及终端权限由你在自己的 AI 工具中配置。下面的命令也可以在终端独立执行，演练使用账套内置的离线规则。

## 1. 生成独立的演练账套

以下命令在仓库根目录的 PowerShell 7 中执行。如果还没安装项目，先完成 [本地运行的安装步骤](../README.md#本地运行) 中创建虚拟环境和安装依赖的部分。

```powershell
$py = '.\.venv\Scripts\python.exe'
$sandbox = 'instance/ai-sandbox-' + [guid]::NewGuid().ToString('N')
& $py scripts/build_demo_2025.py --db "$sandbox/ledger.db" --output "$sandbox/reports"
if ($LASTEXITCODE -ne 0) { throw '生成演练账套失败' }

$env:PYTHONUTF8 = '1'
[Console]::OutputEncoding = [Text.UTF8Encoding]::new()
$env:PERSONAL_LEDGER_DATABASE_URL = 'sqlite:///' + ((Join-Path (Get-Location) "$sandbox/ledger.db") -replace '\\', '/')
$env:PERSONAL_LEDGER_DEEPSEEK_API_KEY = ''
$ledger = '人生台账 · 合成样账'
$env:PERSONAL_LEDGER_DATABASE_URL
```

生成脚本把数据库和报告写到 `instance/ai-sandbox-…`。如果 AI 助手使用单独的终端，把输出的数据库地址设置到它的 `PERSONAL_LEDGER_DATABASE_URL`，并在该终端内也把 `PERSONAL_LEDGER_DEEPSEEK_API_KEY` 设为空字符串。局部环境变量仅对当前终端及其启动的进程生效。

模拟账套的 2024—2025 年已经关账，所以选 2026 年 1 月演练一笔新的工资。这个例子只演示自然语言录入，不需要提前导入银行流水。

## 2. 请助手创建提案

可以把这句话发给自己的助手，并附上刚输出的演练库地址。

> 请在这份独立的合成账套里，为「2026 年 1 月 5 日工资到账 16000 元到工资卡」创建提案。把日期、金额和会计科目给我核对，等我确认后再过账。

助手可以执行以下命令。手动演练时，按顺序运行各节命令，保留当前 PowerShell 会话里的变量。

```powershell
$proposal = & $py -m flask --app app agent ai-propose --ledger $ledger `
    --text '2026 年 1 月 5 日工资到账 16000 元到工资卡' `
    --request-key ai-sandbox-salary-2026-01-05 | ConvertFrom-Json
$id = $proposal.proposal_id
& $py -m flask --app app agent ai-show --ledger $ledger --proposal $id
```

核对状态为 `proposed`，日期为 2026-01-05，金额为 `1600000` 分，收入科目为 `60010101 基本工资`，收款科目为 `1002010101 [示例]工资储蓄卡`。先检查 `missing_fields`。如果提案缺少收款科目，在用户核对后可以补齐，再用 `ai-show` 查看修改结果。

```powershell
& $py -m flask --app app agent ai-update --ledger $ledger --proposal $id `
    --patch '{"settle_account_code":"1002010101"}'
```

## 3. 本人确认后过账

确认提案内容后，你可以回复「确认这笔模拟工资按上述提案入账」。助手应传入你的确认原话和实际会话引用。下面的 `local-ai-sandbox` 是手动演练用的引用。

```powershell
& $py -m flask --app app agent ai-confirm --ledger $ledger --proposal $id `
    --session-ref local-ai-sandbox --text '确认这笔模拟工资按上述提案入账'
if ($LASTEXITCODE -ne 0) { throw '确认失败，请先查询当前提案状态' }

$posted = & $py -m flask --app app agent ai-post --ledger $ledger --proposal $id | ConvertFrom-Json
if ($LASTEXITCODE -ne 0) { throw '过账失败，请用 ai-show 检查原提案' }
$posted | ConvertTo-Json -Depth 5
```

成功时，返回状态 `posted`、凭证号 `voucher_numbers`、凭证 ID `voucher_ids`、记账期间和金额。再次运行同一份演练库中的同一业务时，先查原提案的状态和凭证。新业务应使用新的请求键。

## 4. 打开凭证核对

在同一终端启动网页。这里使用 5090 端口，便于和 README 中 5089 端口上的展览账套同时运行。

```powershell
"http://127.0.0.1:5090/vouchers/$($posted.voucher_ids[0])"
& $py -m flask --app app run --host 127.0.0.1 --port 5090
```

打开命令打印的地址，核对凭证号，以及借记工资储蓄卡 16,000 元、贷记基本工资 16,000 元。这张凭证位于演练库的 2026 年 1 月，已定稿的 2025 年度报告可按原期间查看。
