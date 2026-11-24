# WorkBuddy Windows 命令行长度修复

## 原因与边界

Windows 子进程命令行有 32,767 个 UTF-16 代码单元的上限，包含末尾 NUL。
Python 对参数加引号和转义后的长度才是实际长度，不能用各参数字符数相加代替。
严格报告 Schema 和系统提示词同时经 CLI 参数传递时，可能在 SDK 连接阶段就超过上限。
这发生在模型收到问题、调用 SAP 之前，不代表模型生成失败或账号失效。

## 最小修复

- SDK client 保留完整原始 options，包含系统提示词、原生终态指令、工具、权限、模型、站点和预算。
- 仅 transport 使用独立浅副本，并将副本的 `system_prompt` 设为 `None`。
  完整提示词继续由 SDK 已有的 initialize 控制消息经 stdin 传递；initialize 成功后才发送用户问题。
  字符串提示词与 append 提示词仍保留原有语义。
- Schema 仍按原参数和平台检查器严格校验，不裁剪、不降级、不改成宽松文本输出。
- 在 SDK 实际 `_build_args()` 路径检查完整 `[executable, *args]`，按 Windows quoting、UTF-16 和 NUL 计算。
  其他参数或 Schema 本身仍然过长时，启动前报 `workbuddy_cli_command_too_long`，不启动子进程、不自动重试。
- 不支持的 transport API 明确阻断，不回退到无长度检查或丢提示词的路径。
- 安全诊断保留阶段、受限异常类别、错误码和长度，不保存原始命令行、提示词、路径、凭据或异常文本。

此适配器只依赖标准库和已安装 WorkBuddy SDK，不修改 SDK、CLI、RECORD 或已有环境。
Codex 传输方式、业务规则及权限/证据/终态门禁不变。

## 离线验证

`tests/test_workbuddy_command_line_transport.py` 使用真实已安装 SDK 的参数构造、client、initialize 和标准流实现，
将进程边界替换为内存模拟进程；不启动官方 CLI，不进行认证、模型或 SAP 调用。
通过显式 `SAPBA_TEST_WORKBUDDY_SITE_PACKAGES` 指定待验证 SDK 目录；未提供且 SDK 不可导入时，
该项测试会跳过，不能将跳过视为已验证目标 SDK。不会安装测试依赖或创建新 SDK 环境。

覆盖完整严格报告 v2、长提示词、Unicode 和路径转义、边界长度、初始化确认顺序、初始化失败与取消清理。
`tests/test_workbuddy_cli_failure.py` 通过独立本地模拟 worker 验证错误持久化、展示投影及进程清理。
既有原生 Schema、反馈、格式纠错、终态、权限和预算测试继续保留。

## 合并不等于部署

源文件合并不会改写正在使用的不可变 worker。正式应用需另行授权：冻结新 worker、按既有规则核对
接入与兼容证据、确认无活动任务和待清理进程后受控切换。worker 摘要变化不能通过改写旧认证记录消除。
本次不修改配置或历史 PASS，不自动重试失败查询，也不以离线传输测试冒充业务验收。
