import Foundation

/// The App's SwiftPM resource bundle. The generated `Bundle.module` looks only
/// beside the `.app` and in the absolute build directory, and traps when both
/// are missing, so a packaged App would never find its own resources.
enum AppResources {
    static let bundleName = "Tidemark_TidemarkApp.bundle"

    #if DEBUG
    /// `swift test` loads this code from a test bundle inside SwiftPM's helper
    /// tool, so `.main` is the helper; the build directory holding the test
    /// bundle has the development layout.
    static let bundle: Bundle? = locate(from: .main)
        ?? Bundle(url: Bundle(for: BundleToken.self).bundleURL.deletingLastPathComponent()).flatMap(locate(from:))
    private final class BundleToken {}
    #else
    static let bundle: Bundle? = locate(from: .main)
    #endif

    /// A packaged App keeps the bundle in `Contents/Resources`; a development
    /// build keeps it beside the bare executable, where `resourceURL` and
    /// `bundleURL` both point at the build directory.
    static func locate(from main: Bundle) -> Bundle? {
        [main.resourceURL, main.bundleURL]
            .compactMap { $0?.appending(path: bundleName) }
            .lazy
            .compactMap(Bundle.init(url:))
            .first
    }
}
