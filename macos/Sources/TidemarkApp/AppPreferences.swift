import AppKit
import Foundation
import SwiftUI

enum AppLanguage: String, CaseIterable, Sendable {
    case chinese = "zh-Hans"
    case english = "en"

    static let storageKey = "appLanguage"

    var locale: Locale { Locale(identifier: rawValue) }

    static func systemDefault(preferredLanguages: [String] = Locale.preferredLanguages) -> AppLanguage {
        guard let first = preferredLanguages.first else { return .english }
        return first.lowercased().hasPrefix("zh") ? .chinese : .english
    }

    static func resolved(_ rawValue: String?) -> AppLanguage {
        rawValue.flatMap(Self.init(rawValue:)) ?? systemDefault()
    }
}

enum AppAppearance: String, CaseIterable, Sendable {
    case dark
    case light
    case system

    static let storageKey = "appAppearance"

    var colorScheme: ColorScheme? {
        switch self {
        case .dark: .dark
        case .light: .light
        case .system: nil
        }
    }

    var nsAppearance: NSAppearance? {
        switch self {
        case .dark: NSAppearance(named: .darkAqua)
        case .light: NSAppearance(named: .aqua)
        case .system: nil
        }
    }

    static func resolved(_ rawValue: String?) -> AppAppearance {
        rawValue.flatMap(Self.init(rawValue:)) ?? .system
    }

    static func needsSync(current: NSAppearance?, target: NSAppearance?) -> Bool {
        current?.name != target?.name
    }
}

/// Backdrop settings of the workbench window, Settings card included.
/// `solidness` is the transparency slider (0 glass → 1 solid); `blur` is the
/// backdrop blur slider (0 sharp → 1 heavy frost).
enum WindowAppearance {
    static let solidnessKey = "windowSolidness"
    static let defaultSolidness = 0.28
    static let blurKey = "windowBlur"
    static let defaultBlur = 0.75
}

/// Colour of the solid end in dark appearance. Light is always white.
enum WindowDarkTone: String, CaseIterable, Sendable {
    case gray
    case black

    static let storageKey = "windowDarkTone"

    static func resolved(_ rawValue: String?) -> WindowDarkTone {
        rawValue.flatMap(Self.init(rawValue:)) ?? .gray
    }
}

enum DownloadMethod: String, CaseIterable, Codable, Sendable {
    case ytDlp = "yt_dlp"
    case anonymousBrowser = "browser"

    static let storageKey = "downloadMethod"

    static func resolved(_ rawValue: String?) -> DownloadMethod {
        rawValue.flatMap(Self.init(rawValue:)) ?? .ytDlp
    }
}

enum StoredBoolPreference {
    static func resolved(_ stored: Any?, default defaultValue: Bool = true) -> Bool {
        switch stored {
        case nil:
            return defaultValue
        case let value as Bool:
            return value
        case let number as NSNumber:
            return number.boolValue
        case let text as String:
            switch text.trimmingCharacters(in: .whitespacesAndNewlines).lowercased() {
            case "0", "false", "no", "off":
                return false
            case "1", "true", "yes", "on":
                return true
            default:
                return defaultValue
            }
        default:
            return defaultValue
        }
    }
}

enum DownloadFallback {
    static let storageKey = "downloadFallbackEnabled"

    static func resolved(_ stored: Any?) -> Bool {
        StoredBoolPreference.resolved(stored)
    }
}

/// The slice of UserDefaults that settings read and write. The App passes
/// `UserDefaults.standard`; tests pass an in-memory store so they never touch
/// ~/Library/Preferences.
protocol PreferenceStore: AnyObject {
    func object(forKey defaultName: String) -> Any?
    func string(forKey defaultName: String) -> String?
    func set(_ value: Any?, forKey defaultName: String)
}

extension UserDefaults: PreferenceStore {}

enum AppPreferences {
    static func bootstrap(defaults: any PreferenceStore = UserDefaults.standard, preferredLanguages: [String] = Locale.preferredLanguages) {
        if AppLanguage(rawValue: defaults.string(forKey: AppLanguage.storageKey) ?? "") == nil {
            defaults.set(AppLanguage.systemDefault(preferredLanguages: preferredLanguages).rawValue, forKey: AppLanguage.storageKey)
        }
        if AppAppearance(rawValue: defaults.string(forKey: AppAppearance.storageKey) ?? "") == nil {
            defaults.set(AppAppearance.system.rawValue, forKey: AppAppearance.storageKey)
        }
        if DownloadMethod(rawValue: defaults.string(forKey: DownloadMethod.storageKey) ?? "") == nil {
            defaults.set(DownloadMethod.ytDlp.rawValue, forKey: DownloadMethod.storageKey)
        }
        if defaults.object(forKey: DownloadFallback.storageKey) == nil {
            defaults.set(true, forKey: DownloadFallback.storageKey)
        }
        if defaults.object(forKey: NoteEvidenceOutput.storageKey) == nil {
            defaults.set(true, forKey: NoteEvidenceOutput.storageKey)
        }
    }
}

private struct AppLanguageEnvironmentKey: EnvironmentKey {
    static let defaultValue = AppLanguage.systemDefault()
}

extension EnvironmentValues {
    var appLanguage: AppLanguage {
        get { self[AppLanguageEnvironmentKey.self] }
        set { self[AppLanguageEnvironmentKey.self] = newValue }
    }
}

private struct AppPresentationPreferencesModifier: ViewModifier {
    let language: AppLanguage
    let appearance: AppAppearance

    func body(content: Content) -> some View {
        content
            .environment(\.appLanguage, language)
            .environment(\.locale, language.locale)
            .preferredColorScheme(appearance.colorScheme)
            // The App's own accent rather than the system one, in both windows.
            .tint(Theme.accent)
            .background(AppearanceSyncView(appearance: appearance.nsAppearance).allowsHitTesting(false))
    }
}

private struct AppearanceSyncView: NSViewRepresentable {
    var appearance: NSAppearance?

    func makeNSView(context: Context) -> AppearanceAccessView {
        let view = AppearanceAccessView()
        view.targetAppearance = appearance
        return view
    }

    func updateNSView(_ view: AppearanceAccessView, context: Context) {
        view.targetAppearance = appearance
    }
}

private final class AppearanceAccessView: NSView {
    private var applyScheduled = false

    var targetAppearance: NSAppearance? {
        didSet {
            guard AppAppearance.needsSync(current: oldValue, target: targetAppearance) else { return }
            scheduleApply()
        }
    }

    override func viewDidMoveToWindow() {
        super.viewDidMoveToWindow()
        scheduleApply()
    }

    private func scheduleApply() {
        guard !applyScheduled else { return }
        applyScheduled = true
        DispatchQueue.main.async { [weak self] in
            guard let self else { return }
            self.applyScheduled = false
            self.apply()
        }
    }

    private func apply() {
        if AppAppearance.needsSync(current: NSApp.appearance, target: targetAppearance) {
            NSApp.appearance = targetAppearance
        }
        if AppAppearance.needsSync(current: window?.appearance, target: targetAppearance) {
            window?.appearance = targetAppearance
        }
    }
}

extension View {
    func appPresentationPreferences(languageRawValue: String, appearanceRawValue: String) -> some View {
        modifier(AppPresentationPreferencesModifier(
            language: AppLanguage.resolved(languageRawValue),
            appearance: AppAppearance.resolved(appearanceRawValue)
        ))
    }
}
