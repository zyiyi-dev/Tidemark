import AppKit

@MainActor
final class ApplicationDelegate: NSObject, NSApplicationDelegate {
    weak var state: AppState?
    var openWorkbenchHandler: (() -> Void)?
    var openSettingsHandler: (() -> Void)?
    private var terminationPending = false
    private var menuBarDisplayRequests = MenuBarDisplayRequestBuffer()
    private var menuBarController: MenuBarController?

    func applicationWillFinishLaunching(_ notification: Notification) {
        NotificationCenter.default.addObserver(
            self,
            selector: #selector(menuDidBeginTracking(_:)),
            name: NSMenu.didBeginTrackingNotification,
            object: nil
        )
        NotificationCenter.default.addObserver(
            self,
            selector: #selector(menuDidEndTracking(_:)),
            name: NSMenu.didEndTrackingNotification,
            object: nil
        )
        let menuOnly = UserDefaults.standard.bool(forKey: "menuBarOnly")
        guard NSApp.setActivationPolicy(menuOnly ? .accessory : .regular) else { return }
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        menuBarController = MenuBarController(appDelegate: self)
    }

    /// Bound from the app-menu CommandGroup, which is instantiated even when the
    /// workbench Window is suppressed. `AppState.start()` itself runs only once.
    func attachAndStart(
        state: AppState,
        openWorkbench: @escaping () -> Void,
        openSettings: @escaping () -> Void
    ) async {
        self.state = state
        openWorkbenchHandler = openWorkbench
        openSettingsHandler = openSettings
        await state.start()
    }

    func openWorkbenchFromMenuBar() {
        if let openWorkbenchHandler {
            openWorkbenchHandler()
            return
        }
        NotificationCenter.default.post(name: .openWorkbench, object: nil)
        NSApp.activate(ignoringOtherApps: true)
    }

    func openSettingsFromMenuBar() {
        NSApp.activate(ignoringOtherApps: true)
        if let openSettingsHandler {
            openSettingsHandler()
            return
        }
        // Settings is a page in the workbench window; there is no Settings scene.
        NotificationCenter.default.post(name: .openWorkbench, object: nil)
        state?.settingsPresented = true
    }

    func requestMenuBarOnly(_ enabled: Bool) {
        guard let value = menuBarDisplayRequests.request(enabled) else { return }
        applyMenuBarOnly(value)
    }

    @objc private func menuDidBeginTracking(_ notification: Notification) {
        menuBarDisplayRequests.beginTracking()
    }

    @objc private func menuDidEndTracking(_ notification: Notification) {
        guard let value = menuBarDisplayRequests.endTracking() else { return }
        applyMenuBarOnly(value)
    }

    private func applyMenuBarOnly(_ enabled: Bool) {
        guard NSApp.setActivationPolicy(enabled ? .accessory : .regular) else { return }
        if !enabled { NSApp.activate(ignoringOtherApps: true) }
    }

    // The status item keeps the App running with no window on screen. Without
    // this, AppKit quits as soon as the workbench is ordered out.
    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool {
        false
    }

    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows flag: Bool) -> Bool {
        if let window = sender.windows.first(where: { $0.canBecomeKey }) {
            window.makeKeyAndOrderFront(nil)
            sender.activate(ignoringOtherApps: true)
        } else {
            openWorkbenchFromMenuBar()
        }
        return true
    }

    func applicationDidBecomeActive(_ notification: Notification) {
        state?.applicationDidBecomeActive()
    }

    func applicationShouldTerminate(_ sender: NSApplication) -> NSApplication.TerminateReply {
        guard !terminationPending else { return .terminateLater }
        guard let state, state.backend.hasManagedProcess else { return .terminateNow }
        terminationPending = true
        Task { @MainActor in
            await state.prepareToQuit()
            sender.reply(toApplicationShouldTerminate: true)
        }
        return .terminateLater
    }
}

extension Notification.Name {
    static let openWorkbench = Notification.Name("\(AppIdentity.bundleID).open-workbench")
}
