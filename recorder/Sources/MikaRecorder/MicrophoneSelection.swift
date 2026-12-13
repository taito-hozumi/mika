import Foundation
import MikaMicPolicy

typealias AudioInputCandidate = MikaMicPolicy.AudioInputCandidate
typealias AudioTransport = MikaMicPolicy.AudioTransport
typealias PinnedLookup = MikaMicPolicy.PinnedLookup

extension AudioTransport {
    /// The four characters (`usb `), or hex for a value that is not printable ASCII.
    static func code(_ value: UInt32) -> String {
        let bytes = [24, 16, 8, 0].map { UInt8(truncatingIfNeeded: value >> UInt32($0)) }
        guard value != 0, bytes.allSatisfy({ (0x20...0x7E).contains($0) }) else {
            return String(format: "0x%08x", value)
        }
        return String(decoding: bytes, as: UTF8.self)
    }

    /// `code`, or "unknown" when the transport could not be read.
    static func describe(_ value: UInt32?) -> String {
        value.map(code) ?? "unknown"
    }
}

extension MicPolicy.Rejection {
    var message: String {
        switch self {
        case .noInputChannels: "it has no input channels"
        case .ownDevice: "it is the recorder's own device"
        case .continuity: "it is a Continuity microphone"
        case .aggregate: "it is an aggregate device, which can include a Continuity Camera microphone"
        case .unreadableTransport: "its transport type could not be read"
        case .unknownTransport(let value): "its transport type \(AudioTransport.code(value)) is not known"
        case .bluetoothRequiresPin: "Bluetooth microphones require an explicit selection with --mic-device"
        case .displayOrAirPlayFallback: "it is never chosen automatically"
        case .virtualRequiresPin: "it is a virtual device, used only when selected with --mic-device"
        case .unsupportedFormat: "its input format is not packed, interleaved 32-bit float PCM"
        }
    }
}

extension MicPolicy.Choice {
    var pinnedNote: String? {
        switch pinIssue {
        case nil: nil
        case .absent: "The selected microphone is not connected."
        case .hidden: "The selected microphone is not in the list of visible inputs."
        case .rejected(let name, let why):
            "The selected microphone \"\(name)\" is never used because \(why.message)."
        }
    }

    var summary: String {
        let target = AudioTransport.kind(device.transport) == .builtIn
            ? "the built-in microphone \"\(device.name)\"" : "\"\(device.name)\""
        let base = switch reason {
        case .pinned:
            "Recording from the selected microphone \"\(device.name)\"."
        case .systemDefault:
            "Recording from the default input \"\(device.name)\"."
        case .defaultIsContinuity(let name):
            "The default input \"\(name)\" is a Continuity microphone; recording from \(target) instead."
        case .defaultNotUsable(let name, let why):
            "The default input \"\(name)\" is not used because \(why.message); recording from \(target) instead."
        case .noUsableDefault:
            "No usable default input; recording from \(target) instead."
        }
        return pinnedNote.map { "\(base) \($0)" } ?? base
    }
}

/// Adapter for the recorder's CLI and JSON protocol.
enum MicrophoneSelection {
    /// Prefix of the UIDs of the aggregate devices the recorder creates for itself.
    static let privateDeviceUIDPrefix = "org.mika.recorder.private."
    private static let policy = MicPolicy(privateDeviceUIDPrefix: privateDeviceUIDPrefix)
    typealias Choice = MicPolicy.Choice

    static let unavailableMessage = """
        No usable microphone is available. Continuity microphones from an iPhone or iPad \
        are never used. Connect a built-in or wired microphone, or select a Bluetooth \
        microphone explicitly with --mic-device <UID>.
        """

    static let aggregateMessage = """
        Aggregate devices are not used as the microphone, because they can include a \
        Continuity Camera microphone. Pass the physical device instead.
        """

    static let deviceListUnreadableMessage = "Core Audio could not list the audio devices."

    static let pinnedLookupFailedMessage =
        "Core Audio could not look up the selected microphone, so it cannot be opened yet; no other microphone is used instead."

    /// The chosen device's input channels could not be read.
    static func channelsUnreadableMessage(_ name: String) -> String {
        "Core Audio could not read the input channels of the microphone \"\(name)\", so it cannot be opened yet."
    }

    /// The chosen device's input streams are not settled yet (usually in the middle of a change).
    static func unsettledMessage(_ name: String) -> String {
        "The microphone \"\(name)\" is changing its input format and cannot be opened yet."
    }

    enum Result: Equatable {
        case use(Choice)
        /// No device qualifies now; may change as devices settle.
        case unavailable(String)
        /// The pinned device can never be used (any aggregate device, the recorder's own
        /// included): an error, not a fallback.
        case refused(String)
    }

    static func rejection(_ device: AudioInputCandidate, as use: MicPolicy.Use) -> String? {
        policy.rejection(device, as: use)?.message
    }

    static func isUsable(_ device: AudioInputCandidate) -> Bool {
        policy.isUsable(device)
    }

    static func fallbackRank(_ device: AudioInputCandidate) -> Int? {
        policy.fallbackRank(device)
    }

    static func openability(_ device: AudioInputCandidate, as use: MicPolicy.Use) -> MicPolicy.Openability {
        policy.openability(device, as: use)
    }

    static func refusalBeforeLookup(pinnedUID: String?) -> String? {
        policy.refusalBeforeLookup(pinnedUID: pinnedUID).map { _ in aggregateMessage }
    }

    static func stillAcceptable(_ choice: Choice, now: AudioInputCandidate?) -> Bool {
        policy.stillAcceptable(choice, now: now)
    }

    static func choose(
        from devices: [AudioInputCandidate], pinnedUID: String? = nil, pinnedLookup: PinnedLookup = .absent
    ) -> Result {
        switch policy.choose(from: devices, pinnedUID: pinnedUID, pinnedLookup: pinnedLookup) {
        case .use(let choice): .use(choice)
        case .refused(.aggregate): .refused(aggregateMessage)
        case .unavailable(.noUsableMicrophone): .unavailable(unavailableMessage)
        case .unavailable(.pinnedLookupFailed): .unavailable(pinnedLookupFailedMessage)
        case .unavailable(.channelsUnreadable(let name)): .unavailable(channelsUnreadableMessage(name))
        case .unavailable(.unsettledFormat(let name)): .unavailable(unsettledMessage(name))
        }
    }
}
