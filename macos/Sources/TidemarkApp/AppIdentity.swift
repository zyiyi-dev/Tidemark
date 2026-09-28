import Foundation

/// Single source of truth for the App's identity.
///
/// The same string is the `CFBundleIdentifier`, the Application Support and
/// Logs directory name, the notification namespace, and the `app_id` the
/// Python worker reports back over loopback.
enum AppIdentity {
    /// Current identity.  Must stay equal to `APP_IDENTIFIER` in
    /// `backend/app/config.py`, the `CFBundleIdentifier` written by
    /// `scripts/build_app.zsh`, and `app_id` in
    /// `Resources/InstallDependencies.command`.
    static let bundleID = "io.github.zyiyidev.tidemark"
}
