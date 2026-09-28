import SwiftUI

/// The pages of the Settings card.  Drawn by hand rather than with
/// `TabView`, because the system tab bar paints a solid selection block and
/// exposes no appearance API to replace it with glass.
enum SettingsPage: String, CaseIterable, Hashable {
    case api
    case general
    case workspace
    case dependencies

    var title: String {
        switch self {
        case .api: "API 配置"
        case .general: "通用"
        case .workspace: "工作区"
        case .dependencies: "本地依赖"
        }
    }

    var symbol: String {
        switch self {
        case .api: "key"
        case .general: "paintbrush"
        case .workspace: "folder"
        case .dependencies: "wrench.and.screwdriver"
        }
    }
}

/// Icon-over-title tab bar whose selection is Liquid Glass flowing between
/// pages, matching the segmented controls further down the window.
struct SettingsTabBar: View {
    @Binding var page: SettingsPage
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
                Text(page.title.localizedDisplay(for: appLanguage))
                    .font(.caption)
            }
        }
    }
}
