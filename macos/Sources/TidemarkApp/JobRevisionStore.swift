/// Ordering for one worker session. A full current list covers stream events
/// through its revision. An action instead samples the *global* counter before
/// it runs: only a newer change to that same job can disqualify its reply.
struct JobRevisionStore {
    private(set) var observedRevision = 0
    private var coveredRevision = 0
    private var changes: [String: Int] = [:]
    // Keep the array by value only while history occupies AppState.jobs.
    // On return, unchanged current rows must not look like new observations.
    private var currentBeforeHistory: [Job]?

    private struct Pending {
        let revision: Int
        let job: Job
        let isAction: Bool

        // An action at R runs *after* the worker samples R. Its result can
        // therefore supersede a list at R; an event at R is already covered.
        func supersedes(_ snapshot: Int) -> Bool {
            revision > snapshot || (isAction && revision == snapshot)
        }
    }

    private var pending: [String: Pending] = [:]
    private var deleted: Set<String> = []

    mutating func observe(_ revision: Int?) {
        if let revision { observedRevision = max(observedRevision, revision) }
    }

    /// The worker never reuses IDs. A successful delete has no revision, so
    /// neither an old response nor a queued event can undo it in this session.
    mutating func remove(_ id: String) {
        deleted.insert(id)
        changes[id] = nil
        pending[id] = nil
    }

    /// History is a subset, so it cannot advance the current-list cursor or
    /// add a live row. It can still see replies predating a delete or retry.
    mutating func history(_ list: JobListResponse, leaving current: [Job]?) -> [Job] {
        if let current { currentBeforeHistory = current }
        observe(list.revision)
        return list.jobs.compactMap { job in
            guard !deleted.contains(job.id) else { return nil }
            guard let newer = pending[job.id], newer.supersedes(list.revision) else { return job }
            return newer.job.belongsInHistory ? newer.job : nil
        }
    }

    mutating func acceptEvent(_ job: Job, revision: Int?) -> Bool {
        observe(revision)
        guard !deleted.contains(job.id) else { return false }
        guard let revision else { return coveredRevision == 0 && changes[job.id] == nil }
        guard revision > coveredRevision, revision > (changes[job.id] ?? 0) else { return false }
        record(job, at: revision, isAction: false)
        return true
    }

    mutating func acceptAction(_ job: Job, revision: Int?) -> Bool {
        observe(revision)
        guard !deleted.contains(job.id) else { return false }
        guard let revision else { return changes[job.id] == nil }
        guard revision >= (changes[job.id] ?? 0) else { return false }
        record(job, at: revision, isAction: true)
        return true
    }

    private mutating func record(_ job: Job, at revision: Int, isAction: Bool) {
        changes[job.id] = revision
        // A late action can be valid even after a newer list only changed
        // other IDs. Protect it from a replay of that same list, without
        // assigning the unrelated revision to this job in `changes`.
        pending[job.id] = Pending(revision: max(coveredRevision, revision), job: job, isAction: isAction)
    }

    /// HTTP and reconnect snapshots share the same rules. Drop covered payloads,
    /// not the per-job revision needed to reject an even later action reply.
    mutating func merge(_ list: JobListResponse, replacing current: [Job]) -> [Job]? {
        guard list.revision >= coveredRevision else { return nil }
        observe(list.revision)
        coveredRevision = list.revision
        let baseline = currentBeforeHistory ?? current
        currentBeforeHistory = nil
        var previous = Dictionary(baseline.map { ($0.id, $0) }, uniquingKeysWith: { first, _ in first })
        // The display didn't change while in history, but the stream did.
        for (id, change) in pending { previous[id] = change.job }
        pending = pending.filter { $0.value.supersedes(list.revision) }
        var additions = pending
        var result: [Job] = []
        for job in list.jobs where !deleted.contains(job.id) {
            // A full list may be the first evidence of a change after an SSE gap.
            // Identical rows don't acquire unrelated jobs' revision numbers.
            let old = previous.removeValue(forKey: job.id)
            if let newer = additions.removeValue(forKey: job.id) {
                result.append(newer.job)
            } else {
                if old != job { changes[job.id] = list.revision }
                result.append(job)
            }
        }
        for id in previous.keys where !deleted.contains(id) && additions[id] == nil {
            changes[id] = list.revision
        }
        result += additions.values.sorted {
            ($0.revision, $0.job.id) < ($1.revision, $1.job.id)
        }.map(\.job)
        return result
    }
}

extension Job {
    var belongsInHistory: Bool { status == .succeeded || status == .failed }
}
