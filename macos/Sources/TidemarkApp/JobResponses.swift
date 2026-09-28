import Foundation

extension CreateJobsResponse {
    /// Failures that can go back to Clawd's pile, which needs a URL.
    var submissionFailures: [SubmissionFailure] {
        failed.filter { !$0.url.isEmpty }.map {
            SubmissionFailure(url: $0.url, reason: $0.reason.isEmpty ? "提交失败" : $0.reason)
        }
    }

    var summaryBanner: (message: String, kind: Banner.Kind) {
        var summary = "已提交 \(jobs.count) 条"
        if !skipped.isEmpty { summary += "，跳过 \(skipped.count) 条重复链接" }
        if !failed.isEmpty { summary += "，\(failed.count) 条提交失败" }
        return (
            summary + (failed.isEmpty ? "，正在整理。" : "；成功任务正在整理。"),
            failed.isEmpty ? .success : .error
        )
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
