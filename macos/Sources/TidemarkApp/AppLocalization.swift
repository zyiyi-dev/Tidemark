import Foundation

/// Text the App shows in the chosen language.  Fixed App text is keyed by its
/// Chinese wording; worker messages are keyed by their code
/// (backend/app/messages.py).  Both live in Localizable.strings, where `{name}`
/// takes a parameter and `{name|one|other}` picks the singular form when the
/// number parameter `name` is 1.
indirect enum AppText: Hashable, Sendable, ExpressibleByStringLiteral {
    case localized(String, [String: AppText] = [:])
    /// User, model or service content: shown as is, never looked up.
    case verbatim(String)
    case number(Int)
    case list([AppText])

    init(stringLiteral value: String) { self = .localized(value) }

    /// What the App shows for `error`: its own text when it has one, else the
    /// system's description, which is still looked up as fixed text.
    init(_ error: Error) {
        self = (error as? AppTextError)?.text ?? .localized(error.localizedDescription)
    }

    var key: String? {
        if case .localized(let key, _) = self { return key }
        return nil
    }

    var isEmpty: Bool { self == .verbatim("") || self == .localized("") }

    func resolved(_ language: AppLanguage) -> String {
        switch self {
        case .localized(let key, let parameters):
            return AppLocalization.filled(AppLocalization.template(key, language: language), parameters, language: language)
        case .verbatim(let text):
            return text
        case .number(let value):
            // Chinese text writes counts without digit grouping.
            return language == .english ? value.formatted(.number.locale(language.locale)) : String(value)
        case .list(let items):
            // Whole sentences already end with a full stop; fragments need a separator.
            let texts = items.map { $0.resolved(language) }
            let sentences = texts.allSatisfy { $0.hasSuffix(".") || $0.hasSuffix("。") }
            let separator = switch (language, sentences) {
            case (.english, true): " "
            case (.english, false): "; "
            case (.chinese, true): ""
            case (.chinese, false): "；"
            }
            return texts.joined(separator: separator)
        }
    }
}

/// An error that shows App text rather than a fixed system description.
protocol AppTextError: LocalizedError {
    var text: AppText { get }
}

extension AppTextError {
    /// Only for code that takes a plain string; the App shows `text` itself.
    var errorDescription: String? {
        text.resolved(AppLanguage.resolved(UserDefaults.standard.string(forKey: AppLanguage.storageKey)))
    }
}

/// A worker message on the wire is `{"code", "params"}`.  A parameter is shown
/// text, a whole number, a nested message or a list of messages.
extension AppText: Decodable {
    private enum CodingKeys: String, CodingKey { case code, params }

    private struct Parameter: Decodable {
        let text: AppText

        init(from decoder: Decoder) throws {
            let container = try decoder.singleValueContainer()
            if let value = try? container.decode(Int.self) {
                text = .number(value)
            } else if let value = try? container.decode(String.self) {
                text = .verbatim(value)
            } else if let value = try? container.decode([AppText].self) {
                text = .list(value)
            } else {
                text = try container.decode(AppText.self)
            }
        }
    }

    init(from decoder: Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        let parameters = try container.decode([String: Parameter].self, forKey: .params)
        self = .localized(try container.decode(String.self, forKey: .code), parameters.mapValues(\.text))
    }
}

enum AppLocalization {
    private static let tables: [AppLanguage: Bundle] = Dictionary(uniqueKeysWithValues: AppLanguage.allCases.compactMap { language in
        // The packaged bundle may spell the folder `zh-hans.lproj`; the volume
        // is case-insensitive, so the URL still opens it.
        AppResources.bundle?.resourceURL
            .flatMap { Bundle(url: $0.appending(path: "\(language.rawValue).lproj")) }
            .map { (language, $0) }
    })

    /// Fixed text in `language`; a key without an entry is shown as is.
    static func text(_ key: String, language: AppLanguage) -> String {
        template(key, language: language)
    }

    static func format(_ key: String, _ parameters: [String: AppText], language: AppLanguage) -> String {
        AppText.localized(key, parameters).resolved(language)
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

    static func template(_ key: String, language: AppLanguage) -> String {
        tables[language]?.localizedString(forKey: key, value: key, table: nil) ?? key
    }

    /// Replaces each `{name}` and `{name|one|other}` in `template`.  A
    /// placeholder without its parameter stays as written, so a missing
    /// parameter shows up instead of vanishing.
    static func filled(_ template: String, _ parameters: [String: AppText], language: AppLanguage) -> String {
        guard !parameters.isEmpty else { return template }
        var result = ""
        var rest = template[...]
        while let open = rest.firstIndex(of: "{"), let close = closingBrace(in: rest, from: open) {
            result += rest[..<open]
            let body = rest[rest.index(after: open)..<close]
            result += placeholder(body, parameters, language: language) ?? String(rest[open...close])
            rest = rest[rest.index(after: close)...]
        }
        return result + rest
    }

    private static func closingBrace(in text: Substring, from open: Substring.Index) -> Substring.Index? {
        var depth = 0
        for index in text[open...].indices {
            switch text[index] {
            case "{": depth += 1
            case "}":
                depth -= 1
                if depth == 0 { return index }
            default: break
            }
        }
        return nil
    }

    private static func placeholder(_ body: Substring, _ parameters: [String: AppText], language: AppLanguage) -> String? {
        let forms = body.split(separator: "|", maxSplits: 2, omittingEmptySubsequences: false)
        guard let value = parameters[String(forms[0])] else { return nil }
        guard forms.count == 3 else { return value.resolved(language) }
        guard case .number(let count) = value else { return nil }
        return filled(String(count == 1 ? forms[1] : forms[2]), parameters, language: language)
    }
}

extension String {
    func localizedDisplay(for language: AppLanguage) -> String {
        AppLocalization.text(self, language: language)
    }

    /// This fixed text with its `{name}` parameters filled in.
    func localizedDisplay(for language: AppLanguage, _ parameters: [String: AppText]) -> String {
        AppLocalization.format(self, parameters, language: language)
    }
}
