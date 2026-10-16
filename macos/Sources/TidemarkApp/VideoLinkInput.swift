import Foundation

enum VideoPlatform: String, CaseIterable, Sendable {
    case douyin
    case youtube
    case bilibili
}

enum VideoLinkInput {
    /// Each platform's public pages, with their subdomains. Mirrors the worker's PLATFORM_DOMAINS.
    static let platformDomains: [(platform: VideoPlatform, domains: [String])] = [
        (.douyin, ["douyin.com", "iesdouyin.com"]),
        (.youtube, ["youtube.com", "youtu.be"]),
        (.bilibili, ["bilibili.com", "b23.tv"]),
    ]

    private static let expression = try! NSRegularExpression(
        pattern: "https?://[^\\s\\x1c-\\x1f<>\\\"']+",
        options: [.caseInsensitive]
    )
    private static let trailing = CharacterSet(charactersIn: "。；，、！？!?,.;:)]}〉》」』")
    private static let unsafeEncodings = ["%0d", "%0a", "%00"]

    static func urls(in text: String) -> [URL] {
        let nsRange = NSRange(text.startIndex..., in: text)
        var seen: Set<String> = []
        var result: [URL] = []
        for match in expression.matches(in: text, range: nsRange) {
            guard let range = Range(match.range, in: text) else { continue }
            let matched = String(text[range])
            let raw = String(
                (matched.range(of: "](").map { matched[..<$0.lowerBound] } ?? matched[...])
            ).trimmingCharacters(in: trailing)
            guard let url = URL(string: raw),
                  (url.user ?? "").isEmpty,
                  (url.password ?? "").isEmpty,
                  let encodedHost = url.host(percentEncoded: true) ?? url.host,
                  !encodedHost.isEmpty,
                  !encodedHost.contains("%"),
                  !containsUnsafeEncoding(raw),
                  platform(ofHost: encodedHost) != nil,
                  platform(ofHost: typedHost(raw)) != nil,
                  (0...65535).contains(url.port ?? 0),
                  seen.insert(url.absoluteString).inserted else { continue }
            result.append(url)
        }
        return result
    }

    private static func containsUnsafeEncoding(_ raw: String) -> Bool {
        let lowered = raw.lowercased()
        return unsafeEncodings.contains { lowered.contains($0) }
    }

    /// The host as typed, split like the worker's urlsplit. URL turns a
    /// full-width host into ASCII, which the worker would not accept.
    private static func typedHost(_ raw: String) -> String {
        let afterScheme = raw.range(of: "://").map { raw[$0.upperBound...] } ?? raw[...]
        let netloc = afterScheme.prefix { !"/?#".contains($0) }
        let hostAndPort = netloc.split(separator: "@", omittingEmptySubsequences: false).last ?? netloc
        return String(hostAndPort.prefix { $0 != ":" })
    }

    private static func platform(ofHost host: String) -> VideoPlatform? {
        let name = host.lowercased()
        return platformDomains.first { entry in
            entry.domains.contains { name == $0 || name.hasSuffix("." + $0) }
        }?.platform
    }
}
