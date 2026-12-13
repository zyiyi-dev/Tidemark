# 设计取舍

[SwiftUI 客户端](macos/Sources/TidemarkApp) 管理工作区和凭证；[Python worker](backend/app) 管理视频、模型、任务库与 Vault。两端的消息、版本和状态约束见[跨语言契约](backend/tests/test_cross_language_contracts.py)。

## 任务与草稿

文件系统和 SQLite 不能一起提交。取消要等当前文件操作完成，但等待不等于事务。崩溃恢复不能把用户自己写的同内容笔记当作任务产物；宁可留下待核对的副本，也不要误删。见[写入与恢复](backend/tests/test_vault.py)、[任务状态](backend/tests/test_pipeline_state.py)和[重试恢复](backend/tests/test_pipeline_recovery.py)。

## Vault 与移动

移动只针对用户明确选中的成功任务。跨卷无法安全链接时保留原件，索引失败也不反向改动笔记。其他笔记的路径链接需在 Obsidian 核对。[移动与取消测试](backend/tests/test_main_actions.py)

## 对账与索引

索引和正文摘录分别授权。整理模型最多收到 5 条匹配的标题与相对路径；增强模式每条最多 1,200 字、合计 6,000 字。联网核实不接收这些内容。[检索上限](backend/tests/test_vault_index.py) · [授权边界](backend/tests/test_organizer.py)

## 界面分层

系统控件优先，玻璃用于操作层，内容保持易读；手绘只点缀，复用现有笔触。离线预览可能漏画细线和玻璃底，精细视觉判断以真机为准。

## 运行数据与发行边界

数据、模型和运行环境在 `~/Library/Application Support/io.github.zyiyidev.tidemark/`，日志在 `~/Library/Logs/io.github.zyiyidev.tidemark/`。改存储格式时，优先保留待确认草稿，避免因重做而重复计费。旧文件只清理已发行且确认不再引用的版本。[兼容性测试](backend/tests/test_strict_reading.py) · [凭证与信任边界](SECURITY.md) · [发布](RELEASING.md)
