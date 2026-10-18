# 安全政策

请通过 GitHub Security Advisory 私下报告漏洞，不要在公开 Issue 中附带 API Key、Vault 内容、转录或本机路径。

保护目标是凭证不泄露、本地服务身份可验证、文件操作不损坏用户数据、日志不暴露私人内容。当前保护机制与操作范围：

- 阿里云百炼（按所选功能需要时）、自定义模型及 Firecrawl 的 API Key 保存在 `~/Library/Application Support/<bundle-id>/credentials.json`，权限 `0600`，仅当前 macOS 用户可读；Python 只持有父进程通过一次性 stdin 管道传入的内存副本；本地 HTTP 接口不接收任何 Key，连接测试也只测已保存、经 stdin 注入的 Key。
- 本地 API 仅监听随机 loopback 端口并要求高熵会话令牌；客户端用 HMAC 启动证明确认服务身份，拒绝复用端口上的其他进程。客户端的接口回复不写入磁盘缓存或持久 cookie。
- Vault 选择和依赖检测不写入 Vault。启动 worker 时会补建此前已经用户确认、但创建尚未完成的分类目录。
- 只有成功任务记录指向的笔记允许用户显式移动；来源与目标均校验 Vault 边界，不覆盖或合并已有文件，也不改写正文。实现及异常恢复边界见 [ARCHITECTURE.md](ARCHITECTURE.md#vault-与移动)。
- 不扫描浏览器 Profile/Cookie，不写 `Clippings`，不跟随 Vault 内符号链接。符号链接在校验时拒绝；同一 macOS 用户下并发运行的本机进程在校验与读写、移动之间把目录换成符号链接，不在防护范围内。
- 安装器不执行 upgrade、uninstall、cleanup，不修改 shell 配置，也不把用户输入拼入命令；`installer.log` 只保留最近一次安装，并把用户主目录写成 `~`。
- 本机转写 helper `TidemarkSpeech` 随 App 签名，只经 stdin 接收音频路径、语言和提示词表，不接收凭证，也不写日志。本机转写模型的下载脚本使用固定 URL，校验大小和 SHA-256，拒绝含符号链接或缺文件的压缩包，校验通过后整体改名就位。
- App 内更新只从本仓库的 GitHub Releases 下载 `tidemark-macos.zip`：核对 GitHub 在上传时记录的 SHA-256 与大小，确认包里只有一个 Bundle ID 和版本号都相符、代码签名严格有效（含嵌套代码）的 `Tidemark.app`；当前 App 用 Developer ID 签名时，新版还须满足当前 App 的指定要求（同一团队）。临时签名的构建没有团队身份可比，信任范围与手动从 Releases 下载相同：能改写本仓库发行版的人也能发布恶意更新。替换时整体移动 App bundle，不改动其中的文件；新版放不进去时旧版回到原位。
- 日志不得包含 Key、Vault 正文、完整提示词、转录或私人绝对路径。

## 为什么凭证存文件而不是 Keychain

Keychain 把每个条目绑定到写入它的**代码身份**。本项目默认使用临时签名（ad-hoc），二进制每次重建后代码身份都会变化，macOS 会反复要求重新授权，甚至读不回上一次构建保存的凭证。

文件存储的防护是 POSIX 权限（`0600`）和 macOS 的用户隔离：同机其他用户读不到，但**能以你的身份执行代码的进程可以读到**；Keychain 在配置了稳定签名身份时可以挡住这一类访问。如果你为这个项目配置了 Developer ID 并想改用 Keychain，替换点是 `TidemarkApp.swift` 构造 `AppState` 时传入的 `credentialStore`（现为 `FileCredentialStore(root: WorkspaceStore.applicationSupportDirectory)`，见 `CredentialStore.swift`）。App 不读写 Keychain。
