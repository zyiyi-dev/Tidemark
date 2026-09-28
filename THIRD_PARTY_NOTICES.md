# 第三方说明

各组件仍受其各自许可证与条款约束。本项目自身的许可见 [LICENSE](LICENSE) 与 [NOTICE](NOTICE)。

## 随 App 打包

`Tidemark.app` 只包含本项目自己的 Swift 可执行文件、资源、`backend/` 下的 Python 源码、`InstallDependencies.command`、运行依赖锁 `requirements.runtime.lock`，以及 `LICENSE`、`NOTICE` 和本文件（位于 `Contents/Resources`）。客户端只链接 macOS 系统框架（SwiftUI、AppKit、Foundation、CryptoKit 等），不打包任何第三方库或 Python 解释器。

## 安装时下载：Python 运行依赖

`InstallDependencies.command` 按 `backend/requirements.runtime.lock` 用 `pip --require-hashes --only-binary` 从 PyPI 下载下列 wheel，装进用户 Application Support 下的独立环境。它们不在 App 包里。

许可证与上游地址取自本机 `backend/.venv` 中对应版本已安装包的元数据（`METADATA` 的 License-Expression / License / 许可证分类，以及随包的 `LICENSE` 文件）。

| 组件 | 版本 | 许可证 | 上游 |
|---|---|---|---|
| annotated-doc | 0.0.4 | MIT | https://github.com/fastapi/annotated-doc |
| annotated-types | 0.7.0 | MIT | https://github.com/annotated-types/annotated-types |
| anyio | 4.14.2 | MIT | https://github.com/agronholm/anyio |
| certifi | 2026.6.17 | MPL-2.0 | https://github.com/certifi/python-certifi |
| click | 8.4.2 | BSD-3-Clause | https://github.com/pallets/click |
| fastapi | 0.139.2 | MIT | https://github.com/fastapi/fastapi |
| h11 | 0.16.0 | MIT | https://github.com/python-hyper/h11 |
| httpcore | 1.0.9 | BSD-3-Clause | https://github.com/encode/httpcore |
| httpx | 0.28.1 | BSD-3-Clause | https://github.com/encode/httpx |
| idna | 3.18 | BSD-3-Clause | https://github.com/kjd/idna |
| pydantic | 2.13.4 | MIT | https://github.com/pydantic/pydantic |
| pydantic_core | 2.46.4 | MIT | https://github.com/pydantic/pydantic/tree/main/pydantic-core |
| PyYAML | 6.0.3 | MIT | https://github.com/yaml/pyyaml |
| starlette | 1.3.1 | BSD-3-Clause | https://github.com/Kludex/starlette |
| typing-inspection | 0.4.2 | MIT | https://github.com/pydantic/typing-inspection |
| typing_extensions | 4.16.0 | PSF-2.0 | https://github.com/python/typing_extensions |
| uvicorn | 0.51.0 | BSD-3-Clause | https://github.com/Kludex/uvicorn |
| websockets | 16.1.1 | BSD-3-Clause | https://github.com/python-websockets/websockets |
| yt-dlp | 2026.7.4 | Unlicense | https://github.com/yt-dlp/yt-dlp |

`backend/requirements.lock` 中其余仅用于测试的包（如 pytest）只装进开发用的 `backend/.venv`，不随 App 分发，也不由安装器下载。

## 安装时下载：系统工具

`InstallDependencies.command` 只安装缺失项，不在 App 包内：

- Homebrew：使用固定提交并以 SHA-256 校验官方安装脚本（https://github.com/Homebrew/install）。本机没有它的包元数据，许可证以上游仓库为准。
- Homebrew 公式 `python@3.13` 与 `ffmpeg`：滚动版本，许可证以安装时 Homebrew 给出的为准（FFmpeg 的许可取决于构建配置）。本仓库不记录其版本，安装后以能力检测为准。
- 未找到 Google Chrome 或 Chromium 时，经 Homebrew cask 安装 Google Chrome，受 Google 的服务条款约束。
