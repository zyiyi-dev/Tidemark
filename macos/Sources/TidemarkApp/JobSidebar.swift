import SwiftUI

struct JobSidebar: View {
    @EnvironmentObject private var state: AppState
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    @Environment(\.appLanguage) private var appLanguage
    @Environment(\.windowIsFullScreen) private var fullScreen

    private let filterOptions: [(filter: JobFilter, label: String)] = [
        (.all, "全部"),
        (.active, "处理中"),
        (.attention, "需处理"),
        (.succeeded, "成功"),
    ]

    var body: some View {
        // Filtered and sorted once per render, not once per use.
        let jobs = state.filteredJobs
        // A sidebar List fills the whole column and ignores VStack siblings.
        // Never keep an empty List (or an overlay on one) or it eats clicks
        // on 处理中/需处理 after the filter has nothing to show.
        VStack(spacing: 0) {
            filterBar
            Group {
                if jobs.isEmpty {
                    emptyState
                } else {
                    List(selection: Binding(get: { state.selectedJobID }, set: { state.selectJob($0) })) {
                        if state.composingNewTask && state.view == .current {
                            NewTaskRow()
                                .listRowBackground(Color.clear)
                                .transition(Theme.insertFromAbove(reduceMotion, offset: Theme.insertionOffset))
                        }
                        ForEach(jobs) { job in
                            JobRow(job: job)
                                .tag(job.id)
                                .listRowBackground(JobRowBackground(isSelected: state.selectedJobID == job.id))
                                .transition(Theme.insertFromBelow(reduceMotion, offset: Theme.insertionOffset))
                        }
                        if state.view == .current {
                            ListEndMark(text: "今天就这些")
                                .listRowBackground(Color.clear)
                                .selectionDisabled()
                        }
                    }
                    .listStyle(.sidebar)
                    .scrollContentBackground(fullScreen ? .hidden : .automatic)
                }
            }
            .animation(Theme.motion(reduceMotion), value: jobs.map(\.id))
            .animation(Theme.motion(reduceMotion), value: state.selectedHistoryDay)
            .animation(Theme.motion(reduceMotion), value: state.composingNewTask)
        }
        .safeAreaInset(edge: .bottom, spacing: 0) {
            if state.view == .current { IngestLane() }
        }
        // Full screen's page is a dotted notebook; the sidebar is the same
        // paper.
        .background {
            if fullScreen {
                NotebookDots(spreads: false)
                    .ignoresSafeArea()
                    .allowsHitTesting(false)
            }
        }
        .toolbar {
            // `.disabled` on the window root is not relied on to reach
            // toolbar items, which stay visible above the Settings card.
            ToolbarItem { NewTaskToolbarButton().disabled(state.settingsPresented) }
            ToolbarItem {
                Button {
                    Task { await state.switchView() }
                } label: {
                    Label {
                        Text((state.view == .history ? "返回进程" : "查看历史").localizedDisplay(for: appLanguage))
                    } icon: {
                        // A pen clock, or an arrow curling back from history;
                        // each draws itself in as the view flips.
                        InkIcon(kind: state.view == .history ? .back : .clock)
                            .id(state.view)
                    }
                }
                .disabled(state.isSwitchingView || state.settingsPresented)
                .help((state.view == .history ? "回到正在处理的任务" : "查看已录入的历史").localizedDisplay(for: appLanguage))
            }
        }
    }

    @ViewBuilder private var filterBar: some View {
        if state.view == .current {
            GlassSegmentedControl(
                values: filterOptions.map(\.filter),
                selection: $state.filter,
                horizontalPadding: 8
            ) { filter in
                Text(label(for: filter).localizedDisplay(for: appLanguage))
            }
            .padding(.horizontal, 10)
            .padding(.vertical, 8)
            .accessibilityLabel("筛选任务".localizedDisplay(for: appLanguage))
        } else {
            let availableBuckets = HistoryArchive.availableBuckets(in: state.historyBuckets)
            if !availableBuckets.isEmpty {
                Picker("近五个自然月录入".localizedDisplay(for: appLanguage), selection: historyDayBinding) {
                    ForEach(Array(availableBuckets.reversed())) { bucket in
                        Text(bucket.menuTitle(language: appLanguage)).tag(bucket.day)
                    }
                }
                .pickerStyle(.menu)
                .labelsHidden()
                .controlSize(.small)
                .padding(.horizontal, 10)
                .padding(.vertical, 8)
                .accessibilityLabel("近五个自然月录入日期".localizedDisplay(for: appLanguage))
            }
        }
    }

    private func label(for filter: JobFilter) -> String {
        filterOptions.first { $0.filter == filter }?.label ?? ""
    }

    @ViewBuilder private var emptyState: some View {
        jobBrowserPlaceholder(isHistory: state.view == .history, jobsEmpty: state.jobs.isEmpty) {
            // The rows to come, pencilled in where they will appear.
            VStack(spacing: 14) {
                GhostRows()
                VStack(spacing: 4) {
                    Text("暂无任务".localizedDisplay(for: appLanguage))
                        .font(.headline)
                    Text("喂 Clawd 链接并开工后，进度会显示在这里。".localizedDisplay(for: appLanguage))
                        .font(.caption)
                        .foregroundStyle(.secondary)
                        .multilineTextAlignment(.center)
                }
                Spacer(minLength: 0)
            }
            .padding(.horizontal, 12)
            .padding(.top, 6)
            .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .top)
        }
    }

    private var historyDayBinding: Binding<Date> {
        Binding(
            get: {
                state.selectedHistoryDay
                    ?? HistoryArchive.availableBuckets(in: state.historyBuckets).last?.day
                    ?? Calendar.autoupdatingCurrent.startOfDay(for: Date())
            },
            set: { state.selectHistoryDay($0) }
        )
    }
}

/// What the job list and the detail pane show when there is nothing to list
/// or select.  `idle` covers a current view with no jobs at all.
@MainActor @ViewBuilder
func jobBrowserPlaceholder(
    isHistory: Bool,
    jobsEmpty: Bool,
    @ViewBuilder idle: () -> some View
) -> some View {
    if isHistory && jobsEmpty {
        InteractiveEmptyState(
            title: "最近五个自然月暂无历史记录",
            art: .doodle(.tray),
            description: "成功和失败的记录会按本机日期显示在这里。"
        )
    } else if isHistory {
        InteractiveEmptyState(
            title: "这一天暂无记录",
            art: .doodle(.calendar),
            description: "这一天没有成功或失败的记录。"
        )
    } else if !jobsEmpty {
        InteractiveEmptyState(
            title: "此筛选下暂无任务",
            art: .doodle(.tray),
            description: "切换左侧筛选条件可查看其他任务。"
        )
    } else {
        idle()
    }
}

/// ⌘N: back to the welcome page and Clawd, whatever the list holds.
/// The pen plus takes a quarter turn and draws itself again on each press.
private struct NewTaskToolbarButton: View {
    @EnvironmentObject private var state: AppState
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    @Environment(\.appLanguage) private var appLanguage
    @State private var presses = 0

    var body: some View {
        Button {
            presses += 1
            Task { await state.startNewTask() }
        } label: {
            Label {
                Text("新建整理".localizedDisplay(for: appLanguage))
            } icon: {
                InkIcon(kind: .plus, replay: presses)
                    .rotationEffect(.degrees(Theme.allowsDisplacement(reduceMotion) ? Double(presses) * 90 : 0))
                    .animation(Theme.motion(reduceMotion, Theme.knobSlide), value: presses)
            }
        }
        .keyboardShortcut("n", modifiers: .command)
        .disabled(state.isSwitchingView)
        .help("新建整理（⌘N）".localizedDisplay(for: appLanguage))
    }
}

/// The new task's place at the head of the list while its page is open: a
/// pencilled dashed slot with a plus, a card still to be filled in.
private struct NewTaskRow: View {
    @Environment(\.appLanguage) private var appLanguage

    var body: some View {
        HStack(spacing: 10) {
            InkIcon(kind: .plus)
                .scaleEffect(0.8)
            Text("新的整理".localizedDisplay(for: appLanguage))
                .font(.body.weight(.medium))
                .foregroundStyle(.secondary)
            Spacer(minLength: 0)
        }
        .padding(.horizontal, 8)
        .padding(.vertical, 9)
        .background {
            SketchShape { rect in
                HandDrawn.roundedRect(rect.insetBy(dx: 0.5, dy: 0.5), radius: 9, wobble: 0.6, seed: 19)
            }
            .stroke(Theme.ink.opacity(0.4), style: StrokeStyle(lineWidth: 1, lineCap: .round, dash: [3, 4]))
        }
        .padding(.vertical, 2)
        .accessibilityElement(children: .combine)
    }
}

private struct JobRowBackground: View {
    let isSelected: Bool

    var body: some View {
        // Opaque on purpose: the native selection draws behind the row
        // background, and anything translucent lets it show through.
        RoundedRectangle(cornerRadius: 9, style: .continuous)
            .fill(isSelected ? Theme.rowSelection : Color.clear)
            .overlay {
                // Gone round once in pencil, drawn as the row is picked.
                if isSelected {
                    InkSketch(
                        path: { rect in
                            HandDrawn.roundedRect(
                                rect.insetBy(dx: 0.5, dy: 0.5).offsetBy(dx: 0.8, dy: 0.8),
                                radius: 9, wobble: 0.6, seed: 17
                            )
                        },
                        color: Theme.ink.opacity(0.3),
                        lineWidth: 1
                    )
                }
            }
            .padding(.horizontal, 6)
            .padding(.vertical, 1)
    }
}

private struct JobRow: View {
    let job: Job
    @EnvironmentObject private var state: AppState
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    @Environment(\.appLanguage) private var appLanguage

    var body: some View {
        HStack(alignment: .firstTextBaseline, spacing: 10) {
            StatusGlyph(status: job.status)
                .alignmentGuide(.firstTextBaseline) { $0[VerticalAlignment.center] + 4 }
            VStack(alignment: .leading, spacing: 3) {
                Text(job.displayTitle(for: appLanguage))
                    .font(.body.weight(.medium))
                    .lineLimit(2)
                HStack(spacing: 6) {
                    Text(job.status.label.localizedDisplay(for: appLanguage))
                    if job.status.isActive {
                        Text("\(Int(job.progress ?? 0))%")
                            .font(Theme.numeric())
                            .contentTransition(.numericText())
                    } else if state.view == .history, let time = HistoryArchive.listTimeText(for: job) {
                        Text(time)
                            .font(Theme.numeric())
                    } else {
                        if job.status == .succeeded, let category = job.category, !category.isEmpty {
                            Text(category).truncationMode(.middle)
                        }
                        if let instant = job.ingestInstant {
                            // Re-rendered each minute so "3 分钟前" does not go stale.
                            TimelineView(.everyMinute) { _ in
                                Text(instant, format: .relative(presentation: .named).locale(appLanguage.locale))
                            }
                        }
                    }
                }
                .lineLimit(1)
                .font(.caption)
                .foregroundStyle(.secondary)
                .animation(Theme.motion(reduceMotion, Theme.hover), value: job.progress)
                if job.status.isActive {
                    // The detail page's road in miniature.
                    MiniRoad(snapshot: job.knowledgeFlow, isLive: job.status.isProcessing)
                        .frame(maxWidth: 150)
                        .padding(.top, 3)
                        .transition(.opacity)
                }
            }
        }
        .padding(.vertical, 5)
        // The selection plate is a light neutral grey, so selected rows keep
        // their ordinary text colours instead of the white used on accent.
        .environment(\.backgroundProminence, .standard)
    }
}

/// The sidebar's floor: Clawd scuttles along it while videos are being
/// ingested, strolls while some wait, cheers when one lands, and naps when
/// there is nothing to do.  Today's stored notes are counted beside him in
/// pen strokes.  His bowl sits at the end of the road: links dropped there,
/// or anywhere on the lane, or on the clipboard when he is clicked, are fed
/// to him.
private struct IngestLane: View {
    @EnvironmentObject private var state: AppState
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    @Environment(\.appLanguage) private var appLanguage
    @State private var cheering = false
    @State private var cheerGeneration = 0
    @State private var hungry = false
    @State private var cue = ClawdCue()

    var body: some View {
        VStack(alignment: .leading, spacing: 6) {
            HStack(alignment: .bottom, spacing: 2) {
                LivelyClawd(mode: mode, cell: 2.4, road: [.plain], cue: cue, onTap: feedFromClipboard)
                FeedingBowl(active: hungry)
                    .frame(width: 34, height: 22)
                    .padding(.bottom, 1)
            }
            .help(ClawdFeeding.hint.localizedDisplay(for: appLanguage))
            HStack(alignment: .center, spacing: 6) {
                Text((hungry ? "松手，喂给 Clawd" : summary).resolved(appLanguage))
                    .contentTransition(.opacity)
                Spacer(minLength: 8)
                if storedToday > 0 {
                    Text("今天".localizedDisplay(for: appLanguage))
                    InkTally(count: min(storedToday, Self.tallyLimit), size: 10)
                        .accessibilityElement()
                        .accessibilityLabel("今天录入 {count} 条".localizedDisplay(for: appLanguage, ["count": .number(storedToday)]))
                }
            }
            .font(.caption)
            .foregroundStyle(.secondary)
        }
        .padding(.horizontal, 16)
        .padding(.top, 10)
        .padding(.bottom, 12)
        .frame(maxWidth: .infinity, alignment: .leading)
        .contentShape(Rectangle())
        .feedsClawd(hungry: $hungry) { text in ClawdFeeding.serve(text, cue: $cue, to: state) }
        .animation(Theme.motion(reduceMotion, Theme.hover), value: hungry)
        .onChange(of: storedCount) { previous, current in
            if current > previous { cheer() }
        }
        .accessibilityElement(children: .combine)
        .accessibilityAction(named: "用剪贴板里的链接喂 Clawd".localizedDisplay(for: appLanguage)) { _ = feedFromClipboard() }
    }

    private func feedFromClipboard() -> Bool {
        guard let text = ClawdFeeding.clipboardLinks() else { return false }
        ClawdFeeding.serve(text, cue: $cue, to: state)
        return true
    }

    private var processing: Int { state.jobs.filter(\.status.isProcessing).count }
    private var queued: Int { state.jobs.filter { $0.status == .queued }.count }
    private var storedCount: Int { state.jobs.filter { $0.status == .succeeded }.count }
    private var storedToday: Int {
        state.jobs.filter { job in
            job.status == .succeeded && job.ingestInstant.map(Calendar.autoupdatingCurrent.isDateInToday) == true
        }.count
    }
    /// Four groups of five fit beside the summary in the narrowest sidebar.
    private static let tallyLimit = 20

    private var mode: ClawdStage.Mode {
        if hungry { return .hungry }
        if cheering { return .cheering }
        if processing > 0 { return .fetching }
        return queued > 0 ? .idle : .sleeping
    }

    private var summary: AppText {
        if processing > 0 { return .localized("正在录入 {count} 个视频", ["count": .number(processing)]) }
        if queued > 0 { return .localized("{count} 个视频排队中", ["count": .number(queued)]) }
        return "空闲"
    }

    private func cheer() {
        cheerGeneration &+= 1
        let generation = cheerGeneration
        cheering = true
        Task { @MainActor in
            try? await Task.sleep(for: .milliseconds(Int(Theme.clawdCheerDuration * 1000)))
            guard cheerGeneration == generation else { return }
            cheering = false
        }
    }
}
