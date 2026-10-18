import Foundation

extension CreateJobsResponse {
    /// Failures that can go back to Clawd's pile, which needs a URL.
    var submissionFailures: [SubmissionFailure] {
        failed.filter { !$0.url.isEmpty }.map {
            SubmissionFailure(url: $0.url, reason: $0.reason ?? "提交失败")
        }
    }

    var summaryBanner: (message: AppText, kind: Banner.Kind) {
        let key = switch (skipped.isEmpty, failed.isEmpty) {
        case (true, true): "已提交 {submitted} 条，正在整理。"
        case (false, true): "已提交 {submitted} 条，跳过 {skipped} 条重复链接，正在整理。"
        case (true, false): "已提交 {submitted} 条，{failed} 条提交失败；成功任务正在整理。"
        case (false, false): "已提交 {submitted} 条，跳过 {skipped} 条重复链接，{failed} 条提交失败；成功任务正在整理。"
        }
        let counts: [String: AppText] = [
            "submitted": .number(jobs.count), "skipped": .number(skipped.count), "failed": .number(failed.count),
        ]
        return (.localized(key, counts), failed.isEmpty ? .success : .error)
    }
}

extension NoteLocator {
    /// `obsidian://open` by the absolute path the worker checked against the Vault.
    var obsidianURL: URL? {
        var components = URLComponents()
        components.scheme = "obsidian"
        components.host = "open"
        components.queryItems = [URLQueryItem(name: "path", value: absolutePath)]
        return components.url
    }
}
