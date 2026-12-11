import Foundation

/// One input-capable audio device as Core Audio reports it, in plain values so the
/// selection policy can be tested without hardware.
struct AudioInputCandidate: Equatable {
    /// Whether the device's input stream formats are ones the recorder can take as they are
    /// (read-only: `kAudioStreamPropertyVirtualFormat`, see `HALInputLayout.check`).
    enum Format: Equatable {
        case supported
        /// A stream format the ring cannot take: never opened.
        case unsupported
        /// Not readable or not settled yet (usually a device in the middle of a change).
        /// Not a reason to pass the device over: opening it is retried.
        case unsettled
    }

    var uid: String
    var name: String
    /// `kAudioDevicePropertyTransportType`, or nil when Core Audio did not report it.
    var transport: UInt32?
    var inputChannels: Int
    var isDefault = false
    var format: Format = .supported
}

/// Transport type IDs from `AudioHardwareBase.h`, as plain four-character codes.
enum AudioTransport {
    enum Kind: Equatable {
        case builtIn
        /// USB, Thunderbolt, FireWire, PCI, AVB: a local wired interface or microphone.
        case wired
        /// Classic and LE Bluetooth. Opening a headset microphone switches it to a
        /// low-quality call profile for everything it plays.
        case bluetooth
        /// iPhone or iPad microphones offered through Continuity Camera.
        case continuity
        case aggregate
        case virtual
        /// HDMI, DisplayPort, AirPlay: output routes rather than microphones.
        case displayOrAirPlay
        case unknown
    }

    static let builtIn = fourCC("bltn")
    static let aggregate = fourCC("grup")
    static let autoAggregate = fourCC("fgrp")
    static let virtual = fourCC("virt")
    static let pci = fourCC("pci ")
    static let usb = fourCC("usb ")
    static let fireWire = fourCC("1394")
    static let bluetooth = fourCC("blue")
    static let bluetoothLE = fourCC("blea")
    static let hdmi = fourCC("hdmi")
    static let displayPort = fourCC("dprt")
    static let airPlay = fourCC("airp")
    static let avb = fourCC("eavb")
    static let thunderbolt = fourCC("thun")
    static let continuityCaptureWired = fourCC("ccwd")
    static let continuityCaptureWireless = fourCC("ccwl")
    /// Deprecated since macOS 13 in favor of the two above, still recognized.
    static let continuityCapture = fourCC("ccap")

    static func fourCC(_ text: String) -> UInt32 {
        text.utf8.prefix(4).reduce(UInt32(0)) { ($0 << 8) | UInt32($1) }
    }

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

    static func kind(_ value: UInt32?) -> Kind {
        guard let value else { return .unknown }
        return switch value {
        case builtIn: .builtIn
        case usb, thunderbolt, fireWire, pci, avb: .wired
        case bluetooth, bluetoothLE: .bluetooth
        case continuityCaptureWired, continuityCaptureWireless, continuityCapture: .continuity
        case aggregate, autoAggregate: .aggregate
        case virtual: .virtual
        case hdmi, displayPort, airPlay: .displayOrAirPlay
        default: .unknown
        }
    }
}

/// Which microphone the recorder opens. Pure: `InputDevices` lists devices, this decides.
///
/// - A pinned device (`--mic-device <UID>`) is used while it exists and qualifies.
/// - Otherwise the system default input is used, unless it is a Continuity microphone or
///   another device the default may not be. macOS can move the default input to a nearby
///   iPhone or iPad when headphones disconnect; the recorder then falls back to a local
///   microphone: built-in first, then wired (USB, Thunderbolt, FireWire, PCI, AVB).
/// - Continuity microphones are never opened, not even when pinned.
/// - Aggregate devices are never opened, whether pinned, the default or a fallback: their
///   sub-devices can include a Continuity microphone, and can change at any moment. Pinning
///   one is an error; as the default, the automatic fallback applies.
/// - A device whose transport type is unknown or could not be read is never opened: it
///   could be anything, a Continuity microphone included.
/// - A device whose input streams use a format the recorder cannot take as it is (see
///   `StreamFormat.isSupported`) is never opened.
/// - Bluetooth, display and AirPlay devices are used only as the default input or when
///   pinned, never as an automatic fallback: opening a Bluetooth headset microphone
///   degrades its playback.
/// - Virtual devices are used only when pinned: where their audio comes from cannot be
///   checked, so being the system default is not enough.
/// - The recorder's own private aggregate device (UID prefix `privateDeviceUIDPrefix`) is
///   never opened as a microphone.
///
/// The choice is made when the `mic` track starts or reopens. While recording, a change of
/// the default input or of the device list never moves the open microphone (see
/// `stillAcceptable`).
enum MicrophoneSelection {
    /// Prefix of the UIDs of the aggregate devices the recorder creates for itself.
    static let privateDeviceUIDPrefix = "org.mika.recorder.private."

    static let unavailableMessage = """
        No usable microphone is available. Continuity microphones from an iPhone or iPad \
        are never used. Connect a built-in or wired microphone, or choose another input \
        in System Settings > Sound.
        """

    static let aggregateMessage = """
        Aggregate devices are not used as the microphone, because they can include a \
        Continuity Camera microphone. Pass the physical device instead.
        """

    /// How a device came to be chosen, which decides what it may be.
    enum Use: Equatable {
        case pinned
        case defaultInput
        case fallback
    }

    enum Reason: Equatable {
        case pinned
        case systemDefault
        /// The default input is a Continuity microphone (its name).
        case defaultIsContinuity(String)
        /// The default input is a device the default may not be (its name, and why).
        case defaultNotUsable(String, String)
        /// No usable default input: none, no input channels, or the recorder's own device.
        case noUsableDefault
    }

    struct Choice: Equatable {
        let device: AudioInputCandidate
        let reason: Reason
        /// Why a pinned device was not used, when one was given and the automatic choice applied.
        let pinnedNote: String?

        var use: Use {
            switch reason {
            case .pinned: .pinned
            case .systemDefault: .defaultInput
            case .defaultIsContinuity, .defaultNotUsable, .noUsableDefault: .fallback
            }
        }

        var isFallback: Bool { use == .fallback }

        /// Whether the recorder uses another microphone than the one it would normally use.
        var needsWarning: Bool { isFallback || pinnedNote != nil }

        var reasonCode: String {
            switch reason {
            case .pinned: "pinned"
            case .systemDefault: "default"
            case .defaultIsContinuity: "continuity_default"
            case .defaultNotUsable: "unusable_default"
            case .noUsableDefault: "no_usable_default"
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
                "The default input \"\(name)\" is not used because \(why); recording from \(target) instead."
            case .noUsableDefault:
                "No usable default input; recording from \(target) instead."
            }
            return pinnedNote.map { "\(base) \($0)" } ?? base
        }
    }

    enum Result: Equatable {
        case use(Choice)
        /// No device qualifies now; may change as devices settle.
        case unavailable(String)
        /// The pinned device can never be used (an aggregate device): an error, not a fallback.
        case refused(String)
    }

    static func isContinuity(_ device: AudioInputCandidate) -> Bool {
        AudioTransport.kind(device.transport) == .continuity
    }

    static func isAggregate(_ device: AudioInputCandidate) -> Bool {
        AudioTransport.kind(device.transport) == .aggregate
    }

    /// Why the device may not be opened for the use, or nil when it may.
    static func rejection(_ device: AudioInputCandidate, as use: Use) -> String? {
        guard device.inputChannels > 0 else { return "it has no input channels" }
        guard !device.uid.hasPrefix(privateDeviceUIDPrefix) else { return "it is the recorder's own device" }
        let transport = device.transport
        switch AudioTransport.kind(transport) {
        case .builtIn, .wired:
            break
        case .continuity:
            return "it is a Continuity microphone"
        case .aggregate:
            return "it is an aggregate device, which can include a Continuity Camera microphone"
        case .unknown:
            return transport == nil
                ? "its transport type could not be read"
                : "its transport type \(AudioTransport.code(transport ?? 0)) is not known"
        case .bluetooth, .displayOrAirPlay:
            if use == .fallback { return "it is never chosen automatically" }
        case .virtual:
            if use != .pinned { return "it is a virtual device, used only when selected with --mic-device" }
        }
        if device.format == .unsupported {
            return "its input format is not packed, interleaved 32-bit float PCM"
        }
        return nil
    }

    /// Whether the device may be opened at all: when pinned, the most permissive use.
    static func isUsable(_ device: AudioInputCandidate) -> Bool {
        rejection(device, as: .pinned) == nil
    }

    /// Fallback rank, lower first; nil means never an automatic fallback.
    static func fallbackRank(_ device: AudioInputCandidate) -> Int? {
        guard rejection(device, as: .fallback) == nil else { return nil }
        switch AudioTransport.kind(device.transport) {
        case .builtIn: return 0
        case .wired: return 1
        default: return nil
        }
    }

    static func choose(from devices: [AudioInputCandidate], pinnedUID: String? = nil) -> Result {
        var pinnedNote: String?
        if let pinnedUID, !pinnedUID.isEmpty {
            if let pinned = devices.first(where: { $0.uid == pinnedUID }) {
                if isAggregate(pinned) && !pinned.uid.hasPrefix(privateDeviceUIDPrefix) {
                    return .refused(aggregateMessage)
                }
                guard let why = rejection(pinned, as: .pinned) else {
                    return .use(Choice(device: pinned, reason: .pinned, pinnedNote: nil))
                }
                pinnedNote = "The selected microphone \"\(pinned.name)\" is never used because \(why)."
            } else {
                pinnedNote = "The selected microphone is not connected."
            }
        }
        let current = devices.first(where: \.isDefault)
        let reason: Reason
        if let current {
            guard let why = rejection(current, as: .defaultInput) else {
                return .use(Choice(device: current, reason: .systemDefault, pinnedNote: pinnedNote))
            }
            if isContinuity(current) {
                reason = .defaultIsContinuity(current.name)
            } else if current.inputChannels <= 0 || current.uid.hasPrefix(privateDeviceUIDPrefix) {
                reason = .noUsableDefault
            } else {
                reason = .defaultNotUsable(current.name, why)
            }
        } else {
            reason = .noUsableDefault
        }
        let ranked = devices.enumerated().compactMap { index, device in
            fallbackRank(device).map { (rank: $0, index: index, device: device) }
        }.min { ($0.rank, $0.index) < ($1.rank, $1.index) }
        guard let fallback = ranked?.device else { return .unavailable(unavailableMessage) }
        return .use(Choice(device: fallback, reason: reason, pinnedNote: pinnedNote))
    }

    /// Whether the chosen device, as Core Audio reports it now (nil when it is gone), may
    /// still be opened or kept open for the use it was chosen for. Used right before IO
    /// starts and whenever the open device's own properties change.
    ///
    /// Whether the device is still the default input does not matter: while recording, a
    /// change of the default input (macOS moves it to AirPods each time they connect, and
    /// to an iPhone when they leave) never stops or moves the open microphone. Following
    /// it would split the recording and switch AirPods to their call profile, and the
    /// notifications do not tell a user's choice from an automatic one. To use another
    /// input, start recording again.
    static func stillAcceptable(_ choice: Choice, now: AudioInputCandidate?) -> Bool {
        guard let now, now.uid == choice.device.uid else { return false }
        return rejection(now, as: choice.use) == nil
    }
}
