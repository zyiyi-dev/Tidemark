import AppKit
import SwiftUI

/// Semantic colours and the one motion scale for the whole interface.
///
/// Every colour resolves through AppKit, so the interface follows the system
/// appearance instead of painting a fixed light palette over a dark desktop.
///
/// Durations, scales and offsets live here so pages do not invent their own.
enum Theme {
    static let surface = Color(nsColor: .controlBackgroundColor)

    /// Opaque end of the window-glass slider: solid white in light, slightly
    /// lifted grey in dark.
    private static let windowGrayFill = appearanceColor(
        "tidemark.windowSolidFill",
        dark: NSColor(calibratedWhite: 0.16, alpha: 1),
        light: NSColor(calibratedWhite: 1, alpha: 1)
    )

    /// Black variant of the solid end. Only dark changes; light stays white.
    private static let windowBlackFill = appearanceColor(
        "tidemark.windowBlackFill",
        dark: NSColor(calibratedWhite: 0, alpha: 1),
        light: NSColor(calibratedWhite: 1, alpha: 1)
    )

    static func windowSolidFillNSColor(darkTone: WindowDarkTone) -> NSColor {
        darkTone == .black ? windowBlackFill : windowGrayFill
    }

    static func windowSolidFill(darkTone: WindowDarkTone) -> Color {
        Color(nsColor: windowSolidFillNSColor(darkTone: darkTone))
    }

    /// Full screen's page: the system window colour, the same colour AppKit
    /// fills the full-screen toolbar with, so the two read as one surface.
    static let fullScreenPageFillNSColor = NSColor.windowBackgroundColor
    static let fullScreenPageFill = Color(nsColor: fullScreenPageFillNSColor)
    /// Dims the workbench behind the Settings card; clicking it closes Settings.
    static let settingsScrim = Color(nsColor: appearanceColor(
        "tidemark.settingsScrim",
        dark: NSColor.black.withAlphaComponent(0.30),
        light: NSColor.black.withAlphaComponent(0.12)
    ))

    /// One named colour that resolves to `dark` under a dark appearance and to
    /// `light` otherwise.
    private static func appearanceColor(_ name: String, dark: NSColor, light: NSColor) -> NSColor {
        NSColor(name: name) { appearance in
            appearance.bestMatch(from: [.darkAqua, .aqua]) == .darkAqua ? dark : light
        }
    }

    /// Maps the transparency slider onto the solid overlay.
    /// Light and dark-black stay linear: white over a light backdrop and black
    /// over a dark one never read as fog. Dark-grey uses a quadratic ease-in so
    /// mid-low values do not grey out the backdrop. Endpoints stay 0 → 0 and 1 → 1.
    static func windowOverlayOpacity(
        solidness: Double,
        isDark: Bool,
        darkTone: WindowDarkTone = .gray,
        reduceTransparency: Bool = false
    ) -> Double {
        if reduceTransparency { return 1 }
        let clamped = min(max(solidness, 0), 1)
        guard isDark, darkTone == .gray else { return clamped }
        return clamped * clamped
    }

    /// Maps the blur slider onto the opacity of AppKit's system-managed
    /// behind-window effect.
    static func windowBlurBlendOpacity(blur: Double) -> CGFloat {
        let clamped = min(max(blur, 0), 1)
        return CGFloat(clamped * clamped)
    }

    static let line = Color(nsColor: .separatorColor)
    static let muted = Color(nsColor: .secondaryLabelColor)

    static let positive = Color(nsColor: .systemGreen)
    static let warning = Color(nsColor: .systemOrange)
    static let danger = Color(nsColor: .systemRed)
    static let running = accent
    /// Labels on an ink-filled primary button: ivory on the dark ink of
    /// light mode, near-black on the ivory of dark mode.
    static let onAccent = Color(nsColor: appearanceColor(
        "tidemark.onAccent",
        dark: NSColor(calibratedRed: 0.12, green: 0.12, blue: 0.11, alpha: 1),
        light: NSColor(calibratedRed: 0.98, green: 0.98, blue: 0.96, alpha: 1)
    ))

    static let activityCellSelectedScale: CGFloat = 1.08

    static func historyIntensityFill(_ level: Int) -> Color {
        let clamped = min(4, max(0, level))
        if clamped == 0 { return Color(nsColor: .quaternarySystemFill) }
        let alpha: CGFloat
        switch clamped {
        case 1: alpha = 0.22
        case 2: alpha = 0.40
        case 3: alpha = 0.62
        default: alpha = 0.88
        }
        return accent.opacity(alpha)
    }

    // MARK: - Accent

    /// The App's main accent is ink, the way Anthropic's own pages do it: a
    /// warm near-black on light, ivory on dark.  Status feedback keeps the
    /// system's semantic colours; Claude's orange is for Clawd, the sidebar
    /// spark, the stage being worked on and some hand-drawn highlights.
    static let accent = Color(nsColor: appearanceColor(
        "tidemark.accent",
        dark: NSColor(calibratedRed: 0.94, green: 0.93, blue: 0.89, alpha: 1),
        light: NSColor(calibratedRed: 0.12, green: 0.12, blue: 0.11, alpha: 1)
    ))
    /// Claude's orange, the same in both appearances: Clawd's shell, the
    /// thinking spark in the sidebar, the wash under the current stage and
    /// hand-drawn highlights such as the marker button and picked circles.
    /// Clawd's eyes are the dark of a terminal, never the backdrop.
    static let claudeOrange = Color(nsColor: NSColor(calibratedRed: 0.85, green: 0.47, blue: 0.34, alpha: 1))
    static let clawdEye = Color(nsColor: NSColor(calibratedWhite: 0.1, alpha: 1))
    /// The note Clawd carries while a job is being stored.
    static let clawdPaper = Color(nsColor: NSColor(calibratedWhite: 0.97, alpha: 1))

    // MARK: - Hand-drawn

    /// Pen ink for hand-drawn lines: warm near-black on light, chalk on dark.
    static let ink = Color(nsColor: appearanceColor(
        "tidemark.ink",
        dark: NSColor(calibratedRed: 0.94, green: 0.93, blue: 0.90, alpha: 0.82),
        light: NSColor(calibratedRed: 0.12, green: 0.12, blue: 0.11, alpha: 0.82)
    ))
    /// How far a hand-drawn line strays from its path, in points.
    static let inkWobble: CGFloat = 1.1
    /// Line boil: a live drawing is redrawn with a fresh wobble this often,
    /// the way hand-drawn animation shimmers between frames.
    static let boilInterval: Double = 0.26
    /// A pen drawing drawing itself in, start to finish, when it appears.
    static let inkDrawDuration: Double = 0.6
    static let inkDraw: Animation = .easeOut(duration: inkDrawDuration)
    /// Gap between sketches that draw in one after another.
    static let inkDrawStagger: Double = 0.08
    /// One round of the ink spinner: the loop drawn, then wiped.
    static let inkSpinnerPeriod: Double = 1.2
    /// One sweep of the magnifier doodle there and back while searching.
    static let searchSweepPeriod: Double = 2.4
    /// Full screen's notebook page: pencil dots this far apart, faint enough
    /// to sit under everything.
    static let notebookDotSpacing: CGFloat = 24
    static let notebookDotRadius: CGFloat = 0.9
    static let notebookDot = Color(nsColor: appearanceColor(
        "tidemark.notebookDot",
        dark: NSColor(calibratedWhite: 1, alpha: 0.11),
        light: NSColor(calibratedWhite: 0, alpha: 0.1)
    ))
    /// Paper for Clawd's speech bubbles and ringed numbers: opaque, so the
    /// pen line over it reads on any backdrop.
    static let bubbleFill = Color(nsColor: .textBackgroundColor)
    /// Clawd moves on to the next welcome panel this often while nobody is
    /// pointing at one.
    static let storyTourInterval: Double = 2.8
    /// Gap between welcome panels drawing themselves in, left to right.
    static let storyPanelStagger: Double = 0.22
    /// Between the welcome captions and Clawd's road; more while he talks.
    static let storyQuietGap: CGFloat = 6
    static let storyTalkingGap: CGFloat = 40
    /// Width over height of a welcome panel's picture.
    static let storyPanelAspect: CGFloat = 1.15
    /// How far above a panel's bottom edge Clawd lands when he jumps in.
    static let storyLandingInset: CGFloat = 16
    /// How far the panel Clawd stands under lifts off the page.
    static let storyPanelLift: CGFloat = 3
    /// The dot grid spreading out from the middle as full screen or the
    /// Settings card opens.
    static let pageRevealDuration: Double = 0.9
    static let pageReveal: Animation = .smooth(duration: pageRevealDuration)

    /// Selected sidebar row: the system's own neutral selection grey.  Opaque,
    /// so the native highlight drawn behind the row never shows through.
    static let rowSelection = Color(nsColor: .unemphasizedSelectedContentBackgroundColor)

    static let cornerRadius: CGFloat = 12
    static let insetCornerRadius: CGFloat = 8
    /// Widest a draft table cell grows before its text wraps.
    static let tableCellMaxWidth: CGFloat = 240
    /// Reading width of the detail column and Clawd's corner under it.
    static let readingWidth: CGFloat = 780
    /// The welcome page's four-panel strip.
    static let storyboardWidth: CGFloat = 940
    /// The usage notice popover in Settings.
    static let usageNoticeWidth: CGFloat = 420
    /// Settings floats over the workbench as a card that takes a share of the
    /// window between these bounds, so the workbench stays visible around it,
    /// and always leaves a margin in a small window.
    static let settingsCardMinSize = CGSize(width: 560, height: 600)
    static let settingsCardMaxSize = CGSize(width: 740, height: 820)
    static let settingsCardMargin: CGFloat = 24

    static func settingsCardSize(in window: CGSize) -> CGSize {
        func side(_ length: CGFloat, share: CGFloat, lower: CGFloat, upper: CGFloat) -> CGFloat {
            min(max(length * share, lower), upper, length - 2 * settingsCardMargin)
        }
        return CGSize(
            width: side(window.width, share: 0.62, lower: settingsCardMinSize.width, upper: settingsCardMaxSize.width),
            height: side(window.height, share: 0.9, lower: settingsCardMinSize.height, upper: settingsCardMaxSize.height)
        )
    }
    static let settingsCardCornerRadius: CGFloat = 14
    static let settingsCardShadowRadius: CGFloat = 24
    static let settingsCardShadowY: CGFloat = 8
    static let settingsCardShadow = Color.black.opacity(0.22)
    /// Settings' tab row under the card's top edge, and its gutter to the side.
    static let settingsHeaderTopPadding: CGFloat = 12
    static let settingsHeaderSideInset: CGFloat = 20

    /// Content cards are translucent washes, not opaque plates, so the window
    /// transparency, blur and grey/black tone stay visible through them.
    /// Dark lifts with white; light brightens toward white over the glass.
    static let cardFill = Color(nsColor: appearanceColor(
        "tidemark.cardFill",
        dark: NSColor(calibratedWhite: 1, alpha: 0.07),
        light: NSColor(calibratedWhite: 1, alpha: 0.55)
    ))

    /// Hairline that keeps a translucent card's edge readable on any backdrop.
    static let cardStroke = Color(nsColor: appearanceColor(
        "tidemark.cardStroke",
        dark: NSColor(calibratedWhite: 1, alpha: 0.10),
        light: NSColor(calibratedWhite: 0, alpha: 0.08)
    ))

    /// Nested wells (code, tables) layered on a card: a further translucent step.
    static let codeFill = Color(nsColor: appearanceColor(
        "tidemark.codeFill",
        dark: NSColor(calibratedWhite: 1, alpha: 0.06),
        light: NSColor(calibratedWhite: 0, alpha: 0.05)
    ))

    static let calloutFill = Color(nsColor: appearanceColor(
        "tidemark.calloutFill",
        dark: NSColor(calibratedWhite: 1, alpha: 0.045),
        light: NSColor(calibratedWhite: 0, alpha: 0.035)
    ))

    /// Tabular figures for counters, durations and token totals so numbers stop
    /// jittering as they update.
    static func numeric(_ style: Font.TextStyle = .caption) -> Font {
        .system(style).monospacedDigit()
    }

    // MARK: - Glass segments

    /// Geometry for the Liquid Glass segmented control.  The track hugs the
    /// options; `segmentGlassSpacing` is the container's fusion distance, which
    /// is what lets the moving glass stretch toward its neighbour instead of
    /// jumping.
    static let segmentTrackPadding: CGFloat = 3
    static let segmentSpacing: CGFloat = 2
    static let segmentGlassSpacing: CGFloat = 14
    static let segmentCornerRadius: CGFloat = 9
    static let segmentTrackCornerRadius: CGFloat = 12
    static let segmentLabelPadding: CGFloat = 12
    static let segmentLabelVerticalPadding: CGFloat = 5
    static let segmentDisabledOpacity: Double = 0.45

    /// Four options have to fit a 240pt sidebar, and the English labels are
    /// longer than the Chinese ones.  Shrinking a little beats truncating to
    /// an ellipsis, which is what "处…" looked like.
    static let segmentLabelMinimumScale: CGFloat = 0.85

    /// Pressed compression for a single option.  Small: the hover highlight
    /// already answers the pointer, the label only needs to acknowledge the click.
    static let segmentPressScale: CGFloat = 0.97

    /// Squash & stretch while the selection travels.  `segmentStretch` is the
    /// peak horizontal gain for a move to the neighbouring option;
    /// `segmentSquash` is how much of it comes back out of the height, which is
    /// what reads as a droplet being dragged.
    static let segmentStretch: CGFloat = 0.07
    static let segmentSquash: CGFloat = 0.55
    /// A drop dragged further stretches further: each extra option crossed adds
    /// this much gain, so jumping the whole filter bar reads as a longer pull
    /// than stepping one across.
    static let segmentStretchPerStep: CGFloat = 0.025
    /// Ceiling on that growth.  The two-option row in a Form is a short capsule
    /// and a wider peak would push the glass past its own track.
    static let segmentStretchCeiling: CGFloat = 0.13

    /// The `.interactive()` glass never sees the pointer: it lives in a
    /// background layer under the buttons, and moving the layer out from under
    /// them would put it back on top of the labels.  Readability wins, so the
    /// hover highlight is painted instead — same weight as the unselected hint.
    static let segmentGlassHoverTint = Color(nsColor: appearanceColor(
        "tidemark.segmentGlassHoverTint",
        dark: NSColor(calibratedWhite: 1, alpha: 0.10),
        light: NSColor(calibratedWhite: 1, alpha: 0.22)
    ))

    /// Reduced transparency turns glass into a flat pane, so the selection
    /// falls back to AppKit's neutral selection fill, which keeps contrast in
    /// both appearances without painting a blue block.
    static let segmentSolidSelectionFill = Color(nsColor: .unemphasizedSelectedContentBackgroundColor)

    /// One identity for the whole control, so the selected glass is the same
    /// element before and after a change and the system can morph it.
    static let segmentSelectionGlassID = "tidemark.segment.selection"

    /// Selection travel: enough overshoot to read as liquid weight, damped
    /// before it turns into a bounce.
    static let glassMorph: Animation = .spring(response: 0.34, dampingFraction: 0.72)
    /// Rise of the stretch, ahead of the travel.  The stretch builds faster
    /// than the travel and relaxes with it, so the glass leads into the move
    /// and settles into the new option.
    static let segmentStretchRise: Animation = .easeOut(duration: 0.14)
    static let segmentPress: Animation = .easeOut(duration: pressDuration)

    // MARK: - Motion

    /// Pressed compression.  Short enough to feel mechanical, not playful.
    static let pressDuration: Double = 0.11
    /// Hover, selection, and compact control changes.
    static let hoverDuration: Double = 0.17
    /// Layout shifts: banners, track advancement, Clawd's scrap pile.
    static let layoutDuration: Double = 0.28
    /// Success hold of a saved setting: green tint and checkmark pop.  Play once.
    static let successDuration: Double = 0.36
    /// Breathing and launch glow.  Only while something is genuinely live.
    static let loopDuration: Double = 1.6

    static let emptyStateScale: CGFloat = 1.04
    static let overlayAppearScale: CGFloat = 0.96
    static let bubblePopScale: CGFloat = 0.6
    /// How far Clawd's speech bubble sinks into the room over his head.
    static let bubbleHeadroomOverlap: CGFloat = 10
    static let launchGlowScale: CGFloat = 1.08
    static let launchMarkScale: CGFloat = 1.02
    static let launchMarkRest: CGFloat = 0.98

    static let hoverLift: CGFloat = 1
    static let emptyStateLift: CGFloat = 2.5
    static let insertionOffset: CGFloat = 6
    static let detailOffset: CGFloat = 8
    static let bannerOffset: CGFloat = 6
    static let launchAppearOffset: CGFloat = 4
    static let messageOffset: CGFloat = 4

    /// Room over the corner's Clawd for what he says.
    static let cornerBubbleHeight: CGFloat = 40

    static let hover: Animation = .easeInOut(duration: hoverDuration)
    /// The settings icon's pen knobs sliding along their lines.
    static let knobSlide: Animation = .spring(duration: 0.45, bounce: 0.3)
    static let layout: Animation = .smooth(duration: layoutDuration)
    static let launchBreath: Animation = .easeInOut(duration: loopDuration).repeatForever(autoreverses: true)

    // MARK: - Spark and Clawd

    /// Each shape of the thinking spark (dot, four rays, six, twelve) holds for
    /// this long while it morphs into the next, the way Claude Code's glyph
    /// steps through · ✢ ✶ ✻.
    static let sparkFrameDuration: Double = 0.34
    /// Slow drift of the whole spark while it thinks.
    static let sparkSpinDegreesPerSecond: Double = 22
    /// One step of Clawd's legs or claws.
    static let clawdStepDuration: Double = 0.16
    /// Clawd's scene redraws at a pixel-art frame rate, not at 60 fps: he
    /// moves in whole cells, which is both the look and cheap to draw.
    static let clawdFrameInterval: Double = 1.0 / 12
    /// Points per second Clawd scuttles at full pace.
    static let clawdWalkSpeed: Double = 34
    /// How long one of Clawd's one-off acts plays: a cheer, eating a link,
    /// fretting, a greeting.
    static let clawdCheerDuration: Double = 1.6
    /// Points per second Clawd trots at when he crosses to something new,
    /// and the shortest and longest such trip.
    static let clawdDashSpeed: Double = 220
    static let clawdDashRange: ClosedRange<Double> = 0.25...1.1
    /// His sprint when he delivers links through the welcome panels.
    static let clawdSprintSpeed: Double = 520
    /// His jump from the road up into a welcome panel, and back down.
    static let clawdLeapDuration: Double = 0.5
    static let clawdLeap: Animation = .spring(duration: clawdLeapDuration, bounce: 0.35)

    /// Returns `nil` when the user asked for reduced motion, which SwiftUI
    /// treats as "apply the change without animating".
    static func motion(_ reduceMotion: Bool, _ animation: Animation = layout) -> Animation? {
        reduceMotion ? nil : animation
    }

    /// Displacement, scale, spin and breathing are opt-out.  Colour and
    /// opacity changes remain available under reduced motion.
    static func allowsDisplacement(_ reduceMotion: Bool) -> Bool { !reduceMotion }

    /// Clawd is a character, not a progress indicator: he keeps his slow
    /// pixel loop whenever he is on screen, and freezes under reduced motion.
    static func clawdAnimates(_ reduceMotion: Bool) -> Bool { allowsDisplacement(reduceMotion) }

    /// Looping visuals are allowed only for genuine in-flight work, and never
    /// when the user asked to reduce motion.
    static func loopingAllowed(_ reduceMotion: Bool, isLive: Bool) -> Bool {
        allowsDisplacement(reduceMotion) && isLive
    }

    static func hoverLiftOffset(
        reduceMotion: Bool,
        isEnabled: Bool,
        interactive: Bool,
        hovering: Bool,
        pressed: Bool,
        lift: CGFloat = hoverLift
    ) -> CGFloat {
        guard allowsDisplacement(reduceMotion), isEnabled, interactive, hovering, !pressed else { return 0 }
        return -lift
    }

    static func insertFromBelow(_ reduceMotion: Bool, offset: CGFloat) -> AnyTransition {
        insertion(reduceMotion, y: offset)
    }

    static func insertFromAbove(_ reduceMotion: Bool, offset: CGFloat) -> AnyTransition {
        insertion(reduceMotion, y: -offset)
    }

    /// A speech bubble popping up from its tail.
    static func popIn(_ reduceMotion: Bool) -> AnyTransition {
        if reduceMotion { return .opacity }
        return .asymmetric(
            insertion: .opacity.combined(with: .scale(scale: bubblePopScale, anchor: .bottom)),
            removal: .opacity
        )
    }

    /// The Settings card popping up over the dimmed workbench.
    static func cardPop(_ reduceMotion: Bool) -> AnyTransition {
        reduceMotion ? .opacity : .opacity.combined(with: .scale(scale: overlayAppearScale))
    }

    private static func insertion(_ reduceMotion: Bool, y: CGFloat) -> AnyTransition {
        if reduceMotion { return .opacity }
        return .asymmetric(
            insertion: .opacity.combined(with: .offset(y: y)),
            removal: .opacity
        )
    }
}

extension View {
    func bannerChrome(tint: Color) -> some View {
        padding(.horizontal, 14)
            .padding(.vertical, 11)
            .glassEffect(
                .regular.tint(tint.opacity(0.18)),
                in: .rect(cornerRadius: Theme.cornerRadius)
            )
    }

    /// Translucent content-layer card. Not Liquid Glass (content is not the
    /// control layer), and not opaque, so it follows the window's
    /// transparency, blur and dark tone. `fillsWidth: false` hugs the content.
    /// Its edge is a pencil line drawn a touch off the fill, like a print
    /// out of register, and it draws itself when the card appears.
    func contentCard(padding: CGFloat = 12, fillsWidth: Bool = true) -> some View {
        self
            .padding(padding)
            .frame(maxWidth: fillsWidth ? .infinity : nil, alignment: .leading)
            .background(Theme.cardFill, in: RoundedRectangle(cornerRadius: Theme.cornerRadius, style: .continuous))
            .modifier(PencilEdge())
    }

    /// A block of the detail page that sits on the page rather than in a
    /// card: a pen rule above it and room to breathe, like a document.
    func documentSection() -> some View {
        frame(maxWidth: .infinity, alignment: .leading)
            .padding(.top, 18)
            .overlay(alignment: .top) {
                HandDrawnRule().frame(height: 4)
            }
    }

    func contentFill(cornerRadius: CGFloat = Theme.insetCornerRadius) -> some View {
        background(
            Theme.cardFill,
            in: RoundedRectangle(cornerRadius: cornerRadius, style: .continuous)
        )
    }

    /// Inline outcome message: orange when something went wrong, green when it
    /// worked, and selectable so the text can be copied into a report.
    func feedbackStyle(isError: Bool) -> some View {
        font(.callout)
            .foregroundStyle(isError ? Theme.warning : Theme.positive)
            .textSelection(.enabled)
    }
}

/// The pencil edge of a card.  While the pointer is over the card the line
/// boils, redrawn with a fresh wobble a few times a second, as hand-drawn
/// animation does; at rest it holds still.
private struct PencilEdge: ViewModifier {
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    @State private var hovering = false

    func body(content: Content) -> some View {
        let boiling = hovering && Theme.allowsDisplacement(reduceMotion)
        content
            .overlay {
                // One timeline either way, so the edge keeps its identity and
                // does not draw itself in again when the pointer arrives.
                TimelineView(.periodic(from: .now, by: boiling ? Theme.boilInterval : 3600)) { context in
                    let boil = boiling ? Int(context.date.timeIntervalSinceReferenceDate / Theme.boilInterval) % 3 : 0
                    InkSketch(
                        path: { rect in
                            HandDrawn.roundedRect(
                                rect.insetBy(dx: 0.5, dy: 0.5).offsetBy(dx: 0.8, dy: 0.8),
                                radius: Theme.cornerRadius,
                                wobble: 0.7,
                                seed: 7 + boil
                            )
                        },
                        color: Theme.ink.opacity(boiling ? 0.32 : 0.22),
                        lineWidth: 1
                    )
                }
                .allowsHitTesting(false)
            }
            .onHover { hovering = $0 }
    }
}
