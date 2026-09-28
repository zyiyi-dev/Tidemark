import AppKit
import SwiftUI

@main
struct TidemarkApp: App {
    @NSApplicationDelegateAdaptor(ApplicationDelegate.self) private var appDelegate
    @StateObject private var state = AppState(
        api: APIClient(),
        workspaceStore: WorkspaceStore(root: WorkspaceStore.applicationSupportDirectory),
        credentialStore: FileCredentialStore(root: WorkspaceStore.applicationSupportDirectory),
        defaults: UserDefaults.standard,
        logsDirectory: BackendService.userLogsDirectory
    )
    @AppStorage("menuBarOnly") private var menuBarOnly = false
    @AppStorage(AppLanguage.storageKey) private var languageRawValue = AppLanguage.systemDefault().rawValue
    @AppStorage(AppAppearance.storageKey) private var appearanceRawValue = AppAppearance.system.rawValue

    init() {
        AppPreferences.bootstrap()
    }

    var body: some Scene {
        // Settings is a page inside this window, not a separate scene, so it
        // follows the workbench into full screen instead of opening elsewhere.
        Window("Tidemark", id: "workbench") {
            WorkbenchRoot(state: state, appDelegate: appDelegate)
                .appPresentationPreferences(
                    languageRawValue: languageRawValue,
                    appearanceRawValue: appearanceRawValue
                )
        }
        .defaultSize(width: 1120, height: 760)
        .defaultLaunchBehavior(menuBarOnly ? .suppressed : .presented)
        .commands {
            CommandGroup(replacing: .appSettings) {
                AppMenuSettingsCommand(state: state)
            }
            CommandGroup(replacing: .appTermination) {
                AppMenuLifecycleHook(state: state, appDelegate: appDelegate)
            }
        }
    }
}

/// Sole owner of ⌘, in the App. The main menu's key equivalent is app-wide and
/// wins over any window-local shortcut. It toggles the in-window Settings page:
/// closes it when it is on screen, otherwise brings the workbench forward with
/// it open. Replacing the group also drops SwiftUI's auto-generated item, whose
/// title follows the system language instead of `AppLanguage`.
private struct AppMenuSettingsCommand: View {
    let state: AppState
    @Environment(\.openWindow) private var openWindow
    @AppStorage(AppLanguage.storageKey) private var languageRawValue = AppLanguage.systemDefault().rawValue

    var body: some View {
        Button(AppLocalization.text(
            "设置…",
            language: AppLanguage.resolved(languageRawValue)
        )) {
            let workbench = NSApp.windows.first {
                MenuBarWindowIdentity.isWorkbench(identifier: $0.identifier?.rawValue)
            }
            let onScreen = NSApp.isActive && workbench.map {
                MenuBarWorkbenchPresentation.isPresented(isVisible: $0.isVisible, isMiniaturized: $0.isMiniaturized)
            } == true
            state.toggleSettings(onScreen: onScreen)
            guard state.settingsPresented else { return }
            if let workbench, workbench.isMiniaturized { workbench.deminiaturize(nil) }
            openWindow(id: "workbench")
            NSApp.activate(ignoringOtherApps: true)
        }
        .keyboardShortcut(",", modifiers: .command)
    }
}

/// Lives in the app menu, so it is created even when the workbench Window is
/// suppressed. It starts `AppState` once and captures `openWindow` for the
/// AppKit status item.
private struct AppMenuLifecycleHook: View {
    let state: AppState
    let appDelegate: ApplicationDelegate
    @Environment(\.openWindow) private var openWindow
    @AppStorage(AppLanguage.storageKey) private var languageRawValue = AppLanguage.systemDefault().rawValue

    var body: some View {
        Button(AppLocalization.text(
            "退出 Tidemark",
            language: AppLanguage.resolved(languageRawValue)
        )) { NSApp.terminate(nil) }
        .keyboardShortcut("q")
        .task {
            await appDelegate.attachAndStart(
                state: state,
                openWorkbench: {
                    openWindow(id: "workbench")
                    NSApp.activate(ignoringOtherApps: true)
                },
                openSettings: {
                    openWindow(id: "workbench")
                    state.settingsPresented = true
                    NSApp.activate(ignoringOtherApps: true)
                }
            )
        }
    }
}

private struct WorkbenchRoot: View {
    @ObservedObject var state: AppState
    let appDelegate: ApplicationDelegate
    @Environment(\.openWindow) private var openWindow
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    @AppStorage(WindowAppearance.solidnessKey) private var solidness = WindowAppearance.defaultSolidness
    @AppStorage(WindowAppearance.blurKey) private var blur = WindowAppearance.defaultBlur
    @AppStorage(WindowDarkTone.storageKey) private var darkToneRawValue = WindowDarkTone.gray.rawValue

    var body: some View {
        ZStack {
            Group {
                if showsLaunchSurface {
                    LaunchScreenView()
                        .transition(.opacity)
                } else if state.startupPhase == .onboarding {
                    OnboardingView()
                        .transition(Theme.insertFromBelow(reduceMotion, offset: Theme.launchAppearOffset))
                } else {
                    WorkbenchView()
                        .transition(Theme.insertFromBelow(reduceMotion, offset: Theme.launchAppearOffset))
                }
            }
            // Keyboard shortcuts and VoiceOver must not reach the page underneath.
            .disabled(showsSettings)
            .accessibilityHidden(showsSettings)

            if showsSettings {
                Theme.settingsScrim
                    .ignoresSafeArea()
                    .contentShape(Rectangle())
                    .onTapGesture { state.settingsPresented = false }
                    .accessibilityHidden(true)
                    .transition(.opacity)
                    .zIndex(1)
                settingsCard
                    .transition(Theme.cardPop(reduceMotion))
                    .zIndex(2)
            }
        }
        .frame(minWidth: 760, minHeight: 560)
        .animation(Theme.motion(reduceMotion, Theme.layout), value: state.startupPhase)
        .animation(Theme.motion(reduceMotion, Theme.layout), value: state.settingsPresented)
        .environmentObject(state)
        .windowGlass(
            solidness: solidness,
            blur: blur,
            darkTone: WindowDarkTone.resolved(darkToneRawValue)
        )
        .animation(Theme.motion(reduceMotion, Theme.layout), value: showsLaunchSurface)
        .onAppear { appDelegate.state = state }
        .onDisappear { state.settingsPresented = false }
        .onReceive(NotificationCenter.default.publisher(for: .openWorkbench)) { _ in
            openWindow(id: "workbench")
            NSApp.activate(ignoringOtherApps: true)
        }
    }

    /// Settings as a card floating over the workbench, kept inside the window
    /// with a margin when the window is smaller.
    private var settingsCard: some View {
        GeometryReader { proxy in
            let shape = RoundedRectangle(cornerRadius: Theme.settingsCardCornerRadius, style: .continuous)
            SettingsView()
                .frame(
                    width: min(Theme.settingsCardWidth, proxy.size.width - 2 * Theme.settingsCardMargin),
                    height: min(Theme.settingsCardHeight, proxy.size.height - 2 * Theme.settingsCardMargin)
                )
                .clipShape(shape)
                .overlay { shape.strokeBorder(Theme.line) }
                .shadow(color: Theme.settingsCardShadow, radius: Theme.settingsCardShadowRadius, y: Theme.settingsCardShadowY)
                .frame(maxWidth: .infinity, maxHeight: .infinity)
        }
    }

    private var showsSettings: Bool {
        state.settingsPresented && !showsLaunchSurface
    }

    private var showsLaunchSurface: Bool {
        // `.starting` must stay on the workbench after the first paint so a
        // configured user still sees the banner and can open Settings / quit
        // paths other than waiting on the logo.
        !state.launchPresentationComplete || state.startupPhase == .checking
    }
}

private struct LaunchScreenView: View {
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    @Environment(\.appLanguage) private var appLanguage
    @State private var isGlowing = false

    var body: some View {
        VStack(spacing: 10) {
            ZStack {
                launchMark
                    .opacity(reduceMotion ? 0.22 : (isGlowing ? 0.42 : 0.12))
                    .scaleEffect(reduceMotion ? 1 : (isGlowing ? Theme.launchGlowScale : 1))
                    .blur(radius: 14)

                launchMark
                    .opacity(reduceMotion ? 0.82 : (isGlowing ? 0.92 : 0.55))
                    .scaleEffect(reduceMotion ? 1 : (isGlowing ? Theme.launchMarkScale : Theme.launchMarkRest))
            }
            .frame(width: 112, height: 112)
            // Clawd scuttles along a pen line under the mark while the
            // backend starts.
            ClawdStage(mode: .fetching, cell: 3, road: [.plain])
                .frame(width: 180)
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .transition(.opacity)
        .accessibilityElement(children: .ignore)
        .accessibilityLabel("Tidemark 正在启动".localizedDisplay(for: appLanguage))
        .onAppear { updateAnimation() }
        .onChange(of: reduceMotion) { _, _ in updateAnimation() }
    }

    private var launchMark: some View {
        Image(nsImage: Self.markImage)
            .renderingMode(.template)
            .resizable()
            .scaledToFit()
            .foregroundStyle(Color(nsColor: .labelColor))
            .frame(width: 46, height: 46)
    }

    private func updateAnimation() {
        withAnimation(nil) { isGlowing = false }
        guard Theme.loopingAllowed(reduceMotion, isLive: true) else { return }
        withAnimation(Theme.launchBreath) {
            isGlowing = true
        }
    }

    private static let markImage: NSImage = {
        let image = AppResources.bundle?.url(
            forResource: "LaunchIcon",
            withExtension: "png",
            subdirectory: "Assets.xcassets/LaunchIcon.imageset"
        ).flatMap(NSImage.init(contentsOf:))
            ?? NSImage(systemSymbolName: "circle.hexagongrid", accessibilityDescription: "Tidemark")!
        image.isTemplate = true
        return image
    }()
}
