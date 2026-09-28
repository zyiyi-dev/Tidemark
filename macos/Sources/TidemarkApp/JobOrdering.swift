import Foundation

enum JobView: String, Sendable { case current, history }
enum JobFilter: String, Sendable {
    case all, active, attention, succeeded

    func matches(_ job: Job, view: JobView) -> Bool {
        guard view == .current else { return true }
        switch self {
        case .all: return true
        case .active: return job.status.isActive
        case .attention: return job.status == .failed || job.status == .needsAction || job.status == .awaitingConfirmation
        case .succeeded: return job.status == .succeeded
        }
    }
}

enum JobOrdering {
    static func before(_ left: Job, _ right: Job) -> Bool {
        if left.status.isActive != right.status.isActive { return left.status.isActive }
        return (sortDate(left) ?? "", left.id) > (sortDate(right) ?? "", right.id)
    }

    /// A job that failed before finishing carries `completed_at: ""`; like the
    /// worker's `NULLIF(completed_at, '')`, that counts as missing.
    private static func sortDate(_ job: Job) -> String? {
        if job.status.isActive { return job.updatedAt }
        return job.completedAt.flatMap { $0.isEmpty ? nil : $0 } ?? job.updatedAt ?? job.createdAt
    }

    /// The job to select after `deletedID` leaves `ordered`: the next one,
    /// else the previous one.
    static func nextID(after deletedID: String, in ordered: [Job]) -> String? {
        guard let index = ordered.firstIndex(where: { $0.id == deletedID }) else {
            return ordered.first?.id
        }
        if ordered.indices.contains(index + 1) { return ordered[index + 1].id }
        if index > 0 { return ordered[index - 1].id }
        return nil
    }
}

enum JobCollection {
    static func upserting(_ job: Job, into jobs: [Job]) -> [Job] {
        var result = jobs
        if let index = result.firstIndex(where: { $0.id == job.id }) { result[index] = job }
        else { result.append(job) }
        return result
    }
}
