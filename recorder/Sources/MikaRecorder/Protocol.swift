import AVFoundation
import Darwin
import Foundation
import RecorderSupport

let version = "0.3.0"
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
    /// The UID of the microphone to record from while it is connected (`--mic-device`).
    let micDevice: String?
    let micSuspended: Bool
    let exclusions: ProcessExclusions

    init(_ arguments: [String]) throws {
        let allowed = ["--source", "--out-dir", "--rotate-seconds", "--synthetic",
                       "--synthetic-hz", "--duration", "--mic-device"]
        var values: [String: String] = [:]
        var ids: [String] = []
        var prefixes: [String] = []
        var arguments = arguments.makeIterator()
        while let option = arguments.next() {
            if option == "--mic-suspended", values[option] == nil {
                values[option] = "true"
                continue
            }
            guard let value = arguments.next() else {
                throw RecorderError("Missing value for \(option).")
            }
            if option == "--exclude-bundle-id" || option == "--exclude-bundle-prefix" {
                guard value.range(of: #"^[A-Za-z0-9_.-]{1,255}\z"#, options: .regularExpression) != nil else {
                    throw RecorderError("Invalid bundle identifier or prefix.")
                }
                if option == "--exclude-bundle-id" { ids.append(value) }
                else { prefixes.append(value) }
                continue
            }
            guard allowed.contains(option), values[option] == nil else {
                throw RecorderError("Unknown or repeated record option: \(option)")
            }
            values[option] = value
        }
        exclusions = ProcessExclusions(ids: ids, prefixes: prefixes)
        micSuspended = values["--mic-suspended"] != nil
        guard let source = Source(rawValue: values["--source"] ?? "") else {
            throw RecorderError("--source must be mic, system, or both.")
        }
        guard !micSuspended || source == .both else {
            throw RecorderError("--mic-suspended requires --source both.")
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
        micDevice = try micDeviceOption(values["--mic-device"])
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

func micDeviceOption(_ value: String?) throws -> String? {
    guard let value else { return nil }
    guard !value.isEmpty, value.count <= 1024, !value.contains(where: \.isNewline) else {
        throw RecorderError("--mic-device must be a device UID as listed by mika-recorder devices.")
    }
    return value
}

private func transportValue(_ transport: UInt32?) -> Any {
    transport.map(AudioTransport.code) ?? NSNull()
}

func inputDeviceReport(
    _ devices: [AudioInputCandidate], pinnedUID: String?, pinnedLookup: PinnedLookup = .absent
) -> [String: Any] {
    var event: [String: Any] = [
        "event": "devices",
        // Devices without input channels are listed for the selection only (so that a
        // pinned aggregate is refused whatever its channels), not reported as inputs. A
        // device whose channels could not be read is reported, with `input_channels` null.
        "inputs": devices.filter { $0.inputChannels != 0 }.map { device in
            // The most permissive use: what `--mic-device` would allow.
            let why = MicrophoneSelection.rejection(device, as: .pinned)
            var input: [String: Any] = [
                "uid": device.uid, "name": device.name,
                "transport": transportValue(device.transport),
                "input_channels": device.inputChannels.map { $0 as Any } ?? NSNull(), "default": device.isDefault,
                "usable": why == nil,
            ]
            if let why {
                input["unusable_reason"] = "It is never used because \(why)."
            }
            return input
        },
    ]
    // The same decision `record` makes when it starts: what it would open now, or nothing
    // (for example while the device it would choose is changing its format).
    switch MicrophoneSelection.choose(from: devices, pinnedUID: pinnedUID, pinnedLookup: pinnedLookup) {
    case .use(let choice):
        event["mic"] = [
            "uid": choice.device.uid, "name": choice.device.name,
            "transport": transportValue(choice.device.transport),
            "reason": choice.reasonCode, "message": choice.summary,
        ]
    case .unavailable(let message), .refused(let message):
        event["mic"] = NSNull()
        event["message"] = message
    }
    return event
}

/// Lists input devices and the microphone `record` would open. Reads properties only: it
/// starts no IO, changes no device setting and shows no permission dialog.
func devices(_ arguments: [String], output: EventOutput) throws {
    var pinnedUID: String?
    switch arguments.count {
    case 0:
        break
    case 2 where arguments[0] == "--mic-device":
        pinnedUID = try micDeviceOption(arguments[1])
    default:
        throw RecorderError("devices accepts only --mic-device <UID>.")
    }
    try output.emit(devicesReport(pinnedUID: pinnedUID))
}

/// The `devices` event. The recorder's own private UIDs are refused before Core Audio is asked
/// anything: that refusal does not depend on the device list, which is then reported only if
/// it can be read. Otherwise a list that cannot be read is an error.
func devicesReport(
    pinnedUID: String?,
    list: () -> [InputDevices.Device]? = { InputDevices.visibleDevices() },
    resolve: (String) -> PinnedLookup = { InputDevices.resolve(uid: $0) }
) throws -> [String: Any] {
    if MicrophoneSelection.refusalBeforeLookup(pinnedUID: pinnedUID) != nil {
        return inputDeviceReport([], pinnedUID: pinnedUID).merging(
            ["inputs": inputDeviceReport(list()?.map(\.candidate) ?? [], pinnedUID: nil)["inputs"] ?? []]
        ) { $1 }
    }
    guard let devices = list() else {
        throw RecorderError(MicrophoneSelection.deviceListUnreadableMessage)
    }
    return inputDeviceReport(
        devices.map(\.candidate), pinnedUID: pinnedUID, pinnedLookup: pinnedUID.map(resolve) ?? .absent
    )
}

/// Version 1 also accepts an omitted version. Ignore unrelated stdin bytes
/// (legacy keepalives), including the rest of an oversized line.
struct ControlInput {
    private struct Command: Decodable {
        let v: Int?
        let cmd: String
        let request_id: String?
    }

    private var line = Data()
    private var overflow = false
    private var requests: [String?] = []

    mutating func consume(_ bytes: ArraySlice<UInt8>) -> Bool {
        for byte in bytes {
            if byte == 10 {
                defer {
                    line.removeAll(keepingCapacity: true)
                    overflow = false
                }
                guard !overflow, let item = try? JSONDecoder().decode(Command.self, from: line),
                      item.v ?? 1 == 1 else { continue }
                if item.cmd == "stop" { return true }
                if item.cmd == "suspend_mic", (item.request_id?.utf8.count ?? 0) <= 128,
                   requests.count < 64 {
                    requests.append(item.request_id)
                }
            } else if line.count < 4096 {
                line.append(byte)
            } else {
                overflow = true
            }
        }
        return false
    }

    mutating func takeSuspensions() -> [String?] {
        defer { requests.removeAll() }
        return requests
    }
}
