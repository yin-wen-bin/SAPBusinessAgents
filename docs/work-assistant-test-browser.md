# 工作助手的独立测试浏览器

Codex 和 WorkBuddy 共用 `test_browser`。它既可以操作原有按钮测试页，也可以打开与当前已激活版本匹配的 SAPBusinessAgents 隔离前台。浏览器读取的是经逐文件核对的发布页面和客户端代码；没有连接个人标签页、宿主目录、真实模型或 SAP 的入口。

同一会话、同一页面和目标修订内，`click` 通过浏览器的指针事件点击按钮；`read` 从 DOM 读取计数、随机回执及是否为浏览器派发的事件。结果标记为 `isolated_test_page`，不属于 SAP 证据或业务 PASS。模型自行声称点过不构成成功。

通常回合结束即关闭。需要下一轮接手时，最后一个浏览器动作须为 `handoff`；成功结束的回合最多保留 60 秒，同一会话和目标才可接手。取消、失败、显式关闭、超时或 API 退出均不续租。浏览器空闲 5 分钟回收，使用后重新计时，构建期间不按空闲处理。任务预算、构建时限与实际资源上限仍有效。组件和前台源码支持按 offset/next_offset 分段读取。控制器意外退出后，Windows Job 回收所属进程；新进程不会打开上次的配置或恢复不确定的点击。

浏览器使用专用 [Chrome for Testing](https://developer.chrome.com/blog/chrome-headless-shell) 无头引擎、临时配置和继承的私有管道，不开放调试端口。没有可寻址的预览服务器。文档、脚本和样式由管道从验证包提供；后台请求只允许使用显式提供的合成数据，未模拟的接口返回不可用。没有请求转发、真实凭据、文件上传或下载。SDK 本身的工具、认证与权限不变。

## 验证前台修改

1. `open_frontend` 指定包内路由，例如 `/zh/settings/?section=history`。返回真实 DOM 中的可见控件、状态、对应文件和前台版本。使用相对路由，不接受任意网址。
2. `code` 指定上一步的文件标识（可加 `find` 定位）；`edit` 使用上次读到的 SHA-256 和唯一原文替换会话副本中的客户端代码。重新打开对应路由后，浏览器才会使用修改后的版本。`input` 和 `press` 使用 DOM 返回的控件标识，通过浏览器派发真实输入和点击；`read` 读取页面反馈，不能用模型生成的文字作为测试结果。
3. 上述轻量路径可以测试发布包中的 HTML、JS、CSS，以及能与发布页面逐字对应的 Astro 内联客户端代码。它不能证明服务端模板或 React 源码已经重新编译；这两类改动须走下面的构建路径。版本、源映射或控件无法核实时，不能报告验证通过。

### 修改 Astro / TSX 后验证真实构建

打开隔离路由后，用 `components` 找到组件，`component` 读取文件和摘要，`component_edit` 用该摘要和唯一匹配的原文修改会话副本，然后执行 `build`。必须重新 `open_frontend`，才能从新构建取页面和静态资源。两种编辑模式不能混用；未编译、编译失败、缺少页面或源码包版本不符均不能回退到旧页面冒充成功。

编译使用与前台匹配的源码清单、随版本封存的 Node、Astro、React 及其锁定依赖，不运行安装器。Windows 为每个构建创建独立低权限身份和进程作业；输入及工具只读，唯一可写处是专属临时输出和缓存。Astro 与 esbuild 用同一身份的私有管道交换数据，不开网络端口。不得把候选组件交给宿主 Node。取消或超时后须等编译子进程确认退出，清理不确定时继续阻断维护。

构建回执给出源码与产物摘要、实际退出状态和页面数；它不等同于交互验证。应在新页面输入、点击并用 `read` 核对由修改后的程序产生的可辨识结果。副本中的修改不写入真实工程，也不授予业务 PASS。

查询历史设置的读取与保存使用每个会话独享的内存数据，初始为 30 天；后台缺少模拟接口时，在 `missing_fixtures` 中说明。修改及合成写入都不会改变工程原件、线上设置或历史。打开其他会话不会看到它们。真实页面观察标记为 `isolated_sapba_frontend`，不是业务证据。

## 离线制品与验证

本版本锁定 Windows x64 的 `chrome-headless-shell-158.0.8127.107.zip`（SHA-256：`8d16d67cab7cd6a45a90af8cb56446c02afad7e5d6f2e3741f026054607b7de8`）。部署人员用冻结版本的 `work_assistant_tools.stage_test_browser(verified_zip, data_root / "work-assistant-browser")` 独立预置，不改任何 SDK 配置。打开会话时核对完整文件树；缺失、增加、篡改文件或链接均阻断。不会在线下载、临时改用个人 Chrome/Edge 或关闭浏览器沙箱。

隔离前台包用 `scripts/package-work-assistant-frontend.py` 根据同一版本的逐文件构建证明和源码清单生成。制品摘要随 API 绑定；生产打开前还要核对正式前台的当前指针。不匹配时要求重新准备已验证的前台包，不回退到工作区或生产网址。

发布回归必须指定 `SAPBA_TEST_BROWSER_ZIP`、`SAPBA_FRONTEND_TEST_ZIP` 和 `SAPBA_REQUIRE_TEST_BROWSER=1`，运行 `tests/test_work_browser.py` 和 `tests/test_work_frontend_browser.py`。除原有点击、进程清理与维护锁外，两种模拟 SDK 分别修改同一真实页面、输入保存，并由另一 SDK 接手读回；还应检查独立会话、错误版本、宿主连接拒绝及未模拟接口。以上变量仅供测试使用。

组件构建发布回归另须指定 `SAPBA_COMPONENT_BUILD_FIXTURES`（三个已审核的离线 zip）和 `SAPBA_REQUIRE_COMPONENT_BUILD=1`，运行 `tests/test_work_component_build.py`。不允许以跳过本机浏览器测试、替换最终 HTML 或宿主机编译作为上线依据。
