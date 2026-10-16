# 第三方说明

各组件仍受其各自许可证与条款约束。本项目自身的许可见 [LICENSE](LICENSE) 与 [NOTICE](NOTICE)。

## 随 App 打包

`Tidemark.app` 只包含本项目自己的 Swift 可执行文件（App 与语音识别 helper `TidemarkSpeech`）、资源、`backend/` 下的 Python 源码、`InstallDependencies.command`、`InstallLocalSpeechModel.command`、运行依赖锁 `requirements.runtime.lock`，以及 `LICENSE`、`NOTICE` 和本文件（位于 `Contents/Resources`）。客户端只链接 macOS 系统框架（SwiftUI、AppKit、Foundation、CryptoKit、Speech、AVFoundation 等），不打包任何第三方库或 Python 解释器。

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
| deno | 2.9.7 | MIT | https://github.com/denoland/deno |
| fastapi | 0.139.2 | MIT | https://github.com/fastapi/fastapi |
| h11 | 0.16.0 | MIT | https://github.com/python-hyper/h11 |
| httpcore | 1.0.9 | BSD-3-Clause | https://github.com/encode/httpcore |
| httpx | 0.28.1 | BSD-3-Clause | https://github.com/encode/httpx |
| idna | 3.18 | BSD-3-Clause | https://github.com/kjd/idna |
| pydantic | 2.13.4 | MIT | https://github.com/pydantic/pydantic |
| pydantic_core | 2.46.4 | MIT | https://github.com/pydantic/pydantic/tree/main/pydantic-core |
| PyYAML | 6.0.3 | MIT | https://github.com/yaml/pyyaml |
| sherpa-onnx | 1.13.8 | Apache-2.0 | https://github.com/k2-fsa/sherpa-onnx |
| sherpa-onnx-core | 1.13.8 | Apache-2.0 | https://github.com/k2-fsa/sherpa-onnx |
| starlette | 1.3.1 | BSD-3-Clause | https://github.com/Kludex/starlette |
| typing-inspection | 0.4.2 | MIT | https://github.com/pydantic/typing-inspection |
| typing_extensions | 4.16.0 | PSF-2.0 | https://github.com/python/typing_extensions |
| uvicorn | 0.51.0 | BSD-3-Clause | https://github.com/Kludex/uvicorn |
| websockets | 16.1.1 | BSD-3-Clause | https://github.com/python-websockets/websockets |
| yt-dlp | 2026.7.4 | Unlicense | https://github.com/yt-dlp/yt-dlp |
| yt-dlp-ejs | 0.8.0 | Unlicense AND MIT AND ISC | https://github.com/yt-dlp/ejs |

`backend/requirements.lock` 中其余仅用于测试的包（如 pytest）只装进开发用的 `backend/.venv`，不随 App 分发，也不由安装器下载。

## 用户选择下载：本机转写模型

只有用户在设置里点「下载模型…」，`InstallLocalSpeechModel.command` 才从 sherpa-onnx 的 GitHub 发布页下载 `sherpa-onnx-qwen3-asr-0.6B-int8-2026-03-25`（固定 URL、大小与 SHA-256），装进 Application Support 下的 `Models/`。它是阿里通义千问 Qwen3-ASR 0.6B（Apache-2.0，https://huggingface.co/Qwen/Qwen3-ASR-0.6B）由 sherpa-onnx（https://github.com/k2-fsa/sherpa-onnx）导出的 int8 版本，不在 App 包里，也不是运行的必需项。

## 安装时下载：系统工具

`InstallDependencies.command` 只安装缺失项，不在 App 包内：

- Homebrew：使用固定提交并以 SHA-256 校验官方安装脚本（https://github.com/Homebrew/install）。本机没有它的包元数据，许可证以上游仓库为准。
- Homebrew 公式 `python@3.13` 与 `ffmpeg`：滚动版本，许可证以安装时 Homebrew 给出的为准（FFmpeg 的许可取决于构建配置）。本仓库不记录其版本，安装后以能力检测为准。
- 未找到 Google Chrome 或 Chromium 时，经 Homebrew cask 安装 Google Chrome，受 Google 的服务条款约束。
