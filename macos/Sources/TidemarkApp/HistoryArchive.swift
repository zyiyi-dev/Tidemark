import Foundation

enum ISOStamp {
    static func localDateTimeText(_ value: String?, timeZone: TimeZone = .autoupdatingCurrent) -> String? {
        guard let date = parse(value) else { return nil }
        let formatter = DateFormatter()
        formatter.locale = Locale(identifier: "en_US_POSIX")
        formatter.calendar = Calendar(identifier: .gregorian)
        formatter.timeZone = timeZone
        formatter.dateFormat = "yyyy-MM-dd HH:mm"
        return formatter.string(from: date)
    }

    static func parse(_ value: String?) -> Date? {
        guard let raw = value?.trimmingCharacters(in: .whitespacesAndNewlines), !raw.isEmpty else {
            return nil
        }
        return isoDate(raw)
    }

    /// Built once: the job list parses every row's timestamps on each render.
    /// Configured here and only read afterwards; ISO8601DateFormatter parsing
    /// is thread-safe.
    nonisolated(unsafe) private static let parsers: [ISO8601DateFormatter] = [
        [.withInternetDateTime, .withFractionalSeconds, .withColonSeparatorInTimeZone],
        [.withInternetDateTime, .withColonSeparatorInTimeZone],
        [.withInternetDateTime, .withFractionalSeconds],
        [.withInternetDateTime],
    ].map { (options: ISO8601DateFormatter.Options) in
        let formatter = ISO8601DateFormatter()
        formatter.formatOptions = options
        return formatter
    }

    private static func isoDate(_ raw: String) -> Date? {
        parsers.lazy.compactMap { $0.date(from: raw) }.first
    }
}

extension Job {
    var ingestInstant: Date? {
        ISOStamp.parse(completedAt) ?? ISOStamp.parse(updatedAt) ?? ISOStamp.parse(createdAt)
    }
}

struct HistoryDayBucket: Identifiable, Equatable, Sendable {
    var id: Date { day }
    let day: Date
    let jobs: [Job]
    let count: Int
    let intensity: Int

    func shortDateText(calendar: Calendar = .autoupdatingCurrent, language: AppLanguage = .chinese) -> String {
        let parts = calendar.dateComponents([.month, .day], from: day)
        if language == .english { return "\(parts.month ?? 0)/\(parts.day ?? 0)" }
        return "\(parts.month ?? 0) 月 \(parts.day ?? 0) 日"
    }

    func fullDateText(calendar: Calendar = .autoupdatingCurrent, language: AppLanguage = .chinese) -> String {
        let parts = calendar.dateComponents([.year, .month, .day], from: day)
        if language == .english { return "\(parts.year ?? 0)/\(parts.month ?? 0)/\(parts.day ?? 0)" }
        return "\(parts.year ?? 0)年\(parts.month ?? 0)月\(parts.day ?? 0)日"
    }

    func menuTitle(calendar: Calendar = .autoupdatingCurrent, language: AppLanguage = .chinese) -> String {
        if language == .english { return "\(shortDateText(calendar: calendar, language: language)) · \(count) entries" }
        return "\(shortDateText(calendar: calendar)) · \(count) 条"
    }

    func helpText(calendar: Calendar = .autoupdatingCurrent, language: AppLanguage = .chinese) -> String {
        if language == .english { return "\(fullDateText(calendar: calendar, language: language)) · \(count) entries" }
        return "\(fullDateText(calendar: calendar)) · \(count) 条录入"
    }

    func accessibilityLabel(isSelected: Bool, calendar: Calendar = .autoupdatingCurrent, language: AppLanguage = .chinese) -> String {
        if language == .english {
            return "\(fullDateText(calendar: calendar, language: language)), \(count) entries\(isSelected ? ", selected" : "")"
        }
        let selected = isSelected ? "，已选择" : ""
        return "\(fullDateText(calendar: calendar))，\(count) 条录入\(selected)"
    }
}

struct HistoryMonthMarker: Identifiable, Equatable, Sendable {
    var id: Date { day }
    let day: Date
    let column: Int
}

enum HistoryCalendarGrid {
    static func gridStart(
        for buckets: [HistoryDayBucket],
        calendar: Calendar = .autoupdatingCurrent
    ) -> Date? {
        guard let first = buckets.first?.day else { return nil }
        let daysSinceSunday = calendar.component(.weekday, from: first) - 1
        return calendar.date(byAdding: .day, value: -daysSinceSunday, to: first)
    }

    static func position(
        of day: Date,
        gridStart: Date,
        calendar: Calendar = .autoupdatingCurrent
    ) -> (column: Int, row: Int) {
        let offset = calendar.dateComponents([.day], from: gridStart, to: day).day ?? 0
        return (max(0, offset / 7), max(0, calendar.component(.weekday, from: day) - 1))
    }

    static func weekCount(
        for buckets: [HistoryDayBucket],
        calendar: Calendar = .autoupdatingCurrent
    ) -> Int {
        guard let start = gridStart(for: buckets, calendar: calendar),
              let last = buckets.last?.day else { return 0 }
        return position(of: last, gridStart: start, calendar: calendar).column + 1
    }

    static func monthMarkers(
        for buckets: [HistoryDayBucket],
        calendar: Calendar = .autoupdatingCurrent
    ) -> [HistoryMonthMarker] {
        guard let start = gridStart(for: buckets, calendar: calendar) else { return [] }
        return buckets.enumerated().compactMap { index, bucket in
            let isFirstMonth = index == 0
            let changedMonth = index > 0
                && !calendar.isDate(bucket.day, equalTo: buckets[index - 1].day, toGranularity: .month)
            guard isFirstMonth || changedMonth else { return nil }
            return HistoryMonthMarker(
                day: bucket.day,
                column: position(of: bucket.day, gridStart: start, calendar: calendar).column
            )
        }
    }
}

enum HistoryArchive {
    static let windowMonths = 5

    static func windowStart(
        now: Date = Date(),
        calendar: Calendar = .autoupdatingCurrent
    ) -> Date? {
        // The worker counts the window in Gregorian months; only the time zone
        // follows the user. Dates are still shown in the user's own calendar.
        var gregorian = Calendar(identifier: .gregorian)
        gregorian.timeZone = calendar.timeZone
        let today = gregorian.startOfDay(for: now)
        guard let currentMonth = gregorian.dateInterval(of: .month, for: today)?.start else {
            return nil
        }
        return gregorian.date(byAdding: .month, value: -(windowMonths - 1), to: currentMonth)
    }

    static func buckets(
        jobs: [Job],
        now: Date = Date(),
        calendar: Calendar = .autoupdatingCurrent
    ) -> [HistoryDayBucket] {
        let today = calendar.startOfDay(for: now)
        guard let start = windowStart(now: now, calendar: calendar),
              let dayCount = calendar.dateComponents([.day], from: start, to: today).day else {
            return []
        }
        var grouped: [Date: [Job]] = [:]
        for job in jobs {
            guard let day = day(of: job, calendar: calendar), day >= start, day <= today else { continue }
            grouped[day, default: []].append(job)
        }
        let maxCount = grouped.values.map(\.count).max() ?? 0
        return (0...dayCount).compactMap { offset in
            guard let day = calendar.date(byAdding: .day, value: offset, to: start) else { return nil }
            let dayJobs = (grouped[day] ?? []).sorted(by: jobOrder)
            return HistoryDayBucket(
                day: day,
                jobs: dayJobs,
                count: dayJobs.count,
                intensity: intensity(count: dayJobs.count, maxCount: maxCount)
            )
        }
    }

    static func availableBuckets(in buckets: [HistoryDayBucket]) -> [HistoryDayBucket] {
        buckets.filter { $0.count > 0 }
    }

    static func intensity(count: Int, maxCount: Int) -> Int {
        guard count > 0, maxCount > 0 else { return 0 }
        let scaled = Int((Double(count) / Double(maxCount) * 4.0).rounded(.up))
        return min(4, max(1, scaled))
    }

    static func day(of job: Job, calendar: Calendar = .autoupdatingCurrent) -> Date? {
        guard let instant = job.ingestInstant else { return nil }
        return calendar.startOfDay(for: instant)
    }

    static func jobOrder(_ left: Job, _ right: Job) -> Bool {
        if let leftDate = left.ingestInstant, let rightDate = right.ingestInstant, leftDate != rightDate {
            return leftDate > rightDate
        }
        return left.id > right.id
    }

    static func jobs(
        on day: Date,
        in jobs: [Job],
        calendar: Calendar = .autoupdatingCurrent
    ) -> [Job] {
        let target = calendar.startOfDay(for: day)
        return jobs.filter { self.day(of: $0, calendar: calendar) == target }.sorted(by: jobOrder)
    }

    static func defaultDay(in buckets: [HistoryDayBucket]) -> Date? {
        buckets.reversed().first(where: { $0.count > 0 })?.day
    }

    static func reconciledDay(
        selected: Date?,
        buckets: [HistoryDayBucket],
        calendar: Calendar = .autoupdatingCurrent
    ) -> Date? {
        if let selected {
            let selectedDay = calendar.startOfDay(for: selected)
            if buckets.contains(where: { $0.day == selectedDay && $0.count > 0 }) {
                return selectedDay
            }
        }
        return defaultDay(in: buckets)
    }

    static func latestJobID(
        on day: Date,
        jobs: [Job],
        calendar: Calendar = .autoupdatingCurrent
    ) -> String? {
        self.jobs(on: day, in: jobs, calendar: calendar).first?.id
    }

    /// The day and job to show after the history list changed: the selected
    /// job while it is still on the reconciled day, else that day's newest.
    static func reconciledSelection(
        day selectedDay: Date?,
        jobID selectedJobID: String?,
        in jobs: [Job]
    ) -> (day: Date?, jobID: String?) {
        let day = reconciledDay(selected: selectedDay, buckets: buckets(jobs: jobs))
        let visibleIDs = Set(day.map { self.jobs(on: $0, in: jobs).map(\.id) } ?? [])
        if let selectedJobID, visibleIDs.contains(selectedJobID) {
            return (day, selectedJobID)
        }
        return (day, day.flatMap { latestJobID(on: $0, jobs: jobs) })
    }

    static func listTimeText(for job: Job, calendar: Calendar = .autoupdatingCurrent) -> String? {
        guard let instant = job.ingestInstant else { return nil }
        let formatter = DateFormatter()
        formatter.calendar = calendar
        formatter.timeZone = calendar.timeZone
        formatter.locale = .autoupdatingCurrent
        formatter.setLocalizedDateFormatFromTemplate("Hm")
        return formatter.string(from: instant)
    }
}

