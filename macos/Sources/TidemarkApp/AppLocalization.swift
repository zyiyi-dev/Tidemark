import Foundation

enum AppLocalization {
    private static let englishBundle: Bundle? = {
        AppResources.bundle?.path(forResource: AppLanguage.english.rawValue, ofType: "lproj")
            .flatMap(Bundle.init(path:))
    }()

    static func text(_ source: String, language: AppLanguage) -> String {
        guard language == .english else { return source }
        let exact = localizedResource(source)
        if exact != source { return exact }
        return translatedTemplate(source) ?? source
    }

    /// Elapsed time, formatted from the number rather than translated from a
    /// Chinese label.
    static func duration(_ seconds: Double, language: AppLanguage) -> String {
        let total = max(Int(seconds.rounded()), 0)
        let minutes = total / 60
        let remainder = total % 60
        switch (language, minutes) {
        case (.english, 0): return "\(remainder) sec"
        case (.english, _): return "\(minutes) min \(remainder) sec"
        case (.chinese, 0): return "\(remainder) 秒"
        case (.chinese, _): return "\(minutes) 分 \(remainder) 秒"
        }
    }

    private static func localizedResource(_ key: String) -> String {
        guard let bundle = englishBundle else { return key }
        return bundle.localizedString(forKey: key, value: key, table: nil)
    }

    private static func translatedTemplate(_ source: String) -> String? {
        for (expression, replacement) in templates {
            guard let groups = captures(expression, in: source) else { continue }
            return filled(replacement, with: groups)
        }
        return nil
    }

    private static let placeholder = compiled(#"\$([0-9])|\{([0-9])\}|\[([0-9])\]"#)

    /// `$n` keeps a capture as is (user or model content), `{n}` translates it
    /// as one App or worker message, and `[n]` translates each item of a
    /// "；"-joined list of such messages.  Only fixed text goes in `{n}`/`[n]`:
    /// a user title that happens to equal a key must not be translated.
    private static func filled(_ replacement: String, with groups: [String]) -> String {
        guard let placeholder else { return replacement }
        var result = ""
        var rest = replacement[...]
        let range = NSRange(replacement.startIndex..., in: replacement)
        for match in placeholder.matches(in: replacement, range: range) {
            guard let whole = Range(match.range, in: replacement) else { continue }
            result += replacement[rest.startIndex..<whole.lowerBound]
            rest = replacement[whole.upperBound...]
            // Exactly one of the three alternatives matched; its capture holds the digit.
            guard let kind = (1...3).first(where: { match.range(at: $0).location != NSNotFound }),
                  let digit = Range(match.range(at: kind), in: replacement),
                  let number = Int(replacement[digit]), groups.indices.contains(number - 1) else { continue }
            let group = groups[number - 1]
            switch kind {
            case 2: result += text(group, language: .english)
            case 3:
                let items = group.components(separatedBy: "；").map { text($0, language: .english) }
                // Whole sentences already end with a period; fragments need a separator.
                result += items.joined(separator: items.allSatisfy { $0.hasSuffix(".") } ? " " : "; ")
            default: result += group
            }
        }
        return result + rest
    }

    private static let templates: [(NSRegularExpression, String)] = [
            // Checked first: they wrap other messages that templates below would match.
            (#"^工作区「(.+)」的 Vault 不可用：(.+)$"#, "The Vault for workspace “$1” is unavailable: {2}"),
            (#"^(.+)（临时文件已清理）$"#, "{1} (temporary files cleaned)"),
            // Worker stages and errors that embed a value or another message.
            (#"^联网核实 (.+)$"#, "Web verification: $1"),
            (#"^(.+?)下载失败：(.+)$"#, "{1} download failed: {2}"),
            (#"^获取(.+)视频$"#, "Fetching {1} video"),
            (#"^本机转写中（(.+)，([0-9]+)%）$"#, "Transcribing on this Mac ({1}, $2%)"),
            (#"^本机转写中（(.+)）$"#, "Transcribing on this Mac ({1})"),
            (#"^理解画面：细看 ([0-9]+)/([0-9]+) 处$"#, "Reading the picture: close look $1/$2"),
            (#"^不是本机转写引擎：(.+)$"#, "Not an on-device transcription engine: $1"),
            (#"^未找到 (.+)，请安装 ffmpeg 后重试$"#, "$1 was not found. Install ffmpeg and try again."),
            (#"^Apple 语音识别不支持这个视频的语言（(.+)），请改用 Qwen3-ASR 或云端转写$"#, "Apple Speech doesn't support this video's language ($1). Use Qwen3-ASR or cloud transcription instead."),
            (#"^读取媒体信息超时（超过 ([0-9]+) 秒），视频可能已损坏，请稍后重试或更换视频链接$"#, "Reading media information timed out (over $1 sec). The video may be damaged; try again later or use another link."),
            (#"^音频提取超时（超过 ([0-9]+) 秒），视频可能已损坏，请稍后重试或更换视频链接$"#, "Audio extraction timed out (over $1 sec). The video may be damaged; try again later or use another link."),
            (#"^视频时长超过限制（最大 (.+)）$"#, "The video exceeds the duration limit (maximum {1})"),
            (#"^([0-9]+) 分钟$"#, "$1 min"),
            (#"^建议目录“(.+)”需用户确认后创建$"#, "The suggested folder “$1” is created only after you confirm it"),
            (#"^匿名浏览器命令超时（(.+)）$"#, "The anonymous browser command timed out ($1)"),
            (#"^公开视频媒体下载网络中断（(.+)）$"#, "The public video media download was interrupted by a network error ($1)"),
            (#"^转写任务失败：(.+)$"#, "Transcription task failed: $1"),
            (#"^转写任务等待超过 ([0-9]+) 分钟，请稍后重试$"#, "The transcription task waited more than $1 minutes. Try again later."),
            (#"^调用(.+)时网络连接中断，已尝试 ([0-9]+) 次：(.+)$"#, "The network connection to {1} was interrupted after $2 attempts: $3"),
            (#"^调用(.+)时网络连接中断：(.+)$"#, "The network connection to {1} was interrupted: $2"),
            (#"^调用(.+)失败$"#, "Request to {1} failed"),
            (#"^百炼搜索使用的内置模型 (.+) 已不可用。请在设置中配置 Firecrawl，或更新 Tidemark。$"#, "The built-in model $1 used by Bailian search is no longer available. Configure Firecrawl in Settings, or update Tidemark."),
            (#"^内置整理模型 (.+) 已不可用。请在设置中配置自定义整理模型，或更新 Tidemark。$"#, "The built-in organization model $1 is no longer available. Configure a custom organization model in Settings, or update Tidemark."),
            (#"^内置画面理解模型 (.+) 已不可用。请在设置中关闭视频理解，或更新 Tidemark。$"#, "The built-in vision model $1 is no longer available. Turn off video understanding in Settings, or update Tidemark."),
            (#"^模型服务处理失败（(.+)）$"#, "The model service failed to process the request ($1)"),
            (#"^模型服务按内容安全策略拒绝了本次请求（(.+)）$"#, "The model service refused the request under its content safety policy ($1)"),
            (#"^模型服务按内容安全策略中止了输出（(.+)），内容不完整$"#, "The model service stopped the output under its content safety policy ($1); the content is incomplete"),
            (#"^模型输出提前结束，内容不完整（(.+)）$"#, "The model output ended early; the content is incomplete ($1)"),
            (#"^Firecrawl 调用失败（(.+)）$"#, "Firecrawl call failed ($1)"),
            (#"^一次最多提交 ([0-9]+) 条链接$"#, "You can submit at most $1 links at a time"),
            (#"^草稿未通过检查：(.+)$"#, "The draft failed checks: [1]"),
            (#"^无法准备任务临时目录：(.+)$"#, "Unable to prepare the job's temporary folder: {1}"),
            (#"^未知流水线阶段：(.+)$"#, "Unknown pipeline stage: $1"),
            (#"^分类目录暂时无法检查：(.+?)：(.+)$"#, "The category folder cannot be checked right now: $1: {2}"),
            (#"^目标分类未登记或未启用：(.+)$"#, "The destination category is not registered or not enabled: $1"),
            (#"^目标分类未登记或禁止写入：(.+)$"#, "The destination category is not registered or cannot be written: $1"),
            (#"^目标分类目录不存在：(.+)$"#, "The destination category folder does not exist: $1"),
            (#"^目标目录存在同名笔记：(.+)$"#, "A note with the same name already exists in the destination folder: $1"),
            (#"^同名笔记已存在且内容不同：(.+)$"#, "A different note with the same name already exists: $1"),
            (#"^同名笔记已存在：(.+)$"#, "A note with the same name already exists: $1"),
            (#"^新目录路径不安全：(.+)。$"#, "The new folder path is unsafe: {1}."),
            (#"^子目录路径不安全：(.+)。$"#, "The subfolder path is unsafe: {1}."),
            (#"^低置信度目录不存在：(.+)$"#, "The low-confidence folder does not exist: $1"),
            (#"^Vault 中存在规范化后重名的目录：(.+)$"#, "The Vault has folders whose names collide after normalization: $1"),
            // Client messages that embed a value or another message.
            (#"^工作区「(.+)」的低置信度目录“(.+)”已被删除。$"#, "The low-confidence folder “$2” for workspace “$1” was deleted."),
            (#"^工作区扫描失败：(.+)$"#, "Workspace scan failed: $1"),
            (#"^低置信度目录“(.+)”已被删除；请恢复目录或重新配置工作区。$"#, "The low-confidence folder “$1” was deleted. Restore it or reconfigure the workspace."),
            (#"^本地工作区状态更新失败：(.+)$"#, "Unable to update the local workspace state: $1"),
            (#"(?s)^工作台启动失败\n\n(.+)\n\n完整日志：\n(.+)$"#, "Workbench startup failed\n\n$1\n\nFull log:\n$2"),
            (#"(?s)^没有找到 Python 环境：\n(.+)\n请先按 README 安装依赖。$"#, "Python environment not found:\n$1\nInstall the dependencies in README first."),
            (#"(?s)^没有找到后端启动文件：\n(.+)$"#, "Worker startup file not found:\n$1"),
            (#"^无法删除「(.+)」：(.+)$"#, "Unable to delete “$1”: {2}"),
            // Request validation (HTTP 422); several fields are joined with "；".
            (#"^([^；]+(?:过长|过短|不能为空|不符合要求)[^；]*。(?:；[^；]+。)+)$"#, "[1]"),
            (#"^(.+?) ?过长，最多 ([0-9]+) 个字符。$"#, "{1} is too long; the maximum is $2 characters."),
            (#"^(.+?) ?过长。$"#, "{1} is too long."),
            (#"^(.+?) ?过短，至少 ([0-9]+) 个字符。$"#, "{1} is too short; the minimum is $2 characters."),
            (#"^(.+?) ?过短。$"#, "{1} is too short."),
            (#"^(.+?) ?不能为空。$"#, "{1} cannot be empty."),
            (#"^(.+?) ?不符合要求。$"#, "{1} is invalid."),
            (#"^服务状态：(.+)$"#, "Service status: $1"),
            (#"^正在检查(.+)$"#, "Checking $1"),
            (#"^检查(.+)$"#, "Check $1"),
            (#"^使用上级 Vault：(.+)$"#, "Use Parent Vault: $1"),
            (#"^将复用 ([0-9]+) 个现有目录，不移动旧笔记。$"#, "Reuse $1 existing folders without moving old notes."),
            (#"^检测到上级 Obsidian Vault：(.+)$"#, "Found a parent Obsidian Vault: $1"),
            (#"^搜索 ([0-9]+)$"#, "Search $1"),
            (#"^检索证据（([0-9]+)）$"#, "Research findings ($1)"),
            (#"^读页 ([0-9]+)$"#, "Reads $1"),
            (#"^今天录入 ([0-9]+) 条$"#, "$1 stored today"),
            (#"^Clawd 嘴里有 ([0-9]+) 条链接$"#, "Clawd is holding $1 links"),
            (#"^举着 ([0-9]+) 条$"#, "Holding $1"),
            (#"^有 ([0-9]+) 条没被收下，点这里看看$"#, "$1 weren't taken; click to see why"),
            (#"^检索耗时 (.+)$"#, "Research time $1"),
            (#"^当前：(.+)$"#, "Current: $1"),
            (#"^原因：(.+)$"#, "Reason: {1}"),
            (#"^创建“(.+)”并保存$"#, "Create “$1” and save"),
            (#"^创建「(.+)」$"#, "Create “$1”"),
            (#"^计划目录：(.+)$"#, "Planned folder: $1"),
            (#"^相关元数据 ([0-9]+) 篇 · 正文摘录 ([0-9]+) 篇 / ([0-9]+) 字$"#, "$1 related metadata notes · $2 excerpts / $3 characters"),
            (#"^建议新分类：(.+)$"#, "Suggested new category: $1"),
            (#"^已索引 ([0-9]+) 篇 · 上次变化 ([0-9]+) 项$"#, "$1 indexed notes · $2 changes in last sync"),
            (#"^目录同步 (.+)$"#, "Folder sync $1"),
            (#"^索引同步 (.+)$"#, "Index sync $1"),
            (#"^最近同步 (.+)$"#, "Last synced $1"),
            // Search test results: the provider label and the worker's message are fixed text.
            (#"^(百炼搜索|Firecrawl) 可用：(.+)$"#, "{1} available: {2}"),
            (#"^(百炼搜索|Firecrawl) 失败：(.+)$"#, "{1} failed: {2}"),
            (#"^(.+) 可用：(.+)$"#, "$1 available: $2"),
            (#"^(.+) 失败：(.+)$"#, "$1 failed: $2"),
            (#"^(.+) 可用$"#, "$1 available"),
            (#"^(.+) 失败$"#, "$1 failed"),
            (#"^([0-9]+) 条链接$"#, "$1 links"),
            (#"^云端转写中（已等待 ([0-9]+):([0-9]{2})）$"#, "Cloud transcription in progress (waited $1:$2)"),
            (#"^视频体积超过限制（最大 (.+)）$"#, "The video exceeds the size limit (maximum $1)"),
            (#"^公开视频媒体下载失败（HTTP ([0-9]+)）$"#, "Public video download failed (HTTP $1)"),
            (#"^请求失败（HTTP ([0-9]+)）$"#, "Request failed (HTTP $1)"),
            (#"^无法保存凭证：(.+)$"#, "Unable to save credentials: $1"),
            (#"^无法写入凭证文件：(.+)$"#, "Unable to write the credential file: $1"),
            (#"^整理模型：(.+)$"#, "Organization model: {1}"),
            (#"^临时文件清理失败：(.+)$"#, "Unable to clean temporary files: {1}"),
            (#"^整理结果未通过验收：(.+)$"#, "The organized result failed validation: [1]"),
            (#"^带质量提示的成品未通过机械验收：(.+)$"#, "The result with quality warnings failed mechanical validation: [1]"),
            (#"^已耗时 (.+)$"#, "Elapsed $1"),
            (#"^本阶段 (.+)$"#, "This stage $1"),
            (#"^([0-9]+) 秒$"#, "$1 sec"),
            (#"^([0-9]+) 分 ([0-9]+) 秒$"#, "$1 min $2 sec"),
            (#"^音频 ([0-9]+) 秒$"#, "Audio $1 sec"),
            (#"^输入 ([0-9]+) · 输出 ([0-9]+)$"#, "Input $1 · Output $2"),
            (#"^内容复核 (.+)$"#, "Content review $1"),
            (#"^未触发内容复核$"#, "Content review not used"),
            (#"^归档 (.+)$"#, "Filed in $1"),
            (#"^画面理解未完成：(.+)$"#, "Picture reading incomplete: {1}"),
            (#"^画面补充 ([0-9]+) 条$"#, "$1 picture notes"),
            (#"^视觉模型：(.+)$"#, "Vision model: $1"),
            (#"^质量提示 ([0-9]+) 项$"#, "$1 quality warnings"),
            (#"^录入时间 (.+)$"#, "Completed $1"),
            (#"^最近处理 (.+)$"#, "Last processed $1"),
            (#"^([0-9]+)% 实色$"#, "$1% solid"),
            (#"^([0-9]+)% 模糊$"#, "$1% blurred"),
            (#"^(.+)需要处理$"#, "$1 needs attention"),
            (#"^已取消，停在(.+)$"#, "Cancelled at $1"),
            (#"^当前(.+)$"#, "Current: $1"),
            (#"^已提交 ([0-9]+) 条，正在整理。$"#, "Submitted $1 links; organizing now."),
            (#"^已提交 ([0-9]+) 条，跳过 ([0-9]+) 条重复链接，正在整理。$"#, "Submitted $1 links and skipped $2 duplicates; organizing now."),
            (#"^已提交 ([0-9]+) 条，([0-9]+) 条提交失败；成功任务正在整理。$"#, "Submitted $1 links; $2 failed. Successful jobs are being organized."),
            (#"^已提交 ([0-9]+) 条，跳过 ([0-9]+) 条重复链接，([0-9]+) 条提交失败；成功任务正在整理。$"#, "Submitted $1 links, skipped $2 duplicates, and $3 failed. Successful jobs are being organized."),
            (#"^([0-9]+) tokens$"#, "$1 tokens"),
            (#"^正在录入 ([0-9]+) 个视频$"#, "Ingesting $1 videos"),
            (#"^([0-9]+) 个视频排队中$"#, "$1 videos queued"),
            // DashScope HTTP failures: a fixed prefix plus the status or the service's own message.
            (#"^(.+?失败)（HTTP ([0-9]+)）$"#, "{1} (HTTP $2)"),
            (#"^(.+?失败)：(.+)$"#, "{1}: $2"),
        ].compactMap { pattern, replacement in
            compiled(pattern).map { ($0, replacement) }
        }

    private static func compiled(_ pattern: String) -> NSRegularExpression? {
        try? NSRegularExpression(pattern: pattern)
    }

    private static func captures(_ expression: NSRegularExpression?, in source: String) -> [String]? {
        guard let expression,
              let match = expression.firstMatch(in: source, range: NSRange(source.startIndex..., in: source)) else {
            return nil
        }
        return (1..<match.numberOfRanges).map { index in
            Range(match.range(at: index), in: source).map { String(source[$0]) } ?? ""
        }
    }
}

extension String {
    func localizedDisplay(for language: AppLanguage) -> String {
        AppLocalization.text(self, language: language)
    }
}
