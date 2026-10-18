import Foundation

/// Single source of truth for the App's identity.
///
/// The same string is the `CFBundleIdentifier`, the Application Support and
/// Logs directory name, the notification namespace, and the `app_id` the
/// Python worker reports back over loopback.
enum AppIdentity {
    static let bundleID = "io.github.zyiyidev.tidemark"
    static let author = "zyiyi-dev"
    /// Where the source lives and releases are published; updates come from here.
    static let repository = "\(author)/Tidemark"
    static let authorPage = URL(string: "https://github.com/\(author)")!
    static let repositoryPage = URL(string: "https://github.com/\(repository)")!
}
