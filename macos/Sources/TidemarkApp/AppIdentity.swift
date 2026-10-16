import Foundation

/// Single source of truth for the App's identity.
///
/// The same string is the `CFBundleIdentifier`, the Application Support and
/// Logs directory name, the notification namespace, and the `app_id` the
/// Python worker reports back over loopback.
enum AppIdentity {
    static let bundleID = "io.github.zyiyidev.tidemark"
}
