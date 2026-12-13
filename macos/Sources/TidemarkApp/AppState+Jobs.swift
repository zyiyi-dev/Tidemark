import AppKit
import Foundation

/// Jobs, drafts, confirmations, and the live event stream.
extension AppState {
    func refresh() async {
        await refreshJobs(includeHealth: false)
    }

    func selectHistoryDay(_ day: Date) {
        guard view == .history else { return }
        let start = Calendar.autoupdatingCurrent.startOfDay(for: day)
        guard historyBuckets.contains(where: { $0.day == start && $0.count > 0 }) else { return }
        selectedHistoryDay = start
        selectedJobID = HistoryArchive.latestJobID(on: start, jobs: jobs)
    }

    /// A list sampled while a mutation is in flight cannot prove the worker
    /// will still be idle when that request reaches it.
    private func changeJob<Value>(_ request: () async throws -> Value) async throws -> Value? {
        jobChangesInFlight += 1
        defer { jobChangesInFlight -= 1 }
        return try await inCurrentSession(request)
    }

    func submit() async {
        guard !isSubmitting else { return }
        guard canSubmit else { show("工作台尚未就绪，请先解决上方提示。"); return }
        isSubmitting = true
        defer { isSubmitting = false }
        let urls = VideoLinkInput.urls(in: input)
        guard !urls.isEmpty else { show("没有检测到有效的抖音、YouTube 或 B站链接。"); return }
        guard urls.count <= 20 else { show("一次最多提交 20 条链接。"); return }
        guard input.count <= 30_000 else { show("提交内容过长，最多 30000 个字符。"); return }
        let submittedInput = input
        let epoch = sessionEpoch
        do {
            guard let response = try await changeJob({ try await api.createJobs(text: submittedInput) }) else { return }
            submissionFailures = response.submissionFailures
            if input == submittedInput {
                input = submissionFailures.map(\.url).joined(separator: "\n")
            }
            if view == .history {
                view = .current
                filter = .all
                selectedHistoryDay = nil
                await refreshJobs(includeHealth: false)
                guard epoch == sessionEpoch else { return }
            }
            response.jobs.forEach { upsertActionResult($0, revision: response.revision) }
            let submittedIDs = Set(response.jobs.map(\.id))
            let submitted = jobs.filter { submittedIDs.contains($0.id) }
            if !submitted.isEmpty {
                if submitted.contains(where: { !filter.matches($0, view: .current) }) {
                    filter = .all
                }
                selectedJobID = submitted.sorted(by: JobOrdering.before).first?.id
            }
            let banner = response.summaryBanner
            show(banner.message, kind: banner.kind)
            if backend.ownership == .owned {
                Task { _ = await self.reconcileActiveWorkspace() }
            }
        } catch let error as APIClientError {
            if case .submissionsRejected(let response) = error {
                submissionFailures = response.submissionFailures
                if let detail = response.detail {
                    show(detail)
                } else {
                    let banner = response.summaryBanner
                    show(banner.message, kind: banner.kind)
                }
                return
            }
            handleRequestFailure(error)
        } catch {
            handleRequestFailure(error)
        }
    }

    /// The links Clawd is holding, one per line of `input`, in the order
    /// they were fed.  `submit()` sends them all.
    var fedLinks: [String] {
        input.split(whereSeparator: \.isNewline)
            .map { $0.trimmingCharacters(in: .whitespaces) }
            .filter { !$0.isEmpty }
    }

    /// Feeds Clawd whatever text was pasted, dropped or copied: its Douyin
    /// links join the ones he holds, one per line, skipping any already
    /// there.  Text with no new link, or one that would take him past 20, is refused
    /// with a banner saying why.  Nothing is submitted until `submit()`.
    @discardableResult
    func feed(_ text: String) -> Bool {
        guard !clawdLaunching else {
            show("Clawd 正在送这一批，送完再喂。")
            return false
        }
        let existing = fedLinks
        let fresh = VideoLinkInput.urls(in: text).map(\.absoluteString).filter { !existing.contains($0) }
        guard !fresh.isEmpty else {
            show(VideoLinkInput.urls(in: text).isEmpty ? "没有检测到有效的抖音、YouTube 或 B站链接。" : "这些链接已经喂给 Clawd 了。")
            feedRefusals &+= 1
            return false
        }
        guard existing.count + fresh.count <= 20 else {
            show("一次最多提交 20 条链接。")
            feedRefusals &+= 1
            return false
        }
        input = (existing + fresh).joined(separator: "\n")
        feedings &+= 1
        return true
    }

    func removeFedLink(_ link: String) {
        input = fedLinks.filter { $0 != link }.joined(separator: "\n")
        submissionFailures.removeAll { $0.url == link }
    }

    func retry(_ job: Job) async { await mutate(job) { try await api.retry(job.id) } }
    func move(_ job: Job, category: String, createNew: Bool) async {
        guard canChangeJobs, job.canMove, committingJobIDs.insert(job.id).inserted else { return }
        defer { committingJobIDs.remove(job.id) }
        let epoch = sessionEpoch
        await waitForReconciliation()
        // A switch or a worker exit meanwhile leaves this move to the old session.
        guard epoch == sessionEpoch, canChangeJobs else { return }
        vaultMutationGeneration &+= 1
        do {
            let beforeRequest = jobRevisions.observedRevision
            guard let moved = try await changeJob({
                try await api.move(job.id, category: category, createNew: createNew)
            }) else { return }
            upsertActionResult(moved.job, revision: beforeRequest)
            recordOwnedVaultMutation(
                moved.job, removingAbsolutePath: job.finalPath,
                addingCategory: createNew ? moved.job.category : nil
            )
            showFeedback(
                for: job.id,
                message: moved.indexSyncNeeded ? "已移动，索引稍后同步" : "笔记已移动，内容保持不变",
                isError: false
            )
            _ = await reconcileActiveWorkspace()
        } catch {
            showFeedback(for: job.id, message: AppText(error), isError: true)
        }
    }
    func cancel(_ job: Job) async { await mutate(job) { try await api.cancel(job.id) } }
    func stop(_ job: Job) async { await mutate(job) { try await api.stop(job.id) } }

    /// The job has a draft on screen: ready to commit, or already being edited.
    func hasDraft(for job: Job) -> Bool {
        job.canCommit || draftEdits[job.id] != nil
    }

    func loadDraft(_ job: Job) async {
        guard job.canCommit else { return }
        do {
            guard let draft = try await inCurrentSession({ try await api.draft(job.id) }) else { return }
            jobDrafts[job.id] = draft
            // Refresh/re-verify updates evidence metadata only; keep in-session body edits.
            if draftEdits[job.id] == nil {
                draftEdits[job.id] = DraftEdits(draft)
            }
        } catch {
            showFeedback(for: job.id, message: AppText(error), isError: true)
        }
    }

    func commitDraft(_ job: Job, title: String, category: String) async {
        await finishDraftCommit(job, title: title, category: category, confirmSuggested: false)
    }

    func commitDraftWithSuggestedCategory(_ job: Job, title: String) async {
        guard job.hasSuggestedCategory else { return }
        await finishDraftCommit(job, title: title, category: "", confirmSuggested: true)
    }

    private func finishDraftCommit(
        _ job: Job,
        title: String,
        category: String,
        confirmSuggested: Bool
    ) async {
        guard canChangeJobs, job.canCommit, committingJobIDs.insert(job.id).inserted else { return }
        defer { committingJobIDs.remove(job.id) }
        if let body = draftEdits[job.id]?.body, body.unicodeScalars.count > RequestLimits.draftBodyMaxCharacters {
            showFeedback(for: job.id, message: RequestLimits.draftBodyTooLongMessage, isError: true)
            return
        }
        let epoch = sessionEpoch
        await waitForReconciliation()
        guard epoch == sessionEpoch, canChangeJobs else { return }
        vaultMutationGeneration &+= 1
        do {
            let beforeRequest = jobRevisions.observedRevision
            guard let updated = try await changeJob({ try await api.commit(
                job.id,
                title: title,
                category: confirmSuggested ? nil : category,
                confirmSuggestedCategory: confirmSuggested,
                draftBody: draftEdits[job.id]?.body
            ) }) else { return }
            jobDrafts[job.id] = nil
            draftEdits[job.id] = nil
            upsertActionResult(updated, revision: beforeRequest)
            recordOwnedVaultMutation(
                updated,
                addingCategory: confirmSuggested ? updated.category : nil
            )
            if confirmSuggested {
                show("已创建分类并写入 Vault", kind: .success)
            }
        } catch {
            showFeedback(for: job.id, message: AppText(error), isError: true)
        }
    }

    func discardDraft(_ job: Job) async {
        guard canChangeJobs, job.canDiscard else { return }
        guard committingJobIDs.insert(job.id).inserted else {
            showFeedback(for: job.id, message: "正在保存，请稍后再放弃", isError: true)
            return
        }
        defer { committingJobIDs.remove(job.id) }
        do {
            let beforeRequest = jobRevisions.observedRevision
            guard let updated = try await changeJob({ try await api.discard(job.id) }) else { return }
            jobDrafts[job.id] = nil
            draftEdits[job.id] = nil
            upsertActionResult(updated, revision: beforeRequest)
        } catch {
            showFeedback(for: job.id, message: AppText(error), isError: true)
        }
    }

    func reveal(_ job: Job) async {
        do {
            guard let locator = try await inCurrentSession({ try await api.reveal(job.id) }) else { return }
            guard let url = locator.obsidianURL, NSWorkspace.shared.open(url) else {
                throw MessageError.message("无法打开 Obsidian")
            }
            showFeedback(for: job.id, message: "已在 Obsidian 中打开", isError: false)
        } catch {
            showFeedback(for: job.id, message: AppText(error), isError: true)
        }
    }

    func confirmClean(_ job: Job) { pendingConfirmation = .clean(job) }
    func confirmDelete(_ job: Job) { pendingConfirmation = .delete(job) }

    func acknowledgeWarnings(_ job: Job) async {
        guard canChangeJobs else { return }
        do {
            let beforeRequest = jobRevisions.observedRevision
            guard let updated = try await changeJob({ try await api.acknowledgeWarnings(job.id) }) else { return }
            upsertActionResult(updated, revision: beforeRequest)
            showFeedback(for: job.id, message: "已记录人工核对状态，笔记保持不变", isError: false)
        } catch {
            reportJobFailure(job, error)
        }
    }

    func performConfirmation(_ confirmation: Confirmation) async {
        pendingConfirmation = nil
        switch confirmation {
        case .clean(let job): await mutate(job) { try await api.clean(job.id) }
        case .delete(let job):
            guard canChangeJobs else { return }
            do {
                guard try await changeJob({ try await api.delete(job.id) }) != nil else { return }
                jobRevisions.remove(job.id)
                let removedSelectedJob = selectedJobID == job.id
                let visibleBefore = filteredJobs
                jobs.removeAll { $0.id == job.id }
                if view == .history {
                    reconcileHistorySelection()
                } else if composingNewTask {
                    // Deleting from the list leaves the new-task page up.
                } else if removedSelectedJob || selectedJobID == nil || !filteredJobs.contains(where: { $0.id == selectedJobID }) {
                    selectedJobID = JobOrdering.nextID(after: job.id, in: visibleBefore)
                }
            } catch {
                reportJobFailure(job, error, hiddenDelete: true)
            }
        }
    }

    func controlResearch(_ job: Job, action: ResearchAction, provider: SearchProvider? = nil) async {
        guard canChangeJobs, researchingJobIDs.insert(job.id).inserted else { return }
        defer { researchingJobIDs.remove(job.id) }
        do {
            guard let updated = try await changeJob({
                try await api.controlResearch(job.id, action: action, provider: provider)
            }) else { return }
            upsertActionResult(updated.job, revision: updated.revision)
        } catch {
            showFeedback(for: job.id, message: AppText(error), isError: true)
        }
    }

    private func mutate(_ job: Job, _ operation: () async throws -> JobActionResponse) async {
        guard canChangeJobs else { return }
        do {
            guard let updated = try await changeJob(operation) else { return }
            upsertActionResult(updated.job, revision: updated.revision)
        } catch {
            reportJobFailure(job, error)
        }
    }

    private func reportJobFailure(_ job: Job, _ error: Error, hiddenDelete: Bool = false) {
        if let apiError = error as? APIClientError, apiError == .identityMismatch {
            health = nil
        }
        if hiddenDelete, !filteredJobs.contains(where: { $0.id == job.id }) {
            show(.localized("无法删除「{title}」：{reason}", ["title": .verbatim(job.displayTitle), "reason": AppText(error)]))
            return
        }
        showFeedback(for: job.id, message: AppText(error), isError: true)
    }

    func refreshJobs(includeHealth: Bool) async {
        guard !isSwitchingView else { return }
        refreshGeneration += 1
        let generation = refreshGeneration
        let requestedView = view
        do {
            guard let response = try await inCurrentSession({ try await api.jobs(view: requestedView) }) else { return }
            guard generation == refreshGeneration, requestedView == view else { return }
            if requestedView == .history {
                reconcileHistory(with: historyJobs(from: response))
            } else if let current = currentJobs(from: response) {
                jobs = current
            }
            if includeHealth {
                await refreshHealth()
            }
        } catch {
            handleRequestFailure(error)
        }
    }

    func refreshHealth() async {
        do {
            guard let status = try await inCurrentSession({ try await api.health() }) else { return }
            health = status
        } catch let error as APIClientError where error == .identityMismatch {
            health = nil
        } catch {
            return
        }
    }

    func applyStreamEvent(_ envelope: JobEventEnvelope) async {
        if envelope.malformed { return }
        switch envelope.type {
        case "ready":
            return
        case "snapshot":
            guard let snapshot = envelope.jobs, let revision = envelope.revision else { return }
            jobRevisions.observe(revision)
            guard view == .current,
                  let merged = currentJobs(from: JobListResponse(jobs: snapshot, revision: revision)) else { return }
            jobs = merged
        case "reset":
            jobRevisions.observe(envelope.revision)
            await refreshJobs(includeHealth: true)
        case "workspace_sync":
            jobRevisions.observe(envelope.revision)
            if let sync = envelope.vaultSync, let current = health {
                health = current.applyingVaultSync(sync)
            }
        default:
            // Track job events even while viewing history, without inserting
            // live jobs into the history projection.
            guard let job = envelope.job,
                  jobRevisions.acceptEvent(job, revision: envelope.revision) else { return }
            if view == .current { upsert(job) }
        }
    }

    func currentJobs(from response: JobListResponse) -> [Job]? {
        jobRevisions.merge(response, replacing: view == .current ? jobs : [])
    }

    func historyJobs(from response: JobListResponse) -> [Job] {
        jobRevisions.history(response, leaving: view == .current ? jobs : nil)
    }

    private func upsert(_ job: Job) {
        if view == .history {
            guard let index = jobs.firstIndex(where: { $0.id == job.id }) else { return }
            if job.belongsInHistory {
                jobs[index] = job
            } else {
                jobs.remove(at: index)
            }
            reconcileHistorySelection()
        } else {
            jobs = JobCollection.upserting(job, into: jobs)
        }
    }

    /// For endpoints without a wire revision (commit, discard, move, acknowledge),
    /// the last revision seen before sending is a conservative lower bound.
    private func upsertActionResult(_ job: Job, revision: Int?) {
        guard jobRevisions.acceptAction(job, revision: revision) else { return }
        upsert(job)
    }

    func presentHistory(_ response: [Job]) {
        composingNewTask = false
        let buckets = HistoryArchive.buckets(jobs: response)
        let day = HistoryArchive.defaultDay(in: buckets)
        view = .history
        filter = .all
        jobs = response
        selectedHistoryDay = day
        selectedJobID = day.flatMap { HistoryArchive.latestJobID(on: $0, jobs: response) }
    }

    func presentCurrent(_ response: [Job]) {
        composingNewTask = false
        view = .current
        filter = .all
        jobs = response
        selectedHistoryDay = nil
        selectedJobID = response.sorted(by: JobOrdering.before).first?.id
    }

    private func reconcileHistory(with response: [Job]) {
        jobs = response
        reconcileHistorySelection()
    }

    /// A job the list no longer shows is never kept selected, so a deleted
    /// selection always moves on.
    private func reconcileHistorySelection() {
        let selection = HistoryArchive.reconciledSelection(
            day: selectedHistoryDay,
            jobID: selectedJobID,
            in: jobs
        )
        selectedHistoryDay = selection.day
        if selectedJobID != selection.jobID { selectedJobID = selection.jobID }
    }

    func listenForEvents() {
        eventTask?.cancel()
        eventTask = Task { [weak self] in
            var delay = 1
            while !Task.isCancelled {
                do {
                    guard let self else { return }
                    let stream = await self.api.events()
                    for try await envelope in stream {
                        if Task.isCancelled { return }
                        await self.applyStreamEvent(envelope)
                    }
                    delay = 1
                } catch {
                    if Task.isCancelled { return }
                }
                if Task.isCancelled { return }
                try? await Task.sleep(for: .seconds(delay))
                delay = min(delay * 2, 5)
            }
        }
    }
}
