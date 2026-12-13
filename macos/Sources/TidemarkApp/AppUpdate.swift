import CryptoKit
import Foundation
import Security

/// `MAJOR.MINOR.PATCH`, the only form the release workflow tags.
struct AppVersion: Comparable, Hashable, Sendable, CustomStringConvertible {
    let components: [Int]

    /// Takes the bundle's `1.2.3` and the tag's `v1.2.3`.
    init?(_ text: String) {
        let parts = (text.hasPrefix("v") ? text.dropFirst() : Substring(text))
            .split(separator: ".", omittingEmptySubsequences: false)
        let numbers = parts.compactMap { part in
            part.unicodeScalars.allSatisfy { ("0"..."9").contains($0) } ? Int(part) : nil
        }
        guard parts.count == 3, numbers.count == 3 else { return nil }
        components = numbers
    }

    /// Nil when the build has no version, as under `swift test`.
    static var running: AppVersion? {
        (Bundle.main.object(forInfoDictionaryKey: "CFBundleShortVersionString") as? String).flatMap(AppVersion.init)
    }

    static func < (lhs: Self, rhs: Self) -> Bool {
        lhs.components.lexicographicallyPrecedes(rhs.components)
    }

    var description: String { components.map(String.init).joined(separator: ".") }
}

/// A published release that carries the App archive.
struct AppRelease: Equatable, Sendable {
    let version: AppVersion
    let page: URL
    let archive: URL
    let archiveSize: Int
    /// Lowercase hex SHA-256 that GitHub recorded when the archive was uploaded.
    let sha256: String
}

protocol ReleaseSource: Sendable {
    func newestRelease() async throws -> AppRelease?
}

/// The GitHub Releases of this repository, the same place the README sends
/// people to download.
struct GitHubReleases: ReleaseSource {
    static let feed = URL(string: "https://api.github.com/repos/\(AppIdentity.repository)/releases?per_page=20")!
    /// What release.yml uploads. Renaming it strands every installed copy.
    static let archiveName = "tidemark-macos.zip"

    func newestRelease() async throws -> AppRelease? {
        var request = URLRequest(url: Self.feed)
        request.setValue("application/vnd.github+json", forHTTPHeaderField: "Accept")
        let data: Data
        let response: URLResponse
        do {
            (data, response) = try await AppUpdateInstaller.session.data(for: request)
        } catch {
            throw UpdateError.unreachable
        }
        // 404 until the repository is public, 403 when GitHub rate-limits.
        let status = (response as? HTTPURLResponse)?.statusCode ?? 0
        guard status == 200 else { throw UpdateError.refused(status: status) }
        return try Self.newest(in: data)
    }

    private struct Release: Decodable {
        let tagName: String
        let draft: Bool
        let htmlUrl: URL
        let assets: [Asset]
    }

    private struct Asset: Decodable {
        let name: String
        let browserDownloadUrl: URL
        let size: Int
        let digest: String?
    }

    /// The highest version among published releases whose archive has a
    /// digest. Pre-releases count too.
    static func newest(in data: Data) throws -> AppRelease? {
        let decoder = JSONDecoder()
        decoder.keyDecodingStrategy = .convertFromSnakeCase
        guard let releases = try? decoder.decode([Release].self, from: data) else { throw UpdateError.unreadableFeed }
        return releases.compactMap { release -> AppRelease? in
            guard !release.draft, let version = AppVersion(release.tagName),
                  let asset = release.assets.first(where: { $0.name == archiveName }),
                  let digest = asset.digest, digest.hasPrefix("sha256:") else { return nil }
            return AppRelease(
                version: version,
                page: release.htmlUrl,
                archive: asset.browserDownloadUrl,
                archiveSize: asset.size,
                sha256: digest.dropFirst("sha256:".count).lowercased()
            )
        }
        .max { $0.version < $1.version }
    }
}

/// A checked new bundle waiting in a temporary folder.
struct StagedUpdate: Sendable {
    let app: URL
    let folder: URL
}

/// Replaces the running bundle the way a person would: a whole new bundle
/// moved in under the same name, never files changed inside the old one.
struct AppUpdateInstaller: Sendable {
    /// No disk cache and no cookies; nothing of the check stays behind.
    static let session = URLSession(configuration: .ephemeral)

    let target: URL

    /// Why this copy cannot replace itself, known before downloading anything.
    func blocker() -> AppText? {
        let folder = target.deletingLastPathComponent()
        if target.pathExtension != "app" { return "只有打包好的 App 能自动更新。" }
        // Opened straight from a download, macOS runs a read-only copy elsewhere.
        if target.path.contains("/AppTranslocation/") {
            return "Tidemark 正在 macOS 的临时隔离位置运行。请先把它拖进「应用程序」，重新打开后再更新。"
        }
        if !FileManager.default.isWritableFile(atPath: folder.path) {
            return .localized("没有权限替换「{folder}」里的 Tidemark，请在 GitHub 下载新版手动替换。", ["folder": .verbatim(folder.path)])
        }
        return nil
    }

    func prepare(_ release: AppRelease) async throws -> StagedUpdate {
        let manager = FileManager.default
        let folder = manager.temporaryDirectory.appending(path: "tidemark-update-\(UUID().uuidString)")
        try manager.createDirectory(at: folder, withIntermediateDirectories: true)
        do {
            let archive = folder.appending(path: GitHubReleases.archiveName)
            do {
                let (download, response) = try await Self.session.download(from: release.archive)
                guard (response as? HTTPURLResponse)?.statusCode == 200 else { throw UpdateError.downloadFailed }
                try manager.moveItem(at: download, to: archive)
            } catch {
                throw UpdateError.downloadFailed
            }
            return StagedUpdate(app: try unpack(archive, of: release, into: folder), folder: folder)
        } catch {
            try? manager.removeItem(at: folder)
            throw error
        }
    }

    /// Accepts only the archive GitHub recorded, holding a validly signed
    /// Tidemark of exactly that version.
    func unpack(
        _ archive: URL,
        of release: AppRelease,
        into folder: URL,
        requirement: SecRequirement? = AppUpdateInstaller.runningTeamRequirement()
    ) throws -> URL {
        let data = try Data(contentsOf: archive, options: .mappedIfSafe)
        let digest = SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined()
        guard data.count == release.archiveSize, digest == release.sha256 else { throw UpdateError.archiveMismatch }
        let unpacked = folder.appending(path: "unpacked")
        let ditto = Process()
        ditto.executableURL = URL(filePath: "/usr/bin/ditto")
        ditto.arguments = ["-x", "-k", archive.path, unpacked.path]
        ditto.standardOutput = FileHandle.nullDevice
        ditto.standardError = FileHandle.nullDevice
        try ditto.run()
        ditto.waitUntilExit()
        guard ditto.terminationStatus == 0,
              try FileManager.default.contentsOfDirectory(atPath: unpacked.path) == ["Tidemark.app"] else {
            throw UpdateError.unexpectedArchive
        }
        let app = unpacked.appending(path: "Tidemark.app")
        let info = (try? Data(contentsOf: app.appending(path: "Contents/Info.plist")))
            .flatMap { try? PropertyListSerialization.propertyList(from: $0, format: nil) as? [String: Any] }
        guard info?["CFBundleIdentifier"] as? String == AppIdentity.bundleID,
              info?["CFBundleShortVersionString"] as? String == release.version.description else {
            throw UpdateError.unexpectedArchive
        }
        var code: SecStaticCode?
        let flags = SecCSFlags(rawValue: kSecCSCheckAllArchitectures | kSecCSStrictValidate | kSecCSCheckNestedCode)
        guard SecStaticCodeCreateWithPath(app as CFURL, [], &code) == errSecSuccess, let code,
              SecStaticCodeCheckValidity(code, flags, requirement) == errSecSuccess else {
            throw UpdateError.invalidSignature
        }
        return app
    }

    /// A Developer ID build only takes a build from the same team. An ad-hoc
    /// build has no team: the digest GitHub recorded is all there is to check,
    /// the same trust as downloading the release by hand.
    static func runningTeamRequirement() -> SecRequirement? {
        var running: SecCode?
        var code: SecStaticCode?
        var information: CFDictionary?
        var requirement: SecRequirement?
        guard SecCodeCopySelf([], &running) == errSecSuccess, let running,
              SecCodeCopyStaticCode(running, [], &code) == errSecSuccess, let code,
              SecCodeCopySigningInformation(code, SecCSFlags(rawValue: kSecCSSigningInformation), &information) == errSecSuccess,
              (information as? [String: Any])?[kSecCodeInfoTeamIdentifier as String] != nil,
              SecCodeCopyDesignatedRequirement(code, [], &requirement) == errSecSuccess else { return nil }
        return requirement
    }

    /// Moves the old bundle aside, the new one in, and the old one back if
    /// the new one cannot take its place.
    func replace(with update: StagedUpdate) throws {
        let manager = FileManager.default
        defer { try? manager.removeItem(at: update.folder) }
        let old = target.deletingLastPathComponent().appending(path: ".\(target.lastPathComponent).old-\(UUID().uuidString)")
        try manager.moveItem(at: target, to: old)
        do {
            try manager.moveItem(at: update.app, to: target)
        } catch {
            try? manager.moveItem(at: old, to: target)
            throw error
        }
        try? manager.removeItem(at: old)
    }

    /// Opens the new bundle once this process has exited, so the old and new
    /// App never run side by side.
    @discardableResult
    func relaunchAfterExit(of pid: pid_t = getpid()) throws -> Process {
        let waiter = Process()
        waiter.executableURL = URL(filePath: "/bin/sh")
        waiter.arguments = [
            "-c", #"while /bin/kill -0 "$1" 2>/dev/null; do /bin/sleep 0.2; done; exec /usr/bin/open "$2""#,
            "sh", String(pid), target.path,
        ]
        waiter.standardOutput = FileHandle.nullDevice
        waiter.standardError = FileHandle.nullDevice
        try waiter.run()
        return waiter
    }
}

enum UpdateError: AppTextError, Equatable {
    case unreachable
    case refused(status: Int)
    case unreadableFeed
    case downloadFailed
    case archiveMismatch
    case unexpectedArchive
    case invalidSignature
    case jobsStarted
    case jobsUnconfirmed

    var text: AppText {
        switch self {
        case .unreachable: "连不上 GitHub，请检查网络后再试。"
        case .refused(let status):
            .localized("GitHub 没有给出版本信息（HTTP {status}），请稍后再试。", ["status": .verbatim(String(status))])
        case .unreadableFeed: "读不懂 GitHub 返回的版本信息。"
        case .downloadFailed: "下载新版本失败，请检查网络后再试。"
        case .archiveMismatch: "下载的文件与 GitHub 记录的校验值不符，已丢弃。"
        case .unexpectedArchive: "下载的文件里不是这个版本的 Tidemark，已丢弃。"
        case .invalidSignature: "新版本的代码签名无效，已丢弃。"
        case .jobsStarted: "下载期间有新任务开始，等任务结束后再安装。"
        case .jobsUnconfirmed: "暂时无法确认后台任务状态，请稍后再试。"
        }
    }
}
