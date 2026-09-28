import SwiftUI

/// Leading glyph of a job row.  Work in flight gets a small thinking spark;
/// every other state a distinct hand-drawn mark, so the state never rests on
/// colour alone and "Differentiate without colour" needs no special case.
struct StatusGlyph: View {
    let status: JobStatus
    var size: CGFloat = 16

    var body: some View {
        Group {
            switch status {
            case .queued:
                ThinkingSpark(phase: .waiting, size: size)
            case .awaitingConfirmation:
                ThinkingSpark(phase: .settled, size: size)
            case .succeeded:
                // Explicit colours: a hierarchical style turns white in a
                // selected table row.
                InkGlyph(kind: .success, size: size, tone: Theme.muted, washed: false)
            case .failed, .needsAction:
                InkGlyph(kind: .problem, size: size)
            case .cancelled, .unknown:
                InkGlyph(kind: .stopped, size: size, tone: Color(nsColor: .tertiaryLabelColor), washed: false)
            default:
                ThinkingSpark(phase: .thinking, size: size)
            }
        }
        .frame(width: size, height: size)
        .accessibilityHidden(true)
    }
}
