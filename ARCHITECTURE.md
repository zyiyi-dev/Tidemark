# 架构与维护定位

底线见 [AGENTS.md](AGENTS.md)，验证命令见 [CONTRIBUTING.md](CONTRIBUTING.md)。数值以源码为准。

## 进程边界

```text
SwiftUI / AppKit ── loopback HTTP + SSE ── Python worker
工作区、凭证、窗口、依赖入口              下载、ASR、模型、SQLite、Vault
```

stdin 注入会话凭据和模型密钥，再用 HMAC 确认身份。HTTP 做操作与快照；SSE 先发 `ready`；随后清空订阅后已入队的旧事件，再取样 revision（两步之间无挂起点）并异步读取任务快照，发出 `snapshot`；取样之后入队的 `job` / `reset` 留在队列中继续投递。客户端用快照替换列表，丢掉 revision 不更大的事件。`GET /api/jobs` 同样在读库前取样 revision：比它新的已收事件（含历史视图期间收到的）保留流式状态，其余用 HTTP 结果，再把已应用 revision 推到该值。重试、核实控制、取消、清理和提交的回包也带动作前取样的 revision，同一任务收到过更新的流式事件就不采用回包；没有流式事件时回包照常生效。超过 1 MiB 的事件由 `SSEParser` 丢弃并报出，客户端按 `reset` 走 HTTP 重取；60 秒无数据（keepalive 15 秒）就重连。切换工作区、停服或意外退出后，会话代次丢弃在途结果；切换一开始就让代次失效，旧 worker 迟到的回包（含健康检查）不再采用，几次切换先后等待时只有最后一次继续。启动流程在停止旧 worker、Vault 检查、worker 启动、设置同步整体完成、对账（含对账失败后的停服）和任务加载之后核对代次，变了就放手，不再改界面状态或开事件流；设置同步内部的两次请求之间不核对。接手的切换在目标工作区对账失败时自行回到带提示的工作台，不留在启动中。保存和移动等对账回来后，再核对代次和操作资格。选择 Vault、首次开启索引和完成设置时的目录遍历都在主线程之外，迟到的检查结果不覆盖更新的选择，也不重置用户对更新选择的目录勾选；新检查在途时不能完成设置。旧 worker 确认停下后才激活新工作区或保存新档案；停不下时留在原工作区并给出阻塞提示。切换、重启期间或 worker 未通过身份校验时，提交和任务变更（保存、移动、重试、删除等）在入口被阻止；切换、重启期间也不能进入添加或修复工作区流程。worker 身份可信但状态里有前提为 false（Vault 不可写、运行工具缺失等）时，映射为带修复入口的启动提示，worker 照常保留。Swift 不读后端数据库，Python 不做图形操作。接口版本是 `main.py` 的 `API_VERSION`，Swift 在 `SettingsStatus.swift` 中校验同一版本号。

## 模块定位

Swift 路径相对于 `macos/Sources/TidemarkApp/`，Python 路径相对于 `backend/app/`。

| 修改对象 | 主要实现 | 优先检查 |
|---|---|---|
| 启动、菜单栏与就绪 | `TidemarkApp.swift`、`ApplicationDelegate.swift`、`MenuBarController.swift`、`StartupPlanner.swift`、`MenuBarDisplayRequestBuffer.swift`、`AppState+Startup.swift` | 只有从未配置的工作区才全屏引导；菜单栏是自持的 `NSStatusItem` |
| 界面状态与提交 | `AppState.swift`（被观察的状态与会话代次）、`AppState+Jobs.swift`、`JobResponses.swift`、`WorkbenchView.swift` | 提交期间输入变化、工作区切换丢弃在途结果 |
| 任务列表与草稿 | `JobsView.swift`、`JobSidebar.swift`、`JobDetailColumn.swift`、`JobDetailView.swift`、`StatusDot.swift`、`HistoryActivityChart.swift`、`JobOrdering.swift`、`HistoryArchive.swift`、`KnowledgeFlow.swift`、`DraftReviewView.swift` | 删除与历史窗口不在 Swift 另造状态机 |
| 玻璃、主题与设置 | `Theme.swift`、`WindowGlass.swift`、`MotionComponents.swift`、`ClaudeComponents.swift`、`SketchScenes.swift`、`GlassSegmentedControl.swift`、`SettingsTabBar.swift`、`SettingsView.swift`、`SettingsSupport.swift`、`SetupComponents.swift`、`OnboardingView.swift` | 见[界面分层](#界面分层) |
| 本地化 | `AppLocalization.swift`、`Resources/zh-Hans.lproj`、`Resources/en.lproj` | 中英文同步 |
| 资源包定位 | `AppResources.swift` | 先找 `Contents/Resources`，再找可执行文件旁；不得直接用 `Bundle.module` |
| 工作区与依赖 | `Workspace.swift`、`VaultSetupForm.swift`、`Dependencies.swift`；`workspace.py` | 依赖检测只读 |
| 通信与解码 | `APIClient.swift`、`Models.swift`、`SettingsStatus.swift`、`Research.swift`、`SSEParser.swift`、`DouyinInput.swift`；`main.py`、`models.py` | 接口版本同号；SSE 先快照再增量 |
| 视频下载与后备 | `downloader.py`、`browser_downloader.py`、`security.py`、`main.py`、`backend/run.py`；`AppPreferences.swift`、`SettingsView.swift`、`AppState.swift` | 已开始的下载沿用开始时的方式与后备快照 |
| 身份、凭证、进程 | `AppIdentity.swift`、`CredentialStore.swift`、`BackendService.swift`；`config.py`、`runtime_credentials.py`、`redaction.py`、`service_instance_lock.py` | stdin 凭证、只停自己的 worker、包内零写入 |
| 流水线与恢复 | `pipeline.py`、`job_cleanup.py`、`research_refresh.py`、`job_processor.py`、`checkpoints.py`、`database.py`、`async_utils.py`、`fs_utils.py` | 条件更新；取消延迟到文件操作结束，shield 不是事务 |
| 整理、核实、格式 | `organizer.py`、`organizer_research.py`、`search_tools.py`、`page_fetcher.py`、`organizer_protocols.py`、`dashscope_client.py`、`note_format.py`、`note_markdown.py`、`note_links.py`、`note_quality_warnings.py`、`note_unverified.py` | Vault 数据不进联网搜索；单页失败不暂停整次核实 |
| 目录、写入与移动 | `categories.py`、`organizer_category_policy.py`、`vault.py`、`fs_utils.py`、`main.py` | 不越出 Vault、不跟随符号链接；移动先记下新路径再删旧路径 |
| 对账与索引 | `workspace.py`、`vault_index.py`；`AppState+Workspace.swift`、`WorkspaceSync.swift` | 索引内容不进入联网搜索 |
| 测试隔离 | `test_guard.py`、`backend/tests/conftest.py` | 临时根目录、网络禁用 |

## 任务与草稿

状态转换以 `pipeline.py`、`job_cleanup.py`、`research_refresh.py` 和数据库条件更新为准。`succeeded` 的删除是软删除；`cancelled` 与 `failed` 先认领清理、删临时目录，再写 `deleted_at`；`needs_action` 不可删。失败记录的终态维护不改 `updated_at`。过期清理用 `cleanup_pending` 认领，并在事务内重验状态和截止日期。历史按有效完成时间归档，顺序是 `completed_at` → `updated_at` → `created_at`，窗口为最近五个自然月（公历月、本机时区，与系统历法无关）；`database.py` 的查询与 `HistoryArchive.swift` 的分桶用同一顺序，改一边必须改另一边。

需要下载时先取得下载槽，才从 `queued` 认领，所以还在等待下载的任务仍可取消；从已完成阶段恢复的任务不占下载槽。并发默认值在 `config.py`（`StageLimiter`）。写入路径由后端重校验。新笔记独占创建；链接前先把临时文件的 inode 与摘要记入任务，崩溃恢复和丢弃草稿只认这份记录，不认领 Vault 里已有的同字节笔记。`async_utils.py` 把取消推迟到文件操作结束，这不是事务。库和索引用 WAL 与 `busy_timeout`。

## 下载

默认 `yt-dlp`，失败时默认允许换另一种方式。关闭后备后只跑所选方式，错误只报告该方式。已开始的下载沿用开始时的首选方式与后备开关快照。

`downloader.py` 把取源媒体和提取音频分开：完整落盘后写 `source.complete.json`，标记一致则重试只提取音频，成功后删除源媒体。yt-dlp 对瞬时网络错误先有限自重试，不可恢复错误再按后备开关处理；元数据已超出时长或体积限额时直接失败，不换方式。

## Vault 与移动

选择 Vault 只认真实 `.obsidian`，不伪造标记。已有安全分类可任意深度；新建议最多两级；低置信度必须显式映射。

`POST /api/categories/confirm` 有 `job_id` 才移动该成功笔记，`create_new=false` 只用已登记目录；没有 `job_id` 只登记分类。来源取自任务记录。

`VaultWriter.relocate_note` 先独占硬链接到目标，记下新路径，再删原路径；不改字节，不合并同内容。数据库回退失败就留下副本。崩溃可能留下两个路径，不能因内容相同就自动删。跨盘硬链接失败则保留来源，不改成覆盖复制。索引失败不撤销移动。移动不会改写其他笔记里的路径型链接，要在 Obsidian 里核对。

移动笔记、目录同步、索引重建和检索控制共用 `main.py` 的 `_sync_lock` 串行执行。分类确认在请求取消后仍用 `await_cancellation_safe` 把锁留到持久化结束。

## 模型、搜索与恢复

默认整理模型是 DS Flash；自定义连接只走 ingestion。只有最终写作（`organizer.py` 的 `_render`）请求开启思考，分析、检索、修复和复核都关闭；思考开关只对默认百炼和自定义 DashScope 原生格式生效，其他自定义格式不带这个参数。开启思考的请求读超时 600 秒，返回 400 时关闭思考重试一次；400 指明输出上限时先降低上限、保留思考。“未核实”清单由 `organizer_protocols.py` 的 `unverified_claim_texts` 给出：只收外部事实或普遍性结论、且关联证据为 `conflicted`（搜过且来源否定）的原句；没有证据、`unresolved`、检索关闭或预算用尽都不收，个人自述不收；对齐后的原句若明确是本人经历、习惯、感受、计划或自报数字，即使模型标成外部事实也按个人自述处理，不搜索（`_reclassify_personal_accounts`）。定稿只把清单内说法的 `（未核实）` 转成段后警示块，清单外的行内标记和已有警示块里清单外的条目直接去掉（条目删空则整块删除），覆盖判断要求主体与否定方向一致，加了“我”或方向相反的句子不算覆盖；清单内的否定说法在顶部质量提示里只汇总一条（`organizer.py` 的 `_content_unresolved_from_evidence`），任务仍算“含质量提示”。逻辑与幂等约束见 `note_unverified.py` 开头注释。无 Firecrawl Key 用百炼，有 Key 用 Firecrawl，不静默切换。

轮次、缓存、防空转和截断再读见 `organizer_research.py` 开头注释。Vault 分类、索引和摘录不进联网搜索。百炼读页遇到网站 403/404、Firecrawl 读页遇到 `SCRAPE_*` 站点错误都只失败该页。Firecrawl 扩展重读失败按工具错误处理，认证或额度失败才暂停；扩展重读的临时失败不占 2 次名额，另有上限；重读结果并入该页已读正文。失败的搜索或读页不算已做的动作，重试会重发请求。模型与 ASR 的 HTTP 429/5xx 在 8 秒总等待内最多重试 2 次，ASR 提交只重试 429/503；搜索 429/503 按临时错误计，连续三次才暂停。百炼搜索摘要只供规划参考，被截断时保留来源和已写出的部分，不算工具错误。工具错误在 worker 日志记类别、异常类名和是否暂停，不记内容。搜索与读页次数按实际发出的请求计。详情只给摘要和结论。`POST /api/jobs/{job_id}/research` 为 finish、resume、refresh。初始检索暂停是 `needs_action`；草稿重新核实时暂停仍是 `awaiting_confirmation`。`POST /api/search/test` 用固定公开查询，请求体只有 `provider`（多余字段返回 422），只测经 stdin 注入的已保存 Key。

## 对账与索引

启动、切换工作区、回到前台、写入或移动笔记前、手动同步，对当前 Vault 做差异对账，不扫未激活 Vault。提交链接不等待对账。路径、大小、修改时间未变则不读正文；这份 Markdown 快照只存在客户端 `profiles.json`，不写入给 worker 的 `workspace.json`。对账期间改了 Vault 上下文授权时，结果只合并进当前档案，不恢复扫描开始时的授权。目录同步始终开启，索引单独授权。首次设置里取消勾选的目录记在档案与 manifest 的 `excluded_category_paths`，两端对账都跳过（低置信度目录除外），比较口径相同（Python `_category_identity` 与 Swift `WorkspaceSync.categoryIdentity`：逐段 NFKC、去首尾空白、casefold）；确认为分类即解除排除。发现目录和读取 manifest 时，按数据库口径（另压缩段内空白）出现重名即报配置错误，由用户自行处理，不自动合并或改名。

索引在 Application Support。最终写作时向整理模型提供最多 5 篇相关笔记，用于关联笔记（分析阶段不提供）：基础模式只给标题和相对路径；增强模式再给每篇最多 1,200 字、合计最多 6,000 字摘录。摘录只给整理模型，不能进入联网搜索。

## 界面分层

工具栏、主操作、横幅和浮层用系统 Liquid Glass；内容卡不用玻璃，滚动内容里也不放玻璃。主强调色是墨色（`Theme.accent`：浅色为近黑、深色为象牙白），主按钮、开关和历史热度都用它；状态反馈用系统语义色（`Theme.positive`/`warning`/`danger` 即系统绿/橙/红，用于成功按钮、横幅和 `InkGlyph` 记号）；Claude 橙（`Theme.claudeOrange`）给 Clawd、侧栏火花、当前阶段色带，以及部分手绘强调（`InkButtonStyle` 的马克笔底、标题波浪线、选中圈、目录图的新建分枝等）。任务状态由 `ClaudeComponents.swift` 的 Clawd 场景表达：他在当前阶段对应的路段里演出该阶段的动作。手绘线条（墨线、错位色块、line boil）集中在同文件的 `HandDrawn`，全部由种子决定，只有种子变化时画面才变；`InkSketch` 让线条出现时一笔画出（卡片铅笔边、分隔线、统计涂鸦、提示记号、印章圈、入库圈、热力图选中圈），状态记号统一用 `InkGlyph` / `InkLabel` 而不是 SF Symbols，工具栏按钮用 `InkIcon` / `InkSlidersIcon`，`InkSpinner` 代替系统转圈。侧栏火花、当前阶段的抖线、墨线转圈和检索放大镜只在工作进行中循环；Clawd 作为角色常驻低帧率像素动画（`Theme.clawdAnimates`），「减弱动态效果」时静止；`LivelyClawd` 给场景加上点击欢呼和出现时打招呼，任务详情、侧栏、空白页、热力图、设置和引导都用它。由这些积木拼成的整幅场景在 `SketchScenes.swift`：会小跑到目标位置的 `TrottingClawd`（热力图与空白页分镜共用）、空白页四格分镜 `WelcomeStoryboard`、进度卡里 Clawd 的对话气泡 `SpeechBubble`、详情页的「一路手记」`JourneyLogView`（各站说明由 `JourneyLog.entries` 从任务数据推出）、侧栏行的 `MiniRoad`、空列表占位 `GhostRows`，以及“喂 Clawd”：没有文字输入框，`ClawdFeeding` 接住 ⌘V（`isPasteForClawd`：仅工作台窗口、无文本编辑器聚焦时）、拖入的文本/链接（一次拖入多项时按顺序合并成一批）或剪贴板里的抖音链接，交给 `AppState.feed`；后者只把新链接逐行并入 `input`（去重、最多 20 条，`fedLinks` 即 Clawd 嘴里的链接），欢迎分镜显示时（`JobDetailColumn.showsStoryboard`）页面只有分镜的 Clawd：他举着链接（`.holding`/`.carrying`），「开工！」后先演一段送件动画（沿小路跑到第一格、跳进画里、跑过其余三格，高度按实测的分镜行高计算），再调用 `submit()`，由新任务的选中切到进度页；动画期间 `AppState.clawdLaunching` 让 `feed` 拒收，页面消失或 `sessionEpoch` 与点击时不同则取消、不提交。其余当前视图页面由 `JobsView.swift` 在底部画出 Clawd 的小路、身边的纸堆和对话气泡（没有框），气泡里的「开工！」（`InkButtonStyle`）直接调用 `submit()`。⌘V 由 `ClawdPasteMonitor` 在整个当前视图接管，喂食成功和被拒分别计入 `feedings`/`feedRefusals`，画面上的 Clawd 据此进食或不安。分段高亮与整窗模糊的取舍见 `GlassSegmentedControl.swift`、`WindowGlass.swift` 的注释，以及 Swift 契约门禁。颜色和动效常量在 `Theme.swift`。

设置没有独立的 `Settings` scene：`AppState.settingsPresented` 为真时，`WorkbenchRoot` 在当前内容上铺一层遮罩（点击关闭），再居中放一张固定尺寸的 `SettingsView` 卡片（`Theme.settingsCard*`，窗口较小时留边收缩），同一窗口、同一桌面（含全屏）。卡片自带不透明的全屏纸面（`Theme.fullScreenPageFill` + `NotebookDots`），不走 `windowGlass`。⌘, 只由 App 菜单的 `AppMenuSettingsCommand` 持有，按 `AppState.toggleSettings(onScreen:)` 开关；设置打开时下层内容 `.disabled`，仍显示在遮罩上方的工具栏按钮各自禁用，`ClawdPasteMonitor` 停用。契约脚本拦截引入 `Settings` scene 或 `openSettings` 的改动。

## 运行数据与发行边界

配置、凭证、数据库、索引和 Python 运行时在 `~/Library/Application Support/io.github.zyiyidev.tidemark/`；日志在对应的 `~/Library/Logs/`。每次依赖安装生成一个新的运行时版本目录；安装器不删旧版本（App 的 worker 可能还在用），由 App 下次启动、起 worker 之前删掉清单不再指向的版本。`installer.log` 只保留最近一次安装。凭证取舍见 [SECURITY.md](SECURITY.md)。本地文件只认当前格式，没有迁移：任务数据库的 `user_version` 须为 0 或 `database.py` 的 `SCHEMA_VERSION`，已有的 `jobs`、`categories` 表须与 `SCHEMA` 一致（列名、顺序、类型、非空、默认值、主键与唯一约束）；版本为当前时两张表都须存在，版本为 0（首次初始化中途停下）时补齐缺的表和索引再写入当前版本号；`workspace.json` 须是 `schema_version` 1 并含 Python 读取的全部字段；不符时报错、拒绝打开，不做格式迁移也不删除文件；检查点版本不是 `checkpoints.py` 的版本号或缺字段时被忽略，该阶段重做后写入当前版本的检查点；`credentials.json` 与 `profiles.json` 没有版本号，缺少必填字段即读取失败；按设计可选、编码时省略的字段（自定义模型连接、上次同步时间与错误）允许缺失。维护时的同一规则见 [AGENTS.md](AGENTS.md#容易踩的坑)。

产品源码是 `macos/Sources` 与 `backend/app`，测试不发行。构建按包树复制 `backend/app` 的 Python 模块（含子目录）和 `resources/` 下的 Markdown 规则，其余文件不进包；扫描逐个核对模块，并拒绝日志、运行媒体、agent 状态等开发内容。包运行时零写入（`backend/run.py` 禁止 `__pycache__`）。签名见 [RELEASING.md](RELEASING.md)。
