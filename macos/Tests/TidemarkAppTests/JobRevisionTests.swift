import Foundation
import Testing
@testable import TidemarkApp

extension AppTests { @Suite struct JobRevisionTests {} }

extension AppTests.JobRevisionTests {
    @MainActor
    @Test func testCoveredStreamEventStillProtectsAgainstADelayedAction() async throws {
        let root = FileManager.default.temporaryDirectory.appending(path: "tidemark-order-\(UUID().uuidString)")
        defer {
            MockURLProtocol.handler = nil
            try? FileManager.default.removeItem(at: root)
        }
        let state = isolatedAppState(root: root)
        state.health = readyHealthStatus()
        let failed = Job(id: "a", status: .failed)
        let other = Job(id: "b", status: .queued)
        state.jobs = [failed, other]
        state.filter = .active
        state.selectedJobID = other.id

        MockURLProtocol.handler = { request in
            try #require(request.url?.path == "/api/jobs/a/retry")
            try whileInFlight {
                await state.applyStreamEvent(JobEventEnvelope(
                    type: "job", job: Job(id: "a", status: .downloading), revision: 7
                ))
                // The HTTP refresh now covers the event, so its payload is no
                // longer pending by the time the retry's revision-4 reply lands.
                let list = JobListResponse(jobs: [Job(id: "a", status: .succeeded), other], revision: 8)
                let refreshed: [Job]? = state.currentJobs(from: list)
                if let refreshed { state.jobs = refreshed }
            }
            return (response(for: request), [Data(#"{"id":"a","status":"queued","revision":4}"#.utf8)])
        }
        await state.retry(failed)
        #expect(state.jobs.first { $0.id == "a" }?.status == .succeeded)
        #expect(state.filter == .active && state.filteredJobs == [other] && state.selectedJobID == "b")

        MockURLProtocol.handler = { request in
            try #require(request.url?.path == "/api/jobs/b/cancel")
            return (response(for: request), [Data(#"{"id":"b","status":"cancelled","revision":1}"#.utf8)])
        }
        await state.cancel(other)
        #expect(state.jobs.first { $0.id == "b" }?.status == .cancelled, "A 的变化不能吞掉 B 的回包")
        #expect(state.filteredJobs.isEmpty && state.selectedJobID == nil)
    }

    @MainActor
    @Test func testReconnectAndFailedResetCannotRewindTheStream() async throws {
        let root = FileManager.default.temporaryDirectory.appending(path: "tidemark-reconnect-\(UUID().uuidString)")
        defer {
            MockURLProtocol.handler = nil
            try? FileManager.default.removeItem(at: root)
        }
        let state = isolatedAppState(root: root)
        let old = Job(id: "a", status: .queued)
        let live = Job(id: "a", status: .analyzing)
        let other = Job(id: "b", status: .failed)
        await state.applyStreamEvent(JobEventEnvelope(type: "snapshot", jobs: [old], revision: 5))
        await state.applyStreamEvent(JobEventEnvelope(type: "job", job: live, revision: 9))
        await state.applyStreamEvent(JobEventEnvelope(type: "snapshot", jobs: [old, other], revision: 7))
        #expect(state.jobs == [live, other], "重连快照覆盖旧行，但不能回滚已收到的增量")
        await state.applyStreamEvent(JobEventEnvelope(type: "snapshot", jobs: [], revision: 6))
        await state.applyStreamEvent(.malformedEvent)
        MockURLProtocol.handler = { request in (response(for: request, status: 503), [Data("{}".utf8)]) }
        await state.applyStreamEvent(.droppedEvent)
        await state.applyStreamEvent(JobEventEnvelope(type: "job", job: old, revision: 8))
        #expect(state.jobs == [live, other] && state.banner?.kind == .error)

        let done = Job(id: "a", status: .succeeded)
        await state.applyStreamEvent(JobEventEnvelope(type: "snapshot", jobs: [done], revision: 10))
        await state.applyStreamEvent(JobEventEnvelope(type: "job", job: other, revision: 10))
        #expect(state.jobs == [done], "较新的完整快照可删除已消失的任务")
    }

    @MainActor
    @Test func testDeleteWinsOverPendingAndLateDataOnlyInItsOwnSession() async throws {
        let root = FileManager.default.temporaryDirectory.appending(path: "tidemark-delete-\(UUID().uuidString)")
        defer {
            MockURLProtocol.handler = nil
            try? FileManager.default.removeItem(at: root)
        }
        let state = isolatedAppState(root: root)
        state.health = readyHealthStatus()
        let gone = Job(id: "gone", status: .failed)
        await state.applyStreamEvent(JobEventEnvelope(type: "job", job: gone, revision: 7))
        MockURLProtocol.handler = { request in
            if request.httpMethod == "DELETE" { return (response(for: request), [Data("{}".utf8)]) }
            return (response(for: request), [Data(#"{"jobs":[],"revision":6}"#.utf8)])
        }
        await state.performConfirmation(.delete(gone))
        await state.refresh()
        #expect(state.jobs.isEmpty, "尚未被全量覆盖的旧增量也必须丢弃")
        await state.applyStreamEvent(JobEventEnvelope(type: "snapshot", jobs: [gone], revision: 8))
        await state.applyStreamEvent(JobEventEnvelope(type: "job", job: gone, revision: 9))
        #expect(state.jobs.isEmpty && state.selectedJobID == nil)

        state.invalidateSession()
        await state.applyStreamEvent(JobEventEnvelope(type: "snapshot", jobs: [gone], revision: 0))
        #expect(state.jobs == [gone] && state.selectedJobID == gone.id, "新工作区可使用同一 ID 和从零开始的版本")
    }

    @MainActor
    @Test func testUnversionedAcknowledgementDoesNotUndoANewerMove() async throws {
        let root = FileManager.default.temporaryDirectory.appending(path: "tidemark-ack-\(UUID().uuidString)")
        defer {
            MockURLProtocol.handler = nil
            try? FileManager.default.removeItem(at: root)
        }
        let state = isolatedAppState(root: root)
        state.health = readyHealthStatus()
        let original = Job(id: "a", status: .succeeded, finalPath: "first/note.md")
        let moved = Job(id: "a", status: .succeeded, finalPath: "second/note.md")
        state.jobs = [original]
        MockURLProtocol.handler = { request in
            try whileInFlight {
                await state.applyStreamEvent(JobEventEnvelope(type: "job", job: moved, revision: 3))
            }
            let stale = #"{"id":"a","status":"succeeded","final_path":"first/note.md"}"#
            return (response(for: request), [Data(stale.utf8)])
        }
        await state.acknowledgeWarnings(original)
        #expect(state.jobs == [moved])
    }

    @MainActor
    @Test func testHistoryRetryDoesNotInsertAnActiveRowIntoHistory() async throws {
        let root = FileManager.default.temporaryDirectory.appending(path: "tidemark-retry-\(UUID().uuidString)")
        defer {
            MockURLProtocol.handler = nil
            try? FileManager.default.removeItem(at: root)
        }
        let state = isolatedAppState(root: root)
        state.health = readyHealthStatus()
        let failed = Job(id: "a", status: .failed, completedAt: ISO8601DateFormatter().string(from: Date()))
        state.presentHistory([failed])
        MockURLProtocol.handler = { request in
            let body = request.httpMethod == "POST"
                ? #"{"id":"a","status":"queued","revision":5}"#
                : #"{"jobs":[{"id":"a","status":"failed"}],"revision":4}"#
            return (response(for: request), [Data(body.utf8)])
        }
        await state.retry(failed)
        #expect(state.view == .history && state.jobs.isEmpty && state.selectedJobID == nil)
        await state.refresh()
        #expect(state.jobs.isEmpty, "旧历史列表不能让已经重试的任务重新出现")
        await state.switchView()
        #expect(state.view == .current && state.jobs == [Job(id: "a", status: .queued)])
    }

    @MainActor
    @Test func testUnrelatedActionSurvivesHistoryAndAnEqualRevisionReconnect() async throws {
        let root = FileManager.default.temporaryDirectory.appending(path: "tidemark-twin-\(UUID().uuidString)")
        defer {
            MockURLProtocol.handler = nil
            try? FileManager.default.removeItem(at: root)
        }
        for viaHistory in [false, true] {
            let state = isolatedAppState(root: root)
            state.health = readyHealthStatus()
            let first = Job(id: "a", status: .failed)
            let done = Job(id: "a", status: .succeeded)
            let other = Job(id: "b", status: .queued)
            let cancelled = Job(id: "b", status: .cancelled)
            await state.applyStreamEvent(JobEventEnvelope(type: "snapshot", jobs: [first, other], revision: 1))
            MockURLProtocol.handler = { request in
                let payload: String
                if request.httpMethod == "POST" {
                    // B's reply was sampled before the changes to A.
                    payload = #"{"id":"b","status":"cancelled","revision":2}"#
                } else if request.url?.query == "view=history" {
                    payload = #"{"jobs":[{"id":"a","status":"failed"}],"revision":3}"#
                } else {
                    payload = #"{"jobs":[{"id":"a","status":"succeeded"},{"id":"b","status":"queued"}],"revision":9}"#
                }
                return (response(for: request), [Data(payload.utf8)])
            }
            if viaHistory { await state.switchView() }
            await state.applyStreamEvent(JobEventEnvelope(type: "job", job: done, revision: 8))
            if viaHistory { await state.switchView() } else { await state.refresh() }
            await state.cancel(other)
            #expect(state.jobs == [done, cancelled], "跨页不能把没有变化的 B 当成新版本")
            await state.applyStreamEvent(JobEventEnvelope(type: "snapshot", jobs: [done, other], revision: 9))
            #expect(state.jobs == [done, cancelled], "重复的旧快照不能撤回 B 的操作")
        }
    }

    @Test func testPerJobActionOrderingAndDeletion() {
        var revisions = JobRevisionStore()
        let running = Job(id: "a", status: .downloading)
        let old = Job(id: "a", status: .queued)
        let other = Job(id: "b", status: .queued)
        let started = revisions.acceptAction(running, revision: 8)
        let stale = revisions.acceptAction(old, revision: 5)
        let independent = revisions.acceptEvent(other, revision: 6)
        #expect(started && !stale && independent)
        let delayed = JobListResponse(jobs: [old], revision: 4)
        #expect(revisions.merge(delayed, replacing: [running]) == [running, other])
        revisions.remove("a")
        let lateAction = revisions.acceptAction(old, revision: 10)
        let lateEvent = revisions.acceptEvent(old, revision: nil)
        #expect(!lateAction && !lateEvent)
        #expect(revisions.merge(delayed, replacing: [other]) == [other])
    }

    @Test func testCurrentComparisonIncludesEventsSeenFromHistory() {
        var revisions = JobRevisionStore()
        let failed = Job(id: "a", status: .failed)
        let busy = Job(id: "a", status: .downloading)
        _ = revisions.merge(JobListResponse(jobs: [failed], revision: 1), replacing: [])
        _ = revisions.history(JobListResponse(jobs: [failed], revision: 3), leaving: [failed])
        _ = revisions.acceptEvent(busy, revision: 8)
        _ = revisions.merge(JobListResponse(jobs: [busy], revision: 9), replacing: [])
        let stopped = revisions.acceptAction(Job(id: "a", status: .cancelled), revision: 8)
        #expect(stopped, "历史页已收到的运行状态在版本 9 没有变化")
    }

    @Test func testFirstSnapshotAfterAGapAndActionAtTheSameRevision() {
        var revisions = JobRevisionStore()
        let old = Job(id: "a", status: .queued)
        let done = Job(id: "a", status: .failed)
        let list = JobListResponse(jobs: [done], revision: 10)
        #expect(revisions.merge(list, replacing: []) == [done])
        let lateCreate = revisions.acceptAction(old, revision: 4)
        #expect(!lateCreate, "首次全量快照也不能被旧的创建回包覆盖")

        let retried = revisions.acceptAction(old, revision: 10)
        #expect(retried, "操作的 revision 在执行前采样，可与已知状态相等")
        #expect(revisions.merge(list, replacing: [old]) == [old], "同时采样的旧列表不能撤回重试")
        let finished = JobListResponse(jobs: [done], revision: 11)
        #expect(revisions.merge(finished, replacing: [old]) == [done])
    }
}
