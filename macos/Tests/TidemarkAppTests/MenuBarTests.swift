import AppKit
import CryptoKit
import Darwin
import Foundation
import SwiftUI
import Testing
@testable import TidemarkApp

extension AppTests { @Suite struct MenuBarTests {} }

extension AppTests.MenuBarTests {
    @Test func testMenuBarDisplayRequestsWaitUntilTrackingEnds() throws {
        var requests = MenuBarDisplayRequestBuffer()
        #expect(requests.request(false) == false, "菜单未打开时应立即应用显示策略")

        requests.beginTracking()
        requests.beginTracking()
        #expect(requests.request(true) == nil, "菜单跟踪期间不得切换 Dock 显示策略")
        #expect(requests.request(false) == nil, "菜单跟踪期间应保留最后一次请求")
        #expect(requests.endTracking() == nil, "嵌套菜单结束时不得过早应用显示策略")
        #expect(requests.endTracking() == false, "最外层菜单结束时应立即应用最后一次请求")
        #expect(requests.endTracking() == nil, "多余的结束通知不得重复应用旧请求")
    }

    @Test func testMenuBarClickRouterDistinguishesToggleAndMenu() throws {
        #expect(
            MenuBarClickRouter.action(eventType: .leftMouseUp, controlKeyDown: false) == .toggleWorkbench,
            "左键单击应立即开关工作台，不得等待双击间隔"
        )
        #expect(
            MenuBarClickRouter.action(eventType: .leftMouseDown, controlKeyDown: false) == .toggleWorkbench,
            "左键按下同样立即开关工作台"
        )
        #expect(
            MenuBarClickRouter.action(eventType: .rightMouseUp, controlKeyDown: false) == .showMenu,
            "右键应弹出菜单"
        )
        #expect(
            MenuBarClickRouter.action(eventType: .rightMouseDown, controlKeyDown: false) == .showMenu,
            "右键按下应弹出菜单"
        )
        #expect(
            MenuBarClickRouter.action(eventType: .leftMouseUp, controlKeyDown: true) == .showMenu,
            "Control+左键应弹出菜单"
        )
        #expect(
            MenuBarClickRouter.action(eventType: .rightMouseUp, controlKeyDown: true) == .showMenu,
            "带 Control 的右键仍应弹出菜单"
        )
        #expect(
            MenuBarClickRouter.action(eventType: .otherMouseUp, controlKeyDown: false) == nil,
            "其它鼠标键不得当成开关或菜单"
        )
    }

    @Test func testMenuBarWorkbenchPresentationChoosesHideOrShow() throws {
        #expect(
            MenuBarWorkbenchPresentation.isPresented(isVisible: true, isMiniaturized: false),
            "可见且未最小化的工作台视为已展示"
        )
        #expect(
            !MenuBarWorkbenchPresentation.isPresented(isVisible: true, isMiniaturized: true),
            "最小化的工作台视为未展示"
        )
        #expect(
            !MenuBarWorkbenchPresentation.isPresented(isVisible: false, isMiniaturized: false),
            "隐藏的工作台视为未展示"
        )
        #expect(
            MenuBarWorkbenchPresentation.nextAction(isPresented: true) == .hide,
            "已展示时应隐藏"
        )
        #expect(
            MenuBarWorkbenchPresentation.nextAction(isPresented: false) == .show,
            "未展示时应打开"
        )
        #expect(
            MenuBarWorkbenchPresentation.nextAction(isVisible: nil, isMiniaturized: nil) == .show,
            "窗口尚未创建时应打开"
        )
    }

    @Test func testMenuBarWindowIdentityIgnoresOtherWindowsAndStatusItem() throws {
        #expect(
            MenuBarWindowIdentity.isWorkbench(identifier: "workbench"),
            "SwiftUI Window id 应识别工作台"
        )
        #expect(
            !MenuBarWindowIdentity.isWorkbench(identifier: "com_apple_SwiftUI_Settings_window"),
            "其他窗口不得当成工作台"
        )
        #expect(
            !MenuBarWindowIdentity.isWorkbench(identifier: nil),
            "菜单栏按钮窗口不得当成工作台"
        )
    }
}
