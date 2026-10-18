import SwiftUI

struct JobDetail: View {
    @EnvironmentObject private var state: AppState
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    @Environment(\.appLanguage) private var appLanguage
    let job: Job
    @State private var displayedStage: KnowledgeFlowStage?
    @State private var celebrated = false
    @State private var storePulse = false
    @State private var storePulseGeneration = 0
    @State private var showingMoveMap = false
    private var displayedResearch: ResearchState {
        job.liveResearchState(draft: state.jobDrafts[job.id])
    }

    private var displayedFindings: [ResearchFinding] {
        job.liveResearchFindings(draft: state.jobDrafts[job.id])
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 22) {
            titleBlock
            statusPanel
            statsRow
            if displayedResearch.hasContent {
                ResearchStatusCard(state: displayedResearch)
            }
            if !state.hasDraft(for: job),
               !displayedFindings.isEmpty || displayedResearch.hasContent {
                ResearchFindingsCard(findings: displayedFindings)
            }
            ResearchActionBar(job: job)
                .disabled(state.jobActionsLocked(job))
            if state.hasDraft(for: job) {
                Text("重新核实只更新证据，不会覆盖已编辑正文。".localizedDisplay(for: appLanguage))
                    .font(.caption)
                    .foregroundStyle(.secondary)
                DraftReviewView(job: job)
            }
            if let path = job.finalPath ?? (job.status == .needsAction ? job.targetPath : nil), !path.isEmpty {
                HStack(alignment: .top, spacing: 12) {
                    InkDoodle(kind: .folder, size: 26)
                    VStack(alignment: .leading, spacing: 6) {
                        Text("写入位置").font(.caption.weight(.semibold)).foregroundStyle(.secondary)
                        Text(path).font(.callout).textSelection(.enabled)
                    }
                }
                .documentSection()
            }
            if !job.unresolvedWarnings.isEmpty, !state.hasDraft(for: job) {
                WarningList(
                    title: job.details?.warningsAcknowledged == true ? "质量提示（已人工核对）" : "质量提示",
                    warnings: job.unresolvedWarnings
                )
                .documentSection()
                .accessibilityElement(children: .combine)
                .accessibilityLabel("质量提示".localizedDisplay(for: appLanguage))
            }
            if let reason = job.details?.categoryReason, !reason.isEmpty {
                DisclosureGroup("分类与处理详情".localizedDisplay(for: appLanguage)) {
                    VStack(alignment: .leading, spacing: 5) {
                        Text("分类依据").font(.caption).foregroundStyle(.secondary)
                        Text("计划目录：{category}".localizedDisplay(for: appLanguage, ["category": .verbatim(job.category ?? "待归类")])).font(.callout)
                        Text(reason).font(.callout).foregroundStyle(.secondary)
                        Text((job.details?.authorPreferenceProvided == true
                             ? "作者目录偏好：已提供给分类模型"
                             : "作者目录偏好：未使用").localizedDisplay(for: appLanguage))
                            .font(.caption).foregroundStyle(.tertiary)
                        let metadata = job.details?.vaultMetadataMatches ?? 0
                        let excerpts = job.details?.vaultExcerptMatches ?? 0
                        let chars = job.details?.vaultExcerptChars ?? 0
                        Text("相关元数据 {metadata} 篇 · 正文摘录 {excerpts} 篇 / {chars} 字".localizedDisplay(
                            for: appLanguage, ["metadata": .number(metadata), "excerpts": .number(excerpts), "chars": .number(chars)]
                        ))
                            .font(.caption).foregroundStyle(.tertiary)
                        if let candidate = job.details?.categoryCandidate,
                           !candidate.isEmpty, candidate != job.category {
                            Text("建议新分类：{category}".localizedDisplay(for: appLanguage, ["category": .verbatim(candidate)]))
                                .font(.caption).foregroundStyle(Theme.warning)
                        }
                    }
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .padding(.top, 8)
                }
                .font(.callout)
                .documentSection()
            }
            JourneyLogView(job: job, snapshot: gatedSnapshot)
            if let feedback = state.jobFeedback[job.id] {
                HStack(alignment: .firstTextBaseline, spacing: 8) {
                    // A fresh mark, drawn in, for every new message.
                    InkGlyph(kind: feedback.isError ? .problem : .success)
                        .alignmentGuide(.firstTextBaseline) { $0[VerticalAlignment.center] + 4 }
                        .id(feedback.message)
                    Text(feedback.message.resolved(appLanguage))
                        .feedbackStyle(isError: feedback.isError)
                }
                .transition(.opacity)
            }
            PageEndFlourish()
                .frame(maxWidth: .infinity)
                .padding(.top, 8)
        }
        .animation(Theme.motion(reduceMotion, Theme.hover), value: state.jobFeedback[job.id])
        .onAppear(perform: syncFlow)
        .task(id: "\(job.id)-\(job.canCommit)") {
            if job.canCommit {
                await state.loadDraft(job)
            }
        }
        .onChange(of: job.status, initial: false) { previous, current in
            if KnowledgeFlow.shouldResetProgress(from: previous, to: current) {
                celebrated = false
                storePulse = false
                storePulseGeneration &+= 1
            }
            advanceFlow(previousStatus: previous)
            if KnowledgeFlow.shouldCelebrate(from: previous, to: current, alreadyPlayed: celebrated) {
                celebrated = true
                pulseStoreNode()
            }
        }
        .onChange(of: job.stage) { _, _ in advanceFlow(previousStatus: job.status) }
        .accessibilityElement(children: .contain)
    }

    /// Title and actions on one line, the source and the filing facts
    /// quietly underneath.
    private var titleBlock: some View {
        VStack(alignment: .leading, spacing: 8) {
            HStack(alignment: .top, spacing: 16) {
                Text(job.displayTitle(for: appLanguage))
                    .font(.system(size: 26, weight: .semibold))
                    .lineLimit(3)
                    .fixedSize(horizontal: false, vertical: true)
                    .frame(maxWidth: .infinity, alignment: .leading)
                actions
                    .fixedSize()
            }
            // The same orange pen stroke that underlines the welcome page,
            // a little different for every job.
            HandDrawnRule(style: .squiggle, color: Theme.handDrawnOrange, lineWidth: 2, seed: titleSeed)
                .frame(width: 64, height: 8)
                .padding(.bottom, 2)
            if let url = URL(string: job.link), !job.link.isEmpty {
                Link(destination: url) {
                    InkLinkLabel(title: job.link).font(.caption).lineLimit(1).truncationMode(.middle)
                }
                .foregroundStyle(.secondary)
            }
            let facts = factValues
            if !facts.isEmpty {
                Text(facts.map { $0.resolved(appLanguage) }.joined(separator: "  ·  "))
                    .font(.caption)
                    .foregroundStyle(.secondary)
                    .fixedSize(horizontal: false, vertical: true)
            }
        }
    }

    private var titleSeed: Int {
        job.id.unicodeScalars.reduce(0) { ($0 &* 31 &+ Int($1.value)) % 9_973 }
    }

    /// Clawd on the pipeline road, saying what the worker is doing, and the
    /// failure in its place when there is one.
    private var statusPanel: some View {
        VStack(alignment: .leading, spacing: 14) {
            KnowledgeFlowStatus(
                snapshot: gatedSnapshot,
                mode: clawdMode,
                isLive: job.status.isProcessing,
                celebrating: storePulse,
                speech: clawdSpeech
            )
            HStack(alignment: .firstTextBaseline, spacing: 12) {
                Spacer(minLength: 8)
                VStack(alignment: .trailing, spacing: 4) {
                    // A percentage only means something while the job moves.
                    if job.status.isActive, !job.researchState.isActiveResearch {
                        HStack(spacing: 8) {
                            InkProgressRing(
                                progress: min(max(job.progress ?? 0, 0), 100) / 100,
                                isLive: job.status.isProcessing
                            )
                            .frame(width: 22, height: 22)
                            Text("\(Int(min(max(job.progress ?? 0, 0), 100)))%")
                                .font(.title3.weight(.semibold).monospacedDigit())
                                .contentTransition(.numericText())
                        }
                    }
                    if !panelTimeLabel.isEmpty {
                        Text(panelTimeLabel.localizedDisplay(for: appLanguage))
                            .font(Theme.numeric())
                            .foregroundStyle(.secondary)
                            .contentTransition(.opacity)
                    }
                }
            }
            if let error = job.error {
                // Opacity only: selectable text is hosted in its own AppKit
                // view, and a scale transition writes its transform straight
                // onto that view's backing layer. Upside-down error text was
                // reported there.
                HStack(alignment: .firstTextBaseline, spacing: 8) {
                    InkGlyph(kind: .problem)
                        .alignmentGuide(.firstTextBaseline) { $0[VerticalAlignment.center] + 4 }
                    Text(error.resolved(appLanguage))
                        .feedbackStyle(isError: true)
                }
                .fixedSize(horizontal: false, vertical: true)
                .transition(.opacity)
            }
        }
        .contentCard(padding: 20)
        .animation(Theme.motion(reduceMotion, Theme.layout), value: gatedSnapshot.stage)
        .animation(Theme.motion(reduceMotion, Theme.hover), value: job.progress)
        .animation(Theme.motion(reduceMotion, Theme.hover), value: job.status)
    }

    /// What Clawd is up to in the status card: each stage is its own act.
    private var clawdMode: ClawdStage.Mode {
        switch job.status {
        case .queued: .sleeping
        case .downloading: .fetching
        case .transcribing: .transcribing
        case .analyzing: .thinking
        case .verifying: .verifying
        case .organizing: .storing
        case .awaitingConfirmation: .asking
        case .succeeded: .done
        case .failed, .needsAction: .trouble
        case .cancelled, .unknown: .stopped
        }
    }

    /// No status word: the stage names under the road and Clawd's act
    /// already say it.  What the worker is doing right now does not, so
    /// Clawd says it; once stored, he says where the note went.
    private var clawdSpeech: String? {
        if job.status == .succeeded {
            guard let category = job.category, !category.isEmpty else { return "已入库".localizedDisplay(for: appLanguage) }
            return "放进了「{category}」".localizedDisplay(for: appLanguage, ["category": .verbatim(category)])
        }
        guard showsStage, job.error == nil else { return nil }
        return (job.stage ?? "等待处理").resolved(appLanguage)
    }

    /// Live jobs count time; finished ones say when they were stored.  The
    /// total lives in the stats row.
    private var panelTimeLabel: String {
        job.status.isActive ? durationLabel : timeLabel
    }

    private var gatedSnapshot: KnowledgeFlowSnapshot {
        var snapshot = job.knowledgeFlow
        snapshot.stage = displayedStage ?? snapshot.stage
        return snapshot
    }

    /// Shown only while the job is active.
    private var durationLabel: String {
        if let total = job.details?.stageTimings?["total"], total > 0 {
            return "已耗时 ".localizedDisplay(for: appLanguage)
                + AppLocalization.duration(total, language: appLanguage)
        }
        let keys = KnowledgeFlow.timingKeys(for: gatedSnapshot.stage)
        if let seconds = keys.compactMap({ job.details?.stageTimings?[$0] }).first(where: { $0 > 0 }) {
            return "本阶段 ".localizedDisplay(for: appLanguage)
                + AppLocalization.duration(seconds, language: appLanguage)
        }
        if timeLabel.isEmpty { return "计时中" }
        return timeLabel
    }

    /// A failed or cancelled job's stage is where it stopped, not what it is
    /// doing, so the line would read as still in progress; a stored job's
    /// stage only repeats the headline.
    private var showsStage: Bool {
        switch job.status {
        case .failed, .cancelled, .succeeded: false
        default: true
        }
    }

    private var searchTotal: Int {
        job.researchState.searchCount > 0 ? job.researchState.searchCount : (job.searchCount ?? 0)
    }

    private func syncFlow() {
        displayedStage = job.knowledgeFlow.stage
        if job.status == .succeeded { celebrated = true }
    }

    private func advanceFlow(previousStatus: JobStatus?) {
        let snapshot = job.knowledgeFlow
        displayedStage = KnowledgeFlow.displayed(
            incoming: snapshot.stage,
            previousDisplayed: displayedStage,
            previousStatus: previousStatus,
            currentStatus: job.status
        )
    }

    private func pulseStoreNode() {
        storePulseGeneration &+= 1
        let generation = storePulseGeneration
        storePulse = true
        guard Theme.allowsDisplacement(reduceMotion) else {
            storePulse = false
            return
        }
        Task { @MainActor in
            try? await Task.sleep(for: .milliseconds(Int(Theme.clawdCheerDuration * 1000)))
            guard storePulseGeneration == generation else { return }
            storePulse = false
        }
    }

    /// The numbers worth reading at a glance, set large with small labels,
    /// like a spec sheet rather than a row of tags.  Each has an ink doodle
    /// that draws itself in, one after another, when the page opens.
    @ViewBuilder private var statsRow: some View {
        let values = statValues
        if !values.isEmpty {
            HStack(alignment: .center, spacing: 12) {
                ForEach(Array(values.enumerated()), id: \.element) { index, stat in
                    StatCell(stat: stat, delay: Double(index) * Theme.inkDrawStagger)
                }
            }
            .padding(.horizontal, 4)
        }
    }

    private struct Stat: Hashable {
        let value: String
        let label: String
        let doodle: InkDoodle.Kind
        var detail: AppText = ""
    }

    /// One figure; its doodle redraws when the pointer comes by.
    private struct StatCell: View {
        let stat: Stat
        let delay: Double
        @Environment(\.appLanguage) private var appLanguage
        @State private var visits = 0

        var body: some View {
            HStack(spacing: 10) {
                InkDoodle(kind: stat.doodle, delay: delay, replay: visits)
                VStack(alignment: .leading, spacing: 3) {
                    Text(stat.value)
                        .font(.system(size: 22, weight: .semibold).monospacedDigit())
                        .lineLimit(1)
                        .minimumScaleFactor(0.75)
                        .contentTransition(.numericText())
                    Text(stat.label.localizedDisplay(for: appLanguage))
                        .font(.caption)
                        .foregroundStyle(.secondary)
                }
            }
            .frame(maxWidth: .infinity, alignment: .leading)
            .contentShape(Rectangle())
            .onHover { if $0 { visits += 1 } }
            .help(stat.detail.resolved(appLanguage))
        }
    }

    private var statValues: [Stat] {
        var result: [Stat] = []
        if let total = job.details?.stageTimings?["total"], total > 0 {
            result.append(Stat(value: AppLocalization.duration(total, language: appLanguage), label: "耗时", doodle: .clock))
        }
        if searchTotal > 0 { result.append(Stat(value: "\(searchTotal)", label: "搜索", doodle: .magnifier)) }
        if job.researchState.readCount > 0 { result.append(Stat(value: "\(job.researchState.readCount)", label: "读页", doodle: .page)) }
        if job.tokenTotal > 0 {
            result.append(Stat(
                value: Self.compactCount(job.tokenTotal),
                label: "tokens",
                doodle: .coins,
                detail: .localized("输入 {input} · 输出 {output}", ["input": .number(job.inputTokens ?? 0), "output": .number(job.outputTokens ?? 0)])
            ))
        }
        if let seconds = job.asrSeconds, seconds > 0 {
            result.append(Stat(value: AppLocalization.duration(seconds, language: appLanguage), label: "音频", doodle: .wave))
        }
        return result
    }

    /// 86839 → 86.8k.  Exact counts stay in the tooltip.
    static func compactCount(_ value: Int) -> String {
        switch value {
        case ..<1000: "\(value)"
        case ..<1_000_000: String(format: "%.1fk", Double(value) / 1000)
        default: String(format: "%.1fM", Double(value) / 1_000_000)
        }
    }

    /// Filing facts, read as one quiet line under the title.
    private var factValues: [AppText] {
        var result: [AppText] = []
        if let category = job.category { result.append(.localized("归档 {category}", ["category": .verbatim(category)])) }
        switch job.details?.transcriptSource {
        case "subtitles": result.append("用作者字幕")
        case "cloud": result.append("云端转写")
        case "qwen3": result.append("本机 Qwen3-ASR 转写")
        case "apple": result.append("本机 Apple 转写")
        default: break
        }
        if let error = job.details?.visualError {
            result.append(.localized("画面理解未完成：{reason}", ["reason": error]))
        } else if let findings = job.details?.visualFindings {
            result.append(findings > 0 ? .localized("画面补充 {count} 条", ["count": .number(findings)]) : "画面无需补充")
        }
        if job.details?.reviewUsed == true {
            result.append(.verbatim(reviewStatusChip(job.details?.reviewStatus)))
        } else if job.details?.reviewUsed == false {
            result.append("未触发内容复核")
        }
        if job.details?.repairUsed == true { result.append("已二次修复") }
        else if job.details?.repairUsed == false { result.append("未二次修复") }
        if job.unresolvedCount > 0 { result.append(.localized("质量提示 {count} 项", ["count": .number(job.unresolvedCount)])) }
        return result
    }

    private func reviewStatusChip(_ status: String?) -> String {
        let (chinese, english) = switch status {
        case "pass": ("内容复核 已通过", "Content review passed")
        case "corrected": ("内容复核 已修订", "Content review corrected")
        case "blocked": ("内容复核 未通过", "Content review needs attention")
        case "unavailable": ("内容复核 未完成", "Content review unavailable")
        default: ("内容复核 已完成", "Content review finished")
        }
        return appLanguage == .chinese ? chinese : english
    }

    /// The next step as the one prominent button; everything else, with the
    /// destructive actions last, behind "…".
    private var actions: some View {
        HStack(spacing: 8) {
            if job.canReveal {
                Button(revealLabel.localizedDisplay(for: appLanguage)) { Task { await state.reveal(job) } }
                    .primaryActionStyle()
            } else if job.canRetry && !job.isResearchPaused {
                Button("重新尝试") { Task { await state.retry(job) } }
                    .primaryActionStyle()
            }
            if job.canCancel { Button("取消排队") { Task { await state.cancel(job) } } }
            if job.canStop {
                Button("停止") { Task { await state.stop(job) } }
                    .help("停止后任务记为失败；重新尝试时保留已完成的步骤。".localizedDisplay(for: appLanguage))
            }
            if hasMoreActions {
                Menu {
                    moreActions
                } label: {
                    Image(systemName: "ellipsis")
                        .frame(height: 16)
                }
                .menuIndicator(.hidden)
                .help("更多操作".localizedDisplay(for: appLanguage))
                .accessibilityLabel("更多操作".localizedDisplay(for: appLanguage))
                .popover(isPresented: $showingMoveMap, arrowEdge: .bottom) { moveMap }
            }
        }
        .buttonStyle(.glass)
        .disabled(state.jobActionsLocked(job))
    }

    private var canDeleteHere: Bool {
        job.status == .failed || state.view == .history || job.canDelete
    }

    private var hasMoreActions: Bool {
        (job.canReveal && job.canRetry && !job.isResearchPaused)
            || job.canMove || job.canAcknowledgeWarnings || job.canClean || job.canDiscard || canDeleteHere
    }

    @ViewBuilder private var moreActions: some View {
        if job.canReveal, job.canRetry, !job.isResearchPaused {
            Button("重新尝试") { Task { await state.retry(job) } }
        }
        if job.canMove {
            Button("移动到…".localizedDisplay(for: appLanguage)) { showingMoveMap = true }
        }
        if job.canAcknowledgeWarnings {
            Button("标记已人工核对".localizedDisplay(for: appLanguage)) {
                Task { await state.acknowledgeWarnings(job) }
            }
        }
        if job.canClean { Button("清理临时文件") { state.confirmClean(job) } }
        if job.canDiscard || canDeleteHere { Divider() }
        if job.canDiscard {
            Button("放弃草稿".localizedDisplay(for: appLanguage), role: .destructive) { Task { await state.discardDraft(job) } }
        }
        if job.status == .failed || state.view == .history {
            Button(role: .destructive) { state.confirmDelete(job) } label: {
                Label("删除记录", systemImage: "trash")
            }
        } else if job.canDelete {
            Button("删除任务", role: .destructive) { state.confirmDelete(job) }
        }
    }

    private var moveMap: some View {
        CategoryMapPicker(
            paths: state.activeWorkspace?.categories.map(\.path) ?? [],
            suggestion: job.hasSuggestedCategory ? job.details?.categoryCandidate : nil,
            current: job.category,
            onMove: { path, createNew in
                showingMoveMap = false
                Task { await state.move(job, category: path, createNew: createNew) }
            },
            onCancel: { showingMoveMap = false }
        )
    }

    private var revealLabel: String {
        if job.duplicateOf != nil { return "查看已录入笔记" }
        return job.status == .needsAction ? "打开冲突笔记" : "在 Obsidian 中显示"
    }

    private var timeLabel: String {
        let value = job.status == .succeeded ? job.completedAt : (job.updatedAt ?? job.createdAt)
        guard let text = ISOStamp.localDateTimeText(value) else { return "" }
        return (job.status == .succeeded ? "录入时间 " : "最近处理 ")
            + text
    }
}
