import Foundation

/// The App's SwiftPM resource bundle. The generated `Bundle.module` looks only
/// beside the `.app` and in the absolute build directory, and traps when both
/// are missing, so a packaged App would never find its own resources.
enum AppResources {
    static let bundleName = "Tidemark_TidemarkApp.bundle"

    static let bundle: Bundle? = locate(from: .main)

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
