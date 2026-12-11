import CoreAudio
import Foundation
import RecorderSupport

/// The virtual format of one input stream (`kAudioStreamPropertyVirtualFormat`): what the
/// IOProc receives for it.
struct StreamFormat: Equatable {
    var sampleRate: Double
    var formatID: UInt32 = kAudioFormatLinearPCM
    var flags: UInt32 = kAudioFormatFlagIsFloat | kAudioFormatFlagIsPacked | StreamFormat.nativeEndianFlag
    var bytesPerPacket: UInt32
    var framesPerPacket: UInt32 = 1
    var bytesPerFrame: UInt32
    var channels: Int
    var bitsPerChannel: UInt32 = 32

    /// `kAudioFormatFlagIsBigEndian` on a big-endian host, else 0 (`kAudioFormatFlagsNativeEndian`).
    static let nativeEndianFlag: UInt32 = UInt32(1).bigEndian == 1 ? kAudioFormatFlagIsBigEndian : 0

    /// A Float32 format as `AudioInbox` expects it, for tests.
    init(sampleRate: Double, channels: Int) {
        self.sampleRate = sampleRate
        self.channels = channels
        bytesPerFrame = UInt32(4 * channels)
        bytesPerPacket = bytesPerFrame
    }

    init(_ description: AudioStreamBasicDescription) {
        sampleRate = description.mSampleRate
        formatID = description.mFormatID
        flags = description.mFormatFlags
        bytesPerPacket = description.mBytesPerPacket
        framesPerPacket = description.mFramesPerPacket
        bytesPerFrame = description.mBytesPerFrame
        channels = Int(description.mChannelsPerFrame)
        bitsPerChannel = description.mBitsPerChannel
    }

    /// Linear PCM, 32-bit float, packed, in native byte order, one frame per packet and the
    /// stream's channels interleaved in its one buffer: exactly what `AudioInbox` copies.
    /// A non-interleaved stream would deliver one buffer per channel, which the ring would
    /// mistake for a layout change, so only a mono one (the same bytes) is accepted.
    var isSupported: Bool {
        guard channels > 0, let frameBytes = UInt32(exactly: 4 * channels) else { return false }
        return formatID == kAudioFormatLinearPCM
            && flags & kAudioFormatFlagIsFloat != 0
            && flags & kAudioFormatFlagIsPacked != 0
            && flags & kAudioFormatFlagIsBigEndian == Self.nativeEndianFlag
            && (flags & kAudioFormatFlagIsNonInterleaved == 0 || channels == 1)
            && bitsPerChannel == 32
            && framesPerPacket == 1
            && bytesPerFrame == frameBytes
            && bytesPerPacket == frameBytes
    }
}

/// How a device's input arrives in its IOProc: one AudioBuffer per input stream
/// (`kAudioDevicePropertyStreamConfiguration`), each holding its channels interleaved.
/// `AudioInbox` accepts that layout as it is, so no conversion happens on the IO thread.
/// Each input stream is kept with its whole format, so any later change is noticed,
/// including a stream replaced by another one with the same format (the format listeners
/// of a capture generation watch the streams it opened).
struct HALInputLayout: Equatable {
    struct Stream: Equatable {
        let id: AudioObjectID
        let format: StreamFormat
    }

    let sampleRate: Double
    let streams: [Stream]

    var formats: [StreamFormat] { streams.map(\.format) }
    var streamChannels: [Int] { streams.map(\.format.channels) }
    var channels: Int { streamChannels.reduce(0, +) }

    enum Check: Equatable {
        case usable(HALInputLayout)
        /// No sample rate or channels yet, or the properties disagree: usually a device
        /// in the middle of a change. Worth retrying.
        case unavailable
        /// A stream format `AudioInbox` cannot take as it is (see `StreamFormat.isSupported`).
        case unsupported
    }

    static func check(rate: Double?, streamChannels: [Int]?, streams: [Stream]?) -> Check {
        guard let rate, rate.isFinite, rate > 0,
              let streamChannels, !streamChannels.isEmpty, streamChannels.allSatisfy({ $0 > 0 }),
              let streams, streams.count == streamChannels.count
        else { return .unavailable }
        for (stream, channels) in zip(streams, streamChannels) {
            guard stream.format.isSupported else { return .unsupported }
            guard stream.format.channels == channels, abs(stream.format.sampleRate - rate) < 0.5 else {
                return .unavailable
            }
        }
        return .usable(HALInputLayout(sampleRate: rate, streams: streams))
    }

    /// Whether the device, as Core Audio reports it now, still delivers exactly this layout
    /// from the same streams. Anything else reopens the capture.
    func isCurrent(_ now: Check) -> Bool {
        now == .usable(self)
    }

    /// What a candidate's format is, for the selection policy.
    static func candidateFormat(_ check: Check) -> AudioInputCandidate.Format {
        switch check {
        case .usable: .supported
        case .unsupported: .unsupported
        case .unavailable: .unsettled
        }
    }
}

/// Core Audio statuses that mean the device went away or changed between listing it and
/// opening it. Opening is then retried (and the microphone chosen again) like a capture
/// whose format is not available yet, instead of ending the recording.
enum CoreAudioStatus {
    static let deviceChanged: Set<OSStatus> = [
        OSStatus(kAudioHardwareBadDeviceError),
        OSStatus(kAudioHardwareBadObjectError),
        OSStatus(kAudioHardwareBadStreamError),
        OSStatus(kAudioHardwareNotRunningError),
        OSStatus(kAudioDeviceUnsupportedFormatError),
    ]

    static func meansDeviceChanged(_ status: OSStatus) -> Bool {
        deviceChanged.contains(status)
    }
}

/// Read-only Core Audio queries for input devices. Nothing here starts IO, changes a
/// default device, sample rate or format, or asks for microphone permission.
enum InputDevices {
    struct Device: Equatable {
        let id: AudioObjectID
        let candidate: AudioInputCandidate
        let isHidden: Bool
    }

    static func address(
        _ selector: AudioObjectPropertySelector,
        _ scope: AudioObjectPropertyScope = kAudioObjectPropertyScopeGlobal
    ) -> AudioObjectPropertyAddress {
        AudioObjectPropertyAddress(mSelector: selector, mScope: scope, mElement: kAudioObjectPropertyElementMain)
    }

    static func value<T>(
        _ object: AudioObjectID, _ selector: AudioObjectPropertySelector,
        scope: AudioObjectPropertyScope = kAudioObjectPropertyScopeGlobal, initial: T
    ) -> T? {
        var address = address(selector, scope)
        guard AudioObjectHasProperty(object, &address) else { return nil }
        var result = initial
        var size = UInt32(MemoryLayout<T>.size)
        let status = withUnsafeMutablePointer(to: &result) {
            AudioObjectGetPropertyData(object, &address, 0, nil, &size, $0)
        }
        return status == noErr && size == MemoryLayout<T>.size ? result : nil
    }

    static func string(_ object: AudioObjectID, _ selector: AudioObjectPropertySelector) -> String? {
        var address = address(selector)
        guard AudioObjectHasProperty(object, &address) else { return nil }
        var value: Unmanaged<CFString>?
        var size = UInt32(MemoryLayout<Unmanaged<CFString>?>.size)
        let status = withUnsafeMutablePointer(to: &value) {
            AudioObjectGetPropertyData(object, &address, 0, nil, &size, $0)
        }
        guard status == noErr, let value else { return nil }
        return value.takeRetainedValue() as String
    }

    static func objects(
        _ object: AudioObjectID, _ selector: AudioObjectPropertySelector,
        scope: AudioObjectPropertyScope = kAudioObjectPropertyScopeGlobal
    ) -> [AudioObjectID]? {
        var address = address(selector, scope)
        var size: UInt32 = 0
        guard AudioObjectGetPropertyDataSize(object, &address, 0, nil, &size) == noErr else { return nil }
        var ids = [AudioObjectID](repeating: 0, count: Int(size) / MemoryLayout<AudioObjectID>.size)
        guard !ids.isEmpty else { return [] }
        let status = ids.withUnsafeMutableBytes {
            AudioObjectGetPropertyData(object, &address, 0, nil, &size, $0.baseAddress!)
        }
        guard status == noErr else { return nil }
        return Array(ids.prefix(Int(size) / MemoryLayout<AudioObjectID>.size))
    }

    static func defaultInputID() -> AudioObjectID? {
        value(AudioObjectID(kAudioObjectSystemObject), kAudioHardwarePropertyDefaultInputDevice, initial: AudioObjectID(0))
            .flatMap { $0 == kAudioObjectUnknown ? nil : $0 }
    }

    static func deviceIDs() -> [AudioObjectID] {
        objects(AudioObjectID(kAudioObjectSystemObject), kAudioHardwarePropertyDevices) ?? []
    }

    static func isAlive(_ id: AudioObjectID) -> Bool {
        (value(id, kAudioDevicePropertyDeviceIsAlive, initial: UInt32(0)) ?? 0) != 0
    }

    /// Channels per input stream, as the IOProc's AudioBufferList carries them.
    static func inputStreamChannels(_ id: AudioObjectID) -> [Int]? {
        var address = address(kAudioDevicePropertyStreamConfiguration, kAudioObjectPropertyScopeInput)
        var size: UInt32 = 0
        guard AudioObjectGetPropertyDataSize(id, &address, 0, nil, &size) == noErr else { return nil }
        guard size >= UInt32(MemoryLayout<AudioBufferList>.size) else { return [] }
        let raw = UnsafeMutableRawPointer.allocate(
            byteCount: Int(size), alignment: MemoryLayout<AudioBufferList>.alignment
        )
        defer { raw.deallocate() }
        guard AudioObjectGetPropertyData(id, &address, 0, nil, &size, raw) == noErr else { return nil }
        let list = UnsafeMutableAudioBufferListPointer(raw.assumingMemoryBound(to: AudioBufferList.self))
        return list.map { Int($0.mNumberChannels) }
    }

    static func inputStreams(_ id: AudioObjectID) -> [HALInputLayout.Stream]? {
        guard let streams = objects(id, kAudioDevicePropertyStreams, scope: kAudioObjectPropertyScopeInput) else {
            return nil
        }
        var result: [HALInputLayout.Stream] = []
        for stream in streams {
            guard let description = value(
                stream, kAudioStreamPropertyVirtualFormat, initial: AudioStreamBasicDescription()
            ) else { return nil }
            result.append(HALInputLayout.Stream(id: stream, format: StreamFormat(description)))
        }
        return result
    }

    static func layout(_ id: AudioObjectID) -> HALInputLayout.Check {
        HALInputLayout.check(
            rate: value(id, kAudioDevicePropertyNominalSampleRate, initial: Float64(0)),
            streamChannels: inputStreamChannels(id), streams: inputStreams(id)
        )
    }

    /// The largest IO buffer the device reports, fixed or variable, or 0 when it reports none.
    static func ioBufferFrames(_ id: AudioObjectID) -> UInt32 {
        max(
            value(id, kAudioDevicePropertyBufferFrameSize, initial: UInt32(0)) ?? 0,
            value(id, kAudioDevicePropertyUsesVariableBufferFrameSizes, initial: UInt32(0)) ?? 0
        )
    }

    static func transport(_ id: AudioObjectID) -> UInt32? {
        value(id, kAudioDevicePropertyTransportType, initial: UInt32(0))
    }

    /// The device as the selection policy sees it, or nil when it is gone, has no UID or has
    /// no input channels. Reads properties only.
    static func candidate(_ id: AudioObjectID, defaultInput: AudioObjectID?) -> AudioInputCandidate? {
        guard isAlive(id), let uid = string(id, kAudioDevicePropertyDeviceUID) else { return nil }
        let channels = inputStreamChannels(id)?.reduce(0, +) ?? 0
        guard channels > 0 else { return nil }
        return AudioInputCandidate(
            uid: uid, name: string(id, kAudioObjectPropertyName) ?? uid,
            transport: transport(id), inputChannels: channels, isDefault: id == defaultInput,
            format: HALInputLayout.candidateFormat(layout(id))
        )
    }

    /// Alive devices with input channels, hidden ones included so callers can decide.
    static func inputDevices() -> [Device] {
        let defaultInput = defaultInputID()
        return deviceIDs().compactMap { id in
            guard let candidate = candidate(id, defaultInput: defaultInput) else { return nil }
            let hidden = (value(id, kAudioDevicePropertyIsHidden, initial: UInt32(0)) ?? 0) != 0
            return Device(id: id, candidate: candidate, isHidden: hidden)
        }
    }

    /// The devices the policy considers: hidden ones (system helpers, other apps' private
    /// devices) are left out.
    static func visibleInputDevices() -> [Device] {
        inputDevices().filter { !$0.isHidden }
    }
}

/// One microphone opened directly through the HAL, with an IOProc on the chosen
/// AudioDeviceID. No AVAudioEngine input node, and so no implicit default input, is ever
/// created: a Continuity microphone is never opened, not even for a moment. Aggregate
/// devices are never opened either (see `MicrophoneSelection`).
///
/// The capture marks its inbox changed, so the recorder reopens it and selects again, only
/// when the open device itself changes: it dies or leaves the device list, its sample rate,
/// input streams (their IDs included) or any stream's format change so that it no longer
/// qualifies, it reports `DeviceHasChanged`, or its IO stops abnormally. A change of the
/// default input, or another device arriving or leaving, never stops it (see
/// `MicrophoneSelection.stillAcceptable`).
final class MicrophoneCapture: DeviceCapture {
    private let pinnedUID: String?
    private(set) var choice: MicrophoneSelection.Choice?
    private var device = AudioObjectID(kAudioObjectUnknown)
    private var ioProc: AudioDeviceIOProcID?
    private var running = false
    /// Owns the ring the IOProc writes into; released only after the IOProc is destroyed.
    private var inbox: AudioInbox?

    private let queue = DispatchQueue(label: "mika.microphone-capture.properties")
    private var listeners: [OpaquePointer] = []

    init(pinnedUID: String? = nil) {
        self.pinnedUID = pinnedUID
    }

    func start() throws -> AudioInbox {
        let devices = InputDevices.visibleInputDevices()
        let choice: MicrophoneSelection.Choice
        switch MicrophoneSelection.choose(from: devices.map(\.candidate), pinnedUID: pinnedUID) {
        case .unavailable(let message):
            throw CaptureFormatUnavailable(track: .mic, detail: message)
        case .refused(let message):
            throw RecorderError(message)
        case .use(let selected):
            choice = selected
        }
        guard let selected = devices.first(where: { $0.candidate.uid == choice.device.uid }) else {
            throw CaptureFormatUnavailable(track: .mic, detail: MicrophoneSelection.unavailableMessage)
        }
        device = selected.id

        // The selection already passed over devices whose format the ring cannot take. A
        // device not settled yet, or changed since it was listed, is retried and chosen again.
        let layout: HALInputLayout
        switch InputDevices.layout(device) {
        case .usable(let usable):
            layout = usable
        case .unavailable:
            throw CaptureFormatUnavailable(track: .mic)
        case .unsupported:
            throw CaptureFormatUnavailable(
                track: .mic,
                detail: "The microphone \"\(choice.device.name)\" changed to a format the recorder cannot take."
            )
        }

        let inbox = try AudioInbox(
            track: .mic, rate: layout.sampleRate, channels: layout.channels,
            deviceBufferFrames: InputDevices.ioBufferFrames(device)
        )
        self.inbox = inbox
        let watch = Watch(device: device, choice: choice, layout: layout, inbox: inbox)
        try observe(device, InputDevices.address(kAudioDevicePropertyDeviceIsAlive)) { watch.verify() }
        try observe(device, InputDevices.address(kAudioDevicePropertyNominalSampleRate)) { watch.verify() }
        try observe(
            device, InputDevices.address(kAudioDevicePropertyStreamConfiguration, kAudioObjectPropertyScopeInput)
        ) { watch.verify() }
        try observe(device, InputDevices.address(kAudioDevicePropertyStreams, kAudioObjectPropertyScopeInput)) {
            watch.verify()
        }
        for stream in layout.streams {
            try observe(stream.id, InputDevices.address(kAudioStreamPropertyVirtualFormat)) { watch.verify() }
        }
        try observe(device, InputDevices.address(kAudioDevicePropertyDeviceHasChanged)) {
            inbox.markFormatChanged()
        }
        try observe(device, InputDevices.address(kAudioDevicePropertyIOStoppedAbnormally)) {
            inbox.markFormatChanged()
        }
        // Only to notice the open device leaving. The default input is deliberately not
        // observed: its changes never stop a recording.
        try observe(AudioObjectID(kAudioObjectSystemObject), InputDevices.address(kAudioHardwarePropertyDevices)) {
            watch.verifyPresent()
        }

        // Last check right before any IO: the device as Core Audio reports it now must still
        // be the one chosen and qualify.
        let now = InputDevices.candidate(device, defaultInput: nil)
        guard MicrophoneSelection.stillAcceptable(choice, now: now) else {
            throw CaptureFormatUnavailable(
                track: .mic,
                detail: "The microphone \"\(choice.device.name)\" changed while opening and no longer qualifies."
            )
        }
        // The IOProc is C (`mika_ring_ioproc`), with the ring as its client data: on the
        // real-time thread it only zeroes any output buffer (the stream usage set below
        // normally hands it none) and copies into the preallocated ring. No allocation,
        // lock, logging, Objective-C or Swift runtime call runs there. `self.inbox` keeps
        // the ring alive until the IOProc is destroyed.
        try requireSuccess(
            AudioDeviceCreateIOProcID(device, mika_ring_ioproc, UnsafeMutableRawPointer(inbox.ring), &ioProc),
            "Install microphone IOProc"
        )
        disableOutputStreams()
        try requireSuccess(AudioDeviceStart(device, ioProc), "Start microphone recording")
        running = true
        // A change between reading the layout and starting IO would otherwise go unnoticed.
        queue.async { watch.verify() }
        self.choice = choice
        return inbox
    }

    func stop() {
        // A listener callback already queued may still run after this, but it holds this
        // generation's Watch and inbox: it can only mark the old inbox, never a new one.
        for listener in listeners {
            reportCleanup(mika_remove_property_listener(listener, queue), "remove Core Audio property listener")
        }
        listeners.removeAll()
        if running {
            reportCleanup(AudioDeviceStop(device, ioProc), "stop microphone IO")
            running = false
        }
        if let ioProc {
            reportCleanup(AudioDeviceDestroyIOProcID(device, ioProc), "destroy microphone IOProc")
            self.ioProc = nil
        }
        inbox = nil
        device = AudioObjectID(kAudioObjectUnknown)
    }

    /// What the property listeners compare against: one capture generation. Runs on the
    /// listener queue only.
    private final class Watch: @unchecked Sendable {
        let device: AudioObjectID
        let choice: MicrophoneSelection.Choice
        let layout: HALInputLayout
        let inbox: AudioInbox

        init(device: AudioObjectID, choice: MicrophoneSelection.Choice, layout: HALInputLayout, inbox: AudioInbox) {
            self.device = device
            self.choice = choice
            self.layout = layout
            self.inbox = inbox
        }

        private var isPresent: Bool {
            InputDevices.deviceIDs().contains(device) && InputDevices.isAlive(device)
        }

        /// The device list changed: reopen only when the open device left.
        func verifyPresent() {
            guard !inbox.formatChanged else { return }
            if !isPresent {
                inbox.markFormatChanged()
            }
        }

        /// The open device died, left, changed its rate, streams (or their IDs) or any
        /// stream format, or no longer qualifies.
        func verify() {
            guard !inbox.formatChanged else { return }
            if !isPresent || !layout.isCurrent(InputDevices.layout(device))
                || !MicrophoneSelection.stillAcceptable(choice, now: InputDevices.candidate(device, defaultInput: nil))
            {
                inbox.markFormatChanged()
            }
        }
    }

    private func observe(
        _ object: AudioObjectID, _ property: AudioObjectPropertyAddress, _ changed: @escaping @Sendable () -> Void
    ) throws {
        var property = property
        guard AudioObjectHasProperty(object, &property) else { return }
        var status: OSStatus = noErr
        let listener = mika_add_property_listener(object, &property, queue, { _, _ in changed() }, &status)
        try requireSuccess(status, "Observe Core Audio property")
        guard let listener else {
            throw RecorderError("Core Audio returned no property listener.")
        }
        listeners.append(listener)
    }

    /// Best effort: tell the HAL this IOProc uses none of the output streams of a device
    /// that also plays audio. It concerns this IOProc only, not the device's settings.
    private func disableOutputStreams() {
        guard let ioProc else { return }
        var address = InputDevices.address(kAudioDevicePropertyIOProcStreamUsage, kAudioObjectPropertyScopeOutput)
        var size: UInt32 = 0
        guard AudioObjectHasProperty(device, &address),
              AudioObjectGetPropertyDataSize(device, &address, 0, nil, &size) == noErr,
              let offset = MemoryLayout<AudioHardwareIOProcStreamUsage>.offset(of: \.mStreamIsOn),
              Int(size) >= offset
        else { return }
        let capacity = max(Int(size), MemoryLayout<AudioHardwareIOProcStreamUsage>.size)
        let raw = UnsafeMutableRawPointer.allocate(
            byteCount: capacity, alignment: MemoryLayout<AudioHardwareIOProcStreamUsage>.alignment
        )
        defer { raw.deallocate() }
        raw.initializeMemory(as: UInt8.self, repeating: 0, count: capacity)
        let usage = raw.assumingMemoryBound(to: AudioHardwareIOProcStreamUsage.self)
        usage.pointee.mIOProc = unsafeBitCast(ioProc, to: UnsafeMutableRawPointer.self)
        guard AudioObjectGetPropertyData(device, &address, 0, nil, &size, raw) == noErr else { return }
        let streams = Int(usage.pointee.mNumberStreams)
        guard streams > 0, offset + streams * MemoryLayout<UInt32>.size <= Int(size) else { return }
        let flags = (raw + offset).assumingMemoryBound(to: UInt32.self)
        for index in 0..<streams {
            flags[index] = 0
        }
        reportCleanup(
            AudioObjectSetPropertyData(device, &address, 0, nil, size, raw),
            "turn off the microphone IOProc's output streams"
        )
    }

    /// A status meaning the device went away or changed is retried while reopening (see
    /// `CoreAudioStatus`); any other failure ends the recording.
    private func requireSuccess(_ status: OSStatus, _ operation: String) throws {
        guard status != noErr else { return }
        if CoreAudioStatus.meansDeviceChanged(status) {
            throw CaptureFormatUnavailable(
                track: .mic,
                detail: "\(operation) failed because the microphone went away or changed (Core Audio status \(status))."
            )
        }
        throw RecorderError("\(operation) failed (Core Audio status \(status)).")
    }

    private func reportCleanup(_ status: OSStatus, _ operation: String) {
        if status != noErr {
            diagnostic("Could not \(operation) (Core Audio status \(status)).")
        }
    }
}
