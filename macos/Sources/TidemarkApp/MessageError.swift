import Foundation

/// An error whose only payload is the user-facing message it shows.
enum MessageError: LocalizedError {
    case message(String)
    var errorDescription: String? { if case .message(let value) = self { value } else { nil } }
}
