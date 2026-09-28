# Agent 维护入口

抖音公开视频链接 → 下载 → ASR → 整理与联网核实 → 草稿确认 → Obsidian Markdown 笔记。SwiftUI（`macos/`）与 Python worker（`backend/`）只走 loopback HTTP/SSE。

文档写当前实现，不是设计上限。用户要求改变行为时，连同实现、测试和文档一起改，不必另外申请许可。与源码冲突以源码为准，并指出差异。底线除外。

## 文档导航

| 任务 | 先读 |
|---|---|
| 模块、状态机、移动、索引 | [ARCHITECTURE.md](ARCHITECTURE.md) |
| 验证命令 | [CONTRIBUTING.md](CONTRIBUTING.md#验证入口) |
| 用户可见行为与安装 | [README.md](README.md) |
| 凭证与本地服务 | [SECURITY.md](SECURITY.md) |
| 数据存哪、发给谁 | [PRIVACY.md](PRIVACY.md) |
| 打包与发布 | [RELEASING.md](RELEASING.md) |

`backend/app/resources/default_note_policy.md` 是发给模型的笔记规则，不是 agent 指令。同一事实只在上表一处详写。

## 底线

实现方式可以重新设计，但下列保护目标必须保持。改相关机制时用回归证明目标仍成立：

- 不覆盖、不合并、不自动改写或移动已有笔记。写入前能看草稿并选目录。“移动到…”只动成功任务的笔记，并保留其字节。删记录不删笔记。
- 文件操作校验 Vault 边界，不跟随符号链接。隐藏目录和保留目录（含 `Clippings`）不可写。
- 索引元数据与正文摘录分开授权，都不进联网搜索。换搜索服务不扩大发送范围。
- API Key 不进命令行、环境变量、日志或 worker 磁盘，只经 stdin 进内存。日志不含 Key、笔记正文、转录、完整提示词或私人绝对路径。
- 本地 API 只听 loopback，并校验会话令牌与 worker 身份。App 只停自己启动的 worker。
- “未核实”只给联网搜过且被来源否定的外部说法。个人自述（含自报数字）、没搜、没搜到或证据不足都不标；写作模型自加的标记不算。
- 测试只用唯一临时目录和 fake，不碰真实 Vault、凭证、Keychain、浏览器 Profile 或系统依赖，不调真实外部服务。真实服务评估须用户另行确认样本、数据范围与费用，结果不能当回归。
- 不提交运行数据、`.venv`、SQLite、媒体、日志、凭证或私人路径。个人状态放已忽略的 `.claude/`、`.local-dev/` 或 `AGENTS.local.md`。

## 验证

纯文档只做 [CONTRIBUTING.md](CONTRIBUTING.md#验证入口) 的文档项。改代码、提示词、依赖或构建脚本时，先跑定向测试，再跑 `scripts/verify.zsh`。只改 Swift 时先跑 `scripts/test_swift_contracts.zsh`，再跑同一条全量验收。汇报实际跑过的检查；fake 通过不等于真实模型或搜索已验证。

## 容易踩的坑

- HTTP/SSE 同时改 `main.py`、`models.py` 与 `Models.swift`、`APIClient.swift`、`SettingsStatus.swift`。`API_VERSION`（`main.py`）与 `SettingsStatus.expectedAPIVersion` 同号，由 `test_cross_language_contracts.py` 守护；测试和脚本引用常量，不写死数字。
- 落盘格式没有迁移，首发前不写兼容旧数据的代码。改任务库、检查点或 `workspace.json` 的格式就升对应版本号（现在都是 1）：版本或表结构不符的任务库、缺少必填字段或版本不符的 `workspace.json` 报错，缺字段或版本不符的检查点被忽略并重做该阶段；`credentials.json`、`profiles.json` 没有版本号，缺少必填字段即读取失败，按设计可选、编码时省略的字段允许缺失；App 发给 worker 的启动配置缺字段即启动失败。开发机上的旧本地数据直接清掉，不在读取处加默认值或回退。严格读取由 `backend/tests/test_strict_reading.py` 和 `macos/Tests/TidemarkAppTests/CredentialWorkspaceTests.swift` 守护。首发后真要迁移，集中写在一个迁移模块里，每个版本一步，带测试，写明何时删除。Swift 合成的 Codable 解码不用属性默认值，给这些文件加非可选字段会让旧文件解码失败。
- `Database.initialize` 在建表和写入分类之后才写版本号；中途失败会留下版本为 0 的库，下次启动补齐。“有表但版本为 0”不是异常。
- 定向跑 pytest 要带隔离环境变量，见 [CONTRIBUTING.md](CONTRIBUTING.md#验证入口)。
- 新文案同时改 `zh-Hans.lproj` 与 `en.lproj`；颜色和动效放 `Theme.swift`。
- Bundle ID 在 `AppIdentity.swift`、`config.py` 的 `APP_IDENTIFIER`、`scripts/build_app.zsh`、`InstallDependencies.command` 的 `app_id`、`scripts/verify_app_bundle.zsh` 和 `scripts/test_backend_lifecycle.py` 保持一致，由 `test_cross_language_contracts.py` 守护。它也是 Application Support 与 Logs 的目录名和偏好设置的域名，改动后 App 读不到已有数据。
- App 包运行时不能写。`__pycache__` 会破坏签名；包内不放 agent 文档或 `.local-dev`。
- 状态转换只在 `pipeline.py`、`job_cleanup.py`、`research_refresh.py` 和数据库条件更新。
- `backend/requirements.lock` 与 `backend/requirements.runtime.lock` 一起更新。
- 用户可见变化写入 [CHANGELOG.md](CHANGELOG.md) 未发布段：写成能力说明，同一功能并进原条目。
