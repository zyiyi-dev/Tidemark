import AppKit

struct MenuBarDisplayRequestBuffer {
    private(set) var trackingDepth = 0
    private var pendingMenuBarOnly: Bool?

    mutating func beginTracking() {
        trackingDepth += 1
    }

    mutating func request(_ menuBarOnly: Bool) -> Bool? {
        guard trackingDepth > 0 else { return menuBarOnly }
        pendingMenuBarOnly = menuBarOnly
        return nil
    }

    mutating func endTracking() -> Bool? {
        guard trackingDepth > 0 else { return nil }
        trackingDepth -= 1
        guard trackingDepth == 0 else { return nil }
        defer { pendingMenuBarOnly = nil }
        return pendingMenuBarOnly
    }
}

enum MenuBarClickAction: Equatable {
    case toggleWorkbench
    case showMenu
}

enum MenuBarClickRouter {
    /// Left-click toggles the workbench immediately. Right-click and Control+left-click
    /// open the menu. There is no double-click delay.
    static func action(
        eventType: NSEvent.EventType,
        controlKeyDown: Bool
    ) -> MenuBarClickAction? {
        switch eventType {
        case .rightMouseDown, .rightMouseUp:
            return .showMenu
        case .leftMouseDown, .leftMouseUp:
            return controlKeyDown ? .showMenu : .toggleWorkbench
        default:
            return nil
        }
    }
}

enum MenuBarWindowPresentation: Equatable {
    case hide
    case show
}

enum MenuBarWorkbenchPresentation {
    static func isPresented(isVisible: Bool, isMiniaturized: Bool) -> Bool {
        isVisible && !isMiniaturized
    }

    static func nextAction(isPresented: Bool) -> MenuBarWindowPresentation {
        isPresented ? .hide : .show
    }

    static func nextAction(isVisible: Bool?, isMiniaturized: Bool?) -> MenuBarWindowPresentation {
        guard let isVisible, let isMiniaturized else { return .show }
        return nextAction(isPresented: isPresented(isVisible: isVisible, isMiniaturized: isMiniaturized))
    }
}

enum MenuBarWindowIdentity {
    static let workbenchID = "workbench"

    static func isWorkbench(identifier: String?) -> Bool {
        identifier == workbenchID
    }
}
