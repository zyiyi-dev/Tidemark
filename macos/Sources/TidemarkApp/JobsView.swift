import AppKit
import SwiftUI

/// Clawd's corner under the current view's content.  Under the content
/// rather than floating over it, so nothing scrolls beneath it.  Left out where the welcome storyboard's Clawd
/// already takes the links, so the page has one Clawd.
struct ClawdCornerInset: ViewModifier {
    var enabled: Bool

    @ViewBuilder
    func body(content: Content) -> some View {
        if enabled {
            VStack(spacing: 0) {
                content
                ClawdCorner()
                    .transition(.opacity)
            }
        } else {
            content
        }
    }
}

/// ⌘V feeds Clawd anywhere in the workbench's current view, whenever no text
/// editor (a draft being edited, a search field) would take the paste.
struct ClawdPasteMonitor: ViewModifier {
    @EnvironmentObject private var state: AppState
    var enabled: Bool
    @State private var monitor: Any?

    func body(content: Content) -> some View {
        content
            .onAppear { if enabled { start() } }
            .onChange(of: enabled) { _, on in on ? start() : stop() }
            .onDisappear(perform: stop)
    }

    private func start() {
        guard monitor == nil else { return }
        monitor = NSEvent.addLocalMonitorForEvents(matching: .keyDown) { event in
            guard ClawdFeeding.isPasteForClawd(
                key: event.charactersIgnoringModifiers,
                modifiers: event.modifierFlags,
                isWorkbench: MenuBarWindowIdentity.isWorkbench(identifier: event.window?.identifier?.rawValue),
                editorHasFocus: event.window?.firstResponder is NSText
            ), let text = NSPasteboard.general.string(forType: .string) else { return event }
            state.feed(text)
            return nil
        }
    }

    private func stop() {
        guard let monitor else { return }
        NSEvent.removeMonitor(monitor)
        self.monitor = nil
    }
}

/// No box, no field: Clawd on a pen road at the foot of a job's page.  Links
/// fed to him (⌘V anywhere in the workbench outside a text editor, dropped
/// here, or on the clipboard when he is clicked) pile up beside him as paper
/// scraps, a few at a time or all at once; click the pile to see them or
/// take one back.  He says what he holds in a speech bubble with a pen
/// 开工 (⌘↩) in it, and only then sets off with all of them.  Links the
/// worker would not take stay in the pile, marked, with the reason.
private struct ClawdCorner: View {
    @EnvironmentObject private var state: AppState
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    @Environment(\.appLanguage) private var appLanguage
    @State private var phase: PrimaryActionPhase = .idle
    @State private var hungry = false
    @State private var hovering = false
    @State private var cue = ClawdCue()

    private static let cell: CGFloat = 2.6
    private static let laneWidth: CGFloat = 120

    var body: some View {
        let links = state.fedLinks
        VStack(alignment: .leading, spacing: 0) {
            bubble(links)
                .frame(height: Theme.cornerBubbleHeight, alignment: .bottomLeading)
            ZStack(alignment: .bottomLeading) {
                HandDrawnRule(color: hungry ? Theme.handDrawnOrange : Theme.ink.opacity(0.3), lineWidth: hungry ? 1.6 : 1, seed: 44)
                    .frame(height: 4)
                    .padding(.bottom, Self.cell * ClawdStage.groundInset - 2)
                HStack(alignment: .bottom, spacing: 2) {
                    LivelyClawd(mode: mode(links), cell: Self.cell, cue: cue, onTap: feedFromClipboard)
                        .frame(width: Self.laneWidth)
                        .help(ClawdFeeding.hint.localizedDisplay(for: appLanguage))
                    if !links.isEmpty {
                        ScrapPile(
                            links: links,
                            failures: ClawdFeeding.failures(state),
                            onRemove: { state.removeFedLink($0) }
                        )
                        .padding(.bottom, Self.cell * ClawdStage.groundInset)
                        .transition(Theme.popIn(reduceMotion))
                    }
                    Spacer(minLength: 0)
                }
            }
        }
        .frame(maxWidth: Theme.readingWidth)
        .padding(.horizontal, 24)
        .padding(.top, 4)
        .padding(.bottom, 10)
        .contentShape(Rectangle())
        .onHover { hovering = $0 }
        .feedsClawd(hungry: $hungry) { text in state.feed(text) }
        .animation(Theme.motion(reduceMotion, Theme.hover), value: hungry)
        .animation(Theme.motion(reduceMotion, Theme.hover), value: hovering)
        .animation(Theme.motion(reduceMotion, Theme.hover), value: phase)
        .animation(Theme.motion(reduceMotion, Theme.layout), value: links)
        // Fed from anywhere else (⌘V, the storyboard, the sidebar): the
        // links land in his pile, so he eats too.
        .onChange(of: state.feedings) { _, _ in cue.play(.eating) }
        .onChange(of: state.feedRefusals) { _, _ in cue.play(.trouble) }
    }

    private func mode(_ links: [String]) -> ClawdStage.Mode {
        switch phase {
        case .submitting: return .fetching
        case .success: return .cheering
        case .idle: break
        }
        if hungry { return .hungry }
        if !links.isEmpty { return .asking }
        return state.canSubmit ? .idle : .sleeping
    }

    /// What Clawd says, over his head.  Quiet while there is nothing to say,
    /// unless the pointer comes by.
    @ViewBuilder private func bubble(_ links: [String]) -> some View {
        let tail = Self.laneWidth / 2 - 4
        Group {
            if hungry {
                SpeechBubble(text: "松手，喂给我".localizedDisplay(for: appLanguage), tail: tail)
            } else if phase == .submitting {
                SpeechBubble(text: "出发！".localizedDisplay(for: appLanguage), tail: tail)
            } else if phase == .success {
                SpeechBubble(text: "交给流水线啦".localizedDisplay(for: appLanguage), tail: tail)
            } else if !links.isEmpty {
                HStack(spacing: 10) {
                    Text(ClawdFeeding.holdingLine(links, state: state).resolved(appLanguage))
                        .font(.callout)
                        .lineLimit(1)
                    Button("开工！".localizedDisplay(for: appLanguage)) { Task { await start() } }
                        .buttonStyle(InkButtonStyle())
                        .keyboardShortcut(.return, modifiers: [.command])
                        .disabled(!canStart(links))
                        .help((state.canSubmit ? "⌘↩ 让 Clawd 开工" : "工作台尚未就绪").localizedDisplay(for: appLanguage))
                }
                .speechBubble(tail: tail)
            } else if hovering {
                SpeechBubble(
                    text: (state.canSubmit ? "⌘V 或把视频链接拖给我" : "工作台还没准备好，我先睡会儿").localizedDisplay(for: appLanguage),
                    tail: tail
                )
            }
        }
        .fixedSize()
        .transition(Theme.popIn(reduceMotion))
    }

    private func canStart(_ links: [String]) -> Bool {
        state.canSubmit && !state.isSubmitting && phase == .idle && !links.isEmpty
    }

    private func start() async {
        guard !state.isSubmitting, phase == .idle else { return }
        phase = .submitting
        await state.submit()
        if state.banner?.kind == .success {
            phase = .success
            try? await Task.sleep(for: .milliseconds(Int(Theme.clawdCheerDuration * 1000)))
        }
        phase = .idle
    }

    private func feedFromClipboard() -> Bool {
        guard let text = ClawdFeeding.clipboardLinks() else { return false }
        state.feed(text)
        return true
    }
}

/// The links Clawd holds, as a little heap of paper beside him, a sheet a
/// link (six at most, the rest counted in 正 strokes).  Click it to see the
/// links on their scraps and take any back out.
private struct ScrapPile: View {
    let links: [String]
    let failures: [String: AppText]
    let onRemove: (String) -> Void
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    @Environment(\.appLanguage) private var appLanguage
    @State private var showing = false
    @State private var hovering = false

    var body: some View {
        Button { showing.toggle() } label: {
            HStack(alignment: .bottom, spacing: 6) {
                ZStack(alignment: .bottomLeading) {
                    ForEach(0..<min(links.count, 6), id: \.self) { index in
                        sheet(index, isTop: index == min(links.count, 6) - 1)
                            .transition(Theme.popIn(reduceMotion))
                    }
                }
                .frame(width: 44, height: 34, alignment: .bottomLeading)
                InkTally(count: links.count, size: 11)
                    .padding(.bottom, 3)
            }
            .offset(y: hovering && Theme.allowsDisplacement(reduceMotion) ? -Theme.emptyStateLift : 0)
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .onHover { hovering = $0 }
        .animation(Theme.motion(reduceMotion, Theme.hover), value: hovering)
        .help("点开看看喂了哪些".localizedDisplay(for: appLanguage))
        .accessibilityLabel("Clawd 嘴里有 {count} 条链接".localizedDisplay(for: appLanguage, ["count": .number(links.count)]))
        .popover(isPresented: $showing, arrowEdge: .top) {
            FedLinkList(links: links, failures: failures, onRemove: onRemove)
        }
    }

    private func sheet(_ index: Int, isTop: Bool) -> some View {
        let refused = isTop && links.contains { failures[$0] != nil }
        let seed = 900 + index * 3
        return RoundedRectangle(cornerRadius: 2, style: .continuous)
            .fill(Theme.bubbleFill)
            .frame(width: 26, height: 18)
            .overlay {
                if isTop {
                    SketchShape { rect in
                        var path = HandDrawn.line(CGPoint(x: rect.minX + 5, y: rect.minY + 6), CGPoint(x: rect.maxX - 5, y: rect.minY + 6), wobble: 0.3, seed: seed, spacing: 5)
                        path.addPath(HandDrawn.line(CGPoint(x: rect.minX + 5, y: rect.minY + 11), CGPoint(x: rect.maxX - 9, y: rect.minY + 11), wobble: 0.3, seed: seed + 1, spacing: 5))
                        return path
                    }
                    .stroke(Theme.handDrawnOrange, style: StrokeStyle(lineWidth: 1.4, lineCap: .round))
                }
            }
            .overlay {
                InkSketch(
                    path: { rect in HandDrawn.roundedRect(rect.insetBy(dx: 0.5, dy: 0.5), radius: 2, wobble: 0.4, seed: seed + 2, spacing: 5) },
                    color: refused ? Theme.warning : Theme.ink.opacity(0.6),
                    lineWidth: 1
                )
            }
            .rotationEffect(.degrees(Double(index % 2 == 0 ? -1 : 1) * (4 + Double(index) * 2.5)))
            .offset(x: CGFloat(index) * 2.5, y: -CGFloat(index) * 2.8)
    }
}

/// The links Clawd holds, on their scraps, each with a pen × to take it
/// back.
struct FedLinkList: View {
    let links: [String]
    let failures: [String: AppText]
    let onRemove: (String) -> Void
    @Environment(\.appLanguage) private var appLanguage

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            HStack(spacing: 8) {
                Text("Clawd 嘴里的链接".localizedDisplay(for: appLanguage))
                    .font(.headline)
                HandDrawnRule(style: .squiggle, color: Theme.handDrawnOrange, lineWidth: 1.6, seed: 46)
                    .frame(width: 32, height: 7)
            }
            ForEach(Array(links.enumerated()), id: \.element) { index, link in
                LinkScrap(link: link, index: index, failure: failures[link], onRemove: { onRemove(link) })
            }
        }
        .padding(16)
        .frame(minWidth: 260, alignment: .leading)
    }
}

/// One fed link on a scrap of paper, pinned a little crooked, with a pen ×
/// to take it back out that darkens under the pointer.  A link the worker
/// refused is marked, with the reason on hover.
private struct LinkScrap: View {
    let link: String
    let index: Int
    let failure: AppText?
    let onRemove: () -> Void
    @Environment(\.appLanguage) private var appLanguage
    @State private var hovering = false

    var body: some View {
        let seed = 700 + index * 5
        HStack(spacing: 5) {
            if failure != nil {
                InkGlyph(kind: .problem, size: 13)
            } else {
                InkDoodle(kind: .link, size: 13)
            }
            Text(verbatim: Self.shortLabel(link))
                .font(.caption)
                .lineLimit(1)
            Button(action: onRemove) {
                SketchShape { rect in
                    var path = HandDrawn.line(CGPoint(x: rect.minX, y: rect.minY), CGPoint(x: rect.maxX, y: rect.maxY), wobble: 0.3, seed: seed, spacing: 3)
                    path.addPath(HandDrawn.line(CGPoint(x: rect.maxX, y: rect.minY), CGPoint(x: rect.minX, y: rect.maxY), wobble: 0.3, seed: seed + 1, spacing: 3))
                    return path
                }
                .stroke(Theme.ink.opacity(0.7), style: StrokeStyle(lineWidth: 1.2, lineCap: .round))
                .frame(width: 7, height: 7)
                .padding(4)
                .contentShape(Rectangle())
            }
            .buttonStyle(.plain)
            .opacity(hovering ? 1 : 0.35)
            .accessibilityLabel("把这条链接拿出来".localizedDisplay(for: appLanguage))
        }
        .padding(.leading, 7)
        .padding(.trailing, 2)
        .padding(.vertical, 3)
        .background(Theme.bubbleFill, in: RoundedRectangle(cornerRadius: 5, style: .continuous))
        .overlay {
            InkSketch(
                path: { rect in HandDrawn.roundedRect(rect.insetBy(dx: 0.5, dy: 0.5), radius: 5, wobble: 0.5, seed: seed + 2, spacing: 6) },
                color: failure == nil ? Theme.ink.opacity(0.35) : Theme.warning,
                lineWidth: 1
            )
            .allowsHitTesting(false)
        }
        .rotationEffect(.degrees(index % 2 == 0 ? -1.5 : 1.2))
        .onHover { hovering = $0 }
        .help(failure.map { $0.resolved(appLanguage) } ?? link)
        .accessibilityElement(children: .contain)
        .accessibilityLabel(link)
    }

    /// v.douyin.com/iAbC123 — the part that tells two links apart.
    static func shortLabel(_ link: String) -> String {
        guard let url = URL(string: link), let host = url.host() else { return link }
        let path = url.path().trimmingCharacters(in: CharacterSet(charactersIn: "/"))
        return path.isEmpty ? host : "\(host)/\(path)"
    }
}
