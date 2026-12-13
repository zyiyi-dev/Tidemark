import Combine
import Foundation
import SwiftUI

@MainActor
final class AppState: ObservableObject {
    @Published var jobs: [Job] = [] {
        didSet { reconcileCurrentSelection() }
    }
    @Published var view: JobView = .current
    @Published var filter: JobFilter = .all {
        didSet { reconcileCurrentSelection() }
    }
    @Published var selectedJobID: String? {
        didSet { if selectedJobID != nil { composingNewTask = false } }
    }
    /// Set by the new-task button: the detail column shows the welcome page
    /// again and no row stays selected until a job is picked or submitted.
    @Published var composingNewTask = false
    /// Counts presses, so each one greets afresh.
    @Published private(set) var newTaskRequests = 0
    @Published var selectedHistoryDay: Date?
    @Published var input = ""
    /// Counts links fed to Clawd, so the Clawd at the foot of the page eats
    /// whichever of him was fed.
    @Published var feedings = 0
    /// Counts feedings refused, so the Clawd in view frets.
    @Published var feedRefusals = 0
    /// Set while the welcome page's delivery run plays: its batch is fixed,
    /// so feeding waits for the next one.
    @Published var clawdLaunching = false
    @Published var banner: Banner?
    @Published var isSubmitting = false
    @Published var submissionFailures: [SubmissionFailure] = []
    @Published var draftEdits: [String: DraftEdits] = [:]
    @Published var committingJobIDs: Set<String> = []
    @Published var health: SettingsStatus?
    @Published var pendingConfirmation: Confirmation?
    @Published var shuttingDown = false
    @Published var jobFeedback: [String: ActionFeedback] = [:]
    @Published var jobDrafts: [String: JobDraft] = [:]
    @Published var startupPhase: StartupPhase = .checking
    @Published private(set) var launchPresentationComplete = false
    @Published var setupIssue: SetupIssue?
    @Published var dependencies: DependencyReport = .checking
    @Published private(set) var dependencyCheckActivity: DependencyCheckActivity = .idle
    @Published private(set) var isSwitchingView = false
    @Published var vaultInspection: VaultInspection? {
        didSet { vaultInspectionRevision &+= 1 }
    }
    /// Bumped by every inspection set or requested, so a scan that finishes
    /// late cannot replace a newer one.
    var vaultInspectionRevision: UInt64 = 0
    /// The revision an inspection request took; pending while still current.
    @Published var pendingVaultInspectionRevision: UInt64?
    @Published var activeWorkspace: WorkspaceProfile? {
        didSet { refreshLoadedProfiles() }
    }
    /// Cached so views never read the workspace manifest from disk while rendering.
    @Published private(set) var workspaceProfiles: [WorkspaceProfile] = []
    /// Set when profiles.json exists but cannot be read or decoded. Empty means the file is missing or valid.
    @Published var workspaceLoadError: String?
    /// Cached so views never read the credential file from disk while rendering.
    @Published var savedCredentials = CredentialPresence(nil)
    /// Set when credentials.json exists but cannot be read or its permissions cannot be tightened.
    @Published var credentialBlockReason: AppText?
    @Published var isAddingWorkspace = false
    /// Settings is a page drawn over the workbench inside its own window, not
    /// a window of its own, so it never lands on another Space or desktop.
    @Published var settingsPresented = false
    @Published private(set) var transcriptionEngine: TranscriptionEngine
    @Published private(set) var videoUnderstandingEnabled: Bool
    @Published private(set) var noteEvidenceEnabled: Bool
    @Published private(set) var noteLanguagePreference: NoteLanguagePreference
    /// Stops and relaunches in progress. Job changes wait for them to settle.
    @Published private(set) var workerReplacements = 0
    @Published var updateCheck: UpdateCheck = .idle
    /// Only the final idle check and swap exclude new work, not the download.
    @Published var finalizingUpdate = false
    var jobChangesInFlight = 0
    /// Why the last check or install the person started did not finish.
    @Published var updateFailure: AppText?

    let api: APIClient
    let backend: BackendService
    let workspaceStore: WorkspaceStore
    private let dependencyChecker: DependencyChecker
    private let dependencyInstaller: DependencyInstaller
    let credentialStore: any CredentialStoring
    private let defaults: any PreferenceStore
    var releaseSource: any ReleaseSource = GitHubReleases()
    var runningVersion = AppVersion.running
    private var bannerTask: Task<Void, Never>?
    private(set) var hasStarted = false
    private(set) var sessionEpoch: UInt64 = 0
    var eventTask: Task<Void, Never>?
    var refreshGeneration = 0
    var appliedEventRevision = 0
    /// The latest streamed state of each job, kept until an HTTP list sampled
    /// at or after its revision covers it.
    var streamedJobs: [String: (revision: Int, job: Job)] = [:]
    var researchingJobIDs: Set<String> = []
    var reconciliationTask: Task<Bool, Never>?
    var reconciliationToken: UUID?
    var reconciliationWorkspaceID: UUID?
    var activeCycleNeedsReconcile = true
    var vaultMutationGeneration: UInt64 = 0
    let syncDateFormatter = ISO8601DateFormatter()

    init(
        api: APIClient,
        workspaceStore: WorkspaceStore,
        credentialStore: any CredentialStoring,
        defaults: any PreferenceStore,
        logsDirectory: URL
    ) {
        self.api = api
        self.backend = BackendService(api: api, logsDirectory: logsDirectory)
        self.workspaceStore = workspaceStore
        self.dependencyChecker = DependencyChecker(workspaceStore: workspaceStore)
        self.dependencyInstaller = DependencyInstaller()
        self.credentialStore = credentialStore
        self.defaults = defaults
        self.transcriptionEngine = TranscriptionEngine.resolved(defaults.string(forKey: TranscriptionEngine.storageKey))
        self.videoUnderstandingEnabled = VideoUnderstandingPreference.resolved(
            defaults.object(forKey: VideoUnderstandingPreference.storageKey)
        )
        self.noteEvidenceEnabled = NoteEvidenceOutput.resolved(
            defaults.object(forKey: NoteEvidenceOutput.storageKey)
        )
        self.noteLanguagePreference = NoteLanguagePreference.resolved(
            defaults.string(forKey: NoteLanguagePreference.storageKey)
        )
        self.backend.onUnexpectedStop = { [weak self] in
            self?.handleUnexpectedBackendStop()
        }
    }

    var filteredJobs: [Job] {
        if view == .history {
            guard let selectedHistoryDay else { return [] }
            return HistoryArchive.jobs(on: selectedHistoryDay, in: jobs)
        }
        return jobs.filter { filter.matches($0, view: view) }.sorted(by: JobOrdering.before)
    }

    /// ⌘, closes Settings while it is on screen and otherwise shows it.  A
    /// page left open in a closed or minimised window is not on screen, so ⌘,
    /// brings it back instead of closing it unseen.
    func toggleSettings(onScreen: Bool) {
        settingsPresented = !(settingsPresented && onScreen)
    }

    private func reconcileCurrentSelection() {
        guard view == .current else { return }
        selectJob(selectedJobID)
    }

    func selectJob(_ id: String?) {
        let visible = filteredJobs
        // A new task keeps the list unselected; only picking a row ends it.
        if composingNewTask, !visible.contains(where: { $0.id == id }) {
            if selectedJobID != nil { selectedJobID = nil }
            return
        }
        // Native List can clear its binding while rebuilding rows. Keep a valid
        // current selection until there really are no visible jobs.
        let next = visible.first(where: { $0.id == id })?.id
            ?? visible.first(where: { $0.id == selectedJobID })?.id
            ?? visible.first?.id
        if selectedJobID != next { selectedJobID = next }
    }

    var historyBuckets: [HistoryDayBucket] {
        guard view == .history else { return [] }
        return HistoryArchive.buckets(jobs: jobs)
    }

    /// Submitting needs a running backend, so anything that blocks startup also
    /// blocks feeding Clawd. `health == nil` is not ready: a configured install
    /// that never finished adopting a worker must not look submittable, nor
    /// may one that is being stopped or replaced.
    var canSubmit: Bool {
        setupIssue == nil && startupPhase == .ready && health?.ready == true && canChangeJobs
    }

    /// The toolbar pill must not keep a previous successful health check after a
    /// blocking setup issue has already taken over the workbench.
    var serviceAppearsReady: Bool {
        setupIssue == nil && health?.ready == true
    }

    /// Job changes go only to a worker that proved its identity, and never
    /// while it is being stopped or replaced: a request sent then could land
    /// in the Vault of the workspace being left.
    var canChangeJobs: Bool {
        health != nil && workerReplacements == 0 && !backend.isStopping && !finalizingUpdate
    }

    func jobActionsLocked(_ job: Job) -> Bool {
        committingJobIDs.contains(job.id) || !canChangeJobs
    }

    /// Wraps a stop-and-relaunch so job changes stay locked until it settles.
    func replacingWorker<Value>(_ body: () async throws -> Value) async rethrows -> Value {
        workerReplacements += 1
        defer { workerReplacements -= 1 }
        return try await body()
    }

    func start() async {
        guard !hasStarted else { return }
        hasStarted = true
        let clock = ContinuousClock()
        let earliestLaunchDismissal = clock.now.advanced(by: .milliseconds(800))
        await performInitialStartup()
        try? await clock.sleep(until: earliestLaunchDismissal)
        launchPresentationComplete = true
    }

    /// Back to the welcome page and Clawd's tray, even when jobs fill the
    /// list; from history it returns to the current view first.
    func startNewTask() async {
        if view == .history {
            await switchView()
            guard view == .current else { return }
        }
        selectedJobID = nil
        composingNewTask = true
        newTaskRequests += 1
    }

    func switchView() async {
        guard !isSwitchingView else { return }
        isSwitchingView = true
        defer { isSwitchingView = false }

        refreshGeneration += 1
        let generation = refreshGeneration
        let sourceView = view
        let targetView: JobView = sourceView == .current ? .history : .current
        do {
            guard let response = try await inCurrentSession({ try await api.jobs(view: targetView) }) else { return }
            guard generation == refreshGeneration, view == sourceView else { return }

            if targetView == .history {
                presentHistory(response.jobs)
            } else {
                presentCurrent(currentJobs(from: response))
            }
        } catch {
            handleRequestFailure(error)
        }
    }

    // MARK: Dependencies

    /// Refreshes the dependency report without touching `startupPhase`: the
    /// caller owns the phase, and this runs both at launch and from a button.
    func recheckDependencies() async {
        await runDependencyCheck(.all, check: { $0.check() }, apply: { $0 })
    }

    func recheckDependency(_ kind: DependencyKind) async {
        await runDependencyCheck(.item(kind), check: { $0.check(kind) }, apply: { dependencies.replacing($0) })
    }

    private func runDependencyCheck<Result: Sendable>(
        _ activity: DependencyCheckActivity,
        check: @escaping @Sendable (DependencyChecker) -> Result,
        apply: (Result) -> DependencyReport
    ) async {
        guard dependencyCheckActivity == .idle else { return }
        dependencyCheckActivity = activity
        let result = await Task.detached { [dependencyChecker] in
            check(dependencyChecker)
        }.value
        dependencies = apply(result)
        dependencyCheckActivity = .idle
        guard dependencies.ready, setupIssue == .dependenciesMissing else { return }
        await reevaluateReadiness()
    }

    func launchDependencyInstaller() {
        do { try dependencyInstaller.launch() }
        catch { show(AppText(error)) }
    }

    // MARK: Credentials and preferences

    func reloadCredentialState() {
        do {
            savedCredentials = CredentialPresence(try credentialStore.load())
            credentialBlockReason = nil
        } catch {
            blockSavedCredentials(AppText(error))
        }
    }

    func blockSavedCredentials(_ message: AppText) {
        savedCredentials = CredentialPresence(nil)
        credentialBlockReason = message
        show(message)
    }

    func recordSavedCredentials(_ credentials: StoredCredentials) {
        savedCredentials = CredentialPresence(credentials)
    }

    /// The App's answer to which of these settings would need the Bailian key
    /// it does not have. Forms pass their unsaved choices; anything left out
    /// is read from what is saved.
    func bailianKeyMissingFor(
        hasBailianKey: Bool? = nil,
        customModelConfigured: Bool? = nil,
        firecrawlConfigured: Bool? = nil
    ) -> [BailianFeature] {
        CredentialRequirements.bailianKeyMissingFor(
            hasBailianKey: hasBailianKey ?? savedCredentials.bailianKey,
            transcriptionEngine: transcriptionEngine,
            videoUnderstandingEnabled: videoUnderstandingEnabled,
            customModelConfigured: customModelConfigured ?? savedCredentials.customModel,
            firecrawlConfigured: firecrawlConfigured ?? savedCredentials.firecrawlKey
        )
    }

    func storedCredentials() throws -> StoredCredentials? {
        try credentialStore.load()
    }

    func refreshLoadedProfiles() {
        do {
            workspaceProfiles = try workspaceStore.loadProfiles()
            workspaceLoadError = nil
        } catch {
            workspaceProfiles = []
            workspaceLoadError = error.localizedDescription
        }
    }

    func saveSettings(
        apiKey: String,
        ingestionModel: CustomModelConfiguration?,
        firecrawlAPIKey: String,
        clearFirecrawlAPIKey: Bool = false
    ) async -> Bool {
        do {
            let current = try credentialStore.load()
            let credentials = try CredentialUpdate.resolve(
                apiKey: apiKey,
                ingestionModel: ingestionModel,
                firecrawlAPIKey: firecrawlAPIKey,
                clearFirecrawlAPIKey: clearFirecrawlAPIKey,
                current: current
            )
            try credentialStore.save(credentials)
            recordSavedCredentials(credentials)
            show("凭证已保存到本机", kind: .success)
            await reevaluateReadiness()
            return true
        } catch { show(AppText(error)); return false }
    }

    /// `nil` when the session moved on: the reply describes the old worker.
    func testSearch(provider: SearchProvider) async -> SearchTestResult? {
        do {
            return try await inCurrentSession { try await api.testSearch(provider: provider) }
        } catch {
            return SearchTestResult(ok: false, provider: provider.rawValue, message: AppText(error))
        }
    }

    @discardableResult
    func updateTranscriptionEngine(_ engine: TranscriptionEngine) async -> Bool {
        await persistSetting(unchanged: engine == transcriptionEngine) {
            if backend.ownership == .owned,
               try await inCurrentSession({ try await api.updateTranscriptionEngine(engine) }) == nil { return }
            defaults.set(engine.rawValue, forKey: TranscriptionEngine.storageKey)
            transcriptionEngine = engine
            await refreshBailianKeyIssue()
        }
    }

    @discardableResult
    func updateVideoUnderstandingEnabled(_ enabled: Bool) async -> Bool {
        await persistSetting(unchanged: enabled == videoUnderstandingEnabled) {
            if backend.ownership == .owned,
               try await inCurrentSession({ try await api.updateVideoUnderstandingEnabled(enabled) }) == nil { return }
            defaults.set(enabled, forKey: VideoUnderstandingPreference.storageKey)
            videoUnderstandingEnabled = enabled
            await refreshBailianKeyIssue()
        }
    }

    /// Opens the Terminal script that downloads the optional Qwen3-ASR model.
    func installLocalSpeechModel() {
        do { try LocalSpeechModelInstaller().launch() } catch { show(AppText(error)) }
    }

    @discardableResult
    func updateNoteEvidenceEnabled(_ enabled: Bool) async -> Bool {
        await persistSetting(unchanged: enabled == noteEvidenceEnabled) {
            if backend.ownership == .owned,
               try await inCurrentSession({ try await api.updateNoteEvidenceEnabled(enabled) }) == nil { return }
            defaults.set(enabled, forKey: NoteEvidenceOutput.storageKey)
            noteEvidenceEnabled = enabled
        }
    }

    /// The worker's `note_language` for jobs submitted now.
    var noteLanguage: String {
        noteLanguagePreference.noteLanguage(interface: AppLanguage.resolved(defaults.string(forKey: AppLanguage.storageKey)))
    }

    @discardableResult
    func updateNoteLanguagePreference(_ preference: NoteLanguagePreference) async -> Bool {
        let language = preference.noteLanguage(interface: AppLanguage.resolved(defaults.string(forKey: AppLanguage.storageKey)))
        return await persistSetting(unchanged: preference == noteLanguagePreference) {
            if backend.ownership == .owned, language != noteLanguage,
               try await inCurrentSession({ try await api.updateNoteLanguage(language) }) == nil { return }
            defaults.set(preference.rawValue, forKey: NoteLanguagePreference.storageKey)
            noteLanguagePreference = preference
        }
    }

    /// A note language that follows the interface changes with it.
    func interfaceLanguageChanged(from previous: AppLanguage) async {
        guard backend.ownership == .owned,
              noteLanguage != noteLanguagePreference.noteLanguage(interface: previous) else { return }
        let language = noteLanguage
        do { _ = try await inCurrentSession { try await api.updateNoteLanguage(language) } } catch {
            show(AppText(error))
        }
    }

    /// A reply from a worker that was replaced meanwhile proves nothing about
    /// the new one, which launched with the stored value: keep that value.
    private func persistSetting(unchanged: Bool, apply: () async throws -> Void) async -> Bool {
        guard !unchanged else { return true }
        do {
            try await apply()
            return true
        } catch {
            show(AppText(error))
            return false
        }
    }

    // MARK: Messages

    func show(_ message: AppText, kind: Banner.Kind = .error) {
        guard !message.isEmpty else { return }
        let banner = Banner(kind: kind, message: message)
        self.banner = banner
        bannerTask?.cancel()
        // Errors stay until dismissed; confirmations should not linger.
        guard kind != .error else { return }
        bannerTask = clearLater(after: .seconds(6)) { state in
            if state.banner?.id == banner.id { state.banner = nil }
        }
    }

    func dismissBanner() {
        bannerTask?.cancel()
        banner = nil
    }

    func showFeedback(
        for jobID: String,
        message: AppText,
        isError: Bool,
        clearAfter: Duration = .seconds(8)
    ) {
        let feedback = ActionFeedback(message: message, isError: isError)
        jobFeedback[jobID] = feedback
        let feedbackID = feedback.id
        clearLater(after: clearAfter) { state in
            if state.jobFeedback[jobID]?.id == feedbackID { state.jobFeedback.removeValue(forKey: jobID) }
        }
    }

    /// Transient messages clear themselves unless something newer replaced them.
    @discardableResult
    private func clearLater(
        after delay: Duration,
        _ clear: @escaping @MainActor @Sendable (AppState) -> Void
    ) -> Task<Void, Never> {
        Task { [weak self] in
            try? await Task.sleep(for: delay)
            guard !Task.isCancelled, let self else { return }
            clear(self)
        }
    }

    // MARK: Session

    func inCurrentSession<Value>(_ request: () async throws -> Value) async throws -> Value? {
        let epoch = sessionEpoch
        do {
            let result = try await request()
            return epoch == sessionEpoch ? result : nil
        } catch {
            guard epoch == sessionEpoch else { return nil }
            throw error
        }
    }

    func invalidateSession() {
        sessionEpoch &+= 1
        eventTask?.cancel()
        eventTask = nil
        appliedEventRevision = 0
        streamedJobs = [:]
    }

    func handleRequestFailure(_ error: Error) {
        if let apiError = error as? APIClientError, apiError == .identityMismatch {
            health = nil
        }
        show(AppText(error))
    }
}

enum StartupPhase: Equatable {
    case checking
    case onboarding
    case starting
    case ready
}

struct Banner: Identifiable, Equatable, Sendable {
    enum Kind: Equatable, Sendable { case success, error }

    let id = UUID()
    let kind: Kind
    let message: AppText
}

enum Confirmation: Identifiable, Sendable {
    case clean(Job), delete(Job)
    var id: String {
        switch self { case .clean(let job): "clean-\(job.id)"; case .delete(let job): "delete-\(job.id)" }
    }
    var title: String {
        switch self {
        case .clean: "清理临时文件？"
        case .delete(let job) where job.status == .failed: "删除记录？"
        case .delete(let job) where job.canDelete: "删除任务？"
        case .delete: "删除历史记录？"
        }
    }
    var message: String {
        switch self {
        case .clean: "清理后将无法从已有阶段断点重试。"
        case .delete(let job) where job.canDelete:
            "将清理该任务的临时文件，并从工作台移除。不会改动 Obsidian 笔记。"
        case .delete: "Obsidian 中的笔记会保留。"
        }
    }
}

struct ActionFeedback: Equatable {
    let id = UUID()
    let message: AppText
    let isError: Bool
}
