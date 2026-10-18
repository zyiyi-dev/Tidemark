import SwiftUI

/// The pages of the Settings card.  Drawn by hand rather than with
/// `TabView`, because the system tab bar paints a solid selection block and
/// exposes no appearance API to replace it with glass.
enum SettingsPage: String, CaseIterable, Hashable {
    case api
    case general
    case workspace
    case dependencies
    case about

    var title: String {
        switch self {
        case .api: "API 配置"
        case .general: "通用"
        case .workspace: "工作区"
        case .dependencies: "本地依赖"
        case .about: "关于"
        }
    }

    var symbol: String {
        switch self {
        case .api: "key"
        case .general: "paintbrush"
        case .workspace: "folder"
        case .dependencies: "wrench.and.screwdriver"
        case .about: "info.circle"
        }
    }
}

/// Icon-over-title tab bar whose selection is Liquid Glass flowing between
/// pages, matching the segmented controls further down the window.
struct SettingsTabBar: View {
    @Binding var page: SettingsPage
    @EnvironmentObject private var state: AppState
    @Environment(\.appLanguage) private var appLanguage

    var body: some View {
        GlassSegmentedControl(
            values: SettingsPage.allCases,
            selection: $page,
            shape: .rounded,
            equalWidths: false,
            showsTrack: false
        ) { page in
            VStack(spacing: Theme.segmentSpacing) {
                Image(systemName: page.symbol)
                    .font(.title3)
                    .symbolVariant(.none)
                    // Symbols differ in height; a fixed box keeps the titles on one line.
                    .frame(height: 24)
                    .overlay(alignment: .topTrailing) {
                        if page == .about && state.updateAvailable { UpdateDot().offset(x: 4) }
                    }
                Text(page.title.localizedDisplay(for: appLanguage))
                    .font(.caption)
            }
        }
    }
}

/// Marks where an update found by a check waits to be installed: the
/// Settings button and the About tab.
struct UpdateDot: View {
    var body: some View {
        Circle()
            .fill(Theme.handDrawnOrange)
            .frame(width: 7, height: 7)
            .accessibilityHidden(true)
    }
}
