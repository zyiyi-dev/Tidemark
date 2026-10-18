import AppKit

@MainActor
final class MenuBarController: NSObject, NSMenuDelegate {
    private weak var appDelegate: ApplicationDelegate?
    private let statusItem: NSStatusItem

    init(appDelegate: ApplicationDelegate) {
        self.appDelegate = appDelegate
        self.statusItem = NSStatusBar.system.statusItem(withLength: NSStatusItem.squareLength)
        super.init()
        configureButton()
    }

    private func configureButton() {
        guard let button = statusItem.button else { return }
        button.image = Self.statusItemImage
        button.toolTip = "Tidemark"
        button.sendAction(on: [.leftMouseUp, .rightMouseUp])
        button.target = self
        button.action = #selector(handleClick(_:))
    }

    @objc private func handleClick(_ sender: Any?) {
        guard let event = NSApp.currentEvent else { return }
        switch MenuBarClickRouter.action(
            eventType: event.type,
            controlKeyDown: event.modifierFlags.contains(.control)
        ) {
        case .toggleWorkbench:
            toggleWorkbench()
        case .showMenu:
            showMenu()
        case nil:
            break
        }
    }

    private func toggleWorkbench() {
        let window = workbenchWindow()
        switch MenuBarWorkbenchPresentation.nextAction(
            isVisible: window?.isVisible,
            isMiniaturized: window?.isMiniaturized
        ) {
        case .hide:
            window?.orderOut(nil)
        case .show:
            revealWorkbench(existing: window)
        }
    }

    private func revealWorkbench(existing: NSWindow?) {
        if let existing {
            if existing.isMiniaturized { existing.deminiaturize(nil) }
            existing.makeKeyAndOrderFront(nil)
            NSApp.activate(ignoringOtherApps: true)
            return
        }
        appDelegate?.openWorkbenchFromMenuBar()
    }

    private func workbenchWindow() -> NSWindow? {
        NSApp.windows.first { MenuBarWindowIdentity.isWorkbench(identifier: $0.identifier?.rawValue) }
    }

    private func showMenu() {
        let menu = makeMenu()
        menu.delegate = self
        statusItem.menu = menu
        statusItem.button?.performClick(nil)
    }

    func menuDidClose(_ menu: NSMenu) {
        statusItem.menu = nil
    }

    private func makeMenu() -> NSMenu {
        let menu = NSMenu()
        menu.appearance = AppAppearance.resolved(
            UserDefaults.standard.string(forKey: AppAppearance.storageKey)
        ).nsAppearance

        menu.addItem(item("打开工作台", #selector(menuShowWorkbench(_:))))
        menu.addItem(item("隐藏工作台", #selector(menuHideWorkbench(_:))))
        menu.addItem(item("设置…", #selector(menuOpenSettings(_:))))
        menu.addItem(.separator())

        let menuBarOnlyItem = item("仅在菜单栏显示", #selector(menuToggleMenuBarOnly(_:)))
        menuBarOnlyItem.state = UserDefaults.standard.bool(forKey: "menuBarOnly") ? .on : .off
        menu.addItem(menuBarOnlyItem)
        menu.addItem(.separator())

        let statusLine = NSMenuItem(title: localizedStatusText(), action: nil, keyEquivalent: "")
        statusLine.isEnabled = false
        menu.addItem(statusLine)
        menu.addItem(item("退出 Tidemark", #selector(menuQuit(_:))))
        return menu
    }

    private func item(_ title: String, _ selector: Selector) -> NSMenuItem {
        let item = NSMenuItem(title: localized(title), action: selector, keyEquivalent: "")
        item.target = self
        return item
    }

    private func localized(_ key: String) -> String {
        AppLocalization.text(key, language: currentLanguage)
    }

    private var currentLanguage: AppLanguage {
        AppLanguage.resolved(UserDefaults.standard.string(forKey: AppLanguage.storageKey))
    }

    private func localizedStatusText() -> String {
        let state = appDelegate?.state
        let text = state?.setupIssue?.message ?? state?.banner?.message ?? state.map { .localized($0.backend.statusText) } ?? ""
        return text.resolved(currentLanguage)
    }

    @objc private func menuShowWorkbench(_ sender: Any?) {
        revealWorkbench(existing: workbenchWindow())
    }

    @objc private func menuHideWorkbench(_ sender: Any?) {
        NSApp.windows.filter(\.canBecomeKey).forEach { $0.orderOut(nil) }
    }

    @objc private func menuOpenSettings(_ sender: Any?) {
        appDelegate?.openSettingsFromMenuBar()
    }

    @objc private func menuToggleMenuBarOnly(_ sender: Any?) {
        let next = !UserDefaults.standard.bool(forKey: "menuBarOnly")
        UserDefaults.standard.set(next, forKey: "menuBarOnly")
        appDelegate?.requestMenuBarOnly(next)
    }

    @objc private func menuQuit(_ sender: Any?) {
        NSApp.terminate(nil)
    }

    // The high-resolution asset is rendered as a template so macOS supplies the
    // correct menu bar color in both Light and Dark Mode.
    private static let statusItemImage: NSImage = {
        let image = AppResources.bundle?.url(
            forResource: "MenuBarIcon",
            withExtension: "png",
            subdirectory: "Assets.xcassets/MenuBarIcon.imageset"
        ).flatMap(NSImage.init(contentsOf:))
            ?? NSImage(systemSymbolName: "circle.hexagongrid", accessibilityDescription: "Tidemark")!
        image.size = NSSize(width: 19, height: 19)
        image.isTemplate = true
        return image
    }()
}
