import SwiftUI

// MARK: - Thinking spark

/// A job row's live mark: a spark that, while the job is working, keeps
/// morphing dot → four rays → six → twelve and back, the way Claude Code's
/// glyph steps through · ✢ ✶ ✻, drifting slowly as it goes.  The other
/// phases hold one still shape.
struct ThinkingSpark: View {
    enum Phase: Equatable {
        /// Work in flight: the only phase that moves.
        case thinking
        /// Queued: a faint seed, not started.
        case waiting
        /// Awaiting confirmation: the full spark at rest.
        case settled
    }

    let phase: Phase
    var size: CGFloat = 44
    @Environment(\.accessibilityReduceMotion) private var reduceMotion

    var body: some View {
        Group {
            if Theme.loopingAllowed(reduceMotion, isLive: phase == .thinking) {
                TimelineView(.animation(minimumInterval: 1.0 / 30)) { context in
                    spark(at: context.date.timeIntervalSinceReferenceDate)
                }
            } else {
                spark(at: nil)
            }
        }
        .frame(width: size, height: size)
        .accessibilityHidden(true)
    }

    private func spark(at time: Double?) -> some View {
        let lengths = time.map(Self.morphedLengths) ?? Self.restingLengths(phase)
        let turn = time.map { ($0 * Theme.sparkSpinDegreesPerSecond).truncatingRemainder(dividingBy: 360) } ?? 0
        return Canvas { context, canvas in
            let radius = min(canvas.width, canvas.height) / 2
            let center = CGPoint(x: canvas.width / 2, y: canvas.height / 2)
            let weight = radius * 0.22
            var rays = Path()
            for (index, length) in lengths.enumerated() {
                let angle = (Double(index) / Double(lengths.count) * 360 + turn - 90) * .pi / 180
                let reach = max(radius * length - weight / 2, 0)
                rays.move(to: center)
                rays.addLine(to: CGPoint(x: center.x + cos(angle) * reach, y: center.y + sin(angle) * reach))
            }
            context.stroke(rays, with: .color(color), style: StrokeStyle(lineWidth: weight, lineCap: .round))
        }
    }

    private var color: Color {
        switch phase {
        case .thinking, .settled: Theme.claudeOrange
        case .waiting: Theme.claudeOrange.opacity(0.6)
        }
    }

    // Twelve ray slots, 30° apart.  Uneven lengths keep the full spark
    // hand-drawn rather than a clip-art asterisk.
    private static let full: [Double] = [1, 0.84, 0.95, 0.8, 0.98, 0.86, 1, 0.82, 0.94, 0.87, 0.99, 0.8]
    private static let nub = 0.2
    private static let dot = Array(repeating: nub, count: 12)
    private static let four = full.indices.map { $0 % 3 == 0 ? 0.96 : nub }
    private static let six = full.indices.map { $0 % 2 == 0 ? full[$0] : nub }
    /// dot → four → six → twelve → six → four, then round again.
    private static let frames = [dot, four, six, full, six, four]

    static func restingLengths(_ phase: Phase) -> [Double] {
        switch phase {
        case .thinking, .settled: full
        case .waiting: dot
        }
    }

    static func morphedLengths(at time: Double) -> [Double] {
        let position = time / Theme.sparkFrameDuration
        let step = Int(position.rounded(.down))
        let from = frames[((step % frames.count) + frames.count) % frames.count]
        let to = frames[((step + 1) % frames.count + frames.count) % frames.count]
        let raw = position - Double(step)
        let eased = raw * raw * (3 - 2 * raw)
        return zip(from, to).map { $0 + ($1 - $0) * eased }
    }
}

// MARK: - Clawd

/// One frame of Clawd, the pixel crab from Claude Code's welcome banner.
struct ClawdPose: Equatable {
    enum Eyes: Equatable { case open, closed }
    var eyes: Eyes = .open
    /// -1 looks left, 1 looks right.
    var look = 0
    var leftClawUp = false
    var rightClawUp = false
    /// Legs one column over: alternating it is the scuttle.
    var legsShifted = false

    static let awake = ClawdPose()
    static let resting = ClawdPose(eyes: .closed)

    static func walking(step: Int, direction: Int) -> ClawdPose {
        ClawdPose(look: direction, legsShifted: step % 2 == 1)
    }

    static func cheering(step: Int) -> ClawdPose {
        ClawdPose(leftClawUp: step % 2 == 0, rightClawUp: step % 2 == 1)
    }
}

/// Clawd drawn from the half-block grid of the terminal banner
///
///      ▐▛███▜▌
///     ▝▜█████▛▘
///       ▘▘ ▝▝
///
/// one quadrant per cell, 18 wide and 5 tall.  Cells are twice as tall as
/// they are wide, like a terminal's, so he keeps his squat shape.
struct ClawdSprite: View {
    let pose: ClawdPose
    /// Width of one cell; the sprite is 18 cells wide and 5 rows, 10 cell
    /// widths, tall.
    var cell: CGFloat = 4

    static let columns: CGFloat = 18
    static let rows: CGFloat = 5

    var body: some View {
        Canvas { context, _ in
            Self.draw(pose, cell: cell, origin: .zero, in: context)
        }
        .frame(width: cell * Self.columns, height: cell * 2 * Self.rows)
        .accessibilityHidden(true)
    }

    static func draw(_ pose: ClawdPose, cell: CGFloat, origin: CGPoint, in context: GraphicsContext) {
        var shell = Path()
        var eyes = Path()
        func add(_ path: inout Path, _ column: Int, _ row: Int, height: CGFloat = 1, fromBottom: Bool = false) {
            let tall = cell * 2
            let y = origin.y + CGFloat(row) * tall + (fromBottom ? tall * (1 - height) : 0)
            path.addRect(CGRect(x: origin.x + CGFloat(column) * cell, y: y, width: cell, height: tall * height))
        }
        // Head and body rows; the two gaps in row 1 are the eyes.
        let eyeColumns = [5 + pose.look, 12 + pose.look]
        for column in 3...14 { add(&shell, column, 0) }
        for column in 3...14 where !eyeColumns.contains(column) { add(&shell, column, 1) }
        for column in 3...14 { add(&shell, column, 2) }
        for column in 3...14 { add(&shell, column, 3) }
        // Claws: level with the body, or one row up.
        for column in [1, 2] { add(&shell, column, pose.leftClawUp ? 1 : 2) }
        for column in [15, 16] { add(&shell, column, pose.rightClawUp ? 1 : 2) }
        // Legs.
        let shift = pose.legsShifted ? 1 : 0
        for column in [4, 6, 11, 13] { add(&shell, column + shift, 4, height: 0.5) }
        for column in eyeColumns {
            if pose.eyes == .closed {
                // Lids: shell over the top of the eye, a thin line of dark left.
                add(&shell, column, 1, height: 0.7)
                add(&eyes, column, 1, height: 0.3, fromBottom: true)
            } else {
                add(&eyes, column, 1)
            }
        }
        context.fill(shell, with: .color(Theme.claudeOrange))
        context.fill(eyes, with: .color(Theme.clawdEye))
    }
}

/// A small prop Clawd works with.
enum ClawdProp: Equatable {
    case none
    /// Rising "z"s; the phase moves them up.
    case snore(Int)
    /// One to three thought dots.
    case dots(Int)
    /// Sound bars beside him; the phase changes their heights.
    case bars(Int)
    /// A note held over his head.
    case page
    /// A little stack of notes held over his head: the links he was fed.
    case pages
    /// A magnifier held out in front.
    case lens
    /// A warning mark over his head.
    case alert
    /// Twinkles around him; the phase picks which ones show.
    case sparkles(Int)
    /// A scrap of paper with a link on it dropping onto his head; the
    /// phase is how far it has fallen.
    case morsel(Int)
}

/// One frame of a Clawd scene.
struct ClawdFrame: Equatable {
    /// Leading edge of the sprite, in points from the start of the lane.
    var x: CGFloat
    /// Rows off the ground: a hop.
    var lift = 0
    var pose = ClawdPose.awake
    var prop = ClawdProp.none
    var heading = 1
}

/// Clawd living along a lane: each mode is a small pixel animation of its
/// own, and with `zones` > 1 he stays in the part of the lane for `zone`,
/// so walking the lane is walking the pipeline.
struct ClawdStage: View {
    enum Mode: Equatable {
        /// Strolls about and blinks.
        case idle
        /// Strolls and waves.
        case greeting
        /// Asleep, "z"s rising.
        case sleeping
        /// Scuttles back and forth: fetching the video.
        case fetching
        /// Paces, claws going, sound bars beside him.
        case transcribing
        /// Wanders, looks about, thought dots over his head.
        case thinking
        /// Hops along with a magnifier.
        case verifying
        /// Carries a note across, comes back for the next.
        case storing
        /// Holds the draft up and waves for a decision.
        case asking
        /// Hops, raising one claw and then the other.
        case cheering
        /// Strolls, with the odd twinkle.
        case done
        /// Fidgets under a warning mark.
        case trouble
        /// Asleep, no "z"s: nothing is coming.
        case stopped
        /// Something is being dragged over him: claws up, bouncing.
        case hungry
        /// A link drops in and he munches it.
        case eating
        /// Stands holding the links he was fed over his head.
        case holding
        /// Runs holding them.
        case carrying
    }

    struct Lane: Equatable {
        /// Leftmost leading edge for the sprite.
        var start: CGFloat
        /// How far the leading edge may travel.
        var span: CGFloat
    }

    let mode: Mode
    var zone = 0
    var zones = 1
    var cell: CGFloat = 3
    /// One stretch per zone for the hand-drawn road under his feet; no road
    /// when empty.
    var road: [RoadStretch] = []
    @Environment(\.accessibilityReduceMotion) private var reduceMotion

    /// Room above his head for props and hops.
    static let headroomRows: CGFloat = 4.2
    /// The ground sits this many cells above the bottom edge, leaving room
    /// for the marker wash under it.
    static let groundInset: CGFloat = 1.8

    var body: some View {
        GeometryReader { geo in
            let lane = lane(width: geo.size.width)
            if Theme.clawdAnimates(reduceMotion) {
                TimelineView(.periodic(from: .now, by: Theme.clawdFrameInterval)) { context in
                    let time = context.date.timeIntervalSinceReferenceDate
                    scene(
                        Self.frame(mode, time: time, lane: lane, cell: cell),
                        boil: Int(time / Theme.boilInterval) % 3
                    )
                }
            } else {
                scene(Self.frame(mode, time: nil, lane: lane, cell: cell), boil: 0)
            }
        }
        .frame(height: cell * 2 * (ClawdSprite.rows + Self.headroomRows))
        .accessibilityHidden(true)
    }

    /// The part of the lane for `zone`, kept clear of the edges so props
    /// held out to the side are never cut off.
    private func lane(width: CGFloat) -> Lane {
        let sprite = cell * ClawdSprite.columns
        let margin = cell * 5
        let slot = width / CGFloat(max(zones, 1))
        let low = margin
        let high = max(width - sprite - margin, low)
        let start = min(max(slot * CGFloat(zone), low), high)
        let end = min(max(slot * CGFloat(zone + 1) - sprite, low), high)
        return Lane(start: start, span: max(end - start, 0))
    }

    private func scene(_ frame: ClawdFrame, boil: Int) -> some View {
        Canvas { context, size in
            drawRoad(size: size, boil: boil, in: context)
            // Whole cells only: pixel art moves in steps.  His feet end nine
            // cells below the sprite's top; they rest on the ground line.
            let x = (frame.x / cell).rounded() * cell
            let ground = size.height - cell * Self.groundInset
            let origin = CGPoint(x: x, y: ground - cell * 9 - CGFloat(frame.lift) * cell * 2)
            Self.draw(frame.prop, heading: frame.heading, origin: origin, cell: cell, in: context)
            ClawdSprite.draw(frame.pose, cell: cell, origin: origin, in: context)
        }
    }

    /// A pen line level with his feet.  Walked stretches sit on a graphite
    /// wash, the stretch he is on on Claude's orange and boils, and the road
    /// ahead is a faint dashed pencil line.
    private func drawRoad(size: CGSize, boil: Int, in context: GraphicsContext) {
        guard !road.isEmpty else { return }
        let slot = size.width / CGFloat(road.count)
        let y = size.height - cell * Self.groundInset
        for (index, stretch) in road.enumerated() {
            let start = CGPoint(x: slot * CGFloat(index) + (index == 0 ? cell : 0), y: y)
            let end = CGPoint(x: slot * CGFloat(index + 1) - (index == road.count - 1 ? cell : 0), y: y)
            let seed = index * 17 + (stretch == .current ? boil : 0)
            if let wash = stretch.wash {
                // A broad marker stroke sitting just under the pen line.
                let marker = HandDrawn.line(
                    CGPoint(x: start.x, y: y + cell * 0.7),
                    CGPoint(x: end.x, y: y + cell * 0.7),
                    wobble: Theme.inkWobble * 0.8,
                    seed: seed + 3,
                    spacing: 18
                )
                context.stroke(marker, with: .color(wash), style: StrokeStyle(lineWidth: cell * 2, lineCap: .round))
            }
            let pen = HandDrawn.line(start, end, wobble: Theme.inkWobble, seed: seed)
            if stretch == .ahead {
                context.stroke(
                    pen,
                    with: .color(Theme.ink.opacity(0.35)),
                    style: StrokeStyle(lineWidth: 1.2, lineCap: .round, dash: [2.5, 4.5])
                )
            } else {
                context.stroke(
                    pen,
                    with: .color(Theme.ink.opacity(stretch == .plain ? 0.4 : 1)),
                    style: StrokeStyle(lineWidth: 1.5, lineCap: .round)
                )
            }
        }
    }

    // MARK: Choreography

    static func frame(_ mode: Mode, time: Double?, lane: Lane, cell: CGFloat) -> ClawdFrame {
        let middle = lane.start + lane.span / 2
        guard let time else { return still(mode, lane: lane, middle: middle) }
        let step = Int(time / Theme.clawdStepDuration)
        let stride = step % 2 == 1

        /// Back and forth across the whole lane at a share of full pace.
        func pace(_ share: Double) -> (x: CGFloat, heading: Int) {
            guard lane.span > 0 else { return (lane.start, 1) }
            let lap = Double(lane.span) * 2
            let travelled = (time * Theme.clawdWalkSpeed * share).truncatingRemainder(dividingBy: lap)
            return travelled < Double(lane.span)
                ? (lane.start + travelled, 1)
                : (lane.start + lap - travelled, -1)
        }
        /// An unhurried sway that slows to a stop at each end.
        func wander(_ rate: Double) -> (x: CGFloat, heading: Int, moving: Bool) {
            let phase = time * rate
            let velocity = cos(phase)
            return (middle + lane.span / 2 * sin(phase), velocity >= 0 ? 1 : -1, abs(velocity) > 0.3)
        }

        switch mode {
        case .idle, .done:
            let walk = wander(0.45)
            let blink = step % 28 == 0
            let twinkle = mode == .done && step % 24 < 6
            return ClawdFrame(
                x: walk.x,
                pose: ClawdPose(eyes: blink ? .closed : .open, look: walk.heading, legsShifted: walk.moving && stride),
                prop: twinkle ? .sparkles(step) : .none,
                heading: walk.heading
            )
        case .greeting:
            let walk = wander(0.35)
            return ClawdFrame(
                x: walk.x,
                lift: step % 6 == 0 ? 1 : 0,
                pose: ClawdPose(look: walk.heading, rightClawUp: step % 2 == 0, legsShifted: walk.moving && stride),
                heading: walk.heading
            )
        case .sleeping:
            return ClawdFrame(x: lane.start, pose: .resting, prop: .snore(step / 2))
        case .stopped:
            return ClawdFrame(x: middle, pose: .resting)
        case .fetching:
            let walk = pace(1)
            return ClawdFrame(x: walk.x, pose: .walking(step: step, direction: walk.heading), heading: walk.heading)
        case .transcribing:
            let walk = pace(0.3)
            return ClawdFrame(
                x: walk.x,
                pose: ClawdPose(look: walk.heading, leftClawUp: step % 2 == 0, rightClawUp: stride, legsShifted: step % 4 < 2),
                prop: .bars(step),
                heading: walk.heading
            )
        case .thinking:
            let walk = wander(0.5)
            let look = walk.moving ? walk.heading : (step / 6 % 2 == 0 ? -1 : 1)
            return ClawdFrame(
                x: walk.x,
                pose: ClawdPose(look: look, legsShifted: walk.moving && stride),
                prop: .dots(step / 3 % 4),
                heading: walk.heading
            )
        case .verifying:
            let walk = pace(0.55)
            return ClawdFrame(
                x: walk.x,
                lift: step % 3 == 0 ? 1 : 0,
                pose: ClawdPose(look: walk.heading, legsShifted: stride),
                prop: .lens,
                heading: walk.heading
            )
        case .storing:
            let walk = pace(0.8)
            let carrying = walk.heading == 1
            return ClawdFrame(
                x: walk.x,
                pose: ClawdPose(look: walk.heading, leftClawUp: carrying, rightClawUp: carrying, legsShifted: stride),
                prop: carrying ? .page : .none,
                heading: walk.heading
            )
        case .asking:
            let walk = wander(0.3)
            return ClawdFrame(
                x: walk.x,
                lift: step % 8 == 0 ? 1 : 0,
                pose: ClawdPose(leftClawUp: true, rightClawUp: step % 2 == 0, legsShifted: walk.moving && stride),
                prop: .page,
                heading: walk.heading
            )
        case .cheering:
            let walk = wander(0.9)
            return ClawdFrame(
                x: walk.x,
                lift: step % 2 == 0 ? 1 : 0,
                pose: .cheering(step: step),
                prop: .sparkles(step),
                heading: walk.heading
            )
        case .holding:
            return ClawdFrame(
                x: middle,
                lift: step % 12 == 0 ? 1 : 0,
                pose: ClawdPose(eyes: step % 28 == 0 ? .closed : .open, leftClawUp: true, rightClawUp: true),
                prop: .pages
            )
        case .carrying:
            let walk = pace(1)
            return ClawdFrame(
                x: walk.x,
                pose: ClawdPose(look: walk.heading, leftClawUp: true, rightClawUp: true, legsShifted: stride),
                prop: .pages,
                heading: walk.heading
            )
        case .hungry:
            return ClawdFrame(
                x: middle,
                lift: step % 2 == 0 ? 1 : 0,
                pose: ClawdPose(look: step / 4 % 2 == 0 ? -1 : 1, leftClawUp: true, rightClawUp: true, legsShifted: stride)
            )
        case .eating:
            // Three steps of the scrap falling, three of munching.
            let beat = step % 6
            if beat < 3 {
                return ClawdFrame(x: middle, pose: ClawdPose(leftClawUp: true, rightClawUp: true), prop: .morsel(beat))
            }
            return ClawdFrame(
                x: middle,
                lift: beat == 5 ? 1 : 0,
                pose: ClawdPose(eyes: beat == 4 ? .closed : .open, leftClawUp: beat == 3, rightClawUp: beat == 4),
                prop: beat == 5 ? .sparkles(step) : .none
            )
        case .trouble:
            // Mostly still, a nervous shuffle now and then.
            let shuffle: CGFloat = step % 10 < 2 ? (stride ? cell : -cell) : 0
            return ClawdFrame(
                x: middle + shuffle,
                pose: ClawdPose(look: step / 5 % 2 == 0 ? -1 : 1),
                prop: step % 6 < 4 ? .alert : .none
            )
        }
    }

    /// Reduced motion: one telling pose per mode, in the middle of the lane.
    private static func still(_ mode: Mode, lane: Lane, middle: CGFloat) -> ClawdFrame {
        switch mode {
        case .idle, .done, .fetching: ClawdFrame(x: middle)
        case .greeting: ClawdFrame(x: middle, pose: ClawdPose(rightClawUp: true))
        case .sleeping: ClawdFrame(x: lane.start, pose: .resting, prop: .snore(2))
        case .stopped: ClawdFrame(x: middle, pose: .resting)
        case .transcribing: ClawdFrame(x: middle, prop: .bars(1))
        case .thinking: ClawdFrame(x: middle, prop: .dots(3))
        case .verifying: ClawdFrame(x: middle, prop: .lens)
        case .storing: ClawdFrame(x: middle, pose: ClawdPose(leftClawUp: true, rightClawUp: true), prop: .page)
        case .asking: ClawdFrame(x: middle, pose: ClawdPose(leftClawUp: true), prop: .page)
        case .cheering: ClawdFrame(x: middle, pose: ClawdPose(leftClawUp: true, rightClawUp: true), prop: .sparkles(1))
        case .trouble: ClawdFrame(x: middle, prop: .alert)
        case .hungry: ClawdFrame(x: middle, pose: ClawdPose(leftClawUp: true, rightClawUp: true))
        case .holding, .carrying: ClawdFrame(x: middle, pose: ClawdPose(leftClawUp: true, rightClawUp: true), prop: .pages)
        case .eating: ClawdFrame(x: middle, pose: ClawdPose(leftClawUp: true, rightClawUp: true), prop: .morsel(2))
        }
    }

    // MARK: Props

    private static func draw(_ prop: ClawdProp, heading: Int, origin: CGPoint, cell: CGFloat, in context: GraphicsContext) {
        func box(_ x: CGFloat, _ y: CGFloat, _ width: CGFloat, _ height: CGFloat) -> Path {
            Path(CGRect(x: origin.x + x * cell, y: origin.y + y * cell, width: width * cell, height: height * cell))
        }
        switch prop {
        case .none:
            break
        case .snore(let phase):
            for offset in [0, 3] {
                let rise = CGFloat((phase + offset) % 6)
                let letter = Text("z")
                    .font(.system(size: cell * (2.4 + rise * 0.35), weight: .bold, design: .rounded))
                    .foregroundStyle(Theme.muted.opacity(1 - rise / 7))
                context.draw(letter, at: CGPoint(x: origin.x + (16 + rise) * cell, y: origin.y - (rise * 1.1 - 1) * cell))
            }
        case .dots(let count):
            for index in 0..<count {
                context.fill(box(12.5 + CGFloat(index) * 2.2, -2.8, 1.4, 1.4), with: .color(Theme.muted))
            }
        case .bars(let phase):
            let patterns: [[CGFloat]] = [[2, 4, 3], [4, 2, 5], [3, 5, 2], [5, 3, 4]]
            let heights = patterns[phase % patterns.count]
            for (index, height) in heights.enumerated() {
                let offset = CGFloat(index) * 1.8
                let x = heading >= 0 ? 19.5 + offset : -2.6 - offset
                context.fill(box(x, 5 - height, 1.1, height), with: .color(Theme.accent))
            }
        case .page:
            let sheet = box(4.5, -5.2, 9, 4.6)
            context.fill(sheet, with: .color(Theme.clawdPaper))
            context.stroke(sheet, with: .color(Theme.line), lineWidth: 1)
            context.fill(box(6, -3.9, 6, 0.6), with: .color(Theme.muted.opacity(0.6)))
            context.fill(box(6, -2.6, 4, 0.6), with: .color(Theme.muted.opacity(0.6)))
        case .pages:
            // Three sheets, each a little askew, the top one written on.
            for (index, shift) in [(0, CGFloat(0.9)), (1, -0.6), (2, 0.2)] {
                let sheet = box(4.5 + shift, -5.6 + CGFloat(index) * 0.9, 9, 4.2)
                context.fill(sheet, with: .color(Theme.clawdPaper))
                context.stroke(sheet, with: .color(Theme.line), lineWidth: 1)
            }
            context.fill(box(6, -3.2, 6, 0.6), with: .color(Theme.claudeOrange))
            context.fill(box(6, -1.9, 4, 0.6), with: .color(Theme.muted.opacity(0.6)))
        case .lens:
            let front: CGFloat = heading >= 0 ? 20.5 : -2.5
            let center = CGPoint(x: origin.x + front * cell, y: origin.y + 1.5 * cell)
            let radius = 1.8 * cell
            var handle = Path()
            let back: CGFloat = heading >= 0 ? -1 : 1
            handle.move(to: CGPoint(x: center.x + back * 1.3 * cell, y: center.y + 1.3 * cell))
            handle.addLine(to: CGPoint(x: center.x + back * 2.6 * cell, y: center.y + 2.6 * cell))
            context.stroke(handle, with: .color(Theme.muted), style: StrokeStyle(lineWidth: cell * 0.8, lineCap: .round))
            context.stroke(
                Path(ellipseIn: CGRect(x: center.x - radius, y: center.y - radius, width: radius * 2, height: radius * 2)),
                with: .color(Theme.accent),
                lineWidth: cell * 0.7
            )
        case .alert:
            context.fill(box(8.5, -6.8, 1, 3), with: .color(Theme.warning))
            context.fill(box(8.5, -3, 1, 1), with: .color(Theme.warning))
        case .morsel(let phase):
            let drop: [CGFloat] = [-9, -6.5, -4]
            let top = drop[min(max(phase, 0), drop.count - 1)]
            let scrap = box(7.5, top, 3, 2.4)
            context.fill(scrap, with: .color(Theme.clawdPaper))
            context.stroke(scrap, with: .color(Theme.clawdEye.opacity(0.7)), lineWidth: max(cell * 0.3, 0.8))
            context.fill(box(8.1, top + 1, 1.8, 0.45), with: .color(Theme.claudeOrange))
        case .sparkles(let phase):
            let spots: [(CGFloat, CGFloat)] = [(-3.5, 1), (19.5, -0.5), (8.5, -5.5)]
            for (index, spot) in spots.enumerated() where (phase + index) % 3 != 0 {
                context.fill(box(spot.0 - 1, spot.1, 3, 1), with: .color(Theme.claudeOrange))
                context.fill(box(spot.0, spot.1 - 1, 1, 3), with: .color(Theme.claudeOrange))
            }
        }
    }
}

/// How a stretch of Clawd's road is drawn.
enum RoadStretch: Equatable {
    /// Done: ink over a soft graphite wash.
    case walked
    /// Where he is: ink over a Claude-orange wash, boiling.
    case current
    /// Still to come: a faint dashed pencil line.
    case ahead
    /// Where it went wrong: ink over a warning wash.
    case trouble
    /// Just ground: a light ink line.
    case plain

    var wash: Color? {
        switch self {
        case .walked: Theme.accent.opacity(0.14)
        case .current: Theme.claudeOrange.opacity(0.48)
        case .trouble: Theme.warning.opacity(0.48)
        case .ahead, .plain: nil
        }
    }
}

// MARK: - Hand-drawn

/// Drawing in the manner of Anthropic's illustrations: ink lines that wobble
/// and never quite close, flat colour printed a little off its outline, and
/// a gentle line boil while something is live.  Everything is seeded, so a
/// drawing only changes when its seed does.
enum HandDrawn {
    /// Deterministic noise in -1...1.
    static func noise(_ index: Int, _ seed: Int) -> CGFloat {
        var x = UInt64(truncatingIfNeeded: (index &* 73_856_093) ^ (seed &* 19_349_663) &+ 0x9E37_79B9)
        x ^= x >> 33
        x = x &* 0xFF51_AFD7_ED55_8CCD
        x ^= x >> 33
        return CGFloat(x % 20_001) / 10_000 - 1
    }

    /// A smooth pen stroke through `points`, each nudged by up to `wobble`.
    static func wobbled(_ points: [CGPoint], wobble: CGFloat, seed: Int) -> Path {
        guard points.count > 1 else { return Path() }
        let nudged = points.enumerated().map { index, point in
            CGPoint(
                x: point.x + wobble * noise(index, seed),
                y: point.y + wobble * noise(index + 101, seed)
            )
        }
        var path = Path()
        path.move(to: nudged[0])
        for index in 1..<(nudged.count - 1) {
            let next = nudged[index + 1]
            let mid = CGPoint(x: (nudged[index].x + next.x) / 2, y: (nudged[index].y + next.y) / 2)
            path.addQuadCurve(to: mid, control: nudged[index])
        }
        path.addLine(to: nudged[nudged.count - 1])
        return path
    }

    /// Corners joined by pen lines, sampled so each edge can wobble.
    static func polyline(_ corners: [CGPoint], wobble: CGFloat, seed: Int, spacing: CGFloat = 5) -> Path {
        guard let first = corners.first else { return Path() }
        var points = [first]
        for (from, to) in zip(corners, corners.dropFirst()) {
            let count = max(Int(hypot(to.x - from.x, to.y - from.y) / spacing), 1)
            for step in 1...count {
                let t = CGFloat(step) / CGFloat(count)
                points.append(CGPoint(x: from.x + (to.x - from.x) * t, y: from.y + (to.y - from.y) * t))
            }
        }
        return wobbled(points, wobble: wobble, seed: seed)
    }

    static func line(_ start: CGPoint, _ end: CGPoint, wobble: CGFloat, seed: Int, spacing: CGFloat = 7) -> Path {
        polyline([start, end], wobble: wobble, seed: seed, spacing: spacing)
    }

    /// A pen circle that runs a little past where it started.  `start` pins
    /// where the pen goes down; otherwise the seed picks it.
    static func loop(center: CGPoint, radius: CGFloat, seed: Int, overshoot: Double = 0.12, start: Double? = nil) -> Path {
        let count = 18
        let start = start ?? Double(noise(3, seed)) * .pi
        let points = (0...count).map { index -> CGPoint in
            let angle = start + Double(index) / Double(count) * 2 * .pi * (1 + overshoot)
            let reach = radius * (1 + 0.07 * noise(index, seed))
            return CGPoint(x: center.x + reach * cos(angle), y: center.y + reach * sin(angle))
        }
        return wobbled(points, wobble: 0, seed: seed)
    }

    /// A closed, lumpy patch of flat colour.
    static func blob(center: CGPoint, radius: CGFloat, seed: Int) -> Path {
        let count = 10
        let points = (0..<count).map { index -> CGPoint in
            let angle = Double(index) / Double(count) * 2 * .pi
            let reach = radius * (1 + 0.12 * noise(index, seed))
            return CGPoint(x: center.x + reach * cos(angle), y: center.y + reach * sin(angle))
        }
        var path = Path()
        let mid = { (a: CGPoint, b: CGPoint) in CGPoint(x: (a.x + b.x) / 2, y: (a.y + b.y) / 2) }
        path.move(to: mid(points[count - 1], points[0]))
        for index in 0..<count {
            path.addQuadCurve(to: mid(points[index], points[(index + 1) % count]), control: points[index])
        }
        path.closeSubpath()
        return path
    }

    /// A rounded rectangle gone over once with a pen: sampled along its edge
    /// so it can wobble, and run on a little past where it began.
    static func roundedRect(_ rect: CGRect, radius: CGFloat, wobble: CGFloat, seed: Int, spacing: CGFloat = 14) -> Path {
        let r = min(radius, rect.width / 2, rect.height / 2)
        var points: [CGPoint] = []
        func edge(_ from: CGPoint, _ to: CGPoint) {
            let count = max(Int(hypot(to.x - from.x, to.y - from.y) / spacing), 1)
            for step in 1..<count {
                let t = CGFloat(step) / CGFloat(count)
                points.append(CGPoint(x: from.x + (to.x - from.x) * t, y: from.y + (to.y - from.y) * t))
            }
        }
        func corner(_ center: CGPoint, from angle: Double) {
            for step in 0...4 {
                let a = angle + Double(step) / 4 * .pi / 2
                points.append(CGPoint(x: center.x + r * cos(a), y: center.y + r * sin(a)))
            }
        }
        let (left, right, top, bottom) = (rect.minX, rect.maxX, rect.minY, rect.maxY)
        points.append(CGPoint(x: left + r, y: top))
        edge(CGPoint(x: left + r, y: top), CGPoint(x: right - r, y: top))
        corner(CGPoint(x: right - r, y: top + r), from: -.pi / 2)
        edge(CGPoint(x: right, y: top + r), CGPoint(x: right, y: bottom - r))
        corner(CGPoint(x: right - r, y: bottom - r), from: 0)
        edge(CGPoint(x: right - r, y: bottom), CGPoint(x: left + r, y: bottom))
        corner(CGPoint(x: left + r, y: bottom - r), from: .pi / 2)
        edge(CGPoint(x: left, y: bottom - r), CGPoint(x: left, y: top + r))
        corner(CGPoint(x: left + r, y: top + r), from: .pi)
        points.append(CGPoint(x: left + r + min(24, rect.width * 0.08), y: top + wobble * 0.6))
        return wobbled(points, wobble: wobble, seed: seed)
    }

    /// A small ink sketch for each stage: a screen, a sound wave, a spark, a
    /// magnifier and an open book.
    static func icon(_ stage: KnowledgeFlowStage, in box: CGRect, seed: Int) -> Path {
        let side = box.width
        let wobble = side * 0.03
        func point(_ x: CGFloat, _ y: CGFloat) -> CGPoint {
            CGPoint(x: box.minX + x * side, y: box.minY + y * side)
        }
        var path = Path()
        switch stage {
        case .acquire:
            path.addPath(polyline(
                [point(0.12, 0.25), point(0.88, 0.22), point(0.9, 0.78), point(0.12, 0.8), point(0.13, 0.23)],
                wobble: wobble, seed: seed
            ))
            path.addPath(polyline(
                [point(0.42, 0.38), point(0.66, 0.51), point(0.42, 0.65), point(0.42, 0.37)],
                wobble: wobble, seed: seed + 1, spacing: 3
            ))
        case .transcribe:
            let heights: [CGFloat] = [0.04, 0.16, 0.3, 0.1, 0.34, 0.18, 0.27, 0.1, 0.04]
            let points = heights.enumerated().map { index, height in
                point(0.1 + CGFloat(index) * 0.1, 0.5 + (index % 2 == 0 ? -height : height))
            }
            path.addPath(wobbled(points, wobble: wobble, seed: seed))
        case .understand:
            for (index, degrees) in [0.0, 45, 90, 135].enumerated() {
                let angle = degrees * .pi / 180
                let half = side * (0.36 + 0.05 * noise(index, seed + 5))
                let center = point(0.5, 0.5)
                path.addPath(line(
                    CGPoint(x: center.x - half * cos(angle), y: center.y - half * sin(angle)),
                    CGPoint(x: center.x + half * cos(angle), y: center.y + half * sin(angle)),
                    wobble: wobble, seed: seed + index, spacing: 4
                ))
            }
        case .verify:
            path.addPath(loop(center: point(0.42, 0.42), radius: side * 0.25, seed: seed))
            path.addPath(line(point(0.6, 0.61), point(0.86, 0.87), wobble: wobble, seed: seed + 2, spacing: 4))
        case .store:
            path.addPath(polyline(
                [point(0.5, 0.3), point(0.14, 0.22), point(0.14, 0.74), point(0.5, 0.82)],
                wobble: wobble, seed: seed
            ))
            path.addPath(polyline(
                [point(0.5, 0.3), point(0.86, 0.22), point(0.86, 0.74), point(0.5, 0.82)],
                wobble: wobble, seed: seed + 1
            ))
            path.addPath(line(point(0.5, 0.3), point(0.5, 0.82), wobble: wobble, seed: seed + 2, spacing: 4))
        }
        return path
    }

    /// A pen arrow curling down, the way you would point at something in a
    /// margin note.
    static func arrow(in box: CGRect, seed: Int) -> Path {
        func point(_ x: CGFloat, _ y: CGFloat) -> CGPoint {
            CGPoint(x: box.minX + x * box.width, y: box.minY + y * box.height)
        }
        var path = wobbled(
            [point(0.2, 0.04), point(0.62, 0.18), point(0.72, 0.42), point(0.58, 0.66), point(0.5, 0.92)],
            wobble: 0.4, seed: seed
        )
        path.addPath(polyline(
            [point(0.2, 0.72), point(0.5, 0.94), point(0.8, 0.74)],
            wobble: 0.4, seed: seed + 1, spacing: 3
        ))
        return path
    }

    /// A paperclip: a long loop with a shorter one inside it.
    static func paperclip(in box: CGRect, seed: Int) -> Path {
        func point(_ x: CGFloat, _ y: CGFloat) -> CGPoint {
            CGPoint(x: box.minX + x * box.width, y: box.minY + y * box.height)
        }
        let points = [
            (0.22, 0.3), (0.2, 0.86), (0.28, 0.97), (0.5, 1.0), (0.72, 0.97), (0.8, 0.86),
            (0.8, 0.14), (0.72, 0.03), (0.57, 0.0), (0.42, 0.03), (0.35, 0.14),
            (0.36, 0.72), (0.42, 0.8), (0.5, 0.82), (0.58, 0.8), (0.64, 0.72), (0.64, 0.28),
        ].map { point($0.0, $0.1) }
        return wobbled(points, wobble: 0.35, seed: seed)
    }

    /// A small ink doodle for one of the figures on the detail page.
    static func doodle(_ kind: InkDoodle.Kind, in box: CGRect) -> Path {
        let side = min(box.width, box.height)
        let wobble = side * 0.03
        func point(_ x: CGFloat, _ y: CGFloat) -> CGPoint {
            CGPoint(x: box.minX + x * side, y: box.minY + y * side)
        }
        var path = Path()
        switch kind {
        case .clock:
            path.addPath(loop(center: point(0.5, 0.52), radius: side * 0.38, seed: 21, overshoot: 0.08))
            path.addPath(polyline(
                [point(0.5, 0.28), point(0.5, 0.53), point(0.68, 0.63)],
                wobble: wobble, seed: 22, spacing: 3
            ))
        case .magnifier:
            path = icon(.verify, in: box, seed: 23)
        case .wave:
            path = icon(.transcribe, in: box, seed: 24)
        case .page:
            // A sheet with its corner folded over, and three lines of text.
            path.addPath(polyline(
                [point(0.6, 0.1), point(0.2, 0.12), point(0.22, 0.9), point(0.8, 0.88),
                 point(0.79, 0.3), point(0.6, 0.1), point(0.61, 0.31), point(0.79, 0.3)],
                wobble: wobble, seed: 25, spacing: 3
            ))
            for (index, y) in [0.46, 0.6, 0.74].enumerated() {
                path.addPath(line(
                    point(0.34, y), point(index == 2 ? 0.54 : 0.67, y + 0.01),
                    wobble: wobble, seed: 26 + index, spacing: 4
                ))
            }
        case .tray:
            path.addPath(polyline(
                [point(0.24, 0.22), point(0.77, 0.2), point(0.9, 0.52), point(0.89, 0.8),
                 point(0.11, 0.82), point(0.1, 0.52), point(0.25, 0.21)],
                wobble: wobble, seed: 33
            ))
            path.addPath(polyline(
                [point(0.1, 0.52), point(0.34, 0.53), point(0.4, 0.65), point(0.6, 0.64),
                 point(0.66, 0.52), point(0.9, 0.52)],
                wobble: wobble, seed: 34, spacing: 3
            ))
        case .calendar:
            path.addPath(polyline(
                [point(0.14, 0.22), point(0.86, 0.2), point(0.87, 0.86), point(0.13, 0.87), point(0.15, 0.2)],
                wobble: wobble, seed: 35
            ))
            path.addPath(line(point(0.14, 0.39), point(0.86, 0.37), wobble: wobble, seed: 36, spacing: 4))
            for (index, x) in [0.33, 0.67].enumerated() {
                path.addPath(line(point(x, 0.1), point(x, 0.29), wobble: wobble, seed: 37 + index, spacing: 3))
            }
            for (index, spot) in [(0.3, 0.56), (0.5, 0.56), (0.7, 0.56), (0.3, 0.72), (0.5, 0.72)].enumerated() {
                path.addPath(line(
                    point(spot.0 - 0.05, spot.1), point(spot.0 + 0.05, spot.1 + 0.01),
                    wobble: 0, seed: 39 + index
                ))
            }
        case .link:
            // Two links of a chain, hooked through each other.
            for (index, center) in [point(0.36, 0.62), point(0.64, 0.38)].enumerated() {
                path.addPath(loop(center: .zero, radius: side * 0.24, seed: 43 + index, overshoot: 0.05)
                    .applying(CGAffineTransform(scaleX: 1, y: 0.55)
                        .concatenating(CGAffineTransform(rotationAngle: -.pi / 4))
                        .concatenating(CGAffineTransform(translationX: center.x, y: center.y))))
            }
        case .folder:
            path.addPath(polyline(
                [point(0.1, 0.3), point(0.1, 0.84), point(0.9, 0.83), point(0.89, 0.34), point(0.47, 0.35),
                 point(0.4, 0.22), point(0.12, 0.21), point(0.1, 0.31)],
                wobble: wobble, seed: 45, spacing: 3
            ))
            path.addPath(line(point(0.1, 0.46), point(0.9, 0.45), wobble: wobble, seed: 46, spacing: 4))
        case .coins:
            // A stack of three, seen from a little above.
            for (index, y) in [0.74, 0.53, 0.32].enumerated() {
                let center = point(0.5 + 0.04 * CGFloat(index % 2), y)
                path.addPath(loop(center: .zero, radius: side * 0.32, seed: 30 + index, overshoot: 0.06)
                    .applying(CGAffineTransform(scaleX: 1, y: 0.36)
                        .concatenating(CGAffineTransform(translationX: center.x, y: center.y))))
            }
        }
        return path
    }
}

/// A hand-drawn path laid out at render time, so it can be trimmed, filled
/// or stroked like any other shape.
struct SketchShape: Shape {
    let make: @Sendable (CGRect) -> Path

    func path(in rect: CGRect) -> Path { make(rect) }
}

/// A pen drawing that draws itself in, the way a line leaves the pen, when
/// it first appears, and wipes and redraws whenever `replay` changes.
/// Under reduced motion it is simply there.
struct InkSketch: View {
    nonisolated let path: @Sendable (CGRect) -> Path
    var color: Color = Theme.ink
    var lineWidth: CGFloat = 1.5
    var delay: Double = 0
    var replay: Int = 0

    var body: some View {
        // Every replay is a fresh take: a new line that draws itself in,
        // rather than wiping this one, which could race its first draw.
        Take(shape: SketchShape(make: path), color: color, lineWidth: lineWidth, delay: replay == 0 ? delay : 0)
            .id(replay)
            .accessibilityHidden(true)
    }

    private struct Take: View {
        let shape: SketchShape
        let color: Color
        let lineWidth: CGFloat
        let delay: Double
        @Environment(\.accessibilityReduceMotion) private var reduceMotion
        @State private var drawn: CGFloat = 0

        var body: some View {
            shape
                .trim(from: 0, to: Theme.allowsDisplacement(reduceMotion) ? drawn : 1)
                .stroke(color, style: StrokeStyle(lineWidth: lineWidth, lineCap: .round, lineJoin: .round))
                .onAppear {
                    guard drawn < 1 else { return }
                    // Under reduced motion the line is simply there, and stays
                    // there if the setting is later turned off.
                    guard Theme.allowsDisplacement(reduceMotion) else {
                        drawn = 1
                        return
                    }
                    withAnimation(Theme.inkDraw.delay(delay)) { drawn = 1 }
                }
        }
    }
}

/// A pen loop drawn and wiped, round and round: the hand-drawn spinner for
/// work in flight.  Inked in the surrounding foreground colour, so it reads
/// on an ink button as well as on the page.
struct InkSpinner: View {
    var lineWidth: CGFloat = 1.6
    @Environment(\.accessibilityReduceMotion) private var reduceMotion

    var body: some View {
        if Theme.loopingAllowed(reduceMotion, isLive: true) {
            TimelineView(.animation(minimumInterval: 1.0 / 30)) { context in
                loop(at: context.date.timeIntervalSinceReferenceDate)
            }
        } else {
            loop(at: nil)
        }
    }

    private func loop(at time: Double?) -> some View {
        let lineWidth = lineWidth
        let rounds = (time ?? 0) / Theme.inkSpinnerPeriod
        let turn = Int(rounds.rounded(.down))
        let phase = rounds - Double(turn)
        // The pen draws the loop, and the tail wipes it after the head.
        let head = time == nil ? 0.8 : Self.eased(phase / 0.6)
        let tail = time == nil ? 0 : Self.eased((phase - 0.4) / 0.6)
        let seed = Int((time ?? 0) / Theme.boilInterval) % 3
        return SketchShape { rect in
            HandDrawn.loop(
                center: CGPoint(x: rect.midX, y: rect.midY),
                radius: min(rect.width, rect.height) / 2 - lineWidth,
                seed: seed,
                overshoot: 0.1,
                start: -.pi / 2
            )
        }
        .trim(from: tail, to: head)
        .stroke(.foreground, style: StrokeStyle(lineWidth: lineWidth, lineCap: .round))
        // Each round starts somewhere new, as a hand would.
        .rotationEffect(.degrees(Double(turn) * 137))
    }

    private static func eased(_ value: Double) -> Double {
        let x = min(max(value, 0), 1)
        return x * x * (3 - 2 * x)
    }
}

/// A hand-drawn mark for a message: a tick when something worked, an
/// exclamation when it did not, a dash for something stopped.  Inked in
/// over a flat patch printed a little off it.
struct InkGlyph: View {
    enum Kind { case success, problem, stopped }
    let kind: Kind
    var size: CGFloat = 17
    /// The pen's colour; quieter marks (a finished job in the sidebar) pass
    /// a secondary one.
    var tone: Color = Theme.ink
    /// Without the patch, for marks that should stay quiet.
    var washed = true
    /// Wipes and redraws the mark whenever it changes.
    var replay = 0

    var body: some View {
        let kind = kind
        ZStack {
            if washed {
                SketchShape { rect in
                    HandDrawn.blob(
                        center: CGPoint(x: rect.midX + rect.width * 0.08, y: rect.midY + rect.height * 0.07),
                        radius: rect.width * 0.42,
                        seed: 5
                    )
                }
                .fill(wash)
            }
            InkSketch(path: { Self.mark(kind, in: $0) }, color: tone, lineWidth: max(size * 0.1, 1.4), replay: replay)
        }
        .frame(width: size, height: size)
        .accessibilityHidden(true)
    }

    private var wash: Color {
        switch kind {
        case .success: Theme.positive.opacity(0.4)
        case .problem: Theme.warning.opacity(0.45)
        case .stopped: Theme.accent.opacity(0.14)
        }
    }

    nonisolated static func mark(_ kind: Kind, in rect: CGRect) -> Path {
        func point(_ x: CGFloat, _ y: CGFloat) -> CGPoint {
            CGPoint(x: rect.minX + x * rect.width, y: rect.minY + y * rect.height)
        }
        let wobble = rect.width * 0.02
        var path = Path()
        switch kind {
        case .success:
            path.addPath(HandDrawn.polyline(
                [point(0.2, 0.5), point(0.42, 0.72), point(0.82, 0.24)],
                wobble: wobble, seed: 3, spacing: 3
            ))
        case .problem:
            path.addPath(HandDrawn.line(point(0.5, 0.16), point(0.49, 0.58), wobble: wobble, seed: 4, spacing: 3))
            path.addPath(HandDrawn.line(point(0.5, 0.8), point(0.5, 0.82), wobble: 0, seed: 5))
        case .stopped:
            path.addPath(HandDrawn.line(point(0.26, 0.53), point(0.74, 0.49), wobble: wobble, seed: 6, spacing: 3))
        }
        return path
    }
}

/// A message with a hand-drawn mark in front, in place of a symbol `Label`.
/// Font and colour modifiers on the whole label reach only the text; the
/// mark keeps its ink.  A new message draws a fresh mark.
struct InkLabel: View {
    let title: String
    let kind: InkGlyph.Kind
    var size: CGFloat = 15

    init(_ title: String, kind: InkGlyph.Kind, size: CGFloat = 15) {
        self.title = title
        self.kind = kind
        self.size = size
    }

    var body: some View {
        HStack(alignment: .firstTextBaseline, spacing: 7) {
            InkGlyph(kind: kind, size: size)
                .alignmentGuide(.firstTextBaseline) { $0[VerticalAlignment.center] + size * 0.25 }
                .id(title)
            Text(title)
        }
    }
}

extension View {
    /// Ringed in pen like a rubber stamp, in `color`; the ring draws itself.
    func inkStamp(_ color: Color) -> some View {
        padding(.horizontal, 7)
            .padding(.vertical, 2)
            .overlay {
                InkSketch(
                    path: { rect in
                        HandDrawn.roundedRect(rect, radius: rect.height / 2, wobble: 0.5, seed: 9, spacing: 6)
                    },
                    color: color.opacity(0.85),
                    lineWidth: 1.1
                )
            }
    }
}

/// A small ink doodle on a graphite patch, drawn in when it appears and
/// redrawn whenever `replay` changes.
struct InkDoodle: View {
    enum Kind: Hashable { case clock, magnifier, page, coins, wave, tray, calendar, link, folder }
    let kind: Kind
    var size: CGFloat = 22
    var delay: Double = 0
    var replay = 0

    var body: some View {
        let kind = kind
        ZStack {
            SketchShape { rect in
                HandDrawn.blob(
                    center: CGPoint(x: rect.midX + rect.width * 0.1, y: rect.midY + rect.height * 0.1),
                    radius: rect.width * 0.36,
                    seed: 11
                )
            }
            .fill(Theme.accent.opacity(0.1))
            InkSketch(path: { HandDrawn.doodle(kind, in: $0) }, lineWidth: max(size * 0.05, 1.4), delay: delay, replay: replay)
        }
        .frame(width: size, height: size)
        .accessibilityHidden(true)
    }
}

/// The five stages as small ink sketches under the road.  Walked stages sit
/// on a graphite patch printed a little off the line, the current one on a
/// Claude-orange patch that boils while the job is live, and stages ahead
/// are pencil-faint.
struct StageSketches: View {
    let kinds: [KnowledgeFlowNodeKind]
    var isLive = false
    var size: CGFloat = 28
    @Environment(\.accessibilityReduceMotion) private var reduceMotion

    var body: some View {
        Group {
            if Theme.loopingAllowed(reduceMotion, isLive: isLive) {
                TimelineView(.periodic(from: .now, by: Theme.boilInterval)) { context in
                    sketches(boil: Int(context.date.timeIntervalSinceReferenceDate / Theme.boilInterval) % 3)
                }
            } else {
                sketches(boil: 0)
            }
        }
        .frame(height: size)
        .accessibilityHidden(true)
    }

    private func sketches(boil: Int) -> some View {
        Canvas { context, canvas in
            let slot = canvas.width / CGFloat(max(kinds.count, 1))
            for (index, stage) in KnowledgeFlowStage.allCases.enumerated() where index < kinds.count {
                let kind = kinds[index]
                let box = CGRect(x: slot * (CGFloat(index) + 0.5) - size / 2, y: 0, width: size, height: size)
                let seed = index * 31 + (kind == .current ? boil : 0)
                if let wash = wash(kind) {
                    let patch = HandDrawn.blob(
                        center: CGPoint(x: box.midX + size * 0.1, y: box.midY + size * 0.08),
                        radius: size * 0.36,
                        seed: seed + 7
                    )
                    context.fill(patch, with: .color(wash))
                }
                context.stroke(
                    HandDrawn.icon(stage, in: box, seed: seed),
                    with: .color(Theme.ink.opacity(kind == .pending || kind == .cancelled ? 0.32 : 1)),
                    style: StrokeStyle(lineWidth: 1.5, lineCap: .round, lineJoin: .round)
                )
            }
        }
    }

    private func wash(_ kind: KnowledgeFlowNodeKind) -> Color? {
        switch kind {
        case .complete: Theme.accent.opacity(0.14)
        case .current: Theme.claudeOrange.opacity(0.55)
        case .warning: Theme.warning.opacity(0.5)
        case .pending, .cancelled: nil
        }
    }
}

/// A short act for Clawd to play once, whenever `id` changes.
struct ClawdCue: Equatable {
    var mode: ClawdStage.Mode = .cheering
    var id = 0

    mutating func play(_ next: ClawdStage.Mode) {
        mode = next
        id &+= 1
    }
}

/// A Clawd scene with a bit of life of its own: click him and he jumps for
/// joy, unless `onTap` takes the click (it returns true when it did); with
/// `greets`, he waves hello for a moment when he first appears, and again
/// whenever `greetsAgainOn` changes; each new `cue` plays its act once.
/// Otherwise he plays `mode`.
struct LivelyClawd: View {
    let mode: ClawdStage.Mode
    var zone = 0
    var zones = 1
    var cell: CGFloat = 3
    var road: [RoadStretch] = []
    var greets = false
    var greetsAgainOn: AnyHashable? = nil
    /// What he does to greet: a wave, or holding something up.
    var greeting: ClawdStage.Mode = .greeting
    var cue = ClawdCue()
    var onTap: (() -> Bool)? = nil
    @State private var act: ClawdStage.Mode?
    @State private var generation = 0

    var body: some View {
        ClawdStage(mode: act ?? mode, zone: zone, zones: zones, cell: cell, road: road)
            .contentShape(Rectangle())
            .onTapGesture { if onTap?() != true { play(.cheering) } }
            .onAppear { if greets { play(greeting) } }
            .onChange(of: greetsAgainOn) { _, _ in if greets { play(greeting) } }
            .onChange(of: cue.id) { _, _ in play(cue.mode) }
    }

    private func play(_ next: ClawdStage.Mode) {
        generation &+= 1
        let current = generation
        act = next
        Task { @MainActor in
            try? await Task.sleep(for: .milliseconds(Int(Theme.clawdCheerDuration * 1000)))
            guard generation == current else { return }
            act = nil
        }
    }
}

/// Progress as a pen circle: a faint pencil loop, and an orange arc drawn
/// round it as the job moves.  It boils while the job is live.
struct InkProgressRing: View {
    let progress: Double
    var isLive = false
    @Environment(\.accessibilityReduceMotion) private var reduceMotion

    var body: some View {
        Group {
            if Theme.loopingAllowed(reduceMotion, isLive: isLive) {
                TimelineView(.periodic(from: .now, by: Theme.boilInterval)) { context in
                    ring(boil: Int(context.date.timeIntervalSinceReferenceDate / Theme.boilInterval) % 3)
                }
            } else {
                ring(boil: 0)
            }
        }
        .animation(Theme.motion(reduceMotion, Theme.layout), value: progress)
        .accessibilityHidden(true)
    }

    private func ring(boil: Int) -> some View {
        ZStack {
            SketchShape { rect in
                HandDrawn.loop(center: CGPoint(x: rect.midX, y: rect.midY), radius: rect.width / 2 - 1.5,
                               seed: 50 + boil, overshoot: 0.04, start: -.pi / 2)
            }
            .stroke(Theme.ink.opacity(0.16), lineWidth: 1.2)
            SketchShape { rect in
                HandDrawn.loop(center: CGPoint(x: rect.midX, y: rect.midY), radius: rect.width / 2 - 1.5,
                               seed: 60 + boil, overshoot: 0, start: -.pi / 2)
            }
            .trim(from: 0, to: min(max(progress, 0), 1))
            .stroke(Theme.claudeOrange, style: StrokeStyle(lineWidth: 2.4, lineCap: .round))
        }
    }
}

/// A paperclip holding a card together, drawn in with the rest of the page.
struct PaperClip: View {
    var body: some View {
        InkSketch(path: { HandDrawn.paperclip(in: $0.insetBy(dx: 1, dy: 1), seed: 71) }, lineWidth: 1.5)
            .frame(width: 13, height: 34)
            .rotationEffect(.degrees(8))
    }
}

/// A link with a chain doodle in front instead of a symbol.  Under the
/// pointer the chain redraws and an orange pen line underlines the link.
struct InkLinkLabel: View {
    let title: String
    @State private var hovering = false
    @State private var visits = 0

    var body: some View {
        HStack(spacing: 5) {
            InkDoodle(kind: .link, size: 14, replay: visits)
            Text(title)
                .overlay(alignment: .bottom) {
                    if hovering {
                        HandDrawnRule(color: Theme.claudeOrange, lineWidth: 1.2, seed: 3)
                            .frame(height: 3)
                            .offset(y: 3)
                            .transition(.opacity)
                    }
                }
        }
        .onHover { inside in
            hovering = inside
            if inside { visits += 1 }
        }
    }
}

/// Links counted the way you count on paper: one stroke of 正 per link in
/// Chinese, tally marks in English, five to a group.  Each new stroke draws
/// itself in, in the order a hand would write it.
struct InkTally: View {
    let count: Int
    var size: CGFloat = 14
    @Environment(\.appLanguage) private var appLanguage

    var body: some View {
        let chinese = appLanguage == .chinese
        HStack(spacing: size * 0.35) {
            ForEach(0..<(count + 4) / 5, id: \.self) { group in
                ZStack {
                    ForEach(0..<min(count - group * 5, 5), id: \.self) { stroke in
                        InkSketch(
                            path: { Self.stroke(stroke, chinese: chinese, seed: group * 5 + stroke, in: $0) },
                            lineWidth: max(size * 0.1, 1.3),
                            delay: Double(stroke) * Theme.inkDrawStagger
                        )
                    }
                }
                .frame(width: size, height: size)
            }
        }
        .accessibilityHidden(true)
    }

    nonisolated static func stroke(_ index: Int, chinese: Bool, seed: Int, in rect: CGRect) -> Path {
        func point(_ x: CGFloat, _ y: CGFloat) -> CGPoint {
            CGPoint(x: rect.minX + x * rect.width, y: rect.minY + y * rect.height)
        }
        let ends: [(CGPoint, CGPoint)] = chinese
            // 正 in stroke order: top, the stem, the short bar, the left
            // leg, and the base that closes the group.
            ? [(point(0.14, 0.12), point(0.86, 0.1)),
               (point(0.5, 0.11), point(0.5, 0.9)),
               (point(0.5, 0.5), point(0.8, 0.49)),
               (point(0.24, 0.42), point(0.24, 0.9)),
               (point(0.06, 0.91), point(0.94, 0.89))]
            // Four posts and the bar struck through them.
            : [(point(0.16, 0.1), point(0.14, 0.9)),
               (point(0.38, 0.1), point(0.37, 0.9)),
               (point(0.62, 0.1), point(0.61, 0.9)),
               (point(0.85, 0.1), point(0.84, 0.9)),
               (point(0.0, 0.78), point(1.0, 0.24))]
        let (start, end) = ends[min(max(index, 0), ends.count - 1)]
        return HandDrawn.line(start, end, wobble: rect.width * 0.03, seed: 120 + seed, spacing: 3)
    }
}

/// Toolbar icons drawn by hand: a pen arrow chasing its tail for refresh, a
/// clock for history, an arrow curling back from it, and a plus in two
/// strokes for a new task.  Inked in the label
/// colour and dimmed with the button; they draw themselves in, and again
/// whenever `replay` changes.
struct InkIcon: View {
    enum Kind { case refresh, clock, back, plus }
    let kind: Kind
    var replay = 0
    @Environment(\.isEnabled) private var isEnabled

    var body: some View {
        let kind = kind
        InkSketch(path: { Self.path(kind, in: $0) }, color: .primary, lineWidth: 1.4, replay: replay)
            .frame(width: 17, height: 17)
            .opacity(isEnabled ? 1 : 0.4)
    }

    nonisolated static func path(_ kind: Kind, in rect: CGRect) -> Path {
        func point(_ x: CGFloat, _ y: CGFloat) -> CGPoint {
            CGPoint(x: rect.minX + x * rect.width, y: rect.minY + y * rect.height)
        }
        switch kind {
        case .refresh:
            // Most of a circle, clockwise, ending at the top with the
            // arrowhead pointing on round.
            let center = point(0.5, 0.54)
            let radius = rect.width * 0.36
            let start = -Double.pi * 0.2
            var path = HandDrawn.loop(center: center, radius: radius, seed: 81, overshoot: -0.15, start: start)
            let end = start + 2 * .pi * 0.85
            let tip = CGPoint(x: center.x + radius * cos(end), y: center.y + radius * sin(end))
            let heading = CGPoint(x: -sin(end), y: cos(end))
            let barb = rect.width * 0.26
            func back(_ turn: Double) -> CGPoint {
                let x = -heading.x * cos(turn) + heading.y * sin(turn)
                let y = -heading.y * cos(turn) - heading.x * sin(turn)
                return CGPoint(x: tip.x + barb * x, y: tip.y + barb * y)
            }
            path.addPath(HandDrawn.polyline([back(0.6), tip, back(-0.6)], wobble: 0.3, seed: 82, spacing: 3))
            return path
        case .clock:
            return HandDrawn.doodle(.clock, in: rect)
        case .back:
            var path = HandDrawn.wobbled(
                [point(0.84, 0.86), point(0.86, 0.5), point(0.66, 0.3), point(0.4, 0.3), point(0.16, 0.32)],
                wobble: 0.3, seed: 83
            )
            path.addPath(HandDrawn.polyline(
                [point(0.36, 0.12), point(0.14, 0.32), point(0.36, 0.52)],
                wobble: 0.3, seed: 84, spacing: 3
            ))
            return path
        case .plus:
            // Down, then across, neither quite straight.
            var path = HandDrawn.line(point(0.48, 0.14), point(0.53, 0.87), wobble: 0.35, seed: 91, spacing: 3)
            path.addPath(HandDrawn.line(point(0.13, 0.52), point(0.87, 0.47), wobble: 0.35, seed: 92, spacing: 3))
            return path
        }
    }
}

/// The settings icon as three pen sliders whose knobs slide across while the
/// pointer is over the button.
struct InkSlidersIcon: View {
    @Environment(\.isEnabled) private var isEnabled
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    @State private var hovering = false
    private static let rows: [CGFloat] = [0.24, 0.52, 0.8]
    private static let resting: [CGFloat] = [0.3, 0.68, 0.44]
    private static let slid: [CGFloat] = [0.66, 0.32, 0.72]
    private static let side: CGFloat = 17
    private static let knob: CGFloat = 5.5

    var body: some View {
        let rows = Self.rows
        ZStack(alignment: .topLeading) {
            InkSketch(
                path: { rect in
                    var path = Path()
                    for (index, row) in rows.enumerated() {
                        path.addPath(HandDrawn.line(
                            CGPoint(x: rect.minX + 1, y: rect.minY + row * rect.height),
                            CGPoint(x: rect.maxX - 1, y: rect.minY + row * rect.height),
                            wobble: 0.3, seed: 85 + index, spacing: 4
                        ))
                    }
                    return path
                },
                color: .primary,
                lineWidth: 1.3
            )
            ForEach(Self.rows.indices, id: \.self) { index in
                InkSketch(
                    path: { rect in
                        HandDrawn.loop(center: CGPoint(x: rect.midX, y: rect.midY), radius: rect.width / 2 - 0.7,
                                       seed: 88 + index, overshoot: 0.1)
                    },
                    color: .primary,
                    lineWidth: 1.3,
                    delay: Theme.inkDrawStagger * Double(index + 1)
                )
                .frame(width: Self.knob, height: Self.knob)
                .offset(
                    x: (hovering ? Self.slid : Self.resting)[index] * Self.side - Self.knob / 2,
                    y: Self.rows[index] * Self.side - Self.knob / 2
                )
            }
        }
        .frame(width: Self.side, height: Self.side)
        .opacity(isEnabled ? 1 : 0.4)
        .animation(Theme.motion(reduceMotion, Theme.knobSlide), value: hovering)
        .onHover { hovering = $0 && Theme.allowsDisplacement(reduceMotion) }
    }
}

/// A pen flourish closing the page, like the end of a chapter: in from the
/// left, once round a small loop, and out to the right.  It draws itself in
/// again each time it scrolls into view.
struct PageEndFlourish: View {
    @State private var visits = 0

    var body: some View {
        InkSketch(path: { Self.path(in: $0) }, color: Theme.ink.opacity(0.4), lineWidth: 1.3, replay: visits)
            .frame(width: 96, height: 22)
            .onScrollVisibilityChange(threshold: 0.9) { visible in
                if visible { visits += 1 }
            }
            .accessibilityHidden(true)
    }

    nonisolated static func path(in rect: CGRect) -> Path {
        let baseline = rect.midY + rect.height * 0.22
        let radius = rect.height * 0.3
        let center = CGPoint(x: rect.midX, y: baseline - radius)
        let reach = rect.midX - rect.minX - 2
        var points = (0...10).map { index -> CGPoint in
            let t = CGFloat(index) / 10
            return CGPoint(x: rect.minX + 2 + t * reach, y: baseline - sin(t * .pi) * rect.height * 0.12)
        }
        // Bottom of the loop, up the right, over the top and round again.
        points += (1...16).map { index -> CGPoint in
            let angle = Double.pi / 2 - Double(index) / 16 * 2 * .pi
            return CGPoint(x: center.x + radius * cos(angle), y: center.y + radius * sin(angle))
        }
        points += (1...10).map { index -> CGPoint in
            let t = CGFloat(index) / 10
            return CGPoint(x: rect.midX + t * reach, y: baseline + sin(t * .pi) * rect.height * 0.12)
        }
        return HandDrawn.wobbled(points, wobble: 0.4, seed: 90)
    }
}

/// The magnifier doodle, sweeping to and fro at a hand-drawn frame rate
/// while a search is running; at rest otherwise.
struct SearchingDoodle: View {
    let isLive: Bool
    var size: CGFloat = 20
    @Environment(\.accessibilityReduceMotion) private var reduceMotion

    var body: some View {
        if Theme.loopingAllowed(reduceMotion, isLive: isLive) {
            TimelineView(.periodic(from: .now, by: Theme.clawdFrameInterval)) { context in
                let angle = context.date.timeIntervalSinceReferenceDate / Theme.searchSweepPeriod * 2 * .pi
                InkDoodle(kind: .magnifier, size: size)
                    .rotationEffect(.degrees(10 * sin(angle + 1)))
                    .offset(x: size * 0.25 * sin(angle), y: -size * 0.08 * abs(cos(angle)))
            }
        } else {
            InkDoodle(kind: .magnifier, size: size)
        }
    }
}

/// A pen rule: a hand-drawn divider, or a squiggle to underline a heading.
/// Drawn in from the left when it appears.
struct HandDrawnRule: View {
    enum Style { case line, squiggle }
    var style: Style = .line
    var color: Color = Theme.ink.opacity(0.22)
    var lineWidth: CGFloat = 1
    var seed = 0

    var body: some View {
        let style = style
        let seed = seed
        InkSketch(path: { Self.path(style, in: $0, seed: seed) }, color: color, lineWidth: lineWidth)
    }

    nonisolated static func path(_ style: Style, in rect: CGRect, seed: Int) -> Path {
        let mid = rect.midY
        switch style {
        case .line:
            return HandDrawn.line(
                CGPoint(x: rect.minX + 1, y: mid),
                CGPoint(x: rect.maxX - 1, y: mid),
                wobble: Theme.inkWobble * 0.8,
                seed: seed,
                spacing: 16
            )
        case .squiggle:
            return HandDrawn.wobbled(
                stride(from: rect.minX + 2, through: rect.maxX - 2, by: 3).map { x in
                    CGPoint(x: x, y: mid + sin((x - rect.minX) / rect.width * 3.5 * 2 * .pi) * rect.height * 0.28)
                },
                wobble: 0.5,
                seed: seed
            )
        }
    }
}
