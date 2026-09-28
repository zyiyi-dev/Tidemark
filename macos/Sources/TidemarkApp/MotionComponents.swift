import SwiftUI

enum PrimaryActionPhase: Equatable, Sendable {
    case idle, submitting, success
}

extension View {
    /// System Liquid Glass prominent button for the few primary actions,
    /// tinted with ink.  Success briefly tints the glass green;
    /// submitting/success labels are supplied by the caller (InkSpinner /
    /// checkmark), not by the style.
    func primaryActionStyle(phase: PrimaryActionPhase = .idle) -> some View {
        modifier(PrimaryActionStyle(phase: phase))
    }
}

private struct PrimaryActionStyle: ViewModifier {
    let phase: PrimaryActionPhase
    @Environment(\.isEnabled) private var isEnabled

    func body(content: Content) -> some View {
        content
            .buttonStyle(.glassProminent)
            .tint(phase == .success ? Theme.positive : Theme.accent)
            .foregroundStyle(label)
    }

    /// Ink glass needs its own label colour: ivory on the dark ink of light
    /// mode, near-black on the ivory of dark mode.  A disabled button loses
    /// the tint and turns grey, where either ink would vanish.
    private var label: AnyShapeStyle {
        if !isEnabled { return AnyShapeStyle(.secondary) }
        return AnyShapeStyle(phase == .success ? Color.white : Theme.onAccent)
    }
}

/// Label of a primary action that reports its own progress: an ink spinner
/// while submitting, a checkmark that pops once on success.
struct PrimaryActionLabel: View {
    let phase: PrimaryActionPhase
    let title: String
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    @Environment(\.appLanguage) private var appLanguage

    var body: some View {
        HStack(spacing: 6) {
            if phase == .submitting {
                InkSpinner().frame(width: 13, height: 13)
            } else if phase == .success {
                Image(systemName: "checkmark")
                    .contentTransition(.symbolEffect(.replace))
            }
            Text(title.localizedDisplay(for: appLanguage))
        }
        .frame(minWidth: 74)
        .contentTransition(.opacity)
        .symbolEffect(.bounce, options: .nonRepeating, value: phase)
        .symbolEffectsRemoved(reduceMotion)
    }
}

/// Button label with a small ink spinner in front while its work runs.
struct BusyLabel: View {
    let title: String
    let busy: Bool
    @Environment(\.appLanguage) private var appLanguage

    var body: some View {
        HStack(spacing: 6) {
            if busy {
                InkSpinner().frame(width: 13, height: 13)
            }
            Text(title.localizedDisplay(for: appLanguage))
        }
    }
}

/// Quiet until the pointer arrives.
struct InteractiveEmptyState: View {
    /// Clawd and the welcome storyboard only where the App waits for a
    /// link; an ink doodle, redrawn when the pointer arrives, everywhere
    /// else.
    enum Art { case clawd, doodle(InkDoodle.Kind) }

    let title: String
    let art: Art
    let description: String
    /// Clawd holds up a fresh sheet whenever this changes: the page was
    /// asked for again with the new-task button.
    var freshSheet: Int? = nil
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    @Environment(\.appLanguage) private var appLanguage
    @State private var hovering = false
    @State private var visits = 0

    var body: some View {
        VStack(spacing: 10) {
            if !clawd {
                icon
                    .offset(y: iconLift)
                    .scaleEffect(iconScale)
                    .accessibilityHidden(true)
            }
            Text(title.localizedDisplay(for: appLanguage))
                .font(clawd ? .title2.weight(.semibold) : .title3.weight(.semibold))
                .multilineTextAlignment(.center)
            if clawd {
                // A pen squiggle under the invitation, in Claude's orange.
                HandDrawnRule(style: .squiggle, color: Theme.claudeOrange, lineWidth: 2.2, seed: 4)
                    .frame(width: 96, height: 9)
            }
            Text(description.localizedDisplay(for: appLanguage))
                .font(.callout)
                .foregroundStyle(.secondary)
                .multilineTextAlignment(.center)
                .frame(maxWidth: 360)
            if clawd {
                // The storyboard holds real controls and hides its own
                // drawings, so it stays in the accessibility tree.
                icon
                    .padding(.top, 26)
            }
        }
        .padding(24)
        .frame(maxWidth: clawd ? Theme.storyboardWidth : 360)
        .modifier(ScrollsWhenShort(enabled: clawd))
        .contentShape(Rectangle())
        .animation(Theme.motion(reduceMotion, Theme.hover), value: hovering)
        .onHover { inside in
            hovering = inside
            if inside { visits += 1 }
        }
        .accessibilityElement(children: clawd ? .contain : .combine)
        .accessibilityLabel(title.localizedDisplay(for: appLanguage))
        .accessibilityValue(description.localizedDisplay(for: appLanguage))
    }

    private var clawd: Bool {
        if case .clawd = art { return true }
        return false
    }

    @ViewBuilder private var icon: some View {
        switch art {
        case .clawd:
            // How a link becomes a note, told in four panels that Clawd
            // tours.
            WelcomeStoryboard(freshSheet: freshSheet)
        case .doodle(let kind):
            InkDoodle(kind: kind, size: 44, replay: visits)
        }
    }

    private var iconLift: CGFloat {
        Theme.hoverLiftOffset(
            reduceMotion: reduceMotion,
            isEnabled: true,
            interactive: true,
            hovering: hovering,
            pressed: false,
            lift: Theme.emptyStateLift
        )
    }

    private var iconScale: CGFloat {
        guard Theme.allowsDisplacement(reduceMotion), hovering else { return 1 }
        return Theme.emptyStateScale
    }
}

/// Fills the space it is given, centred; with `enabled`, content taller
/// than that scrolls instead of forcing the window taller, which would push
/// Clawd's corner off the bottom of the screen, or clip it in full screen.
private struct ScrollsWhenShort: ViewModifier {
    let enabled: Bool

    func body(content: Content) -> some View {
        if enabled {
            GeometryReader { geo in
                ScrollView {
                    content.frame(maxWidth: .infinity, minHeight: geo.size.height)
                }
                .scrollIndicators(.never)
                .scrollBounceBehavior(.basedOnSize)
            }
        } else {
            content.frame(maxWidth: .infinity, maxHeight: .infinity)
        }
    }
}

/// The pipeline as a hand-drawn road: Clawd works in the stretch for the
/// current stage, acting it out, and says what he is doing in a pen speech
/// bubble over it; each stretch has an ink sketch and its name underneath,
/// washed in colour once reached.
struct KnowledgeFlowStatus: View {
    let snapshot: KnowledgeFlowSnapshot
    let mode: ClawdStage.Mode
    var isLive: Bool = false
    var celebrating: Bool = false
    /// Already localized.
    var speech: String? = nil
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    @Environment(\.appLanguage) private var appLanguage
    @State private var bubbleWidth: CGFloat = 0

    var body: some View {
        VStack(spacing: 6) {
            if let speech { bubble(speech) }
            // He waves hello as the page opens, then gets on with the stage.
            LivelyClawd(
                mode: celebrating ? .cheering : mode,
                zone: snapshot.stage.rawValue,
                zones: KnowledgeFlowStage.allCases.count,
                cell: 3.5,
                road: KnowledgeFlowStage.allCases.map { stretch(snapshot.kind(for: $0)) },
                greets: true
            )
            StageSketches(kinds: KnowledgeFlowStage.allCases.map { snapshot.kind(for: $0) }, isLive: isLive)
                .overlay {
                    if snapshot.outcome == .succeeded { storedRing }
                }
                .padding(.top, 8)
            HStack(spacing: 0) {
                ForEach(KnowledgeFlowStage.allCases) { stage in
                    let kind = snapshot.kind(for: stage)
                    Text(stage.label.localizedDisplay(for: appLanguage))
                        .font(.caption2.weight(kind == .current || kind == .warning ? .semibold : .regular))
                        .foregroundStyle(labelColor(kind))
                        .lineLimit(1)
                        .frame(maxWidth: .infinity)
                }
            }
        }
        .animation(Theme.motion(reduceMotion, Theme.layout), value: snapshot)
        .animation(Theme.motion(reduceMotion, Theme.hover), value: speech)
        .accessibilityElement(children: .ignore)
        .accessibilityLabel("知识流转".localizedDisplay(for: appLanguage))
        .accessibilityValue(
            [flowStatusText.localizedDisplay(for: appLanguage), speech].compactMap { $0 }.joined(separator: " · ")
        )
    }

    /// Over the stretch Clawd is in, kept inside the card; its tail points
    /// down at the middle of his stretch.  Each new line pops a new bubble.
    private func bubble(_ speech: String) -> some View {
        GeometryReader { geo in
            let count = CGFloat(KnowledgeFlowStage.allCases.count)
            let center = geo.size.width / count * (CGFloat(snapshot.stage.rawValue) + 0.5)
            let width = min(bubbleWidth, geo.size.width)
            let x = min(max(center - width / 2, 0), max(geo.size.width - width, 0))
            SpeechBubble(text: speech, tail: center - x)
                .onGeometryChange(for: CGFloat.self) { $0.size.width } action: { bubbleWidth = $0 }
                .frame(maxWidth: min(geo.size.width, 380), alignment: .leading)
                .offset(x: x)
                .id(speech)
                .transition(Theme.popIn(reduceMotion))
        }
        .frame(height: 34)
        // Down into Clawd's headroom, clear of anything he holds up.
        .padding(.bottom, -Theme.bubbleHeadroomOverlap)
    }

    /// Stored: the book gets a pen circle in Claude's orange, the way a
    /// finished item is ringed on a list.  It draws itself in as the job
    /// lands, and again whenever the page opens.
    private var storedRing: some View {
        GeometryReader { geo in
            let count = CGFloat(KnowledgeFlowStage.allCases.count)
            InkSketch(
                path: { rect in
                    HandDrawn.loop(
                        center: CGPoint(x: rect.midX, y: rect.midY),
                        radius: rect.width / 2 - 1,
                        seed: 17,
                        overshoot: 0.22
                    )
                },
                color: Theme.claudeOrange,
                lineWidth: 2
            )
            .frame(width: 44, height: 44)
            .position(x: geo.size.width / count * (count - 0.5), y: geo.size.height / 2)
        }
    }

    private func stretch(_ kind: KnowledgeFlowNodeKind) -> RoadStretch {
        switch kind {
        case .complete: .walked
        case .current: .current
        case .pending: .ahead
        case .warning: .trouble
        case .cancelled: .plain
        }
    }

    private func labelColor(_ kind: KnowledgeFlowNodeKind) -> Color {
        switch kind {
        case .current: Color.primary
        case .complete: Theme.muted
        case .pending, .cancelled: Color(nsColor: .tertiaryLabelColor)
        case .warning: Theme.warning
        }
    }

    /// Chinese source text; `AppLocalization` templates carry it into English
    /// once the stage name itself is already localized.
    private var flowStatusText: String {
        let node = snapshot.stage.label.localizedDisplay(for: appLanguage)
        switch snapshot.outcome {
        case .succeeded: return "已入库"
        case .warning: return "\(node)需要处理"
        case .cancelled: return "已取消，停在\(node)"
        case .running: return "当前\(node)"
        }
    }
}
