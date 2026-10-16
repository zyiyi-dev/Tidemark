# 贡献与维护

底线、文档导航和常见坑见 [AGENTS.md](AGENTS.md)。模块职责见 [ARCHITECTURE.md](ARCHITECTURE.md)。

## 验证入口

先按 [README 本地开发](README.md#本地开发) 创建 `backend/.venv`。

| 目的 | 命令 | 范围 |
|---|---|---|
| 完整验收 | `scripts/verify.zsh` | 依次跑下面两项测试、Release 构建、包扫描、工作树检查 |
| 后端测试 | `scripts/test_backend.zsh [pytest 参数]` | 不带参数：Python 回归、compileall、worker spawn/HMAC/进程组、API/实例锁、合成性能探针；带参数：只把参数交给 pytest，如 `scripts/test_backend.zsh tests/test_video_downloader.py -k cache` |
| 仅客户端契约 | `scripts/test_swift_contracts.zsh` | 无真实系统服务的契约与离线 SwiftUI 渲染；加 `TIDEMARK_CAPTURE_UI=1` 导出临时预览图 |
| 工作树门禁 | `python3 scripts/check_worktree.py` | 禁止追踪的运行数据、疑似 API Key、行尾空白 |
| 构建本机 App | `scripts/build_app.zsh` | 生成 `dist/Tidemark.app`，不等于测试通过、安装或发布 |

- 纯文档：与源码一致、相对链接可打开、`git diff --check`、`python3 scripts/check_worktree.py`。不必跑回归或构建 App。
- 代码、运行时提示词、依赖、构建和发布脚本：先跑相关定向测试，再跑 `scripts/verify.zsh`。修 bug 先补能复现的隔离回归；跨进程 API 改动覆盖请求字段、响应解码和错误状态。
- `scripts/test_backend.zsh` 设置 TEST_MODE、唯一临时根、网络禁用和缓存位置，退出时删除临时根。不要另起一套缺少隔离的 worker。
- 定向跑 pytest 也用 `scripts/test_backend.zsh`，不直接调用 pytest：只靠 `conftest.py` 自建的临时根时，启动 worker 子进程的测试会失败，仓库里还会留下 `__pycache__` 和 `.pytest_cache`。
- 用户改变行为目标时，同步修改保护旧行为的测试；仍适用的数据与安全检查保留。
- 环境缺失无法验证时，报告阻塞点和已完成的检查，不用构建代替测试。

测试位置：后端 `backend/tests/`；客户端 `macos/Tests/TidemarkAppTests/`，按领域分文件，`main.swift` 的 `main()` 按顺序调用全部测试，漏调用或调用不存在的测试会被 `scripts/test_swift_contracts.zsh` 拦下；新增测试文件时加入该脚本的 `swiftc` 编译列表。合成样本只检查确定性处理是否保留语义。性能探针只打印隔离环境下的有界耗时，不设门槛。

构建脚本使用 SwiftPM native 构建系统，以保留客户端直接加载的 `Assets.xcassets`。可用 `SDKROOT` 指定本机 SDK。换构建系统时须同时调整图标加载与包扫描。

## 运行时提示词

`backend/app/resources/note_policy.md` 是发给模型的产品规则。修改时说明对新草稿的影响，并更新相关格式、协议或质量回归。已保存的笔记不重写。

## 文档分工

同一事实只在 [AGENTS.md 的文档导航](AGENTS.md#文档导航) 所指的那一处详写，其他文档链接过去。只和单个文件有关的实现细节写成该文件的注释。新增、删除或重命名模块时更新 [ARCHITECTURE.md](ARCHITECTURE.md) 的定位表并搜残留引用。
