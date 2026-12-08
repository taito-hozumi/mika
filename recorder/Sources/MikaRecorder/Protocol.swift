import AVFoundation
import Darwin
import Foundation
import RecorderSupport

let version = "0.1.0"
let sampleRate = 16_000

enum Track: String {
    case mic, system
}

enum Source: String {
    case mic, system, both

    var tracks: [Track] {
        switch self {
        case .mic: [.mic]
        case .system: [.system]
        case .both: [.mic, .system]
        }
    }
}

enum Synthetic: String {
    case sine, silence
}

struct RecorderError: LocalizedError {
    let errorDescription: String?

    init(_ message: String) {
        errorDescription = message
    }
}

struct RecordOptions {
    let source: Source
    let directory: RecordDirectory
    let rotationFrames: Int
    let synthetic: Synthetic?
    let frequency: Double
    let duration: Double?

    init(_ arguments: [String]) throws {
        let allowed = ["--source", "--out-dir", "--rotate-seconds", "--synthetic",
                       "--synthetic-hz", "--duration"]
        var values: [String: String] = [:]
        guard arguments.count.isMultiple(of: 2) else {
            throw RecorderError("Each record option requires a value.")
        }
        for index in stride(from: 0, to: arguments.count, by: 2) {
            let option = arguments[index]
            guard allowed.contains(option), values[option] == nil else {
                throw RecorderError("Unknown or repeated record option: \(option)")
            }
            values[option] = arguments[index + 1]
        }
        guard let source = Source(rawValue: values["--source"] ?? "") else {
            throw RecorderError("--source must be mic, system, or both.")
        }
        self.source = source

        guard let path = values["--out-dir"], path.hasPrefix("/") else {
            throw RecorderError("--out-dir must be an existing absolute directory.")
        }

        guard let seconds = Int(values["--rotate-seconds"] ?? "60"),
              (1...86_400).contains(seconds)
        else {
            throw RecorderError("--rotate-seconds must be an integer from 1 to 86400.")
        }
        rotationFrames = seconds * sampleRate

        synthetic = values["--synthetic"].flatMap(Synthetic.init(rawValue:))
        if values["--synthetic"] != nil && synthetic == nil {
            throw RecorderError("--synthetic must be sine or silence.")
        }
        guard let hz = Double(values["--synthetic-hz"] ?? "440"), hz.isFinite, hz > 0 else {
            throw RecorderError("--synthetic-hz must be a positive finite frequency.")
        }
        frequency = hz.truncatingRemainder(dividingBy: Double(sampleRate))

        if let value = values["--duration"] {
            guard let seconds = Double(value), seconds > 0,
                  seconds < Double(Int.max / sampleRate)
            else {
                throw RecorderError("--duration must be a positive number of seconds in range.")
            }
            duration = seconds
        } else {
            duration = nil
        }
        directory = try RecordDirectory(path: path)
    }
}

// The recorder thread owns stdout, including during shutdown.
final class EventOutput {
    private(set) var stdoutClosed = false

    func emit(_ event: [String: Any]) throws {
        guard !stdoutClosed else { return }
        var line = try JSONSerialization.data(withJSONObject: event, options: [.sortedKeys])
        line.append(0x0A)
        try line.withUnsafeBytes { bytes in
            var offset = 0
            while offset < bytes.count {
                let count = write(STDOUT_FILENO, bytes.baseAddress! + offset, bytes.count - offset)
                if count > 0 {
                    offset += count
                    continue
                }
                let code = count < 0 ? errno : EIO
                if code == EINTR { continue }
                if code == EPIPE {
                    // Stop capture and let the consumer finish processing all queued audio.
                    stdoutClosed = true
                    mika_request_stop()
                    return
                }
                throw RecorderError("Could not write recorder events to stdout: \(String(cString: strerror(code))).")
            }
        }
    }
}

func diagnostic(_ message: String) {
    try? FileHandle.standardError.write(contentsOf: Data((message + "\n").utf8))
}

func check(_ arguments: [String], output: EventOutput) throws {
    guard arguments.count == 2, arguments[0] == "--source",
          Source(rawValue: arguments[1]) != nil
    else {
        throw RecorderError("check requires --source mic, system, or both.")
    }
    let os = ProcessInfo.processInfo.operatingSystemVersion
    let minimum = OperatingSystemVersion(majorVersion: 14, minorVersion: 2, patchVersion: 0)
    let supported = ProcessInfo.processInfo.isOperatingSystemAtLeast(minimum)
    let mic: String
    switch AVCaptureDevice.authorizationStatus(for: .audio) {
    case .authorized: mic = "authorized"
    case .denied: mic = "denied"
    case .notDetermined: mic = "not_determined"
    case .restricted: mic = "restricted"
    @unknown default: mic = "restricted"
    }
    var event: [String: Any] = [
        "event": "check", "macos": "\(os.majorVersion).\(os.minorVersion).\(os.patchVersion)",
        "supported": supported, "mic": mic, "system": "unknown",
    ]
    if !supported {
        event["reason"] = "macOS 14.2 or later is required."
    }
    try output.emit(event)
}
