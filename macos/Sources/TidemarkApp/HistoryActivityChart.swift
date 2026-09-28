import SwiftUI

enum HistoryActivityLayout {
    static let cellSize: CGFloat = 14
    static let cellSpacing: CGFloat = 4
    static let weekdayLabelWidth: CGFloat = 18
    static let labelGap: CGFloat = 8
    static let monthLabelHeight: CGFloat = 16
    static let monthGridGap: CGFloat = 7
}

struct HistoryActivityChart: View {
    let buckets: [HistoryDayBucket]
    let selectedDay: Date?
    let onSelect: (Date) -> Void
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    @Environment(\.appLanguage) private var appLanguage
    @State private var formatters = HistoryDateFormatters()

    var body: some View {
        let calendar = Calendar.autoupdatingCurrent
        let columns = HistoryCalendarGrid.weekCount(for: buckets, calendar: calendar)
        let size = HistoryActivityLayout.cellSize
        let spacing = HistoryActivityLayout.cellSpacing
        let pitch = size + spacing
        let gridWidth = CGFloat(columns) * size + CGFloat(max(columns - 1, 0)) * spacing
        let contentWidth = HistoryActivityLayout.weekdayLabelWidth
            + HistoryActivityLayout.labelGap + gridWidth

        VStack(alignment: .leading, spacing: HistoryActivityLayout.monthGridGap) {
            if let gridStart = HistoryCalendarGrid.gridStart(for: buckets, calendar: calendar),
               let day = selectedDay ?? buckets.last?.day {
                let column = HistoryCalendarGrid.position(of: day, gridStart: gridStart, calendar: calendar).column
                TrottingClawd(target: CGFloat(column) * pitch + size / 2, width: gridWidth)
                    .padding(.leading, HistoryActivityLayout.weekdayLabelWidth + HistoryActivityLayout.labelGap)
            }
            ZStack(alignment: .topLeading) {
                ForEach(HistoryCalendarGrid.monthMarkers(for: buckets, calendar: calendar)) { marker in
                    Text(monthText(marker.day))
                        .font(.caption2)
                        .foregroundStyle(.tertiary)
                        .offset(
                            x: HistoryActivityLayout.weekdayLabelWidth
                                + HistoryActivityLayout.labelGap
                                + CGFloat(marker.column) * pitch
                        )
                }
            }
            // Offsets do not affect layout; a label at the last column may
            // overhang into the card padding rather than be cut mid-glyph.
            .frame(width: contentWidth, height: HistoryActivityLayout.monthLabelHeight, alignment: .topLeading)

            HStack(alignment: .top, spacing: HistoryActivityLayout.labelGap) {
                VStack(spacing: spacing) {
                    ForEach(Array(weekdayLabels.enumerated()), id: \.offset) { _, label in
                        Text(label)
                            .font(.caption2)
                            .foregroundStyle(.tertiary)
                            .frame(
                                width: HistoryActivityLayout.weekdayLabelWidth,
                                height: size,
                                alignment: .leading
                            )
                    }
                }

                ZStack(alignment: .topLeading) {
                    if let gridStart = HistoryCalendarGrid.gridStart(for: buckets, calendar: calendar) {
                        ForEach(buckets) { bucket in
                            let position = HistoryCalendarGrid.position(
                                of: bucket.day,
                                gridStart: gridStart,
                                calendar: calendar
                            )
                            HistoryActivityCell(
                                bucket: bucket,
                                size: size,
                                isSelected: selectedDay.map {
                                    calendar.isDate($0, inSameDayAs: bucket.day)
                                } == true,
                                helpText: hoverDateText(bucket.day),
                                onSelect: { onSelect(bucket.day) }
                            )
                            .offset(
                                x: CGFloat(position.column) * pitch,
                                y: CGFloat(position.row) * pitch
                            )
                            // The selected day's ring reaches over its neighbours.
                            .zIndex(selectedDay.map { calendar.isDate($0, inSameDayAs: bucket.day) } == true ? 1 : 0)
                        }
                    }
                }
                .frame(
                    width: gridWidth,
                    height: 7 * size + 6 * spacing,
                    alignment: .topLeading
                )
            }
        }
        .frame(width: contentWidth, alignment: .leading)
        .contentCard(padding: 14, fillsWidth: false)
        .frame(maxWidth: .infinity, alignment: .leading)
        .animation(Theme.motion(reduceMotion), value: selectedDay)
        .animation(Theme.motion(reduceMotion), value: buckets.map(\.count))
        .accessibilityElement(children: .contain)
        .accessibilityLabel("近五个自然月录入热力图".localizedDisplay(for: appLanguage))
        .onAppear { formatters.prepare(appLanguage.locale) }
        .onChange(of: appLanguage) { _, language in
            formatters.prepare(language.locale)
        }
    }

    private var weekdayLabels: [String] {
        appLanguage == .chinese
            ? ["日", "一", "二", "三", "四", "五", "六"]
            : ["S", "M", "T", "W", "T", "F", "S"]
    }

    private func monthText(_ day: Date) -> String {
        formatters.prepare(appLanguage.locale)
        return formatters.month.string(from: day)
    }

    private func hoverDateText(_ day: Date) -> String {
        formatters.prepare(appLanguage.locale)
        return formatters.hover.string(from: day)
    }
}

private final class HistoryDateFormatters {
    let month = DateFormatter()
    let hover = DateFormatter()
    private var locale: Locale?

    func prepare(_ locale: Locale) {
        guard self.locale != locale else { return }
        self.locale = locale
        month.locale = locale
        month.setLocalizedDateFormatFromTemplate("MMM")
        hover.locale = locale
        hover.dateStyle = .long
        hover.timeStyle = .none
    }
}

private struct HistoryActivityCell: View {
    let bucket: HistoryDayBucket
    let size: CGFloat
    let isSelected: Bool
    let helpText: String
    let onSelect: () -> Void
    @Environment(\.appLanguage) private var appLanguage
    @Environment(\.accessibilityReduceMotion) private var reduceMotion

    var body: some View {
        if bucket.count > 0 {
            Button(action: onSelect) {
                cell
            }
            .buttonStyle(.plain)
            .help(helpText)
            .accessibilityLabel(bucket.accessibilityLabel(isSelected: isSelected, language: appLanguage))
            .accessibilityAddTraits(isSelected ? [.isButton, .isSelected] : .isButton)
            .animation(Theme.motion(reduceMotion, Theme.hover), value: isSelected)
            .animation(Theme.motion(reduceMotion, Theme.hover), value: bucket.intensity)
        } else {
            cell
                .help(helpText)
                .accessibilityLabel(bucket.accessibilityLabel(isSelected: false, language: appLanguage))
        }
    }

    /// A pencil square per day; busy days carry a flat wash printed a touch
    /// off the square, and the selected day is ringed in Claude's orange.
    private var cell: some View {
        let seed = Int(bucket.day.timeIntervalSinceReferenceDate / 86_400)
        let filled = bucket.count > 0
        let wash = Theme.historyIntensityFill(bucket.intensity)
        return Canvas { context, canvas in
            let box = CGRect(origin: .zero, size: canvas).insetBy(dx: 1, dy: 1)
            // The pen finishes a little past where it started.
            let corners = [
                CGPoint(x: box.minX, y: box.minY), CGPoint(x: box.maxX, y: box.minY),
                CGPoint(x: box.maxX, y: box.maxY), CGPoint(x: box.minX, y: box.maxY),
                CGPoint(x: box.minX + 0.6, y: box.minY - 0.4),
            ]
            if filled {
                var patch = HandDrawn.polyline(
                    corners.map { CGPoint(x: $0.x + 0.9, y: $0.y + 0.9) },
                    wobble: 0.6, seed: seed + 1, spacing: 4
                )
                patch.closeSubpath()
                context.fill(patch, with: .color(wash))
            }
            context.stroke(
                HandDrawn.polyline(corners, wobble: 0.45, seed: seed, spacing: 4),
                with: .color(Theme.ink.opacity(filled ? 0.45 : 0.2)),
                style: StrokeStyle(lineWidth: 0.8, lineCap: .round, lineJoin: .round)
            )
        }
        .frame(width: size, height: size)
        .contentShape(Rectangle())
        .overlay {
            if isSelected {
                InkSketch(
                    path: { rect in
                        HandDrawn.loop(
                            center: CGPoint(x: rect.midX, y: rect.midY),
                            radius: rect.width / 2 - 1,
                            seed: seed,
                            overshoot: 0.2
                        )
                    },
                    color: Theme.claudeOrange,
                    lineWidth: 1.6
                )
                .frame(width: size * 1.8, height: size * 1.8)
                .allowsHitTesting(false)
            }
        }
        .scaleEffect(
                Theme.allowsDisplacement(reduceMotion) && isSelected
                    ? Theme.activityCellSelectedScale
                    : 1
            )
    }
}
