# 发行指南

仓库的 `.github/workflows/release.yml` 在 Apple Silicon `macos-26-arm64` runner 上构建、扫描、打包，并发布 App ZIP 与 CycloneDX SBOM。签名与公证是**可选步骤**，由是否配置了 Secret 决定。

版本 tag 写作 `vMAJOR.MINOR.PATCH`（首发为 `v1.0.0`），App 的版本号是去掉 `v` 的部分；不符合该格式的版本会在构建前失败。已安装的 App 在「设置 → 关于」检查更新时，按这个 tag 格式找版本，下载名为 `tidemark-macos.zip` 的发行包，并核对 GitHub 为它记录的 SHA-256；Pre-release 也算，草稿不算。改 tag 格式、发行包名或仓库地址（`AppIdentity.swift`），已安装的 App 就再也找不到更新。推送 tag 会触发发布；手动触发（workflow_dispatch）时输入 `1.2.3` 或 `v1.2.3`，工作流检出并发布**已存在的** `v1.2.3` tag，不会从分支创建 tag 或 Release，tag 不存在时直接失败。

## 无 Developer ID（当前默认路径）

不配置任何签名 Secret 时，打 tag 或手动触发都会正常完成：`scripts/verify.zsh`（测试、生命周期、Swift 契约、构建与内容扫描）→ SBOM → 打包 → 发布。产物是**临时签名**的 App，会被标记为 Pre-release，Release 说明里会附上首次打开的操作步骤。

用户下载后需要在「系统设置 → 隐私与安全性」中点击一次「仍要打开」，详见 [README](README.md)。这类构建不得对外称为 Stable Release。

## 有 Developer ID

在仓库中配置以下 Secret 后，同一个工作流会自动启用签名、Hardened Runtime、公证和 staple：

- `CERTIFICATE_P12_BASE64`
- `CERTIFICATE_PASSWORD`
- `DEVELOPER_ID_APPLICATION`
- `APPLE_API_KEY_ID`
- `APPLE_API_ISSUER`
- `APPLE_API_PRIVATE_KEY`

只配置前三项会得到已签名但未公证的构建，仍按 Pre-release 发布，Release 说明会注明“已签名但未经公证”；六项齐全才会走完公证与 staple 并发布为正式 Release，Release 说明不附首次打开的提示。这些凭证属于各维护者自己的 Apple Developer 账户；Fork 不需要共享原作者凭证。

## 发布前检查

1. 核对 [CHANGELOG.md](CHANGELOG.md) 的未发布行为与版本，确认工作树不包含凭证、运行数据或私人配置。
2. 运行 `scripts/verify.zsh`，检查 App 内容扫描和测试结果。本机构建不代表发布成功，也不会安装 App。
3. 确认走临时签名还是 Developer ID 路径；完整配置对应 Secret，再推送版本 tag 触发工作流（或对已有 tag 手动触发）。不要在日志中输出凭证。
4. 检查工作流最终状态、ZIP、SBOM、Pre-release 标记；公证路径还须检查 staple 和 Gatekeeper 结果。
5. 用上一个发行版在「设置 → 关于」检查并安装更新，确认能装上、重新打开后版本号已变。

工作流以 `DEVELOPER_ID_APPLICATION` 判断是否签名；已签名且配置了 `APPLE_API_KEY_ID` 时才尝试公证。所走路径需要的其余凭证缺失会失败，不会自动降级。未完成公证的构建始终按 Pre-release 对待。

## 成功标准

当前支持三种路径，各自的成功标准：

- 临时签名（不配置签名 Secret）：内容门禁通过、测试全绿、SBOM 已上传、Release 标记为 Pre-release，说明附首次打开步骤。
- 仅签名（只配置前三项）：以上全部，外加 Developer ID + Hardened Runtime 签名有效；Release 仍标记为 Pre-release，说明注明“已签名但未经公证”。
- 签名 + 公证（六项齐全）：内容门禁、测试、SBOM 与签名同上，外加 Apple 公证成功、staple 成功、`spctl` 通过；Release 为正式版，说明不附首次打开提示。
