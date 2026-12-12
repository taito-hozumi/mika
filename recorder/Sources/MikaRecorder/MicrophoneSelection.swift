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
    /// Input channels, or nil when Core Audio could not read them (not the same as 0: such
    /// a device may be the microphone, just not one that can be opened now).
    var inputChannels: Int?
    var isDefault = false
    var format: Format = .supported
}

/// What Core Audio answered when the pinned UID was looked up directly
/// (`kAudioHardwarePropertyTranslateUIDToDevice`), hidden devices included.
enum PinnedLookup: Equatable {
    case found(AudioInputCandidate)
    /// Core Audio answered that no device has the UID.
    case absent
    /// The lookup itself failed, or found a device it could not read: says nothing either way.
    case failed

    /// A successful UID translation returned an object. An unreadable or replaced object
    /// cannot establish absence, or rule out a hidden aggregate.
    static func resolved(uid: String, candidate: AudioInputCandidate?) -> Self {
        guard let candidate, candidate.uid == uid, candidate.transport != nil else { return .failed }
        return .found(candidate)
    }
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
///   one is an error, decided before anything else about it (even with no input channels, or
///   input channels that could not be read, and for the recorder's own private aggregate);
///   as the default, the automatic fallback applies.
/// - A device whose transport type is unknown or could not be read is never opened: it
///   could be anything, a Continuity microphone included.
/// - A device whose input streams use a format the recorder cannot take as it is (see
///   `StreamFormat.isSupported`) is never opened.
/// - Bluetooth microphones require a pin even when set as the default input. Opening
///   a headset microphone can degrade playback and interfere with device switching.
/// - Display and AirPlay devices are used only as the default input or when pinned.
/// - Virtual devices are used only when pinned: where their audio comes from cannot be
///   checked, so being the system default is not enough.
/// - The recorder's own private aggregate device (UID prefix `privateDeviceUIDPrefix`) is
///   never opened as a microphone.
///
/// - The device chosen must be one that can be opened now: when its stream formats are not
///   settled yet, or its input channels could not be read, the result is `.unavailable`
///   rather than another microphone. Such a device is not passed over: `record` fails to
///   start with that message (and `devices` reports no microphone with it), and a reopen
///   retries it within its five seconds.
///
/// The choice is made when the `mic` track starts or reopens, and for `devices`, always by
/// `choose`. While recording, a change of the default input or of the device list never
/// moves the open microphone (see `stillAcceptable`).
enum MicrophoneSelection {
    /// Prefix of the UIDs of the aggregate devices the recorder creates for itself.
    static let privateDeviceUIDPrefix = "org.mika.recorder.private."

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
        /// The pinned device can never be used (any aggregate device, the recorder's own
        /// included): an error, not a fallback.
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
        // Unreadable channels are not a reason to pass a device over (see `choose`).
        if let channels = device.inputChannels, channels <= 0 { return "it has no input channels" }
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
        case .bluetooth:
            if use != .pinned { return "Bluetooth microphones require an explicit selection with --mic-device" }
        case .displayOrAirPlay:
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

    /// The microphone to open now. `devices` lists every alive visible device with a UID,
    /// input channels or not, so that a pinned aggregate is refused even when its input
    /// channels are 0 or could not be read. `pinnedLookup` is the pinned UID resolved
    /// directly by Core Audio (`kAudioHardwarePropertyTranslateUIDToDevice`), which finds a
    /// hidden device too: a hidden aggregate is refused as well, rather than reported as not
    /// connected. A UID with the recorder's own prefix is refused before any lookup.
    /// `record` (start and reopen) and `devices` both decide here.
    static func choose(
        from devices: [AudioInputCandidate], pinnedUID: String? = nil, pinnedLookup: PinnedLookup = .absent
    ) -> Result {
        let result = chooseAnyFormat(from: devices, pinnedUID: pinnedUID, pinnedLookup: pinnedLookup)
        guard case .use(let choice) = result else { return result }
        switch openability(choice.device, as: choice.use) {
        case .openable: return result
        case .notNow(let message): return .unavailable(message)
        case .never: return .unavailable(unavailableMessage)  // `chooseAnyFormat` picks none of these
        }
    }

    /// Whether a device may be opened now for a use: the one decision the selection, the
    /// checks right before and right after IO starts, the open device's own change
    /// listeners and `devices` all make.
    enum Openability: Equatable {
        case openable
        /// Never for this use (`rejection`): Continuity, aggregate, unknown transport, no
        /// input channels, an unsupported format, the recorder's own device, and so on.
        case never(String)
        /// Not now, and not a reason to pass the device over: its input channels could not
        /// be read, or its stream formats are not settled.
        case notNow(String)
    }

    static func openability(_ device: AudioInputCandidate, as use: Use) -> Openability {
        if let why = rejection(device, as: use) { return .never(why) }
        guard let channels = device.inputChannels else { return .notNow(channelsUnreadableMessage(device.name)) }
        guard channels > 0, device.format == .supported else { return .notNow(unsettledMessage(device.name)) }
        return .openable
    }

    /// A pinned UID refused before anything is listed or looked up: the recorder's own
    /// private devices (aggregates). Nil when the UID may be looked up.
    static func refusalBeforeLookup(pinnedUID: String?) -> String? {
        guard let pinnedUID, pinnedUID.hasPrefix(privateDeviceUIDPrefix) else { return nil }
        return aggregateMessage
    }

    private static func chooseAnyFormat(
        from devices: [AudioInputCandidate], pinnedUID: String?, pinnedLookup: PinnedLookup
    ) -> Result {
        var pinnedNote: String?
        if let pinnedUID, !pinnedUID.isEmpty {
            // The recorder's own private devices are aggregates: refused without looking.
            if let message = refusalBeforeLookup(pinnedUID: pinnedUID) {
                return .refused(message)
            }
            if case .found(let resolved) = pinnedLookup, resolved.uid == pinnedUID, isAggregate(resolved) {
                return .refused(aggregateMessage)
            }
            if let pinned = devices.first(where: { $0.uid == pinnedUID }) {
                // Before the input channels or anything else: an aggregate is never a
                // microphone, and pinning one is an error rather than a silent fallback.
                if isAggregate(pinned) {
                    return .refused(aggregateMessage)
                }
                guard let why = rejection(pinned, as: .pinned) else {
                    return .use(Choice(device: pinned, reason: .pinned, pinnedNote: nil))
                }
                pinnedNote = "The selected microphone \"\(pinned.name)\" is never used because \(why)."
            } else {
                switch pinnedLookup {
                case .absent:
                    pinnedNote = "The selected microphone is not connected."
                case .failed:
                    return .unavailable(pinnedLookupFailedMessage)
                case .found(let resolved):
                    guard resolved.uid == pinnedUID, AudioTransport.kind(resolved.transport) != .unknown else {
                        return .unavailable(pinnedLookupFailedMessage)
                    }
                    pinnedNote = "The selected microphone is not in the list of visible inputs."
                }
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
            } else if (current.inputChannels ?? 1) <= 0 || current.uid.hasPrefix(privateDeviceUIDPrefix) {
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

    /// Whether the chosen device, as Core Audio reports it now (nil when it is gone or cannot
    /// be read), is still the same device (UID and transport) and `openability` says it can be
    /// opened now (input channels known and positive, formats supported), so may still be opened or kept open for the use it was chosen for. Used right before IO
    /// starts and whenever the open device's own properties change.
    ///
    /// Whether the device is still the default input does not matter: while recording, a
    /// change of the default input (macOS moves it to AirPods each time they connect, and
    /// to an iPhone when they leave) never stops or moves the open microphone. Following
    /// it would split the recording and switch AirPods to their call profile, and the
    /// notifications do not tell a user's choice from an automatic one. To use another
    /// input, start recording again.
    static func stillAcceptable(_ choice: Choice, now: AudioInputCandidate?) -> Bool {
        guard let now, now.uid == choice.device.uid, now.transport == choice.device.transport else { return false }
        return openability(now, as: choice.use) == .openable
    }
}
