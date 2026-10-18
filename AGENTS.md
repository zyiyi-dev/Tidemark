# Agent 维护入口

抖音、YouTube、B站公开视频链接 → 下载（或取作者字幕）→ 转写（云端或本机）→ 可选的画面理解 → 整理与联网核实 → 草稿确认 → Obsidian Markdown 笔记。SwiftUI（`macos/`）与 Python worker（`backend/`）只走 loopback HTTP/SSE。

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

`backend/app/resources/note_policy.md` 是发给模型的笔记规则，不是 agent 指令。同一事实只在上表一处详写。

## 底线

实现方式可以重新设计，但下列保护目标必须保持。改相关机制时用回归证明目标仍成立：

- 不覆盖、不合并、不自动改写或移动已有笔记。写入前能看草稿并选目录。“移动到…”只动成功任务的笔记，并保留其字节。删记录不删笔记。
- 文件操作校验 Vault 边界，不跟随符号链接。隐藏目录和保留目录（含 `Clippings`）不可写。
- 索引元数据与正文摘录分开授权，都不进联网搜索。换搜索服务不扩大发送范围。
- API Key 不进命令行、环境变量、日志或 worker 磁盘，只经 stdin 进内存。日志不含 Key、笔记正文、转录、完整提示词或私人绝对路径。
- 运行时文件只落在 `~/Library/Application Support/<bundle-id>/`、`~/Library/Logs/<bundle-id>/`、用户的 Vault 和用完即删的临时目录，这是 [PRIVACY.md](PRIVACY.md) 的承诺。引入或升级会写缓存的库和工具时，关掉默认缓存或改到这些目录（现有做法：yt-dlp 的 `cachedir`、`run.py` 设的 `DENO_DIR`、安装器的 `pip --no-cache-dir`）。App 包内不写，`__pycache__` 会破坏签名。
- 本地 API 只听 loopback，并校验会话令牌与 worker 身份。App 只停自己启动的 worker。
- “未核实”只给联网搜过且被来源否定的外部说法。个人自述（含自报数字）、没搜、没搜到或证据不足都不标；写作模型自加的标记不算。
- 测试只用唯一临时目录和 fake，不碰真实 Vault、凭证、Keychain、浏览器 Profile 或系统依赖，不调真实外部服务。真实服务评估须用户另行确认样本、数据范围与费用，结果不能当回归。
- 不提交运行数据、`.venv`、SQLite、媒体、日志、凭证或私人路径；`scripts/check_worktree.py` 拦截前几类和疑似 Key，私人路径要自己查。个人状态放已忽略的 `.claude/`、`.local-dev/` 或 `AGENTS.local.md`；只给自己用的 agent 指令放同样已忽略的 `CLAUDE.local.md`，Claude Code 会自动读取它。

## 验证

纯文档只做 [CONTRIBUTING.md](CONTRIBUTING.md#验证入口) 的文档项。改代码、提示词、依赖或构建脚本时，先跑定向测试（Python 用 `scripts/test_backend.zsh <测试文件>`，Swift 用 `scripts/test_swift_contracts.zsh --filter <套件或测试名>`），交付前再跑一次 `scripts/verify.zsh`；它会重建并替换 `dist/Tidemark.app`。汇报实际跑过的检查；fake 通过不等于真实模型或搜索已验证。

## 容易踩的坑

- HTTP/SSE 同时改 `main.py`、`models.py` 与 `Models.swift`、`APIClient.swift`、`SettingsStatus.swift`、`Research.swift`。`API_VERSION`（`main.py`）与 `SettingsStatus.expectedAPIVersion` 同号，由 `test_cross_language_contracts.py` 守护；测试和脚本引用常量，不写死数字。
- worker 不写界面句子：给 App 看的阶段、错误和原因用 `messages.py` 的 `msg(code, **params)` 或 `MessageError` 子类，新代码先登记进 `CODES`，再在两个 lproj 的 Worker messages 段写中英文（参数名一致，英文计数用 `{n|one|other}`）；只给模型看或只进日志的文字不算。代码集合、参数名和阶段节点由 `test_cross_language_contracts.py` 守护，测试按代码断言，不比中文句子。
- 升级不能让用户丢数据。改落盘格式时把旧数据升级到新格式，升级逻辑集中在一处，不在各个读取点散落默认值、回退或兼容分支（以前就是这样变臃肿的）：
  - 任务库：升 `database.py` 的 `SCHEMA_VERSION`，在 `database_migrations.py` 加一步，从首个发行版本（`FIRST_RELEASED_VERSION`）起每个版本一步、步骤不删，附旧库升级测试。启动时怎么升级、何时拒绝打开见 [ARCHITECTURE.md](ARCHITECTURE.md#运行数据与发行边界)。
  - 检查点是中间产物：版本（`checkpoints.py`）不符或缺字段时被忽略并重做该阶段，会重新调用模型，非必要不改；重做会丢掉用户已在等待确认的草稿时（核实与成品检查点），在读取处升级旧版本，带测试。
  - `workspace.json`（`schema_version` 1）、`credentials.json`、`profiles.json` 目前没有升级步骤。新增字段写成可选；Swift 合成的 Codable 解码不用属性默认值，非可选的新字段会让旧文件解码失败。其他格式变化在读取该文件的那一处加版本判断和升级步骤，带测试。
  - 某个版本不再使用的落盘文件或目录（锁文件、缓存、旧格式文件等），由同一次发行在启动时删除，不留给用户手动清理；做法参照启动时删除旧运行环境的 `WorkspaceStore.removeUnusedRuntimeVersions`。只存在于开发者本机、从未发行过的旧文件直接手动删，不写清理代码。
  - App 发给 worker 的启动配置两端随同一次发行一起改，缺字段即启动失败。
  - 严格读取由 `backend/tests/test_strict_reading.py` 和 `macos/Tests/TidemarkAppTests/CredentialWorkspaceTests.swift` 守护。会让本机已有任务库、历史或配置失效的改动，动手前先向用户说明。
- 在 `backend/` 里直接跑 `pytest`（或编辑器的测试按钮）与 `scripts/test_backend.zsh <参数>` 等价：`tests/conftest.py` 自建同样的隔离根目录，`tmp_path` 和字节码缓存都放在里面，因为测试启动的 worker 只接受这个根目录下的路径。仓库里只会留下 conftest 自己的那一个字节码文件。完整门禁仍是不带参数的 `scripts/test_backend.zsh`，它另跑 compileall、worker 生命周期和性能探针。
- Swift 测试（`macos/Package.swift` 的 `TidemarkAppTests`，Swift Testing）必须声明在 `TestSupport.swift` 的 `AppTests` 套件内：套件外的测试会和其他测试并行，还能从工作目录旁找到 `backend/` 启动真实 worker；`scripts/test_swift_contracts.zsh` 会拦下。写法见 [CONTRIBUTING.md](CONTRIBUTING.md#验证入口)。直接用 `swift test` 时带上 `scripts/swift_toolchain.zsh` 的 `swift_compat`。
- 新文案同时改 `zh-Hans.lproj` 与 `en.lproj`（`test_swift_ui_localization.py` 检查）；带参数的 App 文案写成 `{name}` 模板键用 `AppText` 填，不在 Swift 里拼接或用正则翻译句子；颜色和动效放 `Theme.swift`。
- 界面以系统控件和 Liquid Glass 为主，手绘只作点缀：复用 `HandDrawnComponents.swift` 的 `Ink*` 与 `HandDrawnRule`、`SketchScenes.swift` 的 `InkButtonStyle`，不另造一套。`TIDEMARK_CAPTURE_UI=1` 导出的离线预览会漏画细小墨线（如「!」的点）和玻璃按钮的底，这类细节以真实 App 为准。
- Bundle ID 在 `AppIdentity.swift`、`config.py` 的 `APP_IDENTIFIER`、`scripts/build_app.zsh`、`InstallDependencies.command` 的 `app_id`、`scripts/verify_app_bundle.zsh` 和 `scripts/test_backend_lifecycle.py` 保持一致，由 `test_cross_language_contracts.py` 守护。它也是 Application Support 与 Logs 的目录名和偏好设置的域名，改动后 App 读不到已有数据。
- App 内更新靠 `vMAJOR.MINOR.PATCH` tag、发行包名 `tidemark-macos.zip`（`release.yml` 与 `AppUpdate.swift` 的 `GitHubReleases.archiveName`）和 `AppIdentity.repository` 找到新版；任何一项改动都会让已安装的 App 找不到更新。
- 状态转换只在 `pipeline.py`、`job_processor.py`、`job_cleanup.py`、`research_refresh.py` 和数据库条件更新。
- `backend/requirements.lock` 与 `backend/requirements.runtime.lock` 一起更新。
- 用户可见变化写入 [CHANGELOG.md](CHANGELOG.md) 未发布段：写成能力说明，同一功能并进原条目。
