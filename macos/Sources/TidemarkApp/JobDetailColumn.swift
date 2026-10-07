import SwiftUI

struct JobDetailColumn: View {
    @EnvironmentObject private var state: AppState
    @Environment(\.accessibilityReduceMotion) private var reduceMotion

    var body: some View {
        // filteredJobs filters and sorts every job, so it is read once per render.
        let selectedJob = state.filteredJobs.first { $0.id == state.selectedJobID }
        let storyboard = showsStoryboard(selectedJob: selectedJob)
        // An explicit stack rather than a top safe-area inset: the banner has to
        // sit directly under the toolbar, and a conditional inset does not
        // anchor there reliably.
        VStack(spacing: 0) {
            MessagesInset()
            if state.view == .history {
                HistoryActivityChart(
                    buckets: state.historyBuckets,
                    selectedDay: state.selectedHistoryDay,
                    onSelect: { state.selectHistoryDay($0) }
                )
                .padding(.horizontal, 20)
                .padding(.top, 12)
                .padding(.bottom, 4)
                .transition(Theme.insertFromBelow(reduceMotion, offset: Theme.detailOffset))
            }
            Group {
                if let job = selectedJob {
                    ScrollView {
                        // A centred reading column, like a document, with the
                        // Clawd's corner under it at the same width.
                        JobDetail(job: job)
                            .padding(.horizontal, 32)
                            .padding(.top, 22)
                            .padding(.bottom, 24)
                            .frame(maxWidth: Theme.readingWidth + 64, alignment: .leading)
                            .frame(maxWidth: .infinity, alignment: .top)
                    }
                    .id(job.id)
                    .scrollContentBackground(.hidden)
                    .scrollIndicators(.never)
                    // A scroll view touching the toolbar extends under it and
                    // brings a blurred backdrop that resamples the translucent
                    // window, showing as a lighter strip with an edge.  One
                    // point of clearance keeps it below the toolbar.
                    .padding(.top, 1)
                    .transition(Theme.insertFromBelow(reduceMotion, offset: Theme.detailOffset))
                } else if storyboard && !state.jobs.isEmpty {
                    // A fresh page slid in over the list's work.
                    InteractiveEmptyState(
                        title: "再整理一条",
                        art: .clawd,
                        description: "再喂 Clawd 几条链接，按「开工」后进度会出现在左侧列表。",
                        freshSheet: state.newTaskRequests
                    )
                    .transition(Theme.insertFromBelow(reduceMotion, offset: Theme.detailOffset))
                } else {
                    jobBrowserPlaceholder(isHistory: state.view == .history, jobsEmpty: state.jobs.isEmpty) {
                        InteractiveEmptyState(
                            title: "喂 Clawd 几条抖音链接",
                            art: .clawd,
                            description: "⌘V 粘贴、拖到他身上，或复制后点他；可以连喂几条，喂好了按「开工」。"
                        )
                    }
                }
            }
            .frame(maxWidth: .infinity, maxHeight: .infinity)
        }
        .animation(Theme.motion(reduceMotion), value: state.selectedJobID)
        .animation(Theme.motion(reduceMotion), value: state.view)
        .animation(Theme.motion(reduceMotion), value: state.selectedHistoryDay)
        .animation(Theme.motion(reduceMotion), value: state.composingNewTask)
        .modifier(ClawdCornerInset(enabled: state.view == .current && !storyboard))
        .modifier(ClawdPasteMonitor(enabled: state.view == .current && !state.settingsPresented))
    }

    /// The welcome storyboard is up, and its Clawd takes the links: on the
    /// new-task page, or before there are any jobs at all.
    private func showsStoryboard(selectedJob: Job?) -> Bool {
        state.view == .current && selectedJob == nil && (state.jobs.isEmpty || state.composingNewTask)
    }
}
