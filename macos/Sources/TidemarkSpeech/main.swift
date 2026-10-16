import AVFoundation
import Foundation
import Speech

// On-device transcription with the speech recognition built into macOS, for the
// worker's "apple" engine. `TidemarkSpeech transcribe` reads one JSON request
// line on stdin, {"audio": path, "locale": BCP-47, "hints": [String]}, and
// writes one JSON event per line on stdout: "segment", "progress", then "done",
// or a single "error" with a code the worker turns into a message. Nothing is
// logged, and the audio never leaves this Mac.

struct Request: Decodable {
    let audio: String
    let locale: String
    let hints: [String]
}

enum Failure: String, Error {
    case unsupportedLocale = "unsupported_locale"
    case assetsUnavailable = "assets_unavailable"
    case unreadableAudio = "unreadable_audio"
    case notAuthorized = "not_authorized"
    case failed
}

func emit(_ event: [String: Any]) {
    guard var line = try? JSONSerialization.data(withJSONObject: event) else { return }
    line.append(0x0A)
    FileHandle.standardOutput.write(line)
}

func milliseconds(_ time: CMTime) -> Int {
    time.isNumeric ? max(Int((time.seconds * 1000).rounded()), 0) : 0
}

/// Speech recognition is a privacy permission; macOS asks once, on behalf of the App.
func authorize() async throws(Failure) {
    var status = SFSpeechRecognizer.authorizationStatus()
    if status == .notDetermined {
        status = await withCheckedContinuation { continuation in
            SFSpeechRecognizer.requestAuthorization { continuation.resume(returning: $0) }
        }
    }
    guard status == .authorized else { throw .notAuthorized }
}

func transcribe(_ request: Request) async throws(Failure) {
    // The checks that need no permission come first, so a bad request never prompts.
    let audio: AVAudioFile
    do {
        audio = try AVAudioFile(forReading: URL(filePath: request.audio))
    } catch {
        throw .unreadableAudio
    }
    guard let locale = await SpeechTranscriber.supportedLocale(equivalentTo: Locale(identifier: request.locale)) else {
        throw .unsupportedLocale
    }
    try await authorize()
    let seconds = Double(audio.length) / audio.processingFormat.sampleRate
    let transcriber = SpeechTranscriber(
        locale: locale,
        transcriptionOptions: [],
        reportingOptions: [],
        attributeOptions: [.audioTimeRange]
    )
    do {
        if let installation = try await AssetInventory.assetInstallationRequest(supporting: [transcriber]) {
            try await installation.downloadAndInstall()
        }
    } catch {
        throw .assetsUnavailable
    }

    let analyzer = SpeechAnalyzer(modules: [transcriber])
    let results = Task {
        for try await result in transcriber.results {
            let text = String(result.text.characters)
            emit(["event": "segment", "begin_ms": milliseconds(result.range.start), "end_ms": milliseconds(result.range.end), "text": text])
            if seconds > 0 {
                emit(["event": "progress", "fraction": min(result.range.end.seconds / seconds, 1)])
            }
        }
    }
    do {
        let hints = request.hints.filter { !$0.isEmpty }
        if !hints.isEmpty {
            let context = AnalysisContext()
            context.contextualStrings[.general] = hints
            try await analyzer.setContext(context)
        }
        if let last = try await analyzer.analyzeSequence(from: audio) {
            try await analyzer.finalizeAndFinish(through: last)
        } else {
            await analyzer.cancelAndFinishNow()
        }
        try await results.value
    } catch {
        results.cancel()
        throw .failed
    }
}

guard CommandLine.arguments.dropFirst().first == "transcribe",
      let line = readLine(strippingNewline: true),
      let request = try? JSONDecoder().decode(Request.self, from: Data(line.utf8)) else {
    emit(["event": "error", "code": Failure.failed.rawValue])
    exit(2)
}
do throws(Failure) {
    try await transcribe(request)
    emit(["event": "done"])
} catch {
    emit(["event": "error", "code": error.rawValue])
    exit(1)
}
