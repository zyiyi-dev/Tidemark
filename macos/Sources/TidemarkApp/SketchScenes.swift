import AppKit
import SwiftUI

// MARK: - Trotting Clawd

/// Clawd on a pen line who trots over to `target`, the x his middle should
/// stand at, facing the way he goes, and plays `restingMode` once there.
/// He runs as `trottingMode`, at `pace` points a second, and stands `lift`
/// points above his line (which stays put).
struct TrottingClawd: View {
    let target: CGFloat
    let width: CGFloat
    var cell: CGFloat = 1.6
    var restingMode: ClawdStage.Mode = .idle
    var trottingMode: ClawdStage.Mode = .fetching
    var pace: Double = Theme.clawdDashSpeed
    var lift: CGFloat = 0
    var greets = false
    var greetsAgainOn: AnyHashable? = nil
    var greeting: ClawdStage.Mode = .greeting
    var cue = ClawdCue()
    var onTap: (() -> Bool)? = nil
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    @State private var x: CGFloat?
    @State private var trotting = false
    @State private var facingLeft = false
    @State private var generation = 0

    /// The sprite plus the clear margin ClawdStage keeps either side.
    private var stageWidth: CGFloat { (ClawdSprite.columns + 10) * cell }

    var body: some View {
        ZStack(alignment: .bottomLeading) {
            HandDrawnRule(seed: 12)
                .frame(width: width, height: 4)
                .padding(.bottom, cell * ClawdStage.groundInset - 2)
            LivelyClawd(
                mode: trotting ? trottingMode : restingMode,
                cell: cell,
                greets: greets,
                greetsAgainOn: greetsAgainOn,
                greeting: greeting,
                cue: cue,
                onTap: onTap
            )
            .frame(width: stageWidth)
            .scaleEffect(x: facingLeft ? -1 : 1)
            .offset(x: (x ?? target) - stageWidth / 2, y: -lift)
        }
        .frame(width: width, alignment: .leading)
        .onAppear { x = target }
        .onChange(of: target) { previous, next in trot(from: x ?? previous, to: next) }
        // Hide only Clawd here: the welcome controls layered over it must stay
        // in the accessibility tree, so the storyboard itself is never hidden.
        .accessibilityHidden(true)
    }

    /// How long a trot of `distance` points takes at `pace`.
    static func seconds(for distance: CGFloat, pace: Double = Theme.clawdDashSpeed) -> Double {
        min(max(Double(abs(distance)) / pace, Theme.clawdDashRange.lowerBound), Theme.clawdDashRange.upperBound)
    }

    private func trot(from start: CGFloat, to end: CGFloat) {
        guard Theme.allowsDisplacement(reduceMotion) else {
            x = end
            return
        }
        let seconds = Self.seconds(for: end - start, pace: pace)
        facingLeft = end < start
        trotting = true
        generation &+= 1
        let current = generation
        withAnimation(.linear(duration: seconds)) { x = end }
        Task { @MainActor in
            try? await Task.sleep(for: .milliseconds(Int(seconds * 1000)))
            guard generation == current else { return }
            trotting = false
            facingLeft = false
        }
    }
}

// MARK: - Welcome storyboard

/// One panel of the welcome strip.
enum StoryBeat: Int, CaseIterable, Identifiable {
    case paste, listen, check, file

    var id: Int { rawValue }

    var title: String {
        switch self {
        case .paste: "喂链接"
        case .listen: "转写"
        case .check: "核实"
        case .file: "入库"
        }
    }

    var caption: String {
        switch self {
        case .paste: "⌘V、拖给 Clawd，可以连喂几条"
        case .listen: "把视频里说的话转成文字"
        case .check: "理清要点，联网查证"
        case .file: "你确认草稿后，才写进 Obsidian"
        }
    }

    /// What Clawd acts out standing under the panel.
    var act: ClawdStage.Mode {
        switch self {
        case .paste: .greeting
        case .listen: .transcribing
        case .check: .verifying
        case .file: .storing
        }
    }

    /// Pinned up a little crooked, each its own way.
    var tilt: Double { [-1.2, 0.8, -0.6, 1.1][rawValue] }

    /// The panel's ink drawing, fitted to a square in the middle of `rect`.
    static func drawing(_ beat: StoryBeat, in rect: CGRect) -> Path {
        let side = min(rect.width, rect.height)
        let origin = CGPoint(x: rect.midX - side / 2, y: rect.midY - side / 2)
        func point(_ x: CGFloat, _ y: CGFloat) -> CGPoint {
            CGPoint(x: origin.x + x * side, y: origin.y + y * side)
        }
        func box(_ x: CGFloat, _ y: CGFloat, _ size: CGFloat) -> CGRect {
            CGRect(x: origin.x + x * side, y: origin.y + y * side, width: size * side, height: size * side)
        }
        let wobble = side * 0.012
        var path = Path()
        switch beat {
        case .paste:
            // A phone buzzing with a video, a link hopping out of it.
            path.addPath(HandDrawn.polyline(
                [point(0.3, 0.1), point(0.6, 0.08), point(0.62, 0.9), point(0.31, 0.92), point(0.3, 0.11)],
                wobble: wobble, seed: 301
            ))
            path.addPath(HandDrawn.line(point(0.41, 0.84), point(0.51, 0.84), wobble: 0, seed: 302))
            path.addPath(HandDrawn.polyline(
                [point(0.4, 0.38), point(0.53, 0.47), point(0.4, 0.56), point(0.4, 0.37)],
                wobble: wobble, seed: 303, spacing: 3
            ))
            for (index, y) in [0.3, 0.46, 0.62].enumerated() {
                path.addPath(HandDrawn.line(point(0.12, y + 0.02), point(0.22, y), wobble: 0, seed: 304 + index))
            }
            path.addPath(HandDrawn.doodle(.link, in: box(0.64, 0.12, 0.3)))
        case .listen:
            // A speech bubble with the sound inside it.
            path.addPath(HandDrawn.roundedRect(
                CGRect(origin: point(0.08, 0.14), size: CGSize(width: side * 0.84, height: side * 0.5)),
                radius: side * 0.12, wobble: wobble, seed: 311, spacing: 6
            ))
            path.addPath(HandDrawn.polyline(
                [point(0.28, 0.63), point(0.22, 0.86), point(0.44, 0.64)],
                wobble: wobble, seed: 312, spacing: 3
            ))
            path.addPath(HandDrawn.icon(.transcribe, in: box(0.2, 0.11, 0.6), seed: 313))
        case .check:
            // A page of notes under the magnifier.
            path.addPath(HandDrawn.doodle(.page, in: box(0.04, 0.04, 0.72)))
            path.addPath(HandDrawn.icon(.verify, in: box(0.46, 0.42, 0.5), seed: 321))
        case .file:
            // The open book, with a spark of an idea over it.
            path.addPath(HandDrawn.icon(.store, in: box(0.12, 0.26, 0.76), seed: 331))
            path.addPath(HandDrawn.icon(.understand, in: box(0.39, 0.0, 0.24), seed: 332))
        }
        return path
    }
}

/// The welcome page as a hand-drawn strip of four panels, feed → transcribe
/// → check → file, with Clawd on a pen road underneath: the page's only
/// Clawd.  He tours the strip by himself, acting out each panel, and trots
/// over to whichever panel the pointer is on; that panel redraws and its
/// patch turns orange.
///
/// Links fed to him (⌘V, dropped on the strip, or on the clipboard when he
/// is clicked) he holds over his head where he stands, saying how many in a
/// bubble; click that to see them and take any back, or 开工！ (⌘↩) to send
/// them.  Then he runs from wherever he is to the first panel, jumps up into
/// the picture and runs on through the others, each lighting up and
/// redrawing as he gets there, and the links are submitted from the last;
/// the new job's page takes over from there.  If they are not taken he
/// jumps back down, still holding them.
struct WelcomeStoryboard: View {
    var freshSheet: Int? = nil
    @EnvironmentObject private var state: AppState
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    @Environment(\.appLanguage) private var appLanguage
    @State private var width: CGFloat = 0
    @State private var rowHeight: CGFloat = 0
    @State private var hungry = false
    @State private var cue = ClawdCue()
    @State private var hovered: Int?
    @State private var touring = 0
    @State private var visits = Array(repeating: 0, count: StoryBeat.allCases.count)
    /// The panel he is delivering to, once 开工 is pressed.
    @State private var launch: Int?
    @State private var launchRun: Task<Void, Never>?
    @State private var lift: CGFloat = 0
    @State private var showingLinks = false

    private static let spacing: CGFloat = 16
    private static let cell: CGFloat = 3

    var body: some View {
        let links = state.fedLinks
        VStack(spacing: gap(links)) {
            HStack(alignment: .top, spacing: Self.spacing) {
                ForEach(StoryBeat.allCases) { beat in
                    StoryPanel(beat: beat, lit: beat.rawValue == focus, replay: visits[beat.rawValue])
                        .onHover { inside in
                            guard launch == nil else { return }
                            if inside {
                                hovered = beat.rawValue
                                touring = beat.rawValue
                                visits[beat.rawValue] += 1
                            } else if hovered == beat.rawValue {
                                hovered = nil
                            }
                        }
                }
            }
            .onGeometryChange(for: CGSize.self) { $0.size } action: {
                width = $0.width
                rowHeight = $0.height
            }
            if width > 0 {
                TrottingClawd(
                    target: center(focus),
                    width: width,
                    cell: Self.cell,
                    restingMode: restingMode(links),
                    trottingMode: links.isEmpty && launch == nil ? .fetching : .carrying,
                    pace: launch == nil ? Theme.clawdDashSpeed : Theme.clawdSprintSpeed,
                    lift: lift,
                    greets: freshSheet != nil,
                    greetsAgainOn: freshSheet,
                    greeting: .asking,
                    cue: cue,
                    onTap: feedFromClipboard
                )
                .overlay(alignment: .topLeading) { bubble(links) }
                .help(ClawdFeeding.hint.localizedDisplay(for: appLanguage))
            }
        }
        .contentShape(Rectangle())
        .feedsClawd(hungry: $hungry) { text in state.feed(text) }
        .animation(Theme.motion(reduceMotion, Theme.hover), value: hungry)
        .animation(Theme.motion(reduceMotion, Theme.hover), value: links)
        .animation(Theme.motion(reduceMotion, Theme.layout), value: gap(links))
        .onChange(of: state.feedings) { _, _ in cue.play(.eating) }
        .onChange(of: state.feedRefusals) { _, _ in cue.play(.trouble) }
        // Tours only while nobody is pointing at anything, he has nothing
        // to hold, and motion is not reduced.
        .task(id: hovered == nil && links.isEmpty && !hungry && launch == nil && Theme.clawdAnimates(reduceMotion)) {
            await tour()
        }
        .onDisappear { launchRun?.cancel() }
        .accessibilityElement(children: .contain)
        .accessibilityAction(named: "用剪贴板里的链接喂 Clawd".localizedDisplay(for: appLanguage)) { _ = feedFromClipboard() }
    }

    private var focus: Int { launch ?? hovered ?? touring }

    /// Room between the captions and his road: more while he has something
    /// to say, so his bubble never sits on a caption.
    private func gap(_ links: [String]) -> CGFloat {
        let talking = hungry || !links.isEmpty || (launch != nil && lift == 0)
        return talking ? Theme.storyTalkingGap : Theme.storyQuietGap
    }

    private var pitch: CGFloat {
        let count = CGFloat(StoryBeat.allCases.count)
        return (width - Self.spacing * (count - 1)) / count + Self.spacing
    }

    private func center(_ panel: Int) -> CGFloat {
        (pitch - Self.spacing) / 2 + CGFloat(panel) * pitch
    }

    /// From the road up into the lower part of the panels' pictures, past
    /// their captions, however tall those wrap.
    private var leapHeight: CGFloat {
        let picture = (pitch - Self.spacing) / Theme.storyPanelAspect
        let stage = Self.cell * 2 * (ClawdSprite.rows + ClawdStage.headroomRows)
        let feet = rowHeight + gap(state.fedLinks) + stage - Self.cell * ClawdStage.groundInset
        return max(feet - (picture - Theme.storyLandingInset), 0)
    }

    private func restingMode(_ links: [String]) -> ClawdStage.Mode {
        if hungry { return .hungry }
        if launch != nil || !links.isEmpty { return .holding }
        return StoryBeat(rawValue: focus)?.act ?? .idle
    }

    /// What he says over his head: nothing while he tours.
    @ViewBuilder private func bubble(_ links: [String]) -> some View {
        let x = center(focus)
        let sink = Self.cell * 1.5
        Group {
            if hungry {
                SpeechBubble(text: "松手，喂给我".localizedDisplay(for: appLanguage))
            } else if launch != nil {
                if lift == 0 { SpeechBubble(text: "出发！".localizedDisplay(for: appLanguage)) }
            } else if !links.isEmpty {
                HStack(spacing: 10) {
                    Button { showingLinks.toggle() } label: {
                        Text(ClawdFeeding.holdingLine(links, state: state).localizedDisplay(for: appLanguage))
                            .font(.callout)
                            .underline(pattern: .dot)
                            .fixedSize()
                    }
                    .buttonStyle(.plain)
                    .help("点开看看喂了哪些".localizedDisplay(for: appLanguage))
                    .popover(isPresented: $showingLinks, arrowEdge: .top) {
                        FedLinkList(
                            links: links,
                            failures: ClawdFeeding.failures(state),
                            onRemove: { state.removeFedLink($0) }
                        )
                    }
                    Button { start() } label: {
                        Text("开工！".localizedDisplay(for: appLanguage)).fixedSize()
                    }
                        .buttonStyle(InkButtonStyle())
                        .keyboardShortcut(.return, modifiers: [.command])
                        .disabled(!state.canSubmit || state.isSubmitting)
                        .help((state.canSubmit ? "⌘↩ 让 Clawd 开工" : "工作台尚未就绪").localizedDisplay(for: appLanguage))
                }
                .speechBubble()
            }
        }
        .fixedSize()
        .alignmentGuide(.leading) { $0[HorizontalAlignment.center] - x }
        .alignmentGuide(.top) { $0[.bottom] - sink }
        .transition(Theme.popIn(reduceMotion))
    }

    private func feedFromClipboard() -> Bool {
        guard launch == nil, let text = ClawdFeeding.clipboardLinks() else { return false }
        state.feed(text)
        return true
    }

    /// The delivery run.  Under reduced motion the links simply go.
    private func start() {
        guard launch == nil, state.canSubmit, !state.isSubmitting, !state.fedLinks.isEmpty else { return }
        guard Theme.clawdAnimates(reduceMotion) else {
            Task { await state.submit() }
            return
        }
        let from = center(focus)
        let epoch = state.sessionEpoch
        hovered = nil
        showingLinks = false
        state.clawdLaunching = true
        launchRun = Task { @MainActor in
            defer { state.clawdLaunching = false }
            launch = 0
            await pause(TrottingClawd.seconds(for: center(0) - from, pace: Theme.clawdSprintSpeed))
            visits[0] += 1
            withAnimation(Theme.clawdLeap) { lift = leapHeight }
            await pause(Theme.clawdLeapDuration)
            for panel in 1..<StoryBeat.allCases.count {
                launch = panel
                await pause(TrottingClawd.seconds(for: pitch, pace: Theme.clawdSprintSpeed))
                visits[panel] += 1
            }
            // Left or switched away from mid-run: the batch stays with him
            // and nothing goes to whichever session is current now.
            guard !Task.isCancelled, state.sessionEpoch == epoch else {
                lift = 0
                launch = nil
                return
            }
            cue.play(.cheering)
            await state.submit()
            // Taken, the job's page has replaced this one.  Not taken, he
            // comes back down with the links still in his claws.
            let taken = state.banner?.kind == .success
            withAnimation(Theme.clawdLeap) { lift = 0 }
            touring = StoryBeat.allCases.count - 1
            launch = nil
            if !taken { cue.play(.trouble) }
        }
    }

    private func pause(_ seconds: Double) async {
        try? await Task.sleep(for: .milliseconds(Int(seconds * 1000)))
    }

    private func tour() async {
        guard hovered == nil, state.fedLinks.isEmpty, !hungry, launch == nil, Theme.clawdAnimates(reduceMotion) else { return }
        while !Task.isCancelled {
            try? await Task.sleep(for: .milliseconds(Int(Theme.storyTourInterval * 1000)))
            guard !Task.isCancelled else { return }
            touring = (touring + 1) % StoryBeat.allCases.count
        }
    }
}

/// A panel pinned to the page: a flat patch printed off-register behind an
/// ink drawing, a pencil frame, a ringed number and a caption.
private struct StoryPanel: View {
    let beat: StoryBeat
    let lit: Bool
    let replay: Int
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    @Environment(\.appLanguage) private var appLanguage

    var body: some View {
        let beat = beat
        VStack(spacing: 5) {
            ZStack {
                SketchShape { rect in
                    HandDrawn.blob(
                        center: CGPoint(x: rect.midX + rect.width * 0.06, y: rect.midY + rect.height * 0.08),
                        radius: min(rect.width, rect.height) * 0.36,
                        seed: 210 + beat.rawValue
                    )
                }
                .fill(lit ? Theme.claudeOrange.opacity(0.42) : Theme.accent.opacity(0.07))
                InkSketch(
                    path: { StoryBeat.drawing(beat, in: $0) },
                    lineWidth: 1.6,
                    delay: Double(beat.rawValue) * Theme.storyPanelStagger,
                    replay: replay
                )
                .padding(14)
            }
            .aspectRatio(Theme.storyPanelAspect, contentMode: .fit)
            .frame(maxWidth: .infinity)
            .background(Theme.cardFill, in: RoundedRectangle(cornerRadius: 10, style: .continuous))
            .overlay {
                InkSketch(
                    path: { rect in
                        HandDrawn.roundedRect(rect.insetBy(dx: 0.5, dy: 0.5), radius: 10, wobble: 0.7, seed: 220 + beat.rawValue)
                    },
                    color: Theme.ink.opacity(lit ? 0.5 : 0.25),
                    lineWidth: 1.1,
                    delay: Double(beat.rawValue) * Theme.storyPanelStagger
                )
            }
            .overlay(alignment: .topLeading) { number }
            .rotationEffect(.degrees(beat.tilt))
            .offset(y: lit && Theme.allowsDisplacement(reduceMotion) ? -Theme.storyPanelLift : 0)
            .padding(.bottom, 4)
            Text(beat.title.localizedDisplay(for: appLanguage))
                .font(.callout.weight(.semibold))
            Text(beat.caption.localizedDisplay(for: appLanguage))
                .font(.caption)
                .foregroundStyle(.secondary)
                .multilineTextAlignment(.center)
                .fixedSize(horizontal: false, vertical: true)
        }
        .frame(maxWidth: .infinity)
        .contentShape(Rectangle())
        .animation(Theme.motion(reduceMotion, Theme.hover), value: lit)
    }

    /// The panel's number, ringed in pen.
    private var number: some View {
        let seed = 230 + beat.rawValue
        return Text("\(beat.rawValue + 1)")
            .font(.caption2.weight(.bold).monospacedDigit())
            .frame(width: 18, height: 18)
            .background(Theme.bubbleFill, in: Circle())
            .overlay {
                InkSketch(
                    path: { rect in
                        HandDrawn.loop(center: CGPoint(x: rect.midX, y: rect.midY), radius: rect.width / 2 - 1, seed: seed, overshoot: 0.15)
                    },
                    lineWidth: 1.1
                )
            }
            .offset(x: -6, y: -6)
    }
}

// MARK: - Speech bubble

/// Words in a pen speech bubble, its tail `tail` points in from the leading
/// edge.  Changing the text in place does not draw the outline in again; callers
/// give a new line its own view to draw a new bubble.
struct SpeechBubble: View {
    let text: String
    var tail: CGFloat? = nil

    var body: some View {
        Text(text)
            .font(.callout)
            .lineLimit(1)
            .truncationMode(.tail)
            .speechBubble(tail: tail)
    }
}

extension View {
    /// Wraps the view in Clawd's pen speech bubble, its tail `tail` points in
    /// from the leading edge.
    func speechBubble(tail: CGFloat? = nil) -> some View {
        padding(.horizontal, 12)
            .padding(.vertical, 5)
            .padding(.bottom, SpeechBubbleOutline.tailHeight)
            .background {
                ZStack {
                    SketchShape { SpeechBubbleOutline.path(in: $0, tail: tail) }
                        .fill(Theme.bubbleFill)
                    InkSketch(path: { SpeechBubbleOutline.path(in: $0, tail: tail) }, color: Theme.ink.opacity(0.7), lineWidth: 1.2)
                    // Opens the bubble's bottom edge into the tail.
                    SketchShape { SpeechBubbleOutline.mouth(in: $0, tail: tail) }
                        .fill(Theme.bubbleFill)
                }
            }
    }
}

/// A button written by hand: its word over a stroke of orange marker, gone
/// round in pen while the pointer is on it.  Pressing squashes it a little.
struct InkButtonStyle: ButtonStyle {
    func makeBody(configuration: Configuration) -> some View {
        InkButtonBody(configuration: configuration)
    }
}

private struct InkButtonBody: View {
    let configuration: ButtonStyleConfiguration
    @Environment(\.isEnabled) private var isEnabled
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    @State private var hovering = false

    var body: some View {
        configuration.label
            .font(.callout.weight(.semibold))
            .foregroundStyle(isEnabled ? Color.primary : Color.secondary)
            .padding(.horizontal, 11)
            .padding(.vertical, 4)
            .background {
                SketchShape { rect in
                    HandDrawn.line(
                        CGPoint(x: rect.minX + 6, y: rect.midY + 2),
                        CGPoint(x: rect.maxX - 6, y: rect.midY + 0.5),
                        wobble: 1, seed: 811, spacing: 12
                    )
                }
                .stroke(
                    Theme.claudeOrange.opacity(isEnabled ? (hovering ? 0.75 : 0.5) : 0.15),
                    style: StrokeStyle(lineWidth: 17, lineCap: .round)
                )
            }
            .overlay {
                if hovering && isEnabled {
                    InkSketch(
                        path: { rect in HandDrawn.roundedRect(rect.insetBy(dx: 0.5, dy: 0.5), radius: rect.height / 2, wobble: 0.7, seed: 812, spacing: 8) },
                        lineWidth: 1.2
                    )
                    .allowsHitTesting(false)
                }
            }
            .scaleEffect(configuration.isPressed && Theme.allowsDisplacement(reduceMotion) ? Theme.segmentPressScale : 1)
            .contentShape(Rectangle())
            .onHover { hovering = $0 }
            .animation(Theme.motion(reduceMotion, Theme.hover), value: hovering)
            .animation(Theme.motion(reduceMotion, Theme.segmentPress), value: configuration.isPressed)
    }
}

enum SpeechBubbleOutline {
    static let tailHeight: CGFloat = 7

    static func tip(in rect: CGRect, tail: CGFloat?) -> CGFloat {
        rect.minX + min(max(tail ?? rect.width / 2, 14), max(rect.width - 14, 14))
    }

    static func path(in rect: CGRect, tail: CGFloat?) -> Path {
        let body = CGRect(x: rect.minX + 0.5, y: rect.minY + 0.5, width: rect.width - 1, height: rect.height - tailHeight - 1)
        let tip = tip(in: rect, tail: tail)
        var path = HandDrawn.roundedRect(body, radius: min(body.height / 2, 12), wobble: 0.5, seed: 401, spacing: 10)
        path.addPath(HandDrawn.polyline(
            [CGPoint(x: tip - 6, y: body.maxY), CGPoint(x: tip - 1, y: rect.maxY - 0.5), CGPoint(x: tip + 5, y: body.maxY)],
            wobble: 0.3, seed: 402, spacing: 3
        ))
        return path
    }

    static func mouth(in rect: CGRect, tail: CGFloat?) -> Path {
        let tip = tip(in: rect, tail: tail)
        let bottom = rect.maxY - tailHeight - 0.5
        return Path(CGRect(x: tip - 4.6, y: bottom - 1.6, width: 8.4, height: 2.4))
    }
}

// MARK: - Mini road

/// A job's five stages as a pen road a few points tall, for a sidebar row:
/// walked stretches over a graphite wash, the current one on orange that
/// boils while the job works, the road ahead a faint dashed line.
struct MiniRoad: View {
    let snapshot: KnowledgeFlowSnapshot
    var isLive = false
    @Environment(\.accessibilityReduceMotion) private var reduceMotion

    var body: some View {
        Group {
            if Theme.loopingAllowed(reduceMotion, isLive: isLive) {
                TimelineView(.periodic(from: .now, by: Theme.boilInterval)) { context in
                    road(boil: Int(context.date.timeIntervalSinceReferenceDate / Theme.boilInterval) % 3)
                }
            } else {
                road(boil: 0)
            }
        }
        .frame(height: 6)
        .accessibilityHidden(true)
    }

    private func road(boil: Int) -> some View {
        let snapshot = snapshot
        return Canvas { context, size in
            let stages = KnowledgeFlowStage.allCases
            let gap: CGFloat = 4
            let slot = (size.width - gap * CGFloat(stages.count - 1)) / CGFloat(stages.count)
            let y = size.height / 2
            for (index, stage) in stages.enumerated() {
                let kind = snapshot.kind(for: stage)
                let start = CGPoint(x: CGFloat(index) * (slot + gap) + 1, y: y)
                let end = CGPoint(x: start.x + slot - 2, y: y)
                let seed = index * 13 + (kind == .current ? boil : 0)
                let wash: Color? = switch kind {
                case .complete: Theme.accent.opacity(0.16)
                case .current: Theme.claudeOrange.opacity(0.6)
                case .warning: Theme.warning.opacity(0.55)
                case .pending, .cancelled: nil
                }
                if let wash {
                    context.stroke(
                        HandDrawn.line(start, end, wobble: 0.5, seed: seed + 5, spacing: 10),
                        with: .color(wash),
                        style: StrokeStyle(lineWidth: size.height, lineCap: .round)
                    )
                }
                let pen = HandDrawn.line(start, end, wobble: 0.6, seed: seed, spacing: 8)
                if kind == .pending || kind == .cancelled {
                    context.stroke(pen, with: .color(Theme.ink.opacity(0.3)), style: StrokeStyle(lineWidth: 1, lineCap: .round, dash: [2, 3]))
                } else {
                    context.stroke(pen, with: .color(Theme.ink), style: StrokeStyle(lineWidth: 1.1, lineCap: .round))
                }
            }
        }
    }
}

// MARK: - Journey log

/// One stop of a job's journey: how its stage went, how long it took, and
/// a line about it.
struct JourneyEntry: Equatable {
    let stage: KnowledgeFlowStage
    let kind: KnowledgeFlowNodeKind
    let seconds: Double?
    let note: String
}

enum JourneyLog {
    /// The five stops for `job`, as the road in the status card shows them.
    @MainActor
    static func entries(for job: Job, snapshot: KnowledgeFlowSnapshot, language: AppLanguage) -> [JourneyEntry] {
        KnowledgeFlowStage.allCases.map { stage in
            let kind = snapshot.kind(for: stage)
            let timings = job.details?.stageTimings ?? [:]
            let seconds = KnowledgeFlow.timingKeys(for: stage).compactMap { timings[$0] }.first { $0 > 0 }
            return JourneyEntry(stage: stage, kind: kind, seconds: seconds, note: note(stage, kind: kind, job: job, language: language))
        }
    }

    @MainActor
    private static func note(_ stage: KnowledgeFlowStage, kind: KnowledgeFlowNodeKind, job: Job, language: AppLanguage) -> String {
        let english = language == .english
        func say(_ chinese: String, _ inEnglish: String) -> String { english ? inEnglish : chinese }
        switch kind {
        case .pending:
            return ""
        case .cancelled:
            return say("已取消", "Cancelled")
        case .warning:
            return say("在这一步停下了", "Stopped here")
        case .current:
            if job.status == .queued { return say("排队等待", "Waiting in the queue") }
            return (job.stage ?? "进行中").localizedDisplay(for: language)
        case .complete:
            break
        }
        switch stage {
        case .acquire:
            return say("视频已取回", "Video fetched")
        case .transcribe:
            if let audio = job.asrSeconds, audio > 0 {
                let length = AppLocalization.duration(audio, language: language)
                return say("转写了 \(length) 的音频", "Transcribed \(length) of audio")
            }
            return say("音频已转成文字", "Audio turned into text")
        case .understand:
            if job.tokenTotal > 0 {
                let tokens = JobDetail.compactCount(job.tokenTotal)
                return say("读写了 \(tokens) tokens", "Read and wrote \(tokens) tokens")
            }
            return say("要点已理清", "Key points sorted out")
        case .verify:
            let research = job.researchState
            let searches = research.searchCount > 0 ? research.searchCount : (job.searchCount ?? 0)
            if searches > 0, research.readCount > 0 {
                return say("搜索 \(searches) 次，读了 \(research.readCount) 页", "Searched \(searches) times, read \(research.readCount) pages")
            }
            if searches > 0 { return say("搜索 \(searches) 次", "Searched \(searches) times") }
            return say("核实完成", "Checked")
        case .store:
            if let category = job.category, !category.isEmpty {
                return say("放进了「\(category)」", "Filed in “\(category)”")
            }
            return say("已写入知识库", "Written to the vault")
        }
    }
}

/// The job's journey as notes down a pencil trail: each stop gets its stage
/// sketch, a tick drawn in once it is done, how long it took and a line
/// about it.  The trail is inked as far as the job has walked and dashed
/// beyond.  A stop's sketch redraws when the pointer comes by.
struct JourneyLogView: View {
    let job: Job
    let snapshot: KnowledgeFlowSnapshot
    @Environment(\.appLanguage) private var appLanguage

    var body: some View {
        let entries = JourneyLog.entries(for: job, snapshot: snapshot, language: appLanguage)
        VStack(alignment: .leading, spacing: 0) {
            HStack(alignment: .firstTextBaseline, spacing: 10) {
                Text("一路手记".localizedDisplay(for: appLanguage))
                    .font(.headline)
                HandDrawnRule(style: .squiggle, color: Theme.claudeOrange, lineWidth: 1.6, seed: 31)
                    .frame(width: 36, height: 7)
                Spacer(minLength: 8)
                if let total = job.details?.stageTimings?["total"], total > 0 {
                    Text(totalLabel(total))
                        .font(Theme.numeric())
                        .foregroundStyle(.secondary)
                }
            }
            .padding(.bottom, 14)
            ForEach(Array(entries.enumerated()), id: \.element.stage) { index, entry in
                JourneyStop(
                    entry: entry,
                    isLast: index == entries.count - 1,
                    isLive: job.status.isProcessing && entry.kind == .current,
                    trailWalked: index + 1 < entries.count && entries[index + 1].kind != .pending
                        && entries[index + 1].kind != .cancelled
                )
            }
        }
        .documentSection()
        .accessibilityElement(children: .combine)
    }

    private func totalLabel(_ seconds: Double) -> String {
        let length = AppLocalization.duration(seconds, language: appLanguage)
        return appLanguage == .english ? "\(length) in all" : "共 \(length)"
    }
}

private struct JourneyStop: View {
    let entry: JourneyEntry
    let isLast: Bool
    let isLive: Bool
    let trailWalked: Bool
    @Environment(\.appLanguage) private var appLanguage
    @State private var visits = 0

    var body: some View {
        HStack(alignment: .top, spacing: 14) {
            VStack(spacing: 0) {
                StageMark(stage: entry.stage, kind: entry.kind, isLive: isLive, replay: visits)
                    .frame(width: 30, height: 30)
                if !isLast {
                    trail
                        .frame(width: 4)
                        .frame(maxHeight: .infinity)
                        .padding(.vertical, 3)
                }
            }
            .frame(width: 30)
            VStack(alignment: .leading, spacing: 3) {
                HStack(alignment: .firstTextBaseline, spacing: 8) {
                    Text(entry.stage.label.localizedDisplay(for: appLanguage))
                        .font(.body.weight(entry.kind == .current ? .semibold : .medium))
                        .foregroundStyle(entry.kind == .pending ? .tertiary : .primary)
                    mark
                    Spacer(minLength: 8)
                    if let seconds = entry.seconds {
                        Text(AppLocalization.duration(seconds, language: appLanguage))
                            .font(Theme.numeric())
                            .foregroundStyle(.secondary)
                    }
                }
                if !entry.note.isEmpty {
                    Text(entry.note)
                        .font(.callout)
                        .foregroundStyle(.secondary)
                        .lineLimit(2)
                        .contentTransition(.opacity)
                }
            }
            .padding(.top, 5)
            .padding(.bottom, isLast ? 0 : 14)
        }
        .fixedSize(horizontal: false, vertical: true)
        .contentShape(Rectangle())
        .onHover { if $0 { visits += 1 } }
    }

    /// Drawn in as the stop's state changes.
    @ViewBuilder private var mark: some View {
        switch entry.kind {
        case .complete:
            InkGlyph(kind: .success, size: 14, washed: false)
                .alignmentGuide(.firstTextBaseline) { $0[VerticalAlignment.center] + 4 }
        case .current where isLive:
            InkSpinner(lineWidth: 1.3)
                .frame(width: 11, height: 11)
                .foregroundStyle(Theme.claudeOrange)
        case .warning:
            InkGlyph(kind: .problem, size: 14)
                .alignmentGuide(.firstTextBaseline) { $0[VerticalAlignment.center] + 4 }
        case .cancelled:
            InkGlyph(kind: .stopped, size: 14, tone: Theme.muted, washed: false)
                .alignmentGuide(.firstTextBaseline) { $0[VerticalAlignment.center] + 4 }
        case .current, .pending:
            EmptyView()
        }
    }

    /// Inked down to the next stop once the job has got there, pencil
    /// dashes until then; the ink draws itself down as the stop is reached.
    @ViewBuilder private var trail: some View {
        let path: @Sendable (CGRect) -> Path = { rect in
            HandDrawn.line(CGPoint(x: rect.midX, y: rect.minY), CGPoint(x: rect.midX, y: rect.maxY), wobble: 0.7, seed: 51, spacing: 6)
        }
        if trailWalked {
            InkSketch(path: path, color: Theme.ink.opacity(0.55), lineWidth: 1.3)
        } else {
            SketchShape(make: path)
                .stroke(Theme.ink.opacity(0.28), style: StrokeStyle(lineWidth: 1.1, lineCap: .round, dash: [2.5, 4]))
        }
    }
}

/// A stage sketch on its patch: graphite once done, orange where the job
/// is (boiling while it works), a warning patch where it stopped.
private struct StageMark: View {
    let stage: KnowledgeFlowStage
    let kind: KnowledgeFlowNodeKind
    let isLive: Bool
    let replay: Int
    @Environment(\.accessibilityReduceMotion) private var reduceMotion

    var body: some View {
        let stage = stage
        ZStack {
            if let wash {
                if Theme.loopingAllowed(reduceMotion, isLive: isLive) {
                    TimelineView(.periodic(from: .now, by: Theme.boilInterval)) { context in
                        patch(wash, boil: Int(context.date.timeIntervalSinceReferenceDate / Theme.boilInterval) % 3)
                    }
                } else {
                    patch(wash, boil: 0)
                }
            }
            InkSketch(
                path: { HandDrawn.icon(stage, in: $0.insetBy(dx: 4, dy: 4), seed: stage.rawValue * 31) },
                color: Theme.ink.opacity(kind == .pending || kind == .cancelled ? 0.32 : 1),
                lineWidth: 1.4,
                replay: replay
            )
        }
        .accessibilityHidden(true)
    }

    private var wash: Color? {
        switch kind {
        case .complete: Theme.accent.opacity(0.12)
        case .current: Theme.claudeOrange.opacity(0.5)
        case .warning: Theme.warning.opacity(0.45)
        case .pending, .cancelled: nil
        }
    }

    private func patch(_ wash: Color, boil: Int) -> some View {
        let seed = stage.rawValue * 7 + boil
        return SketchShape { rect in
            HandDrawn.blob(center: CGPoint(x: rect.midX + 2, y: rect.midY + 2), radius: rect.width * 0.42, seed: seed)
        }
        .fill(wash)
    }
}

// MARK: - Feeding Clawd

/// Links handed to Clawd: pasted with ⌘V, dropped on him, or on the
/// clipboard when he is clicked.  He eats them and holds them until 开工;
/// anything else makes him fret, and the banner says why.
enum ClawdFeeding {
    static let hint = "⌘V 粘贴、拖给 Clawd，或复制链接后点他"

    /// ⌘V is Clawd's in the workbench unless a text editor has focus, where
    /// it pastes as usual.
    static func isPasteForClawd(
        key: String?,
        modifiers: NSEvent.ModifierFlags,
        isWorkbench: Bool,
        editorHasFocus: Bool
    ) -> Bool {
        isWorkbench && !editorHasFocus && key?.lowercased() == "v"
            && modifiers.intersection([.command, .shift, .option, .control]) == .command
    }

    /// The clipboard's text, when it holds a Douyin link.
    @MainActor static func clipboardLinks() -> String? {
        guard let text = NSPasteboard.general.string(forType: .string),
              !VideoLinkInput.urls(in: text).isEmpty else { return nil }
        return text
    }

    /// What he says while holding links.
    @MainActor static func holdingLine(_ links: [String], state: AppState) -> String {
        let refused = links.filter { failures(state)[$0] != nil }.count
        if refused > 0 { return "有 \(refused) 条没被收下，点这里看看" }
        return "举着 \(links.count) 条"
    }

    /// Why each refused link was refused.
    @MainActor static func failures(_ state: AppState) -> [String: String] {
        Dictionary(state.submissionFailures.map { ($0.url, $0.reason) }) { first, _ in first }
    }

    @MainActor static func serve(_ text: String, cue: Binding<ClawdCue>, to state: AppState) {
        cue.wrappedValue.play(state.feed(text) ? .eating : .trouble)
    }

    /// Reads every dropped text or link, in order, and hands them to `feed`
    /// as one batch, so its limit and de-duplication judge the whole drop.
    static func accept(_ providers: [NSItemProvider], feed: @escaping @MainActor @Sendable (String) -> Void) -> Bool {
        let readable = providers.filter {
            $0.canLoadObject(ofClass: NSString.self) || $0.canLoadObject(ofClass: URL.self)
        }
        guard !readable.isEmpty else { return false }
        let texts = DroppedTexts(count: readable.count) { feed($0.joined(separator: "\n")) }
        for (index, provider) in readable.enumerated() {
            if provider.canLoadObject(ofClass: NSString.self) {
                _ = provider.loadObject(ofClass: NSString.self) { object, _ in
                    texts.store((object as? NSString).map { String($0) }, at: index)
                }
            } else {
                _ = provider.loadObject(ofClass: URL.self) { url, _ in
                    texts.store(url?.absoluteString, at: index)
                }
            }
        }
        return true
    }
}

/// Collects a drop's texts as they load, in any order, and hands them over
/// in drop order once the last one arrives.
private final class DroppedTexts: @unchecked Sendable {
    private let lock = NSLock()
    private var texts: [String?]
    private var pending: Int
    private let done: @MainActor @Sendable ([String]) -> Void

    init(count: Int, done: @escaping @MainActor @Sendable ([String]) -> Void) {
        texts = Array(repeating: nil, count: count)
        pending = count
        self.done = done
    }

    func store(_ text: String?, at index: Int) {
        lock.lock()
        texts[index] = text
        pending -= 1
        let finished = pending == 0 ? texts.compactMap { $0 }.filter { !$0.isEmpty } : nil
        lock.unlock()
        guard let finished, !finished.isEmpty else { return }
        Task { @MainActor in done(finished) }
    }
}

extension View {
    /// Somewhere to drop links for Clawd; `hungry` is true while something
    /// is held over it.
    func feedsClawd(hungry: Binding<Bool>, feed: @escaping @MainActor @Sendable (String) -> Void) -> some View {
        onDrop(of: [.plainText, .url], isTargeted: hungry) { providers in
            ClawdFeeding.accept(providers, feed: feed)
        }
    }
}

/// Clawd's bowl, in pen, at the end of his road in the sidebar: drop links
/// in it.  It fills with orange while something is held over it.
struct FeedingBowl: View {
    var active = false

    var body: some View {
        ZStack {
            SketchShape { rect in
                HandDrawn.blob(center: CGPoint(x: rect.midX + 1.5, y: rect.midY + 3), radius: rect.width * 0.34, seed: 501)
            }
            .fill(active ? Theme.claudeOrange.opacity(0.5) : Theme.accent.opacity(0.08))
            InkSketch(path: { Self.path(in: $0) }, color: Theme.ink.opacity(active ? 0.9 : 0.6), lineWidth: 1.3)
        }
        .accessibilityHidden(true)
    }

    nonisolated static func path(in rect: CGRect) -> Path {
        func point(_ x: CGFloat, _ y: CGFloat) -> CGPoint {
            CGPoint(x: rect.minX + x * rect.width, y: rect.minY + y * rect.height)
        }
        var path = HandDrawn.loop(center: .zero, radius: rect.width * 0.42, seed: 502, overshoot: 0.06)
            .applying(CGAffineTransform(scaleX: 1, y: 0.24)
                .concatenating(CGAffineTransform(translationX: rect.midX, y: rect.minY + rect.height * 0.36)))
        path.addPath(HandDrawn.wobbled(
            [point(0.08, 0.38), point(0.16, 0.74), point(0.5, 0.94), point(0.84, 0.74), point(0.92, 0.38)],
            wobble: 0.4, seed: 503
        ))
        return path
    }
}

/// An empty list drawn as the rows to come: pencil-dashed cards, each with a
/// spark ring and two pencil lines where the title and status will go,
/// fainter down the list, drawn in one after another.
struct GhostRows: View {
    var count = 3

    var body: some View {
        VStack(spacing: 8) {
            ForEach(0..<count, id: \.self) { index in
                GhostRow(index: index)
                    .opacity(1 - Double(index) * 0.28)
            }
        }
        .accessibilityHidden(true)
    }

    private struct GhostRow: View {
        let index: Int

        var body: some View {
            let seed = 600 + index * 7
            let delay = Double(index) * Theme.storyPanelStagger
            HStack(spacing: 10) {
                InkSketch(
                    path: { rect in HandDrawn.loop(center: CGPoint(x: rect.midX, y: rect.midY), radius: rect.width / 2 - 1, seed: seed) },
                    color: Theme.ink.opacity(0.35),
                    lineWidth: 1.1,
                    delay: delay
                )
                .frame(width: 14, height: 14)
                VStack(alignment: .leading, spacing: 7) {
                    InkSketch(
                        path: { rect in HandDrawn.line(CGPoint(x: rect.minX, y: rect.midY), CGPoint(x: rect.maxX, y: rect.midY), wobble: 0.6, seed: seed + 1, spacing: 8) },
                        color: Theme.ink.opacity(0.3),
                        lineWidth: 2.2,
                        delay: delay + Theme.inkDrawStagger
                    )
                    .frame(width: [150, 118, 136][index % 3], height: 4)
                    InkSketch(
                        path: { rect in HandDrawn.line(CGPoint(x: rect.minX, y: rect.midY), CGPoint(x: rect.maxX, y: rect.midY), wobble: 0.5, seed: seed + 2, spacing: 8) },
                        color: Theme.ink.opacity(0.2),
                        lineWidth: 1.6,
                        delay: delay + Theme.inkDrawStagger * 2
                    )
                    .frame(width: [74, 92, 60][index % 3], height: 4)
                }
                Spacer(minLength: 0)
            }
            .padding(.horizontal, 12)
            .padding(.vertical, 12)
            .background {
                SketchShape { rect in
                    HandDrawn.roundedRect(rect.insetBy(dx: 0.5, dy: 0.5), radius: 9, wobble: 0.6, seed: seed + 3)
                }
                .stroke(Theme.ink.opacity(0.28), style: StrokeStyle(lineWidth: 1, lineCap: .round, dash: [3, 4]))
            }
        }
    }
}

/// Closes a short list with a pen flourish and a word, so the list ends on
/// the page instead of trailing off.
struct ListEndMark: View {
    let text: String
    @Environment(\.appLanguage) private var appLanguage

    var body: some View {
        VStack(spacing: 4) {
            PageEndFlourish()
            Text(text.localizedDisplay(for: appLanguage))
                .font(.caption2)
                // Explicit: a list row resolves hierarchical styles to its
                // own label colour.
                .foregroundStyle(Color(nsColor: .tertiaryLabelColor))
        }
        .frame(maxWidth: .infinity)
        .padding(.top, 10)
        .accessibilityHidden(true)
    }
}
