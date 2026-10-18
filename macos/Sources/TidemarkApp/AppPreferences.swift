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

/// Who turns the audio into words. The raw values are the worker's `ASR_ENGINES`.
enum TranscriptionEngine: String, CaseIterable, Codable, Sendable {
    case cloud
    case qwen3
    case apple

    static let storageKey = "transcriptionEngine"

    static func resolved(_ rawValue: String?) -> TranscriptionEngine {
        rawValue.flatMap(Self.init(rawValue:)) ?? .cloud
    }
}

/// Reading the picture costs time and tokens, so it is off until the user turns it on.
enum VideoUnderstandingPreference {
    static let storageKey = "videoUnderstandingEnabled"

    static func resolved(_ stored: Any?) -> Bool {
        stored as? Bool ?? false
    }
}

/// The language notes are written in. Following the interface means an English
/// interface gets English notes and a Chinese one Chinese notes, whatever the
/// video speaks. The worker only ever hears the resolved `zh` or `en`.
enum NoteLanguagePreference: String, CaseIterable, Sendable {
    case interface
    case chinese = "zh"
    case english = "en"

    static let storageKey = "noteLanguage"

    static func resolved(_ rawValue: String?) -> NoteLanguagePreference {
        rawValue.flatMap(Self.init(rawValue:)) ?? .interface
    }

    var settingsTitle: String {
        switch self {
        case .interface: "跟随界面"
        case .chinese: "中文"
        case .english: "English"
        }
    }

    /// The worker's `note_language` for this choice.
    func noteLanguage(interface: AppLanguage) -> String {
        switch self {
        case .interface: interface == .chinese ? "zh" : "en"
        case .chinese, .english: rawValue
        }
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
        if TranscriptionEngine(rawValue: defaults.string(forKey: TranscriptionEngine.storageKey) ?? "") == nil {
            defaults.set(TranscriptionEngine.cloud.rawValue, forKey: TranscriptionEngine.storageKey)
        }
        if defaults.object(forKey: VideoUnderstandingPreference.storageKey) == nil {
            defaults.set(false, forKey: VideoUnderstandingPreference.storageKey)
        }
        // Each platform now has one way to download, so the download choice is gone.
        for retired in ["downloadMethod", "downloadFallbackEnabled"] where defaults.object(forKey: retired) != nil {
            defaults.set(nil, forKey: retired)
        }
        if defaults.object(forKey: NoteEvidenceOutput.storageKey) == nil {
            defaults.set(true, forKey: NoteEvidenceOutput.storageKey)
        }
        if NoteLanguagePreference(rawValue: defaults.string(forKey: NoteLanguagePreference.storageKey) ?? "") == nil {
            defaults.set(NoteLanguagePreference.interface.rawValue, forKey: NoteLanguagePreference.storageKey)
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
