# 贡献与维护

## 验证入口

先按 [README 本地开发](README.md#本地开发) 准备环境。以下命令在仓库根目录执行：

- `scripts/verify.zsh`：完整验收。会重建并替换 `dist/Tidemark.app`，不会安装或启动它。
- `scripts/test_backend.zsh`：后端全套检查。追加 pytest 参数只跑定向测试，例如 `scripts/test_backend.zsh tests/test_native_worktree.py`。
- `scripts/test_swift_contracts.zsh --filter APIClientContractTests`：定向 Swift 测试。新套件放在 `AppTests` 下，参见 [APIClientContractTests.swift](macos/Tests/TidemarkAppTests/APIClientContractTests.swift)。
- `python3 scripts/check_worktree.py` 和 `git diff --check`：工作树与格式。纯文档改动另跑 `scripts/test_backend.zsh tests/test_maintenance_contracts.py -k guide`。
- `scripts/build_app.zsh`：只构建，不代替验收。

代码、依赖、产品提示词或脚本变更，先用隔离测试复现，再跑完整验收。说明未验证的部分；替身测试不能证明线上效果。

## 文档分工

用户可见变化按能力合并到 [CHANGELOG](CHANGELOG.md) 未发布段。安装与使用见 [README](README.md)，设计取舍见 [架构](ARCHITECTURE.md)，签名与发版见 [发行指南](RELEASING.md)。产品笔记规则 [note_policy.md](backend/app/resources/note_policy.md) 会发给模型，修改时说明对新草稿的影响。
