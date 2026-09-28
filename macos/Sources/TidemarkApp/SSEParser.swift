import Foundation

struct SSEEvent: Equatable, Sendable {
    var name: String
    var data: String
    /// Set on the marker emitted when an event outgrew the buffer and was
    /// thrown away, so the reader can fetch the lost state another way.
    var dropped = false

    static let droppedMarker = SSEEvent(name: "", data: "", dropped: true)
}

struct SSEParser: Sendable {
    static let maxBufferSize = 1_048_576
    private var buffer = Data()
    private var eventName = "message"
    private var dataLines: [String] = []
    private var eventBytes = 0
    private var droppingEvent = false
    private var discardedLineIsEmpty = false

    mutating func feed(_ chunk: Data) -> [SSEEvent] {
        chunk.compactMap { feed($0) }
    }

    // Process each byte once; only decode when a complete line arrives.
    mutating func feed(_ byte: UInt8) -> SSEEvent? {
        if droppingEvent {
            if byte == 0x0A {
                if discardedLineIsEmpty { droppingEvent = false }
                discardedLineIsEmpty = true
            } else if byte != 0x0D {
                discardedLineIsEmpty = false
            }
            return nil
        }
        if byte != 0x0A {
            buffer.append(byte)
            if buffer.count + eventBytes > Self.maxBufferSize {
                buffer.removeAll(keepingCapacity: false)
                dataLines.removeAll(keepingCapacity: false)
                eventBytes = 0
                eventName = "message"
                droppingEvent = true
                discardedLineIsEmpty = false
                return .droppedMarker
            }
            return nil
        }
        if buffer.last == 0x0D { buffer.removeLast() }
        let line = String(data: buffer, encoding: .utf8)
        buffer.removeAll(keepingCapacity: true)
        guard let line else { return nil }
        if line.isEmpty {
            let event = dataLines.isEmpty ? nil : SSEEvent(name: eventName, data: dataLines.joined(separator: "\n"))
            eventName = "message"
            dataLines.removeAll(keepingCapacity: true)
            eventBytes = 0
            return event
        }
        guard !line.hasPrefix(":") else { return nil }
        let parts = line.split(separator: ":", maxSplits: 1, omittingEmptySubsequences: false)
        var value = parts.count > 1 ? String(parts[1]) : ""
        if value.hasPrefix(" ") { value.removeFirst() }
        if parts[0] == "event" { eventName = value }
        if parts[0] == "data" {
            dataLines.append(value)
            eventBytes += value.utf8.count + 1
        }
        return nil
    }
}
