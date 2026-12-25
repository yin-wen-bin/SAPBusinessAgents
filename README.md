# SAP Business Agents

[中文](#中文) · [English](#english)

## 中文

### 产品用途与适用用户

本说明面向当前 `main` 源码。查询、Agent 管理和工作流在 Windows 本地服务中运行；[在线中文目录](https://yin-wen-bin.github.io/SAPBusinessAgents/zh/)仅供浏览，不连接你的 SAP，也不保存运行记录。[MIT 许可证](LICENSE) · [第三方资料署名](data/catalog-seed/NOTICE.md)。

[**v0.2.0 Preview 更新日志**](docs/releases/v0.2.0.md) · [升级与回退](docs/startup-and-activation.md) · [v0.1.0 历史说明](docs/releases/v0.1.0.md)

新版支持在工作助手侧栏跟进任务、核对实际保存结果，在模型选择旁查看兼容性和账号状态，以及在工作流中连接邮箱、提取采购订单号并逐封确认发送。

SAP Business Agents 帮助财务、采购、销售、生产及业务支持人员，查询 SAP 业务状态、核对证据并形成可追踪的处理建议。固定 Agent 按已审核规则执行；自然语言功能负责理解和编排，平台管理的 SAP 调用仍接受只读与证据检查。SDK 原生命令的权限边界见下方安全说明。

SAP 访问限于 OData GET 或已批准的语义只读 ADT 查询。查询、催收建议和清账核对都不代表已经完成付款、催收或 SAP 过账。邮件发送是独立外部动作，必须逐次确认。

> 安全边界：启用 Codex `full_access` 或 WorkBuddy 可信本地模式的操作，可按服务 Windows 账户的权限执行命令、访问文件和网络。工作副本不是操作系统沙盒，平台对注册 SAP 工具的只读限制也不能约束 SDK 原生命令的所有访问。本地运行不等于模型离线运行。请保持服务仅监听本机地址，并将外部文档和网页内容视为不可信数据。详见[安全说明](SECURITY.md)。

### 按任务选择入口

| 你想做什么 | 选择哪个入口 | 是否需要 Agent Runtime |
|---|---|---|
| 重复检查应收、采购、库存或生产状态 | 按模块选择固定 Agent | 不需要；仍须验收与连接可用 |
| 临时提出没有固定入口的问题 | 自由查询 | 需要 |
| 把多个固定 Agent 串成流程 | 我的工作流 | 自然语言编写需要；确定性执行不需要 |
| 根据岗位职责寻找现有能力 | 岗位匹配助理 | 需要；不访问 SAP |
| 创建、修改、验证或停用固定 Agent | Agent 管理 | 对话编写、AI 查样及正式验收需要；手工编辑和静态检查不需要 |
| 配置工作流邮件连接 | 插件 | 需要可用的 Runtime App 或 HTTP MCP 连接；邮件发送须逐次确认 |

精选入口：[应收催收](agents/FI/ar-collection/README.md) · [银行来款核对](agents/FI/ar-cash-application/README.md) · [批量采购到付款](agents/MM/procure-to-pay-status/README.md) · [生产订单成本差异](agents/CO/product-cost-variance/README.md) · [MRP需求覆盖](agents/PP/demand-forecast-planning/README.md) · [新增销售需求模拟](agents/SD/new-sales-demand-coverage/README.md)。

### 首次安装与启动

准备 Git、Python（最低 **3.11**，推荐 **3.13**）和 Node.js **22.19.0 或以上**。以下命令仅用于全新安装，检出 `v0.2.0` 标签并从该版本创建本地 `main`。Agent 发布需要干净的本地 `main`；仅解压源码 ZIP 不具备这个条件。已有部署请走[显式更新流程](docs/startup-and-activation.md)，不要在活跃的 Python 环境中原地升级依赖。

在 PowerShell 中：

```powershell
git clone --branch v0.2.0 https://github.com/yin-wen-bin/SAPBusinessAgents.git
cd SAPBusinessAgents
git switch -c main
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install --upgrade pip setuptools
.\.venv\Scripts\python.exe -m pip install -c constraints-bootstrap.txt -e ".[dev]"
cd site
npm ci
cd ..
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
```

实际读取 SAP 前，编辑本地 `.env`，配置只读 OData 连接的 `SAP_BASE_URL`、`SAP_USERNAME`、`SAP_PASSWORD` 和 `SAP_CLIENT`。不要提交凭据，也不要把密码写入问题文本。

在仓库根目录双击或运行：

```powershell
.\start-sap-business-agents.cmd
```

- **全新安装首次启动**：依赖已安装且没有部署历史时，初始化本机 Python 绑定、冻结 API 源码、构建前台并登记激活版本。不需要复制其他机器的 `.local-data`；启动不安装依赖、不访问 SAP、不调用模型。
- **日常启动和重启**：普通启动只打开或补启已激活的服务；`restart-sap-business-agents.cmd` 只重启该版本。两者都不会应用工作区修改。旧记录损坏、归属不明或切换未完成时，按[启动与激活指南](docs/startup-and-activation.md)处理，不要清空本地状态重新初始化。

打开[本地中文主页](http://127.0.0.1:4321/zh/)；本地 API 默认监听 `127.0.0.1:8765`。端口、安装细节和常见故障见[首次使用指南](docs/getting-started.md)。本地页面可打开不代表 SAP、账号认证或业务验收已通过。

#### 安装平台批准的 SAPSkillhub Skill

只运行内置 OData 功能时可以跳过本段。若希望本机识别当前全部已批准 Skill，在 **SAPBusinessAgents 仓库根目录**继续执行；SAPSkillhub 会放在仓库外的同级目录，不要将其复制进本站仓库：

```powershell
git clone --no-checkout https://github.com/yin-wen-bin/SAPSkillhub.git ..\SAPSkillhub
git -C ..\SAPSkillhub config core.autocrlf true
git -C ..\SAPSkillhub checkout --detach 6d6963749796bce7369a3b08420328c6addef01d
(Resolve-Path ..\SAPSkillhub).Path
```

此固定提交的两个 FI Skill 使用混合换行，Windows 全新检出会让批准摘要不匹配。在**刚克隆、无本地修改**的 SAPSkillhub 副本上执行以下纯格式准备；命令先核对提交与工作区，最后检查 Git 语义内容没有变化。不要在已有修改的副本上执行：

```powershell
$skillhubRoot = (Resolve-Path ..\SAPSkillhub).Path
if ((git -C $skillhubRoot rev-parse HEAD) -ne '6d6963749796bce7369a3b08420328c6addef01d') { throw 'Wrong SAPSkillhub commit' }
if (@(git -C $skillhubRoot status --porcelain --untracked-files=no).Count) { throw 'SAPSkillhub has local changes' }
$utf8 = New-Object System.Text.UTF8Encoding($false)
$lfFiles = @(git -C $skillhubRoot ls-files -- 'skills/FI/sap-bank-receipt-evidence') + @(
  'skills/FI/sap-ar-dunning-history-evidence/README.en.md',
  'skills/FI/sap-ar-dunning-history-evidence/README.zh-CN.md',
  'skills/FI/sap-ar-dunning-history-evidence/references/public-output.schema.json',
  'skills/FI/sap-ar-dunning-history-evidence/references/restricted-row.schema.json'
)
foreach ($relative in $lfFiles) {
  $path = Join-Path $skillhubRoot $relative
  $value = [IO.File]::ReadAllText($path, $utf8).Replace("`r`n", "`n")
  [IO.File]::WriteAllText($path, $value, $utf8)
}
$manifestPath = Join-Path $skillhubRoot 'skills/FI/sap-ar-dunning-history-evidence/manifest.json'
$manifest = [IO.File]::ReadAllText($manifestPath, $utf8).Replace("`r`n", "`n").Replace("`n", "`r`n")
foreach ($field in @('output_schema', 'public_output_schema', 'restricted_row_schema')) {
  $pattern = '(?m)^([^\r\n]*"' + $field + '"[^\r\n]*)\r\n'
  if ([regex]::Matches($manifest, $pattern).Count -ne 1) { throw "Missing manifest field: $field" }
  $manifest = [regex]::Replace($manifest, $pattern, ('$1' + "`n"))
}
[IO.File]::WriteAllText($manifestPath, $manifest, $utf8)
git -c core.safecrlf=false -C $skillhubRoot diff --quiet -- skills/FI/sap-ar-dunning-history-evidence skills/FI/sap-bank-receipt-evidence
if ($LASTEXITCODE) { throw 'Unexpected Skillhub content change' }
git -c core.safecrlf=false -C $skillhubRoot add -u -- skills/FI/sap-ar-dunning-history-evidence skills/FI/sap-bank-receipt-evidence
if ($LASTEXITCODE) { throw 'Could not refresh Skillhub index' }
if (@(git -C $skillhubRoot status --porcelain --untracked-files=no).Count) { throw 'Skillhub checkout is not clean' }
```

这一步只还原批准快照所需的换行字节，不访问 SAP、不放宽批准规则。将上面输出的**绝对路径**填入 SAPBusinessAgents 的 `.env`，例如 `SAPSKILLHUB_ROOT=C:/work/SAPSkillhub`；使用自己的实际路径，不保留示例值或空值。Skill 由 SAPBusinessAgents 的 Python 虚拟环境启动；平台已依赖 `requests==2.34.2`，无需另装 SAPSkillhub 网站的 Node 依赖，也无需逐个安装到 Codex App。

平台当前批准以下 5 个 Skill；配置细节以固定提交中的 Skill 文档为准：

| Skill | 用途与配置说明 |
|---|---|
| [`sap-adt-table-export`](https://github.com/yin-wen-bin/SAPSkillhub/blob/6d6963749796bce7369a3b08420328c6addef01d/skills/Common/sap-adt-table-export/README.zh-CN.md) | 在明确证据缺口下读取有界 ADT 表/CDS 证据；需 Skill 自有连接配置和仓库外的默认 Profile。 |
| [`sap-ar-dunning-history-evidence`](https://github.com/yin-wen-bin/SAPSkillhub/blob/6d6963749796bce7369a3b08420328c6addef01d/skills/FI/sap-ar-dunning-history-evidence/README.zh-CN.md) | 读取已执行的历史催收事件；需目标系统认可的固定来源 Profile。 |
| [`sap-bank-receipt-evidence`](https://github.com/yin-wen-bin/SAPSkillhub/blob/6d6963749796bce7369a3b08420328c6addef01d/skills/FI/sap-bank-receipt-evidence/README.zh-CN.md) | 读取银行来款、冲销及处理证据；还需 Skill 自有的账号 HMAC 密钥。 |
| [`sap-production-order-cost-analysis`](https://github.com/yin-wen-bin/SAPSkillhub/blob/6d6963749796bce7369a3b08420328c6addef01d/skills/CO/sap-production-order-cost-analysis/README.zh-CN.md) | 读取生产订单成本证据；需目标系统的只读成本来源。 |
| [`sap-wbs-object-resolver`](https://github.com/yin-wen-bin/SAPSkillhub/blob/6d6963749796bce7369a3b08420328c6addef01d/skills/CO/sap-wbs-object-resolver/README.zh-CN.md) | 将 WBS 外部编号解析为控制对象；需目标系统认可的固定来源 Profile。 |

OData 连接和 SAPSkillhub 的 ADT 连接是**两套独立配置**。从仓库根目录复制 [ADT Skill 的 `.env.example`](https://github.com/yin-wen-bin/SAPSkillhub/blob/6d6963749796bce7369a3b08420328c6addef01d/skills/Common/sap-adt-table-export/.env.example)和[示例 Profile](https://github.com/yin-wen-bin/SAPSkillhub/blob/6d6963749796bce7369a3b08420328c6addef01d/skills/Common/sap-adt-table-export/references/profiles.example.json)；以下命令不会覆盖已有本地配置：

```powershell
$skillhubRoot = (Resolve-Path ..\SAPSkillhub).Path
$adtSkillDir = Join-Path $skillhubRoot 'skills\Common\sap-adt-table-export'
$profileDir = Join-Path $env:LOCALAPPDATA 'SAPBusinessAgents\sap-adt'
New-Item -ItemType Directory -Path $profileDir -Force | Out-Null
$profileFile = Join-Path $profileDir 'profiles.json'
if (-not (Test-Path (Join-Path $adtSkillDir '.env'))) { Copy-Item (Join-Path $adtSkillDir '.env.example') (Join-Path $adtSkillDir '.env') }
if (-not (Test-Path $profileFile)) { Copy-Item (Join-Path $adtSkillDir 'references\profiles.example.json') $profileFile }
$profileFile
```

编辑 Skill 目录中被 Git 忽略的 `.env`，填写专用的只读 `SAP_ADT_*` 连接值，保持 `SAP_ADT_VERIFY_SSL=true`，并将 `SAP_ADT_PROFILES_FILE` 改为上面输出的**绝对路径**。编辑仓库外的 `profiles.json`，核对 `default_profile`、系统 ID、来源和权限；示例中的系统、账号和 `supported` 标志并不证明你的 SAP 已通过验证。使用银行来款 Skill 时，还须在其目录被 Git 忽略的 `.env` 中设置 `SAP_BANK_RECEIPT_HMAC_KEY_ID=bank-receipt-hmac-v1` 和由至少 32 个随机字节生成的 Base64 `SAP_BANK_RECEIPT_HMAC_KEY_B64`（不要复用示例或公开密钥）。密钥、Profile 和连接凭据都不得进入 Git。其他固定来源 Skill 也须按照上表各自文档核对目标系统；不要把维护者系统的来源结论直接套用到新系统。

在仓库根目录运行以下**不访问 SAP**的依赖检查；Python 必须是刚安装 SAPBusinessAgents 的虚拟环境：

```powershell
$skillCheckPython = (Resolve-Path .\.venv\Scripts\python.exe).Path
Push-Location ..\SAPSkillhub\skills\Common\sap-adt-table-export
try { & $skillCheckPython .\scripts\check_environment.py } finally { Pop-Location }
```

`sap-control-object-commitment-evidence`虽在平台清单中，但当前 `validated=false`，不会进入批准目录；安装文件不能使它获得执行资格。Skill 包可用也不等于目标 SAP 权限、Profile、对象和业务证据已验证；缺少依赖 Skill 时，引用它的固定 Agent 会拒绝运行。

完成可选 Skill 安装并启动服务后，通过本地 API 核对批准目录（不访问 SAP）。如缺少某个 ID，先检查 `SAPSKILLHUB_ROOT`、固定提交、Schema 和依赖：

```powershell
$expectedSkillIds = @('sap-adt-table-export', 'sap-ar-dunning-history-evidence', 'sap-bank-receipt-evidence', 'sap-production-order-cost-analysis', 'sap-wbs-object-resolver')
$approvedSkills = Invoke-RestMethod http://127.0.0.1:8765/api/tools/skills
$missingSkillIds = @($expectedSkillIds | Where-Object { $_ -notin $approvedSkills.skill_id })
if ($missingSkillIds.Count) { throw "Missing approved Skills: $($missingSkillIds -join ', ')" }
$approvedSkills | Select-Object skill_id
```

### 配置与维护 Runtime

自然语言功能使用 Codex 或独立安装的 WorkBuddy；不用 WorkBuddy 时不必安装它。在“系统配置 → AI Runtime”查看各 SDK 的启用、账号、模型和系统默认项。切换 Tab 只查看状态；登录、刷新模型目录、保存模型、启用或设为默认都是显式操作。模型选项以当前 SDK 和账号发现的目录为准，不使用文档中的固定型号清单。

- **兼容与执行**：适用的模型检查结果可复用；缺少适用结果时才需要轻量兼容检查。WorkBuddy 的 SDK 接入认证、账号认证、模型兼容与业务评测各有用途，历史业务 PASS 不作为统一启用门禁。实际任务仍检查安装、认证、能力、权限和范围；配置页的展示状态不授予执行资格。切换默认项不迁移已经冻结的运行绑定。
- **版本维护**：在所属 SDK 的“高级维护”显式检查版本或发起更新。Codex 在独立候选 Python 环境验证支持的目标版本；WorkBuddy 通过 pip 将目标版本装入新的独立环境，核对 SDK、CLI、依赖和接入证据，更新流程可包含当前模型的一次无 SAP 兼容检查。进度窗口区分已安装、待审核、切换中和已生效。通过核对并确认空闲后才切换，失败保留回退路径；结果未知时查原操作，不重装。展开页面或普通启动不会自动升级。

[Runtime 设置](docs/runtime-settings.md) · [账号认证](docs/runtime-authentication.md) · [WorkBuddy 独立环境](docs/workbuddy-runtime.md) · [SDK 更新与回退](docs/runtime-maintenance.md)。

### 第一次运行与结果解读

1. 选择一个已启用且验收通过的 Agent，阅读它的适用范围和证据限制。
2. 输入本系统有权限查看的业务编号、组织范围及日期。文档场景仅是示例，不保证存在对应 SAP 数据。
3. 运行后先看业务结论、缺口和建议动作，再展开凭证与明细。
4. 区分“读取完整”“业务证据充分”和“业务完成”。`inconclusive` 表示不能确认，不是业务成功；完整零结果不同于查询失败。
5. 如需查看受限明细，主动揭示并使用受保护的下载入口；不要把原始银行参考号写入自由文本。

FI 清账不自动证明银行到账；MRP模拟不等于正式ATP；处理建议不等于已执行处理。

- **自由查询与续聊**：可继续提问，复用已有证据，或明确发起新一轮只读查询；重查仍需通过原权限与范围校验。报告分别核对汇总金额、明细金额、业务事实和覆盖范围。源读取完整不等于业务范围完整；提交结果未知时先核对原任务，不重复提交。[自由查询](docs/free-query.md) · [报告验证](docs/report-verification-v2.md)。
- **不确定先询问**：Codex 和 WorkBuddy 在自由查询、Agent 编写及工作流编写中共用这一原则。已有适用答案则复用；若关键口径仍不明确，先问而不猜。用户确认的口径仅用于适用的会话及所属草稿，不能代替 SAP 事实或覆盖证据。无法确认时保留已核实事实和缺口，停止依赖该答案的处理。[澄清与复用规则](docs/business-clarification.md)。
- **从草稿到正式使用**：符合转草稿条件且已获用户确认的结果，即使证据不足，也可以生成待完善固定 Agent 草稿，保留来源、缺口和待办，不因此获得可执行、PASS 或发布资格。静态检查、试运行和正式验收各自独立；正式验收缺少冻结口径或证据时阻断，不在运行中改口径。工作流固定所引用 Agent 的版本，并按编译后的定义确定性执行。[Agent 生命周期](docs/agent-lifecycle-management.md) · [工作流](docs/user-workflows.md)。

### 功能与完整目录

[自由查询](docs/free-query.md) · [Agent 管理](docs/agent-lifecycle-management.md) · [我的工作流](docs/user-workflows.md) · [岗位匹配](docs/role-agent-matching.md) · [AR 业务指南](docs/ar-collection-cash-application.md) · [插件与连接](docs/runtime-integrations.md)。

下表由当前清单及生命周期记录生成；“使用中”与“通过验收”是不同条件。停用或受阻条目保留说明，不意味着可以运行。

<!-- generated:agents-zh:start -->
| 模块 | Agent | 版本 | 生命周期 | 验收 |
|---|---|---|---|---|
| CO | [预算滚动预测助手](agents/CO/budget-rolling-forecast/README.md) | 0.1.1 | 使用中 | 因证据或验收缺口受阻 |
| CO | [CO 月结分配与结算助手](agents/CO/co-month-end-allocation-settlement/README.md) | 0.1.1 | 使用中 | 因证据或验收缺口受阻 |
| CO | [成本中心费用异常助手](agents/CO/cost-center-expense-anomaly/README.md) | 1.0.0 | 使用中 | 验收通过 |
| CO | [内部订单与项目控制助手](agents/CO/internal-order-project-control/README.md) | 0.4.0 | 使用中 | 因证据或验收缺口受阻 |
| CO | [生产订单成本差异分析助手](agents/CO/product-cost-variance/README.md) | 0.2.0 | 使用中 | 验收通过 |
| Common | [岗位匹配助理](agents/Common/role-agent-matching/README.md) | 0.2.0 | 使用中 | 平台能力门禁 |
| FI | [应付账款付款助手](agents/FI/ap-payment/README.md) | 0.2.1 | 使用中 | 验收通过 |
| FI | [银行来款与应收核销核对助手](agents/FI/ar-cash-application/README.md) | 0.1.0 | 使用中 | 验收通过 |
| FI | [应收账款催收助手](agents/FI/ar-collection/README.md) | 1.2.0 | 使用中 | 验收通过 |
| FI | [GR/IR 清账助手](agents/FI/gr-ir-clearing/README.md) | 0.2.1 | 使用中 | 验收通过 |
| FI | [月结助手](agents/FI/month-end-closing/README.md) | 0.2.1 | 使用中 | 验收通过 |
| MM | [供应商截止日采购未清发票查询](agents/MM/fi-ap-supplier-open-items-key-date/README.md) | 0.1.0 | 使用中 | 验收通过 |
| MM | [智能寻源与 RFQ 评估助手](agents/MM/intelligent-sourcing-rfq/README.md) | 0.1.1 | 使用中 | 验收通过 |
| MM | [库存健康检查](agents/MM/inventory-health-balancing/README.md) | 0.4.0 | 使用中 | 验收通过 |
| MM | [外购件短缺采购响应助手](agents/MM/material-shortage-procurement-response/README.md) | 0.2.1 | 使用中 | 验收通过 |
| MM | [采购订单延期的销售订单潜在影响分析](agents/MM/mm-listsofsoaffectedbythepo/README.md) | 0.1.0 | 使用中 | 验收通过 |
| MM | [采购订单入库状态检查](agents/Common/mm-po-gr-status/README.md) | 0.1.1 | 使用中 | 验收通过 |
| MM | [采购到付款状态助手](agents/MM/procure-to-pay-status/README.md) | 0.3.2 | 使用中 | 验收通过 |
| MM | [供应商绩效与交付风险助手](agents/MM/supplier-performance-risk/README.md) | 0.2.3 | 使用中 | 验收通过 |
| PP | [计划订单与计划独立需求覆盖度助手](agents/PP/demand-forecast-planning/README.md) | 0.3.1 | 使用中 | 验收通过 |
| PP | [MRP 异常分析助手](agents/PP/mrp-exception-analysis/README.md) | 0.2.1 | 使用中 | 验收通过 |
| PP | [生产订单执行监控助手](agents/PP/production-order-monitoring/README.md) | 0.2.1 | 使用中 | 验收通过 |
| PP | [生产排程与产能助手](agents/PP/production-scheduling-capacity/README.md) | 0.1.0 | 使用中 | 因证据或验收缺口受阻 |
| PP | [生产数量与物料差异根因分析助手](agents/PP/production-variance-analysis/README.md) | 0.2.1 | 使用中 | 验收通过 |
| SD | [开票冻结诊断](agents/SD/billing-block-diagnosis/README.md) | 0.2.1 | 使用中 | 验收通过 |
| SD | [发票完整性检查](agents/SD/billing-completeness-check/README.md) | 0.1.1 | 使用中 | 验收通过 |
| SD | [发票争议分类](agents/SD/billing-dispute-classification/README.md) | 0.1.0 | 已停用 | 因证据或验收缺口受阻 |
| SD | [发票输出监控](agents/SD/billing-output-monitor/README.md) | 0.1.0 | 已停用 | 因证据或验收缺口受阻 |
| SD | [已发货未开票监控](agents/SD/delivered-not-billed/README.md) | 0.2.1 | 使用中 | 验收通过 |
| SD | [交货延期预测](agents/SD/delivery-delay-prediction/README.md) | 0.1.1 | 使用中 | 验收通过 |
| SD | [到期交货优先级排序](agents/SD/due-delivery-prioritization/README.md) | 0.1.1 | 使用中 | 验收通过 |
| SD | [新增销售需求覆盖度检查助手](agents/SD/new-sales-demand-coverage/README.md) | 0.1.0 | 使用中 | 验收通过 |
| SD | [订单到收款状态助手](agents/SD/order-to-cash-status/README.md) | 0.1.2 | 使用中 | 验收通过 |
| SD | [退货及贷项异常监控](agents/SD/returns-credit-anomaly/README.md) | 0.1.0 | 使用中 | 因证据或验收缺口受阻 |
| SD | [缺货分配建议](agents/SD/shortage-allocation-advisor/README.md) | 0.1.0 | 使用中 | 因证据或验收缺口受阻 |
<!-- generated:agents-zh:end -->

### 开发、测试与部署

[开发指南](docs/developer-guide.md) 收录架构、Schema、接口、离线回归、目录校验、贡献及静态部署说明。历史验收报告按原日期和适用版本保留，不代表重新验证了当前环境。

保存或提交代码不会改变运行版本。获授权的上线应对同一候选完成验证、显式激活及 GET 验活；普通启动不补做部署。按[启动与激活指南](docs/startup-and-activation.md)使用 `scripts/startup-update.py verify` 和 `apply`；前台可独立切换，API 按源码与依赖环境成套回退。

[Codex App 内自动测试](docs/native-auto-test.md)：在聊天中使用 `$sapba-auto-test` 选择功能、生成脚本、执行测试并批量修复。

## English

### Purpose and audience

This README describes the current `main` source. Queries, Agent management and workflows run in the local Windows service. The [online English catalog](https://yin-wen-bin.github.io/SAPBusinessAgents/en/) is for browsing only: it does not connect to your SAP system or store your runs. [MIT license](LICENSE) · [Third-party attribution](data/catalog-seed/NOTICE.md).

[**v0.2.0 Preview release notes**](docs/releases/v0.2.0.md) · [Upgrade and rollback](docs/startup-and-activation.md) · [v0.1.0 archive](docs/releases/v0.1.0.md)

Follow progress and verify saved changes in the assistant sidebar, check compatibility and account status next to the model selector, and use workflow mail connections to extract purchase orders and approve each outgoing message.

SAP Business Agents helps finance, procurement, sales, production and support teams inspect SAP status, reconcile evidence and produce traceable follow-up advice. Fixed Agents run reviewed deterministic rules; natural-language features interpret and compose requests, while platform-managed SAP calls remain subject to read-only and evidence checks. The SDK's native command permissions are described in the security note below.

SAP access is limited to OData GET or approved semantically read-only ADT queries. Query results, collection advice and reconciliation do not execute payments, dunning or SAP postings. Email sending is a separate external action requiring confirmation each time.

> Security boundary: operations that use Codex `full_access` or WorkBuddy's trusted-local mode can run commands and access files and networks with the service's Windows account permissions. A work copy is not an OS sandbox. Read-only restrictions on registered SAP tools do not govern every native SDK action. A local service does not imply offline model inference. Keep the services on loopback addresses and treat external content as untrusted data. See [Security](SECURITY.md).

### Choose by task

| Your task | Entry point | Agent Runtime required? |
|---|---|---|
| Repeat an AR, purchasing, inventory or production check | A fixed Agent in its module | No; acceptance and connections still apply |
| Ask an ad-hoc question without a fixed entry | Free query | Yes |
| Combine fixed Agents into a process | My workflows | For natural-language authoring; not deterministic execution |
| Match job responsibilities to capabilities | Role matching assistant | Yes; it does not access SAP |
| Create, edit, validate or deactivate fixed Agents | Agent management | For conversational authoring, AI sample discovery and formal acceptance; not manual editing or static checks |
| Configure workflow mail connections | Plugins | Requires a ready Runtime App or HTTP MCP connection; each mail send requires confirmation |

Selected tasks: [AR collection](agents/FI/ar-collection/README.md), [bank reconciliation](agents/FI/ar-cash-application/README.md), [batch P2P](agents/MM/procure-to-pay-status/README.md), [production-order costs](agents/CO/product-cost-variance/README.md), [MRP demand coverage](agents/PP/demand-forecast-planning/README.md), [new sales-demand simulation](agents/SD/new-sales-demand-coverage/README.md).

### First installation and startup

Install Git, Python (**3.11** minimum, **3.13** recommended) and Node.js **22.19.0 or newer**. These commands are for a fresh installation: they check out the `v0.2.0` tag and create a local `main` at that version. Agent publication requires a clean local `main`; extracting a source ZIP alone does not provide one. For an existing installation, follow the [explicit update procedure](docs/startup-and-activation.md) rather than upgrading dependencies in the active Python environment.

In PowerShell:

```powershell
git clone --branch v0.2.0 https://github.com/yin-wen-bin/SAPBusinessAgents.git
cd SAPBusinessAgents
git switch -c main
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install --upgrade pip setuptools
.\.venv\Scripts\python.exe -m pip install -c constraints-bootstrap.txt -e ".[dev]"
cd site
npm ci
cd ..
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
```

Before reading SAP data, edit the local `.env` with the read-only OData connection values `SAP_BASE_URL`, `SAP_USERNAME`, `SAP_PASSWORD` and `SAP_CLIENT`. Never commit credentials or put passwords in questions.

From the repository root, double-click the launcher or run:

```powershell
.\start-sap-business-agents.cmd
```

- **First start on a fresh installation**: with dependencies installed and no deployment history, the launcher binds the local Python environment, freezes the API source, builds the frontend and records the activated versions. Do not copy another machine's `.local-data`. Startup does not install dependencies, access SAP or call models.
- **Routine startup and restart**: the ordinary launcher only opens or starts the activated services; `restart-sap-business-agents.cmd` restarts that same version. Neither deploys working-tree changes. For damaged records, unverified process ownership or an unfinished switch, follow [Startup and activation](docs/startup-and-activation.md) rather than clearing local state to reinitialize.

Open the [local English home](http://127.0.0.1:4321/en/). The API listens on `127.0.0.1:8765` by default. See [Getting started](docs/getting-started.md) for installation details, ports and troubleshooting. A reachable page does not prove SAP access, account authentication or business acceptance.

#### Install platform-approved SAPSkillhub Skills

Skip this section if you only use built-in OData capabilities. To make all currently approved Skills discoverable, continue **from the SAPBusinessAgents repository root**. Keep SAPSkillhub in a sibling directory, outside this repository:

```powershell
git clone --no-checkout https://github.com/yin-wen-bin/SAPSkillhub.git ..\SAPSkillhub
git -C ..\SAPSkillhub config core.autocrlf true
git -C ..\SAPSkillhub checkout --detach 6d6963749796bce7369a3b08420328c6addef01d
(Resolve-Path ..\SAPSkillhub).Path
```

Two FI Skills in this pinned commit have mixed line endings; a fresh Windows checkout otherwise fails their approved digests. Run the following format-only preparation on the **new, clean** SAPSkillhub checkout. It checks the commit and Git state first, and verifies that Git content remains unchanged. Do not run it over your own edits:

```powershell
$skillhubRoot = (Resolve-Path ..\SAPSkillhub).Path
if ((git -C $skillhubRoot rev-parse HEAD) -ne '6d6963749796bce7369a3b08420328c6addef01d') { throw 'Wrong SAPSkillhub commit' }
if (@(git -C $skillhubRoot status --porcelain --untracked-files=no).Count) { throw 'SAPSkillhub has local changes' }
$utf8 = New-Object System.Text.UTF8Encoding($false)
$lfFiles = @(git -C $skillhubRoot ls-files -- 'skills/FI/sap-bank-receipt-evidence') + @(
  'skills/FI/sap-ar-dunning-history-evidence/README.en.md',
  'skills/FI/sap-ar-dunning-history-evidence/README.zh-CN.md',
  'skills/FI/sap-ar-dunning-history-evidence/references/public-output.schema.json',
  'skills/FI/sap-ar-dunning-history-evidence/references/restricted-row.schema.json'
)
foreach ($relative in $lfFiles) {
  $path = Join-Path $skillhubRoot $relative
  $value = [IO.File]::ReadAllText($path, $utf8).Replace("`r`n", "`n")
  [IO.File]::WriteAllText($path, $value, $utf8)
}
$manifestPath = Join-Path $skillhubRoot 'skills/FI/sap-ar-dunning-history-evidence/manifest.json'
$manifest = [IO.File]::ReadAllText($manifestPath, $utf8).Replace("`r`n", "`n").Replace("`n", "`r`n")
foreach ($field in @('output_schema', 'public_output_schema', 'restricted_row_schema')) {
  $pattern = '(?m)^([^\r\n]*"' + $field + '"[^\r\n]*)\r\n'
  if ([regex]::Matches($manifest, $pattern).Count -ne 1) { throw "Missing manifest field: $field" }
  $manifest = [regex]::Replace($manifest, $pattern, ('$1' + "`n"))
}
[IO.File]::WriteAllText($manifestPath, $manifest, $utf8)
git -c core.safecrlf=false -C $skillhubRoot diff --quiet -- skills/FI/sap-ar-dunning-history-evidence skills/FI/sap-bank-receipt-evidence
if ($LASTEXITCODE) { throw 'Unexpected Skillhub content change' }
git -c core.safecrlf=false -C $skillhubRoot add -u -- skills/FI/sap-ar-dunning-history-evidence skills/FI/sap-bank-receipt-evidence
if ($LASTEXITCODE) { throw 'Could not refresh Skillhub index' }
if (@(git -C $skillhubRoot status --porcelain --untracked-files=no).Count) { throw 'Skillhub checkout is not clean' }
```

This only restores the approved snapshot's line-ending bytes; it does not access SAP or relax approval. Set `SAPSKILLHUB_ROOT` in the SAPBusinessAgents `.env` to the **absolute path** printed above, for example `SAPSKILLHUB_ROOT=C:/work/SAPSkillhub`; replace the example with your own path rather than leaving it blank. SAPBusinessAgents starts Skills with its own Python virtual environment and already depends on `requests==2.34.2`. Do not install SAPSkillhub's website Node dependencies or install each Skill separately into Codex App.

The platform currently approves these five Skills; use the linked documentation from the pinned commit for target-specific configuration:

| Skill | Purpose and configuration |
|---|---|
| [`sap-adt-table-export`](https://github.com/yin-wen-bin/SAPSkillhub/blob/6d6963749796bce7369a3b08420328c6addef01d/skills/Common/sap-adt-table-export/README.en.md) | Bounded ADT table/CDS evidence for a confirmed gap; requires Skill-owned connection settings and an external default profile. |
| [`sap-ar-dunning-history-evidence`](https://github.com/yin-wen-bin/SAPSkillhub/blob/6d6963749796bce7369a3b08420328c6addef01d/skills/FI/sap-ar-dunning-history-evidence/README.en.md) | Executed historical dunning events; requires a source profile validated for the target SAP system. |
| [`sap-bank-receipt-evidence`](https://github.com/yin-wen-bin/SAPSkillhub/blob/6d6963749796bce7369a3b08420328c6addef01d/skills/FI/sap-bank-receipt-evidence/README.en.md) | Bank receipt, reversal and processing evidence; also requires a Skill-owned account HMAC key. |
| [`sap-production-order-cost-analysis`](https://github.com/yin-wen-bin/SAPSkillhub/blob/6d6963749796bce7369a3b08420328c6addef01d/skills/CO/sap-production-order-cost-analysis/README.en.md) | Production-order cost evidence; requires read-only cost sources on the target SAP system. |
| [`sap-wbs-object-resolver`](https://github.com/yin-wen-bin/SAPSkillhub/blob/6d6963749796bce7369a3b08420328c6addef01d/skills/CO/sap-wbs-object-resolver/README.en.md) | Resolves an external WBS ID to a controlling object; requires a validated source profile. |

The SAPBusinessAgents OData connection and SAPSkillhub ADT connection are **separate**. From the repository root, copy the [ADT Skill `.env.example`](https://github.com/yin-wen-bin/SAPSkillhub/blob/6d6963749796bce7369a3b08420328c6addef01d/skills/Common/sap-adt-table-export/.env.example) and [profile example](https://github.com/yin-wen-bin/SAPSkillhub/blob/6d6963749796bce7369a3b08420328c6addef01d/skills/Common/sap-adt-table-export/references/profiles.example.json). These commands do not overwrite existing local settings:

```powershell
$skillhubRoot = (Resolve-Path ..\SAPSkillhub).Path
$adtSkillDir = Join-Path $skillhubRoot 'skills\Common\sap-adt-table-export'
$profileDir = Join-Path $env:LOCALAPPDATA 'SAPBusinessAgents\sap-adt'
New-Item -ItemType Directory -Path $profileDir -Force | Out-Null
$profileFile = Join-Path $profileDir 'profiles.json'
if (-not (Test-Path (Join-Path $adtSkillDir '.env'))) { Copy-Item (Join-Path $adtSkillDir '.env.example') (Join-Path $adtSkillDir '.env') }
if (-not (Test-Path $profileFile)) { Copy-Item (Join-Path $adtSkillDir 'references\profiles.example.json') $profileFile }
$profileFile
```

Edit the ignored `.env` in the Skill directory with its own read-only `SAP_ADT_*` connection values, keep `SAP_ADT_VERIFY_SSL=true`, and set `SAP_ADT_PROFILES_FILE` to the **absolute path** printed above. Edit `profiles.json` outside both repositories to verify its `default_profile`, system ID, sources and permissions. The example system, account and `supported` value are not evidence that your SAP system has been validated. For bank receipts, also set `SAP_BANK_RECEIPT_HMAC_KEY_ID=bank-receipt-hmac-v1` and `SAP_BANK_RECEIPT_HMAC_KEY_B64` (Base64 of at least 32 random bytes; do not reuse an example or public key) in that Skill's own ignored `.env`. Never commit keys, profiles or connection credentials. Check each other fixed-source Skill against its linked documentation rather than assuming the maintainer's source validation transfers to another SAP system.

From the repository root, run this dependency check **without accessing SAP**, using the SAPBusinessAgents virtual environment:

```powershell
$skillCheckPython = (Resolve-Path .\.venv\Scripts\python.exe).Path
Push-Location ..\SAPSkillhub\skills\Common\sap-adt-table-export
try { & $skillCheckPython .\scripts\check_environment.py } finally { Pop-Location }
```

`sap-control-object-commitment-evidence` is listed but remains `validated=false` and is excluded from the approved catalog; installing its files cannot make it executable. A discoverable package does not prove the target SAP permissions, profiles, objects or business evidence. A fixed Agent referencing a missing Skill is rejected before execution.

After optional Skill installation and startup, verify the approved catalog through the local API; this does not query SAP. If an ID is missing, inspect `SAPSKILLHUB_ROOT`, the pinned checkout, schemas and dependencies:

```powershell
$expectedSkillIds = @('sap-adt-table-export', 'sap-ar-dunning-history-evidence', 'sap-bank-receipt-evidence', 'sap-production-order-cost-analysis', 'sap-wbs-object-resolver')
$approvedSkills = Invoke-RestMethod http://127.0.0.1:8765/api/tools/skills
$missingSkillIds = @($expectedSkillIds | Where-Object { $_ -notin $approvedSkills.skill_id })
if ($missingSkillIds.Count) { throw "Missing approved Skills: $($missingSkillIds -join ', ')" }
$approvedSkills | Select-Object skill_id
```

### Configure and maintain Runtimes

Natural-language features use Codex or an optional, independently installed WorkBuddy environment. In System settings → AI Runtime, view each SDK's enabled state, account, model and default marker. Switching tabs only reads status. Signing in, refreshing the model catalog, saving a model, enabling a Runtime and making it the default are explicit actions. Available models come from the installed SDK and account, not from a hard-coded list in this README.

- **Compatibility and execution**: applicable model checks can be reused; run a lightweight compatibility check only when a suitable result is missing. WorkBuddy SDK integration, account authentication, model compatibility and business evaluation are separate. Historical business PASS is not a universal enablement gate. Jobs still check installation, authentication, capability, permissions and scope. Settings displays do not authorize execution. Changing the default does not migrate frozen execution bindings.
- **Version maintenance**: explicitly check versions or initiate an update in the SDK's Advanced maintenance section. Codex verifies supported target versions in a separate candidate Python environment. WorkBuddy uses pip to install the target version in a new independent environment and checks its SDK, CLI, dependencies and integration evidence; updating can include one no-SAP compatibility check for the current model. The progress dialog distinguishes installed, pending review, switching and active. The switch requires verification and an idle window, with a rollback path if it fails. If the result is uncertain, check the original operation rather than reinstalling. Opening settings or starting the service does not upgrade SDKs.

[Runtime settings](docs/runtime-settings.md) · [Authentication](docs/runtime-authentication.md) · [WorkBuddy environments](docs/workbuddy-runtime.md) · [SDK updates and rollback](docs/runtime-maintenance.md).

### First run and interpreting results

1. Select an active Agent with passed acceptance, then read its scope and evidence limitations.
2. Supply permitted business identifiers, organizational scope and dates. Documentation examples do not guarantee data exists in SAP.
3. Read the business conclusion, gaps and actions before opening document detail.
4. Distinguish complete source reads, sufficient business evidence and completed business processes. `inconclusive` is not success; complete empty results differ from failed queries.
5. Explicitly reveal protected details and use guarded downloads. Do not put raw bank references in free text.

FI clearing does not prove bank settlement; MRP simulation is not formal ATP; advice is not an executed action.

- **Free queries and follow-ups**: continue a conversation by reusing existing evidence or explicitly starting a new read-only round. New reads still require the original permission and scope checks. Reports verify summary amounts, detail amounts, business facts and coverage separately. A complete source read is not proof of complete business coverage. If submission is uncertain, look up the original task instead of submitting again. [Free query](docs/free-query.md) · [Report verification](docs/report-verification-v2.md).
- **Ask when it matters**: Codex and WorkBuddy share the same clarification principle for free queries, Agent authoring and workflow authoring. Reuse an applicable answer; ask rather than guess if a material business rule or intent is unclear. A user-confirmed interpretation applies only to the relevant conversation and its draft; it is not proof of SAP facts or data coverage. If the answer is unavailable, keep verified facts and gaps and stop the work that depends on it. [Clarification and reuse](docs/business-clarification.md).
- **From draft to production**: eligible, user-confirmed results can become fixed-Agent drafts that require completion even when evidence is insufficient. The draft retains provenance, gaps and follow-up tasks; it earns no execution, PASS or publication eligibility. Static checks, trial runs and formal acceptance are distinct. Missing frozen rules or evidence blocks formal acceptance; rules do not change mid-run. Workflows pin the versions of their Agents and run the compiled definition deterministically. [Agent lifecycle](docs/agent-lifecycle-management.md) · [Workflows](docs/user-workflows.md).

### Guides and full catalog

[Free query](docs/free-query.md) · [Agent management](docs/agent-lifecycle-management.md) · [My workflows](docs/user-workflows.md) · [Role matching](docs/role-agent-matching.md) · [AR guide](docs/ar-collection-cash-application.md) · [Plugins and connections](docs/runtime-integrations.md).

This index is generated from current manifests and lifecycle records. Active lifecycle and passed acceptance are separate requirements. Inactive or blocked entries remain documented but are not necessarily runnable.

<!-- generated:agents-en:start -->
| Module | Agent | Version | Lifecycle | Acceptance |
|---|---|---|---|---|
| CO | [Budget Rolling Forecast Assistant](agents/CO/budget-rolling-forecast/README.md) | 0.1.1 | Active | Blocked |
| CO | [CO Month-End Allocation and Settlement Assistant](agents/CO/co-month-end-allocation-settlement/README.md) | 0.1.1 | Active | Blocked |
| CO | [Cost Center Expense Anomaly Assistant](agents/CO/cost-center-expense-anomaly/README.md) | 1.0.0 | Active | Passed |
| CO | [Internal Order and Project Control Assistant](agents/CO/internal-order-project-control/README.md) | 0.4.0 | Active | Blocked |
| CO | [Production Order Cost Variance Analysis Assistant](agents/CO/product-cost-variance/README.md) | 0.2.0 | Active | Passed |
| Common | [Role-to-Agent Matching Assistant](agents/Common/role-agent-matching/README.md) | 0.2.0 | Active | Platform gate |
| FI | [AP Payment Assistant](agents/FI/ap-payment/README.md) | 0.2.1 | Active | Passed |
| FI | [AR Cash Application Reconciliation Assistant](agents/FI/ar-cash-application/README.md) | 0.1.0 | Active | Passed |
| FI | [AR Collection Assistant](agents/FI/ar-collection/README.md) | 1.2.0 | Active | Passed |
| FI | [GR/IR Clearing Assistant](agents/FI/gr-ir-clearing/README.md) | 0.2.1 | Active | Passed |
| FI | [Month-end Closing Assistant](agents/FI/month-end-closing/README.md) | 0.2.1 | Active | Passed |
| MM | [Supplier Procurement Open Invoices as of Key Date](agents/MM/fi-ap-supplier-open-items-key-date/README.md) | 0.1.0 | Active | Passed |
| MM | [Intelligent Sourcing and RFQ Evaluation Assistant](agents/MM/intelligent-sourcing-rfq/README.md) | 0.1.1 | Active | Passed |
| MM | [Inventory Health Check](agents/MM/inventory-health-balancing/README.md) | 0.4.0 | Active | Passed |
| MM | [Material Shortage Procurement Response Assistant](agents/MM/material-shortage-procurement-response/README.md) | 0.2.1 | Active | Passed |
| MM | [Potential Sales Order Impact Analysis for Delayed Purchase Orders](agents/MM/mm-listsofsoaffectedbythepo/README.md) | 0.1.0 | Active | Passed |
| MM | [Purchase order receipt status check](agents/Common/mm-po-gr-status/README.md) | 0.1.1 | Active | Passed |
| MM | [Procure-to-Pay Status Assistant](agents/MM/procure-to-pay-status/README.md) | 0.3.2 | Active | Passed |
| MM | [Supplier Performance and Delivery Risk Assistant](agents/MM/supplier-performance-risk/README.md) | 0.2.3 | Active | Passed |
| PP | [Planned Order and PIR Coverage Assistant](agents/PP/demand-forecast-planning/README.md) | 0.3.1 | Active | Passed |
| PP | [MRP Exception Analysis Assistant](agents/PP/mrp-exception-analysis/README.md) | 0.2.1 | Active | Passed |
| PP | [Production Order Execution Monitoring Assistant](agents/PP/production-order-monitoring/README.md) | 0.2.1 | Active | Passed |
| PP | [Production Scheduling & Capacity Assistant](agents/PP/production-scheduling-capacity/README.md) | 0.1.0 | Active | Blocked |
| PP | [Production Quantity and Material Variance Analysis Assistant](agents/PP/production-variance-analysis/README.md) | 0.2.1 | Active | Passed |
| SD | [Billing Block Diagnosis](agents/SD/billing-block-diagnosis/README.md) | 0.2.1 | Active | Passed |
| SD | [Billing Completeness Check](agents/SD/billing-completeness-check/README.md) | 0.1.1 | Active | Passed |
| SD | [Billing Dispute Classification](agents/SD/billing-dispute-classification/README.md) | 0.1.0 | Inactive | Blocked |
| SD | [Billing Output Monitor](agents/SD/billing-output-monitor/README.md) | 0.1.0 | Inactive | Blocked |
| SD | [Delivered-not-Billed Monitor](agents/SD/delivered-not-billed/README.md) | 0.2.1 | Active | Passed |
| SD | [Delivery Delay Prediction](agents/SD/delivery-delay-prediction/README.md) | 0.1.1 | Active | Passed |
| SD | [Due Delivery Prioritization](agents/SD/due-delivery-prioritization/README.md) | 0.1.1 | Active | Passed |
| SD | [New Sales Demand Coverage Check Assistant](agents/SD/new-sales-demand-coverage/README.md) | 0.1.0 | Active | Passed |
| SD | [Order-to-Cash Status](agents/SD/order-to-cash-status/README.md) | 0.1.2 | Active | Passed |
| SD | [Returns and Credit Anomaly Monitor](agents/SD/returns-credit-anomaly/README.md) | 0.1.0 | Active | Blocked |
| SD | [Shortage Allocation Advisor](agents/SD/shortage-allocation-advisor/README.md) | 0.1.0 | Active | Blocked |
<!-- generated:agents-en:end -->

### Development, testing and deployment

The [Developer guide](docs/developer-guide.md) covers architecture, schemas, interfaces, offline regression, catalog checks, contribution and static deployment. Historical acceptance reports retain their original dates and applicable versions; they do not certify a new environment.

Saving or committing code does not change the running version. For an authorized rollout, verify, explicitly activate and check the same candidate with GET requests; ordinary startup never finishes a deployment. Use `scripts/startup-update.py verify` and `apply` as described in [Startup and activation](docs/startup-and-activation.md). The frontend can be switched independently; API rollback restores the source and dependency environment together.

[Native Codex testing](docs/native-auto-test.md): use `$sapba-auto-test` in the project chat to select features, generate scripts, execute tests, and repair failures in batches.

<!-- Compatibility anchors retained for existing README links. -->
<a id="项目功能"></a><a id="当前-agent"></a><a id="仓库结构"></a><a id="agent-清单契约"></a>
<a id="单机双模式原型"></a><a id="运行依赖版本策略"></a><a id="本地开发"></a><a id="添加新的-agent"></a><a id="自动部署"></a>
<a id="features"></a><a id="current-agents"></a><a id="repository-structure"></a><a id="agent-manifest-contract"></a>
<a id="local-dual-mode-prototype"></a><a id="agent-runtime-selection"></a><a id="runtime-dependency-version-policy"></a><a id="local-development"></a><a id="add-a-new-agent"></a><a id="automated-deployment"></a>

原章节已整理到[开发指南](docs/developer-guide.md)和[首次使用指南](docs/getting-started.md)。 Former sections are now in the [Developer guide](docs/developer-guide.md) and [Getting started](docs/getting-started.md).
