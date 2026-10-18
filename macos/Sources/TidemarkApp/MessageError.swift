import Foundation

/// An error whose only payload is the message it shows.
enum MessageError: AppTextError {
    case message(AppText)
    var text: AppText { switch self { case .message(let value): value } }
}
