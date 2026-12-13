import Foundation

/// One input-capable audio device as Core Audio reports it, in plain values so the
/// selection policy can be tested without hardware.
public struct AudioInputCandidate: Equatable, Sendable {
    /// Whether the device's input stream formats are ones the recorder can take as they are
    /// (read-only: `kAudioStreamPropertyVirtualFormat`, see `HALInputLayout.check`).
    public enum Format: Equatable, Sendable {
        case supported
        /// A stream format the ring cannot take: never opened.
        case unsupported
        /// Not readable or not settled yet (usually a device in the middle of a change).
        /// Not a reason to pass the device over: opening it is retried.
        case unsettled
    }

    public var uid: String
    public var name: String
    /// `kAudioDevicePropertyTransportType`, or nil when Core Audio did not report it.
    public var transport: UInt32?
    /// Input channels, or nil when Core Audio could not read them (not the same as 0: such
    /// a device may be the microphone, just not one that can be opened now).
    public var inputChannels: Int?
    public var isDefault = false
    public var format: Format = .supported

    public init(
        uid: String, name: String, transport: UInt32?, inputChannels: Int?,
        isDefault: Bool = false, format: Format = .supported
    ) {
        self.uid = uid
        self.name = name
        self.transport = transport
        self.inputChannels = inputChannels
        self.isDefault = isDefault
        self.format = format
    }
}

/// What Core Audio answered when the pinned UID was looked up directly
/// (`kAudioHardwarePropertyTranslateUIDToDevice`), hidden devices included.
public enum PinnedLookup: Equatable, Sendable {
    case found(AudioInputCandidate)
    /// Core Audio answered that no device has the UID.
    case absent
    /// The lookup itself failed, or found a device it could not read: says nothing either way.
    case failed

    /// A successful UID translation returned an object. An unreadable or replaced object
    /// cannot establish absence, or rule out a hidden aggregate.
    public static func resolved(uid: String, candidate: AudioInputCandidate?) -> Self {
        guard let candidate, candidate.uid == uid, candidate.transport != nil else { return .failed }
        return .found(candidate)
    }
}

/// Transport type IDs from `AudioHardwareBase.h`, as plain four-character codes.
public enum AudioTransport {
    public enum Kind: Equatable, Sendable {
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

    public static let builtIn = fourCC("bltn")
    public static let aggregate = fourCC("grup")
    public static let autoAggregate = fourCC("fgrp")
    public static let virtual = fourCC("virt")
    public static let pci = fourCC("pci ")
    public static let usb = fourCC("usb ")
    public static let fireWire = fourCC("1394")
    public static let bluetooth = fourCC("blue")
    public static let bluetoothLE = fourCC("blea")
    public static let hdmi = fourCC("hdmi")
    public static let displayPort = fourCC("dprt")
    public static let airPlay = fourCC("airp")
    public static let avb = fourCC("eavb")
    public static let thunderbolt = fourCC("thun")
    public static let continuityCaptureWired = fourCC("ccwd")
    public static let continuityCaptureWireless = fourCC("ccwl")
    /// Deprecated since macOS 13 in favor of the two above, still recognized.
    public static let continuityCapture = fourCC("ccap")

    public static func fourCC(_ text: String) -> UInt32 {
        text.utf8.prefix(4).reduce(UInt32(0)) { ($0 << 8) | UInt32($1) }
    }

    public static func kind(_ value: UInt32?) -> Kind {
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

/// Selects from a snapshot of visible devices and an optional direct UID lookup.
/// The caller owns device discovery, localization, retry timing and route changes.
public struct MicPolicy: Sendable {
    public let privateDeviceUIDPrefix: String

    public init(privateDeviceUIDPrefix: String) {
        self.privateDeviceUIDPrefix = privateDeviceUIDPrefix
    }

    public enum Rejection: Equatable, Sendable {
        case noInputChannels, ownDevice, continuity, aggregate
        case unreadableTransport, unknownTransport(UInt32)
        case bluetoothRequiresPin, displayOrAirPlayFallback, virtualRequiresPin
        case unsupportedFormat
    }

    public enum PinIssue: Equatable, Sendable {
        case absent
        case hidden
        case rejected(String, Rejection)
    }

    public enum Unavailability: Equatable, Sendable {
        case noUsableMicrophone
        case pinnedLookupFailed
        case channelsUnreadable(String)
        case unsettledFormat(String)
    }

    public enum Refusal: Equatable, Sendable {
        case aggregate
    }

    /// How a device came to be chosen, which decides what it may be.
    public enum Use: Equatable, Sendable {
        case pinned
        case defaultInput
        case fallback
    }

    public enum Reason: Equatable, Sendable {
        case pinned
        case systemDefault
        /// The default input is a Continuity microphone (its name).
        case defaultIsContinuity(String)
        /// The default input is a device the default may not be (its name, and why).
        case defaultNotUsable(String, Rejection)
        /// No usable default input: none, no input channels, or the recorder's own device.
        case noUsableDefault
    }

    public struct Choice: Equatable, Sendable {
        public let device: AudioInputCandidate
        public let reason: Reason
        /// Why a pinned device was not used, when one was given and the automatic choice applied.
        public let pinIssue: PinIssue?

        public var use: Use {
            switch reason {
            case .pinned: .pinned
            case .systemDefault: .defaultInput
            case .defaultIsContinuity, .defaultNotUsable, .noUsableDefault: .fallback
            }
        }

        public var isFallback: Bool { use == .fallback }

        /// Whether the recorder uses another microphone than the one it would normally use.
        public var needsWarning: Bool { isFallback || pinIssue != nil }

        public var reasonCode: String {
            switch reason {
            case .pinned: "pinned"
            case .systemDefault: "default"
            case .defaultIsContinuity: "continuity_default"
            case .defaultNotUsable: "unusable_default"
            case .noUsableDefault: "no_usable_default"
            }
        }

    }

    public enum Result: Equatable, Sendable {
        case use(Choice)
        /// No device qualifies now; may change as devices settle.
        case unavailable(Unavailability)
        /// The pinned device can never be used (any aggregate device, the recorder's own
        /// included): an error, not a fallback.
        case refused(Refusal)
    }

    private func isContinuity(_ device: AudioInputCandidate) -> Bool {
        AudioTransport.kind(device.transport) == .continuity
    }

    private func isAggregate(_ device: AudioInputCandidate) -> Bool {
        AudioTransport.kind(device.transport) == .aggregate
    }

    /// Why the device may not be opened for the use, or nil when it may.
    public func rejection(_ device: AudioInputCandidate, as use: Use) -> Rejection? {
        // Unreadable channels are not a reason to pass a device over (see `choose`).
        if let channels = device.inputChannels, channels <= 0 { return .noInputChannels }
        guard !device.uid.hasPrefix(privateDeviceUIDPrefix) else { return .ownDevice }
        let transport = device.transport
        switch AudioTransport.kind(transport) {
        case .builtIn, .wired:
            break
        case .continuity:
            return .continuity
        case .aggregate:
            return .aggregate
        case .unknown:
            return transport.map(Rejection.unknownTransport) ?? .unreadableTransport
        case .bluetooth:
            if use != .pinned { return .bluetoothRequiresPin }
        case .displayOrAirPlay:
            if use == .fallback { return .displayOrAirPlayFallback }
        case .virtual:
            if use != .pinned { return .virtualRequiresPin }
        }
        if device.format == .unsupported {
            return .unsupportedFormat
        }
        return nil
    }

    /// Whether the device may be opened at all: when pinned, the most permissive use.
    public func isUsable(_ device: AudioInputCandidate) -> Bool {
        rejection(device, as: .pinned) == nil
    }

    /// Fallback rank, lower first; nil means never an automatic fallback.
    public func fallbackRank(_ device: AudioInputCandidate) -> Int? {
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
    public func choose(
        from devices: [AudioInputCandidate], pinnedUID: String? = nil, pinnedLookup: PinnedLookup = .absent
    ) -> Result {
        let result = chooseAnyFormat(from: devices, pinnedUID: pinnedUID, pinnedLookup: pinnedLookup)
        guard case .use(let choice) = result else { return result }
        switch openability(choice.device, as: choice.use) {
        case .openable: return result
        case .notNow(let message): return .unavailable(message)
        case .never: return .unavailable(.noUsableMicrophone)  // `chooseAnyFormat` picks none of these
        }
    }

    /// Whether a device may be opened now for a use: the one decision the selection, the
    /// checks right before and right after IO starts, the open device's own change
    /// listeners and `devices` all make.
    public enum Openability: Equatable, Sendable {
        case openable
        /// Never for this use (`rejection`): Continuity, aggregate, unknown transport, no
        /// input channels, an unsupported format, the recorder's own device, and so on.
        case never(Rejection)
        /// Not now, and not a reason to pass the device over: its input channels could not
        /// be read, or its stream formats are not settled.
        case notNow(Unavailability)
    }

    public func openability(_ device: AudioInputCandidate, as use: Use) -> Openability {
        if let why = rejection(device, as: use) { return .never(why) }
        guard let channels = device.inputChannels else { return .notNow(.channelsUnreadable(device.name)) }
        guard channels > 0, device.format == .supported else { return .notNow(.unsettledFormat(device.name)) }
        return .openable
    }

    /// A pinned UID refused before anything is listed or looked up: the recorder's own
    /// private devices (aggregates). Nil when the UID may be looked up.
    public func refusalBeforeLookup(pinnedUID: String?) -> Refusal? {
        guard let pinnedUID, pinnedUID.hasPrefix(privateDeviceUIDPrefix) else { return nil }
        return .aggregate
    }

    private func chooseAnyFormat(
        from devices: [AudioInputCandidate], pinnedUID: String?, pinnedLookup: PinnedLookup
    ) -> Result {
        var pinIssue: PinIssue?
        if let pinnedUID, !pinnedUID.isEmpty {
            // The recorder's own private devices are aggregates: refused without looking.
            if let message = refusalBeforeLookup(pinnedUID: pinnedUID) {
                return .refused(message)
            }
            if case .found(let resolved) = pinnedLookup, resolved.uid == pinnedUID, isAggregate(resolved) {
                return .refused(.aggregate)
            }
            if let pinned = devices.first(where: { $0.uid == pinnedUID }) {
                // Before the input channels or anything else: an aggregate is never a
                // microphone, and pinning one is an error rather than a silent fallback.
                if isAggregate(pinned) {
                    return .refused(.aggregate)
                }
                guard let why = rejection(pinned, as: .pinned) else {
                    return .use(Choice(device: pinned, reason: .pinned, pinIssue: nil))
                }
                pinIssue = .rejected(pinned.name, why)
            } else {
                switch pinnedLookup {
                case .absent:
                    pinIssue = .absent
                case .failed:
                    return .unavailable(.pinnedLookupFailed)
                case .found(let resolved):
                    guard resolved.uid == pinnedUID, AudioTransport.kind(resolved.transport) != .unknown else {
                        return .unavailable(.pinnedLookupFailed)
                    }
                    pinIssue = .hidden
                }
            }
        }
        let current = devices.first(where: \.isDefault)
        let reason: Reason
        if let current {
            guard let why = rejection(current, as: .defaultInput) else {
                return .use(Choice(device: current, reason: .systemDefault, pinIssue: pinIssue))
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
        guard let fallback = ranked?.device else { return .unavailable(.noUsableMicrophone) }
        return .use(Choice(device: fallback, reason: reason, pinIssue: pinIssue))
    }

    /// Revalidate identity and eligibility independently of changes to the default input.
    public func stillAcceptable(_ choice: Choice, now: AudioInputCandidate?) -> Bool {
        guard let now, now.uid == choice.device.uid, now.transport == choice.device.transport else { return false }
        return openability(now, as: choice.use) == .openable
    }
}
