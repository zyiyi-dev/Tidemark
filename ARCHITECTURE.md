# 架构与维护定位

底线见 [AGENTS.md](AGENTS.md)，验证命令见 [CONTRIBUTING.md](CONTRIBUTING.md)。数值以源码为准。

## 进程边界

```text
SwiftUI / AppKit ── loopback HTTP + SSE ── Python worker
工作区、凭证、窗口、依赖入口              下载、ASR、模型、SQLite、Vault
```

stdin 注入会话凭据和模型密钥，再用 HMAC 确认身份。Swift 不读后端数据库，Python 不做图形操作；接口版本是 `main.py` 的 `API_VERSION`，Swift 在 `SettingsStatus.swift` 校验同号。

界面文字只在 Swift。worker 回给 App 的阶段、错误、提示和原因一律是 `{"code", "params"}` 消息（`messages.py` 的 `CODES` 列出全部代码和参数名），不发中文或英文句子；Swift 的 `AppText` 用代码在两个 `Localizable.strings` 的 Worker messages 段取当前语言的模板，`{name}` 填参数，`{name|单数|复数}` 按数字参数选英文单复数。服务商原文、路径、模型名等不翻译的内容作为参数原样显示（先脱敏）。两端的代码集合、参数名和阶段到进度节点的对应由 `test_cross_language_contracts.py` 守护。

- **快照与增量**：SSE 先发 `ready`，丢弃订阅后已入队的旧事件，再取样 revision 并发出 `snapshot`，之后的 `job` / `reset` 按序投递。客户端用快照替换列表，丢掉 revision 不更大的事件。`GET /api/jobs` 和重试、取消、清理、提交等动作的回包都带动作前取样的 revision；同一任务已收到更新的流式事件时不采用回包。超过 1 MiB 的事件由 `SSEParser` 丢弃并按 `reset` 重取；60 秒无数据（keepalive 15 秒）就重连。
- **会话代次**：切换工作区、停服或意外退出会让代次失效，在途结果和旧 worker 迟到的回包（含健康检查）一律丢弃。启动流程每一步完成后核对代次，变了就放手。
- **切换与停服**：先停旧 worker，再激活新工作区或保存新档案。切换、重启期间或 worker 未通过身份校验时，提交和任务变更在入口被阻止；切换、重启期间也不能再次切换或进入添加、修复工作区流程。身份校验失败时仍可切换或修复工作区。worker 可信但前提缺失（Vault 不可写、工具缺失、当前设置要用百炼 Key 却没有等）时给出带修复入口的提示，worker 照常保留。哪些功能要用百炼 Key 由当前设置推出：worker 在 `runtime_credentials.py` 算出并经健康状态的 `bailian_key_missing_for` 报给 App，App 表单在保存前用 `CredentialStore.swift` 的同一规则预判，两边由共用的 `backend/tests/fixtures/bailian_key_requirements.json` 约束；真正调用百炼时只在 `DashScopeClient.auth_headers` 一处检查 Key。
- **主线程**：选择 Vault、开启索引和完成设置时的目录遍历都在主线程之外；迟到的检查结果不覆盖更新的选择，新检查在途时不能完成设置。

## 模块定位

Swift 路径相对于 `macos/Sources/TidemarkApp/`，Python 路径相对于 `backend/app/`。

| 修改对象 | 主要实现 | 优先检查 |
|---|---|---|
| 启动、菜单栏与就绪 | `TidemarkApp.swift`、`ApplicationDelegate.swift`、`MenuBarController.swift`、`StartupPlanner.swift`、`MenuBarDisplayRequestBuffer.swift`、`AppState+Startup.swift` | 只有从未配置的工作区才全屏引导；菜单栏是自持的 `NSStatusItem` |
| 界面状态与提交 | `AppState.swift`（被观察的状态与会话代次）、`AppState+Jobs.swift`、`JobResponses.swift`、`WorkbenchView.swift` | 提交期间输入变化、工作区切换丢弃在途结果 |
| 任务列表与草稿 | `JobsView.swift`、`JobSidebar.swift`、`JobDetailColumn.swift`、`JobDetailView.swift`、`StatusDot.swift`、`HistoryActivityChart.swift`、`JobOrdering.swift`、`HistoryArchive.swift`、`KnowledgeFlow.swift`、`DraftReviewView.swift` | 删除与历史窗口不在 Swift 另造状态机 |
| 玻璃、主题与设置 | `Theme.swift`、`WindowGlass.swift`、`MotionComponents.swift`、`HandDrawnComponents.swift`、`SketchScenes.swift`、`GlassSegmentedControl.swift`、`SettingsTabBar.swift`、`SettingsView.swift`、`SettingsSupport.swift`、`SetupComponents.swift`、`OnboardingView.swift` | 见[界面分层](#界面分层) |
| 本地化 | `AppLocalization.swift`、`Resources/zh-Hans.lproj`、`Resources/en.lproj`、`messages.py` | 中英文同步；worker 只发代码，不写界面句子 |
| 资源包定位 | `AppResources.swift` | 先找 `Contents/Resources`，再找可执行文件旁；`swift test` 的 Debug 构建再找测试包所在的构建目录；不得直接用 `Bundle.module` |
| 工作区与依赖 | `Workspace.swift`、`VaultSetupForm.swift`、`Dependencies.swift`；`workspace.py` | 依赖检测只读 |
| 通信与解码 | `APIClient.swift`、`Models.swift`、`SettingsStatus.swift`、`Research.swift`、`SSEParser.swift`、`VideoLinkInput.swift`；`main.py`、`models.py` | 接口版本同号；SSE 先快照再增量 |
| 视频下载与字幕 | `downloader.py`、`browser_downloader.py`、`subtitles.py`、`media_tools.py`、`security.py`；`VideoLinkInput.swift` | 平台表两端一致；抖音只走匿名 Chrome，YouTube/B站只走 yt-dlp |
| 转写方式 | `local_asr.py`、`job_processor.py`、`dashscope_client.py`、`main.py`；`AppPreferences.swift`、`SettingsView.swift`、`Resources/InstallLocalSpeechModel.command`、`../TidemarkSpeech/main.swift` | Qwen3-ASR 模型可选；helper 只经 stdin/stdout 通信 |
| 视频理解 | `video_understanding.py`、`dashscope_client.py`（`look`）、`checkpoints.py`、`organizer_protocols.py`、`job_processor.py` | 默认关闭，关闭时流程与提示词不变；出错只丢画面，不让任务失败 |
| 笔记语言 | `note_language.py`、`config.py`、`pipeline.py`、`job_processor.py`、`organizer_protocols.py`；`AppPreferences.swift`、`AppState.swift`、`SettingsView.swift` | 任务创建时快照；固定文字只在 `note_language.py`；识别两种语言、输出任务语言 |
| 版本与更新 | `AppUpdate.swift`、`AppState+Updates.swift`、`SettingsView.swift`（关于页）、`AppIdentity.swift`（仓库地址） | 只读本仓库的 GitHub Releases；tag 格式和发行包名是与已安装 App 的约定；有任务时不安装，整体替换 bundle |
| 身份、凭证、进程 | `AppIdentity.swift`、`CredentialStore.swift`、`BackendService.swift`；`config.py`、`runtime_credentials.py`、`redaction.py`、`service_instance_lock.py` | stdin 凭证、只停自己的 worker、包内零写入 |
| 流水线与恢复 | `pipeline.py`、`job_cleanup.py`、`research_refresh.py`、`job_processor.py`、`checkpoints.py`、`database.py`、`database_migrations.py`、`async_utils.py`、`fs_utils.py` | 条件更新；取消延迟到文件操作结束，shield 不是事务；改表结构时加升级步骤 |
| 整理、核实、格式 | `organizer.py`、`organizer_research.py`、`search_tools.py`、`page_fetcher.py`、`organizer_protocols.py`、`dashscope_client.py`、`note_format.py`、`note_markdown.py`、`note_links.py`、`note_quality_warnings.py`、`note_unverified.py` | Vault 数据不进联网搜索；单页失败不暂停整次核实 |
| 目录、写入与移动 | `categories.py`、`organizer_category_policy.py`、`vault.py`、`fs_utils.py`、`main.py` | 不越出 Vault、不跟随符号链接；移动先记下新路径再删旧路径 |
| 对账与索引 | `workspace.py`、`vault_index.py`；`AppState+Workspace.swift`、`WorkspaceSync.swift` | 索引内容不进入联网搜索 |
| 测试隔离 | `test_guard.py`、`backend/tests/conftest.py`；`../../Tests/TidemarkAppTests/TestSupport.swift`（`AppTests`、`WithoutWorker`） | 临时根目录、网络禁用；Swift 测试逐个运行，工作目录旁没有可启动的 worker |

## 任务与草稿

状态转换以 `pipeline.py`、`job_processor.py`、`job_cleanup.py`、`research_refresh.py` 和数据库条件更新为准；各阶段的推进由 `job_processor.py` 决定，经 `pipeline.py` 写入。`succeeded` 的删除是软删除；`cancelled` 与 `failed` 先认领清理、删临时目录，再写 `deleted_at`；`needs_action` 不可删。失败记录的终态维护不改 `updated_at`。过期清理用 `cleanup_pending` 认领，并在事务内重验状态和截止日期。历史按有效完成时间归档，顺序是 `completed_at` → `updated_at` → `created_at`，窗口为最近五个自然月（公历月、本机时区，与系统历法无关）；`database.py` 的查询与 `HistoryArchive.swift` 的分桶用同一顺序，改一边必须改另一边。

需要下载时先取得下载槽，才从 `queued` 认领，所以还在等待下载的任务仍可取消；下载、转写、分析和整理中的任务可停止：worker 在独立任务里跑每个任务，`stop_job` 只取消该任务（下载或文件写入先做完），再记为失败，重试从检查点继续；核实中用检索自己的停止，关机取消 worker 时任务照旧留给启动恢复。从已完成阶段恢复的任务不占下载槽。并发默认值在 `config.py`，由 `pipeline.py` 的 `StageLimiter` 使用。写入路径由后端重校验。新笔记独占创建；链接前先把临时文件的 inode 与摘要记入任务，崩溃恢复和丢弃草稿只认这份记录，不认领 Vault 里已有的同字节笔记。`async_utils.py` 把取消推迟到文件操作结束，这不是事务。库和索引用 WAL 与 `busy_timeout`。

## 下载

每个平台只有一种下载方式。抖音只走 `browser_downloader.py` 的匿名 Chrome（yt-dlp 下载不了抖音），没有后备。YouTube 与 B站只走 yt-dlp：先 `extract_info(process=False)` 探测，`allowed_extractors` 锁定平台，拒绝播放列表、直播和超时长视频，再按这次需要的内容选格式下载；不读浏览器 Cookie。b23.tv 短链由 httpx 逐跳解析，只接受落到 B站视频页的跳转。探测到作者上传、与口语同语言的 vtt/srt 字幕且覆盖足够时（`subtitles.py`），任务直接用字幕、跳过转写，只在需要画面时下载视频。`DownloadRequest` 说明这次要不要音频和画面；下载检查点记录取到了哪些，恢复时只补缺的部分。

`downloader.py` 先确认 ffmpeg/ffprobe 可用再下载，提取音频后删除源媒体；只有任务开启了视频理解，才把视频留到读完画面。yt-dlp 对瞬时网络错误先有限自重试；元数据已超出时长或体积限额时直接失败。

## 转写

转写方式在任务进入转写时读取（`config.py` 的 `processing.asr_engine`），已在转写中的任务不受切换影响。云端转写带上探测到的口语语言。本机两种在 `local_asr.py`：Qwen3-ASR 由 sherpa-onnx 在线程里运行，音频在静音处切成不超过 28 秒的窗口（模型上下文所限），句子时间按窗口内字数比例分配；模型在 `models_dir`（Application Support 下的 `Models/`），文件不全即视为未安装。Apple 方式运行 App 内的 `TidemarkSpeech`：请求经 stdin 传入，路径和标题不进命令行；stdout 每行一个 JSON 事件，出错只回固定代码，由 worker 转成提示；取消任务会结束 helper。本机转写占独立的 `local_asr` 并发槽。

## 笔记语言

App 把「跟随界面」解析成 `zh` 或 `en` 后才交给 worker（启动配置 `note_language`，运行中 `POST /api/settings/note-language`；跟随界面时界面语言一改就重发）。worker 在任务创建时把它快照进 `details.note_language`，之后的每一步（整理、重试、继续检索、重新核实草稿、写入时盖章）都读任务里的值，读不到就是 bug，不在读取处补默认值；往下的函数一律必须显式传入笔记语言（参数没有默认值，`test_note_language.py` 有守卫测试），worker 启动时缺 `TIDEMARK_NOTE_LANGUAGE` 也直接失败；旧任务由数据库第 4 → 5 步统一标成 `zh`。系统写进笔记的固定文字集中在 `note_language.py`：每种语言一份 `NoteWording`（Callout 标题与提示句、总结标题、原视频标题前缀、质量提示、YAML 的内容类型与 evidence 状态等），YAML 键名不分语言。识别宽、输出严：结构识别两种语言的写法都认，所以定稿可重复跑且结果不变；输出与校验只用任务语言的写法（总结标题必须是该语言的）。规则仍只有一份：`note_policy.md` 和各阶段提示词用中文写，提示词里加一句成品语言并把固定写法换成该语言的；分析阶段 `content_units` 保留字幕原文，不翻译。

## 视频理解

开关在任务创建时快照进 `details.video_understanding`，所以之后改设置不影响已提交的任务。流程与取舍见 `video_understanding.py` 开头注释。读画面的结果按转写的 SHA-256 存为检查点，重试不重复计费；出错时记 `visual_error`，按没有画面继续。画面句段（说话人“画面”，编号 `v1…`）存在时，提示词才加上对应规则（`organizer_protocols.py` 的 `has_visual_segments`），关闭视频理解时提示词与之前逐字相同。视觉调用的 tokens 记在 `visual_input_tokens`、`visual_output_tokens`，经 `token_totals` 并入任务用量。

## Vault 与移动

选择 Vault 只认真实 `.obsidian`，不伪造标记。已有安全分类可任意深度；新建议最多两级；低置信度必须显式映射。

`POST /api/categories/confirm` 有 `job_id` 才移动该成功笔记，`create_new=false` 只用已登记目录；没有 `job_id` 只登记分类。来源取自任务记录。

`VaultWriter.relocate_note` 先独占硬链接到目标，记下新路径，再删原路径；不改字节，不合并同内容。数据库回退失败就留下副本。崩溃可能留下两个路径，不能因内容相同就自动删。跨盘硬链接失败则保留来源，不改成覆盖复制。索引失败不撤销移动。移动不会改写其他笔记里的路径型链接，要在 Obsidian 里核对。

移动笔记、目录同步、索引重建和检索控制共用 `main.py` 的 `_sync_lock` 串行执行。分类确认在请求取消后仍用 `await_cancellation_safe` 把锁留到持久化结束。

## 模型、搜索与恢复

默认整理模型是 DS Flash（`config.py` 的 `organizer_model`），百炼搜索也固定用它；自定义连接只走 ingestion。百炼对内置模型答“Model not exist”时，`dashscope_client.py` 改报 `model_unavailable`，按搜索与整理分别提示改配 Firecrawl 或自定义模型；它不带状态码，不触发关思考重试；核实中遇到时以该提示暂停，测试百炼搜索也返回该提示。只有最终写作（`organizer.py` 的 `_render`）请求开启思考，分析、检索、修复和复核都关闭；思考开关只对默认百炼和自定义 DashScope 原生格式生效，其他自定义格式不带这个参数。这两种连接除搜索外都走 SSE 流式（`X-DashScope-SSE` 加 `incremental_output`），`_collect_native_stream` 把增量拼回单次响应再走同一套校验；非流式时，思考或长文生成几分钟没有数据，连接会因空闲被断开。搜索来源随回复返回，仍是单次响应；其他自定义格式不流式。带思考开关的写作请求返回 400 时关闭思考重试一次，其他格式不为此重发；400 指明输出上限时先降低上限、保留思考。“未核实”清单由 `organizer_protocols.py` 的 `unverified_claim_texts` 给出：只收外部事实或普遍性结论、且关联证据为 `conflicted`（搜过且来源否定）的原句；没有证据、`unresolved`、检索关闭或预算用尽都不收，个人自述不收；对齐后的原句若明确是本人经历、习惯、感受、计划或自报数字，即使模型标成外部事实也按个人自述处理，不搜索（`_reclassify_personal_accounts`）。写作模型拿到的是带编号的清单，在句末写 `（未核实 N）`（英文笔记写 `(unverified N)`）；定稿只把清单内说法的标记转成段后警示块，清单外的行内标记和已有警示块里清单外的条目直接去掉（条目删空则整块删除），覆盖判断要求主体与否定方向一致，加了“我”或方向相反的句子不算覆盖；笔记与原句不是同一种文字时（英文笔记写中文视频）无法比字，改认编号：句子须保留原句里的数字且主体与否定方向一致，警示块附上视频原话，供再次定稿时识别；清单内的否定说法在顶部质量提示里只汇总一条（`organizer.py` 的 `_content_unresolved_from_evidence`），任务仍算“含质量提示”。逻辑与幂等约束见 `note_unverified.py` 开头注释。无 Firecrawl Key 用百炼，有 Key 用 Firecrawl，不静默切换。

轮次、缓存、防空转和截断再读见 `organizer_research.py` 开头注释。Vault 分类、索引和摘录不进联网搜索。百炼读页遇到网站 403/404、Firecrawl 读页遇到 `SCRAPE_*` 站点错误都只失败该页。Firecrawl 扩展重读失败按工具错误处理，认证或额度失败才暂停；扩展重读的临时失败不占 2 次名额，另有上限；重读结果并入该页已读正文。失败的搜索或读页不算已做的动作，重试会重发请求。模型与 ASR 的 HTTP 429/5xx 在 8 秒总等待内最多重试 2 次，ASR 提交只重试 429/503；模型请求的网络错误只在连接没建立（`ConnectError`、`ConnectTimeout`）时重发，搜索不重发，请求送达后断开或读超时直接失败，由用户重试，避免后台重复计费；搜索 429/503 按临时错误计，连续三次才暂停。百炼搜索摘要只供规划参考，被截断时保留来源和已写出的部分，不算工具错误。工具错误在 worker 日志记类别、异常类名和是否暂停，不记内容。搜索与读页次数按实际发出的请求计。详情只给摘要和结论。`POST /api/jobs/{job_id}/research` 为 finish、resume、refresh。用户停止过的检索（finish 或核实中停止），任务重试时不再继续，直接用已有证据；重新核实草稿不受影响。初始检索暂停是 `needs_action`；草稿重新核实时暂停仍是 `awaiting_confirmation`。`POST /api/search/test` 用固定公开查询，请求体只有 `provider`（多余字段返回 422），只测经 stdin 注入的已保存 Key。

## 对账与索引

启动、切换工作区、回到前台、写入或移动笔记前、手动同步，对当前 Vault 做差异对账，不扫未激活 Vault。提交链接不等待对账。路径、大小、修改时间未变则不读正文；这份 Markdown 快照只存在客户端 `profiles.json`，不写入给 worker 的 `workspace.json`。对账期间改了 Vault 上下文授权时，结果只合并进当前档案，不恢复扫描开始时的授权。目录同步始终开启，索引单独授权，并只在授权期间存在：关掉「链接相关的已有笔记」时 App 清空 Markdown 快照、重启 worker，worker 启动时发现索引未授权就删除 `vault_index.sqlite3`；再打开时重新扫描并重建。首次设置里取消勾选的目录记在档案与 manifest 的 `excluded_category_paths`，两端对账都跳过（低置信度目录除外），比较口径相同（Python `_category_identity` 与 Swift `WorkspaceSync.categoryIdentity`：逐段 NFKC、去首尾空白、casefold）；确认为分类即解除排除。发现目录和读取 manifest 时，按数据库口径（另压缩段内空白）出现重名即报配置错误，由用户自行处理，不自动合并或改名。

索引在 Application Support。最终写作时向整理模型提供最多 5 篇相关笔记，用于关联笔记（分析阶段不提供）：基础模式只给标题和相对路径；增强模式再给每篇最多 1,200 字、合计最多 6,000 字摘录。摘录只给整理模型，不能进入联网搜索。

## 界面分层

工具栏、主操作、横幅和浮层用系统 Liquid Glass；内容卡和滚动内容里不用玻璃。颜色和动效常量都在 `Theme.swift`：主强调色是墨色 `Theme.accent`，状态反馈用系统语义色（`positive`/`warning`/`danger`），手绘橙 `Theme.handDrawnOrange` 只给 Clawd 和少量手绘强调。

- **手绘积木**（`HandDrawnComponents.swift`）：`HandDrawn` 的线条全部由种子决定，`InkSketch` 一笔画出，状态记号用 `InkGlyph` / `InkLabel` 而不是 SF Symbols，`InkSpinner` 代替系统转圈。循环动画只在工作进行中播放；Clawd 常驻低帧率像素动画，「减弱动态效果」时静止。
- **场景**（`SketchScenes.swift`）：`TrottingClawd`、空白页分镜 `WelcomeStoryboard`、`SpeechBubble`、详情页 `JourneyLogView`、侧栏 `MiniRoad` 等。
- **喂 Clawd**：没有文字输入框。⌘V（`ClawdPasteMonitor`，仅工作台窗口且无文本编辑器聚焦时）、拖入的文本/链接或剪贴板里的视频链接交给 `AppState.feed`，去重后并入 `input`（最多 20 条）。「开工！」先播送件动画再调用 `submit()`；动画期间 `clawdLaunching` 让 `feed` 拒收，页面消失或 `sessionEpoch` 变化则取消、不提交。

分段高亮与整窗模糊的取舍见 `GlassSegmentedControl.swift`、`WindowGlass.swift` 的注释。

设置没有独立的 `Settings` scene：`AppState.settingsPresented` 为真时，`WorkbenchRoot` 在当前内容上铺一层遮罩（点击关闭），再居中放一张固定尺寸的 `SettingsView` 卡片（`Theme.settingsCard*`，窗口较小时留边收缩），同一窗口、同一桌面（含全屏）。卡片自带不透明的全屏纸面（`Theme.fullScreenPageFill` + `NotebookDots`），不走 `windowGlass`。⌘, 只由 App 菜单的 `AppMenuSettingsCommand` 持有，按 `AppState.toggleSettings(onScreen:)` 开关；设置打开时下层内容 `.disabled`，仍显示在遮罩上方的工具栏按钮各自禁用，`ClawdPasteMonitor` 停用。契约脚本拦截引入 `Settings` scene 或 `openSettings` 的改动。

## 运行数据与发行边界

配置、凭证、数据库、索引和 Python 运行时在 `~/Library/Application Support/io.github.zyiyidev.tidemark/`；日志在对应的 `~/Library/Logs/`。别处不留文件：yt-dlp 关掉磁盘缓存；YouTube 要用的 deno 总会写分析缓存，`run.py` 把 `DENO_DIR` 指到工作区目录下的 `deno/`；安装器用 `pip --no-cache-dir`，Homebrew 安装脚本退出即删；App 内更新用不写磁盘缓存的会话，在系统临时目录下载和解包，替换成功或失败都删掉。每次依赖安装生成一个新的运行时版本目录；安装器不删旧版本（App 的 worker 可能还在用），由 App 下次启动、起 worker 之前删掉清单不再指向的版本。版本目录名是 `<依赖锁 SHA-256>-<安装器 pid>`；检测依赖时 App 拿它和包内的 `requirements.runtime.lock` 比对，不一致（App 升级换了依赖）就把 App Python 环境标为需要重新安装。`installer.log` 只保留最近一次安装。凭证取舍见 [SECURITY.md](SECURITY.md)。本地文件按当前格式严格读取，旧格式由集中的升级步骤转换，升级不丢已有记录：任务数据库的 `user_version` 低于 `database.py` 的 `SCHEMA_VERSION` 时，启动时按 `database_migrations.py` 逐版本升级，全部步骤在一个事务里，失败则保持原样；升级后或版本已是当前时，`jobs`、`categories` 两张表都须存在且与 `SCHEMA` 一致（列名、顺序、类型、非空、默认值、主键与唯一约束）；版本为 0（首次初始化中途停下）时，已有的表同样须一致，补齐缺的表和索引再写入当前版本号；比当前新的版本，以及低于首个发行版本（`database_migrations.py` 的 `FIRST_RELEASED_VERSION`，之前的版本只在开发者本机存在过）的版本拒绝打开。`workspace.json` 须是 `schema_version` 1 并含 Python 读取的全部字段。不符时报错、拒绝打开，不删除文件；检查点版本不是 `checkpoints.py` 的版本号或缺字段时被忽略，该阶段重做后写入当前版本的检查点；`credentials.json` 与 `profiles.json` 没有版本号，缺少必填字段即读取失败；按设计可选、编码时省略的字段（百炼 Key、自定义模型连接、上次同步时间与错误）允许缺失。维护时的同一规则见 [AGENTS.md](AGENTS.md#容易踩的坑)。

产品源码是 `macos/Sources` 与 `backend/app`，测试不发行。构建按包树复制 `backend/app` 的 Python 模块（含子目录）和 `resources/` 下的 Markdown 规则，其余文件不进包；扫描逐个核对模块，并拒绝日志、运行媒体、agent 状态等开发内容。包运行时零写入（`backend/run.py` 禁止 `__pycache__`）。签名见 [RELEASING.md](RELEASING.md)。
