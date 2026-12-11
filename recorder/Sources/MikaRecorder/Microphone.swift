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

    /// Every audio device, or nil when Core Audio could not list them. A failure is not an
    /// empty list: nobody may take it to mean that a device left.
    static func deviceIDs() -> [AudioObjectID]? {
        objects(AudioObjectID(kAudioObjectSystemObject), kAudioHardwarePropertyDevices)
    }

    /// `kAudioDevicePropertyDeviceIsAlive`, or nil when it could not be read.
    static func isAlive(_ id: AudioObjectID) -> Bool? {
        value(id, kAudioDevicePropertyDeviceIsAlive, initial: UInt32(0)).map { $0 != 0 }
    }

    static func uid(_ id: AudioObjectID) -> String? {
        string(id, kAudioDevicePropertyDeviceUID)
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

    /// Input channels: 0 only when Core Audio confirms the device has none (an empty stream
    /// configuration, or no input streams), nil when neither could be read.
    static func inputChannelCount(_ id: AudioObjectID) -> Int? {
        if let channels = inputStreamChannels(id) { return channels.reduce(0, +) }
        if let streams = objects(id, kAudioDevicePropertyStreams, scope: kAudioObjectPropertyScopeInput),
           streams.isEmpty
        {
            return 0
        }
        return nil
    }

    /// The device as the selection policy sees it, or nil when it is gone or has no UID.
    /// A device without input channels is kept with 0 channels, and one whose channels could
    /// not be read with nil: the policy refuses a pinned aggregate whatever its channels,
    /// never opens any other device without them, and opens none whose channels are unknown.
    /// Reads properties only.
    static func candidate(_ id: AudioObjectID, defaultInput: AudioObjectID?) -> AudioInputCandidate? {
        guard isAlive(id) == true, let uid = uid(id) else { return nil }
        let channels = inputChannelCount(id)
        return AudioInputCandidate(
            uid: uid, name: string(id, kAudioObjectPropertyName) ?? uid,
            transport: transport(id), inputChannels: channels, isDefault: id == defaultInput,
            format: (channels ?? 0) > 0 ? HALInputLayout.candidateFormat(layout(id)) : .unsettled
        )
    }

    /// The device with this UID as Core Audio resolves it directly
    /// (`kAudioHardwarePropertyTranslateUIDToDevice`), hidden devices included: `.absent` only
    /// when Core Audio answers that there is none, `.failed` when it cannot tell.
    static func resolve(uid: String) -> PinnedLookup {
        var address = address(kAudioHardwarePropertyTranslateUIDToDevice)
        var qualifier = uid as CFString
        var id = AudioObjectID(kAudioObjectUnknown)
        var size = UInt32(MemoryLayout<AudioObjectID>.size)
        let status = withUnsafeMutablePointer(to: &qualifier) { qualifierPointer in
            AudioObjectGetPropertyData(
                AudioObjectID(kAudioObjectSystemObject), &address,
                UInt32(MemoryLayout<CFString>.size), qualifierPointer, &size, &id
            )
        }
        guard status == noErr else { return .failed }
        guard id != kAudioObjectUnknown else { return .absent }
        return candidate(id, defaultInput: nil).map(PinnedLookup.found) ?? .failed
    }

    /// Alive devices with a UID, input channels or not, hidden ones included so callers can
    /// decide; nil when the device list could not be read.
    static func devices() -> [Device]? {
        guard let ids = deviceIDs() else { return nil }
        let defaultInput = defaultInputID()
        return ids.compactMap { id in
            guard let candidate = candidate(id, defaultInput: defaultInput) else { return nil }
            let hidden = (value(id, kAudioDevicePropertyIsHidden, initial: UInt32(0)) ?? 0) != 0
            return Device(id: id, candidate: candidate, isHidden: hidden)
        }
    }

    /// The devices the policy considers: hidden ones (system helpers, other apps' private
    /// devices) are left out. Nil when the device list could not be read.
    static func visibleDevices() -> [Device]? {
        devices()?.filter { !$0.isHidden }
    }
}

/// What adding a property listener did.
enum PropertyListening {
    case added(AnyObject)
    /// The object does not have the property: nothing to observe.
    case notSupported
    case failed(OSStatus)
}

/// The Core Audio calls a `MicrophoneCapture` makes, so tests can drive it with a synthetic
/// HAL that never opens a device. `CoreAudioMicrophoneHAL` is the real one.
protocol MicrophoneHAL: AnyObject {
    /// Visible alive devices with a UID (input channels or not), or nil when the device list
    /// could not be read.
    func visibleDevices() -> [InputDevices.Device]?
    /// Every device ID, or nil when the device list could not be read.
    func deviceIDs() -> [AudioObjectID]?
    /// `kAudioDevicePropertyDeviceIsAlive`, or nil when it could not be read.
    func isAlive(_ device: AudioObjectID) -> Bool?
    func uid(_ device: AudioObjectID) -> String?
    func candidate(_ device: AudioObjectID) -> AudioInputCandidate?
    /// The device with this UID resolved directly by Core Audio, hidden ones included.
    func resolve(uid: String) -> PinnedLookup
    func layout(_ device: AudioObjectID) -> HALInputLayout.Check
    func ioBufferFrames(_ device: AudioObjectID) -> UInt32
    /// Installs `mika_ring_ioproc` with the ring as its client data.
    func createIOProc(_ device: AudioObjectID, ring: OpaquePointer, _ ioProc: inout AudioDeviceIOProcID?) -> OSStatus
    func disableOutputStreams(_ device: AudioObjectID, _ ioProc: AudioDeviceIOProcID)
    func start(_ device: AudioObjectID, _ ioProc: AudioDeviceIOProcID) -> OSStatus
    func stop(_ device: AudioObjectID, _ ioProc: AudioDeviceIOProcID) -> OSStatus
    func destroyIOProc(_ device: AudioObjectID, _ ioProc: AudioDeviceIOProcID) -> OSStatus
    func addListener(
        _ object: AudioObjectID, _ address: AudioObjectPropertyAddress, queue: DispatchQueue,
        _ changed: @escaping @Sendable () -> Void
    ) -> PropertyListening
    func removeListener(_ listener: AnyObject, queue: DispatchQueue) -> OSStatus
    /// `mach_continuous_time`: the clock of the ring's arrival times.
    func now() -> UInt64
}

/// Property listeners through Core Audio (`mika_add_property_listener`), for both captures.
enum CoreAudioListeners {
    final class Handle {
        let pointer: OpaquePointer

        init(_ pointer: OpaquePointer) {
            self.pointer = pointer
        }
    }

    static func add(
        _ object: AudioObjectID, _ address: AudioObjectPropertyAddress, queue: DispatchQueue,
        _ changed: @escaping @Sendable () -> Void
    ) -> PropertyListening {
        var property = address
        guard AudioObjectHasProperty(object, &property) else { return .notSupported }
        var status: OSStatus = noErr
        let listener = mika_add_property_listener(object, &property, queue, { _, _ in changed() }, &status)
        guard status == noErr, let listener else { return .failed(status) }
        return .added(Handle(listener))
    }

    /// A removed listener's handle is freed. One Core Audio did not remove stays valid (it
    /// may still call its block), and `CaptureQuarantine` owns it for the life of the
    /// process; the caller has already disabled what its block calls (`ListenerSet`).
    static func remove(_ listener: AnyObject, queue: DispatchQueue) -> OSStatus {
        guard let listener = listener as? Handle else { return OSStatus(kAudioHardwareBadObjectError) }
        let status = mika_remove_property_listener(listener.pointer, queue)
        if status != noErr {
            CaptureQuarantine.keep(listener)
        }
        return status
    }
}

/// How property listeners reach Core Audio, so tests can stand in for it.
struct PropertyListenerAPI {
    var add: (AudioObjectID, AudioObjectPropertyAddress, DispatchQueue, @escaping @Sendable () -> Void) -> PropertyListening
    var remove: (AnyObject, DispatchQueue) -> OSStatus

    static var coreAudio: PropertyListenerAPI {
        PropertyListenerAPI(add: { CoreAudioListeners.add($0, $1, queue: $2, $3) }, remove: CoreAudioListeners.remove)
    }
}

/// The property listeners of one capture generation, for the microphone and system audio
/// alike. Each callback runs through a `ListenerTarget`, which `removeAll` disables whether or
/// not Core Audio removed the listener: a listener Core Audio keeps then calls nothing and
/// holds no reference to the generation's inbox or ring. The handle of such a listener is
/// owned by `CaptureQuarantine` (see `CoreAudioListeners.remove`).
final class ListenerSet {
    private let api: PropertyListenerAPI
    private let queue: DispatchQueue
    private var listeners: [(token: AnyObject, target: ListenerTarget)] = []

    init(api: PropertyListenerAPI, queue: DispatchQueue) {
        self.api = api
        self.queue = queue
    }

    var isEmpty: Bool { listeners.isEmpty }

    func add(
        _ object: AudioObjectID, _ address: AudioObjectPropertyAddress, _ changed: @escaping @Sendable () -> Void
    ) -> PropertyListening {
        let target = ListenerTarget(changed)
        let result = api.add(object, address, queue, { target.call() })
        if case .added(let token) = result {
            listeners.append((token, target))
        } else {
            target.disable()
        }
        return result
    }

    /// Disables and removes every listener; `report` gets each removal Core Audio refused.
    func removeAll(report: (OSStatus) -> Void) {
        for listener in listeners {
            listener.target.disable()
            let status = api.remove(listener.token, queue)
            if status != noErr { report(status) }
        }
        listeners.removeAll()
    }
}

final class CoreAudioMicrophoneHAL: MicrophoneHAL {

    func visibleDevices() -> [InputDevices.Device]? { InputDevices.visibleDevices() }
    func deviceIDs() -> [AudioObjectID]? { InputDevices.deviceIDs() }
    func isAlive(_ device: AudioObjectID) -> Bool? { InputDevices.isAlive(device) }
    func uid(_ device: AudioObjectID) -> String? { InputDevices.uid(device) }
    func candidate(_ device: AudioObjectID) -> AudioInputCandidate? { InputDevices.candidate(device, defaultInput: nil) }
    func resolve(uid: String) -> PinnedLookup { InputDevices.resolve(uid: uid) }
    func layout(_ device: AudioObjectID) -> HALInputLayout.Check { InputDevices.layout(device) }
    func ioBufferFrames(_ device: AudioObjectID) -> UInt32 { InputDevices.ioBufferFrames(device) }

    // The IOProc is C (`mika_ring_ioproc`), with the ring as its client data: on the
    // real-time thread it only zeroes any output buffer (the stream usage set below normally
    // hands it none) and copies into the preallocated ring. No allocation, lock, logging,
    // Objective-C or Swift runtime call runs there.
    func createIOProc(_ device: AudioObjectID, ring: OpaquePointer, _ ioProc: inout AudioDeviceIOProcID?) -> OSStatus {
        AudioDeviceCreateIOProcID(device, mika_ring_ioproc, UnsafeMutableRawPointer(ring), &ioProc)
    }

    func start(_ device: AudioObjectID, _ ioProc: AudioDeviceIOProcID) -> OSStatus { AudioDeviceStart(device, ioProc) }
    func stop(_ device: AudioObjectID, _ ioProc: AudioDeviceIOProcID) -> OSStatus { AudioDeviceStop(device, ioProc) }

    func destroyIOProc(_ device: AudioObjectID, _ ioProc: AudioDeviceIOProcID) -> OSStatus {
        AudioDeviceDestroyIOProcID(device, ioProc)
    }

    func addListener(
        _ object: AudioObjectID, _ address: AudioObjectPropertyAddress, queue: DispatchQueue,
        _ changed: @escaping @Sendable () -> Void
    ) -> PropertyListening {
        CoreAudioListeners.add(object, address, queue: queue, changed)
    }

    func removeListener(_ listener: AnyObject, queue: DispatchQueue) -> OSStatus {
        CoreAudioListeners.remove(listener, queue: queue)
    }

    func now() -> UInt64 { mach_continuous_time() }

    /// Best effort: tell the HAL this IOProc uses none of the output streams of a device
    /// that also plays audio. It concerns this IOProc only, not the device's settings.
    func disableOutputStreams(_ device: AudioObjectID, _ ioProc: AudioDeviceIOProcID) {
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
        let status = AudioObjectSetPropertyData(device, &address, 0, nil, size, raw)
        if status != noErr {
            diagnostic("Could not turn off the microphone IOProc's output streams (Core Audio status \(status)).")
        }
    }
}

/// Core Audio did not confirm that a capture's IO stopped and its IOProc was removed, so it
/// may still call that IOProc with the generation's ring. The ring is never freed (see
/// `CaptureQuarantine`) and the input is not reopened: the recording ends with an error.
struct CaptureReleaseFailed: LocalizedError {
    let track: Track
    /// `AudioDeviceStop`, or `noErr` when IO had not started.
    let stopStatus: OSStatus
    let destroyStatus: OSStatus

    var errorDescription: String? {
        "Could not release the \(track.rawValue) input (AudioDeviceStop status \(stopStatus), " +
            "AudioDeviceDestroyIOProcID status \(destroyStatus)): Core Audio may still deliver audio to it, " +
            "so its buffer is kept until the helper exits and the input is not reopened."
    }
}

/// Capture generations whose IO Core Audio did not confirm stopped: kept for the life of the
/// process on purpose (a bounded leak, one ring each), so that an IOProc the HAL still calls
/// never writes into freed memory.
enum CaptureQuarantine {
    final class Generation {
        let inbox: AudioInbox
        let device: AudioObjectID
        let ioProc: AudioDeviceIOProcID?

        init(inbox: AudioInbox, device: AudioObjectID, ioProc: AudioDeviceIOProcID?) {
            self.inbox = inbox
            self.device = device
            self.ioProc = ioProc
        }
    }

    private static let lock = NSLock()
    nonisolated(unsafe) private static var kept: [AnyObject] = []

    /// Keeps a generation, or a property listener handle Core Audio did not remove.
    static func keep(_ object: AnyObject) {
        lock.withLock { kept.append(object) }
    }
}

/// What a property listener calls, through one level of indirection: disabling it drops the
/// callback, and everything the callback holds (a capture generation's Watch and ring), even
/// while Core Audio still holds the listener because removing it failed.
final class ListenerTarget: @unchecked Sendable {
    private let lock = NSLock()
    private var changed: (@Sendable () -> Void)?

    init(_ changed: @escaping @Sendable () -> Void) {
        self.changed = changed
    }

    func call() {
        lock.withLock { changed }?()
    }

    func disable() {
        lock.withLock { changed = nil }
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
/// `MicrophoneSelection.stillAcceptable`), and neither does a device list Core Audio could
/// not read for a moment (the device itself is asked instead).
final class MicrophoneCapture: DeviceCapture {
    /// How many generations `start` builds when the device's layout changes between creating
    /// the ring and starting IO, before it gives up as for a format that is not settled.
    static let startAttempts = 3

    private let pinnedUID: String?
    private let hal: any MicrophoneHAL
    private let requeryDelay: Double
    private let requeryLimit: Int
    private(set) var choice: MicrophoneSelection.Choice?
    /// When IO started (`hal.now()` right after `AudioDeviceStart` succeeded).
    private(set) var startedAt: UInt64 = 0
    private var device = AudioObjectID(kAudioObjectUnknown)
    private var ioProc: AudioDeviceIOProcID?
    private var running = false
    /// Owns the ring the IOProc writes into; released only once the IOProc is confirmed
    /// stopped and destroyed.
    private var inbox: AudioInbox?
    /// Set when Core Audio did not confirm a release: nothing is freed or opened afterwards.
    private var releaseFailure: CaptureReleaseFailed?

    private let queue = DispatchQueue(label: "mika.microphone-capture.properties")
    private let listeners: ListenerSet

    /// `requeryDelay` and `requeryLimit`: how often, and how many times, the presence of the
    /// open device is asked again when the device list cannot be read and the device itself
    /// gives no answer either.
    init(
        pinnedUID: String? = nil, hal: any MicrophoneHAL = CoreAudioMicrophoneHAL(),
        requeryDelay: Double = 0.1, requeryLimit: Int = 10
    ) {
        self.pinnedUID = pinnedUID
        self.hal = hal
        self.requeryDelay = requeryDelay
        self.requeryLimit = requeryLimit
        listeners = ListenerSet(
            api: PropertyListenerAPI(
                add: { [hal] in hal.addListener($0, $1, queue: $2, $3) },
                remove: { [hal] in hal.removeListener($0, queue: $1) }
            ),
            queue: queue
        )
    }

    /// `checkDeadline` is the caller's one deadline check (`CaptureReopen.checkDeadline`): it
    /// runs at the entry of every generation, so a generation dropped after the deadline is
    /// never followed by another.
    func start(checkDeadline: () throws -> Void) throws -> AudioInbox {
        if let releaseFailure { throw releaseFailure }
        // The recorder's own private UIDs are refused before Core Audio is asked anything.
        if let message = MicrophoneSelection.refusalBeforeLookup(pinnedUID: pinnedUID) {
            throw RecorderError(message)
        }
        do {
            for _ in 0..<Self.startAttempts {
                try checkDeadline()
                if let inbox = try open() { return inbox }
            }
            throw CaptureFormatUnavailable(
                track: .mic, detail: "The microphone kept changing its input format while opening."
            )
        } catch let failure as CaptureReleaseFailed {
            throw failure
        } catch {
            // A generation that failed to open is released here. One that cannot be released
            // ends the recording rather than being retried.
            try release()
            throw error
        }
    }

    func stop() throws {
        try release()
    }

    /// Opens one capture generation. Returns nil, with the generation released, when the
    /// device's layout changed between sizing the ring and starting IO, or right after:
    /// `start` then builds a new one, and nothing captured in the old ring is ever read.
    /// Chooses the microphone without opening anything: the recorder's own UIDs refused first,
    /// then the device list (a list that cannot be read throws `.deviceList`), then `choose`.
    /// The recorder runs it before system audio IO starts, so its retries and its errors come
    /// first; `start` makes the same choice again right before opening.
    func select() throws -> (device: AudioObjectID, choice: MicrophoneSelection.Choice) {
        if let message = MicrophoneSelection.refusalBeforeLookup(pinnedUID: pinnedUID) {
            throw RecorderError(message)
        }
        guard let devices = hal.visibleDevices() else {
            throw CaptureFormatUnavailable(
                track: .mic, detail: MicrophoneSelection.deviceListUnreadableMessage, kind: .deviceList
            )
        }
        let lookup = pinnedUID.map(hal.resolve(uid:)) ?? .absent
        // A pinned device neither listed nor answered for is retried like an unreadable list.
        if lookup == .failed, let pinnedUID, !devices.contains(where: { $0.candidate.uid == pinnedUID }) {
            throw CaptureFormatUnavailable(
                track: .mic, detail: MicrophoneSelection.pinnedLookupFailedMessage, kind: .deviceList
            )
        }
        switch MicrophoneSelection.choose(from: devices.map(\.candidate), pinnedUID: pinnedUID, pinnedLookup: lookup) {
        case .unavailable(let message):
            throw CaptureFormatUnavailable(track: .mic, detail: message)
        case .refused(let message):
            throw RecorderError(message)
        case .use(let choice):
            guard let selected = devices.first(where: { $0.candidate.uid == choice.device.uid }) else {
                throw CaptureFormatUnavailable(track: .mic, detail: MicrophoneSelection.unavailableMessage)
            }
            return (selected.id, choice)
        }
    }

    private func open() throws -> AudioInbox? {
        let (selectedDevice, choice) = try select()
        device = selectedDevice

        // The selection already passed over devices whose format the ring cannot take, and
        // reported a device not settled yet as unavailable. One that changed since it was
        // listed is retried and chosen again.
        let layout: HALInputLayout
        switch hal.layout(device) {
        case .usable(let usable):
            layout = usable
        case .unavailable:
            throw CaptureFormatUnavailable(track: .mic, detail: MicrophoneSelection.unsettledMessage(choice.device.name))
        case .unsupported:
            throw CaptureFormatUnavailable(
                track: .mic,
                detail: "The microphone \"\(choice.device.name)\" changed to a format the recorder cannot take."
            )
        }

        let inbox = try AudioInbox(
            track: .mic, rate: layout.sampleRate, channels: layout.channels,
            deviceBufferFrames: hal.ioBufferFrames(device)
        )
        self.inbox = inbox
        let watch = Watch(
            hal: hal, queue: queue, device: device, choice: choice, layout: layout, inbox: inbox,
            requeryDelay: requeryDelay, requeryLimit: requeryLimit
        )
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

        // `inbox` keeps the ring alive until the IOProc is confirmed destroyed (`release`).
        try requireSuccess(hal.createIOProc(device, ring: inbox.ring, &ioProc), "Install microphone IOProc")
        guard let ioProc else { throw RecorderError("Core Audio returned no microphone IOProc.") }
        hal.disableOutputStreams(device, ioProc)

        // Right before IO: the device, as Core Audio reports it now, must still be the one
        // chosen and qualify, and its streams (their IDs and formats), sample rate and
        // channels must be those the ring was sized for. A layout that changed meanwhile
        // drops this generation and builds a new one.
        guard MicrophoneSelection.stillAcceptable(choice, now: hal.candidate(device)) else {
            throw CaptureFormatUnavailable(
                track: .mic,
                detail: "The microphone \"\(choice.device.name)\" changed while opening and no longer qualifies."
            )
        }
        guard layout.isCurrent(hal.layout(device)) else {
            try release()
            return nil
        }
        try requireSuccess(hal.start(device, ioProc), "Start microphone recording")
        running = true
        startedAt = hal.now()
        // Checked again now that IO runs: a change between the checks above and the start
        // would deliver the first batches in another format than the ring's, or from another
        // device. Unless the layout is the ring's and the device is still the one chosen (its
        // UID and transport) and qualifies, as far as Core Audio can confirm right now, the
        // generation, with whatever it captured, is dropped before the recorder ever reads
        // its ring, and the microphone is chosen again.
        guard layout.isCurrent(hal.layout(device)),
              MicrophoneSelection.stillAcceptable(choice, now: hal.candidate(device))
        else {
            try release()
            return nil
        }
        // Later changes reach the listeners; this catches one that raced their installation.
        queue.async { watch.verify() }
        self.choice = choice
        return inbox
    }

    /// Removes the listeners, stops IO and destroys the IOProc. The ring is freed only when
    /// Core Audio confirmed both; otherwise the generation is kept for the life of the
    /// process (`CaptureQuarantine`) and the failure is thrown, again on every later call,
    /// without calling Core Audio again.
    private func release() throws {
        if let releaseFailure { throw releaseFailure }
        // Each listener's target is disabled whether or not Core Audio removed it: a callback
        // already queued, or one Core Audio keeps after a failed removal, then does nothing
        // and holds no reference to this generation's Watch or ring.
        listeners.removeAll { reportCleanup($0, "remove Core Audio property listener") }
        var stopStatus: OSStatus = noErr
        var destroyStatus: OSStatus = noErr
        if let ioProc {
            if running {
                stopStatus = hal.stop(device, ioProc)
            }
            destroyStatus = hal.destroyIOProc(device, ioProc)
        }
        running = false
        guard stopStatus == noErr, destroyStatus == noErr else {
            let failure = CaptureReleaseFailed(track: .mic, stopStatus: stopStatus, destroyStatus: destroyStatus)
            diagnostic(failure.localizedDescription)
            if let inbox {
                CaptureQuarantine.keep(CaptureQuarantine.Generation(inbox: inbox, device: device, ioProc: ioProc))
            }
            releaseFailure = failure
            throw failure
        }
        ioProc = nil
        inbox = nil
        device = AudioObjectID(kAudioObjectUnknown)
    }

    /// What the property listeners compare against: one capture generation. Runs on the
    /// listener queue only.
    private final class Watch: @unchecked Sendable {
        enum Presence {
            case present, gone
            /// Neither the device list nor the device itself answered.
            case unknown
        }

        let hal: any MicrophoneHAL
        let queue: DispatchQueue
        let device: AudioObjectID
        let choice: MicrophoneSelection.Choice
        let layout: HALInputLayout
        let inbox: AudioInbox
        let requeryDelay: Double
        let requeryLimit: Int
        /// Re-queries actually made since the device was last confirmed present.
        private var requeries = 0
        /// One re-query timer per generation at most: notifications meanwhile join it.
        private var requeryPending = false

        init(
            hal: any MicrophoneHAL, queue: DispatchQueue, device: AudioObjectID, choice: MicrophoneSelection.Choice,
            layout: HALInputLayout, inbox: AudioInbox, requeryDelay: Double, requeryLimit: Int
        ) {
            self.hal = hal
            self.queue = queue
            self.device = device
            self.choice = choice
            self.layout = layout
            self.inbox = inbox
            self.requeryDelay = requeryDelay
            self.requeryLimit = requeryLimit
        }

        /// Whether the open device is still there. A device list that could not be read
        /// proves nothing about it: the device itself is asked whether it is alive and still
        /// has the UID that was chosen.
        func presence() -> Presence {
            if let ids = hal.deviceIDs() {
                guard ids.contains(device) else { return .gone }
                switch hal.isAlive(device) {
                case true?: return .present
                case false?: return .gone
                case nil: return .unknown
                }
            }
            switch hal.isAlive(device) {
            case false?: return .gone
            case nil: return .unknown
            case true?:
                guard let uid = hal.uid(device) else { return .unknown }
                return uid == choice.device.uid ? .present : .gone
            }
        }

        /// True when the device is present. A device that left marks the inbox. One that
        /// cannot be confirmed either way is asked again every `requeryDelay` seconds by a
        /// single timer, which notifications arriving meanwhile join rather than add to;
        /// only after `requeryLimit` re-queries the timer actually made is it reopened.
        private func settle(_ presence: Presence) -> Bool {
            switch presence {
            case .present:
                requeries = 0
                return true
            case .gone:
                inbox.markFormatChanged()
            case .unknown:
                if requeries >= requeryLimit {
                    diagnostic("Core Audio could not confirm that the microphone is still present; reopening it.")
                    inbox.markFormatChanged()
                } else if !requeryPending {
                    requeryPending = true
                    queue.asyncAfter(deadline: .now() + requeryDelay) { [self] in
                        requeryPending = false
                        requeries += 1
                        verify()
                    }
                }
            }
            return false
        }

        /// The device list changed: reopen only when the open device left.
        func verifyPresent() {
            guard !inbox.formatChanged else { return }
            _ = settle(presence())
        }

        /// The open device died, left, changed its rate, streams (or their IDs) or any
        /// stream format, or no longer qualifies.
        func verify() {
            guard !inbox.formatChanged, settle(presence()) else { return }
            if !layout.isCurrent(hal.layout(device))
                || !MicrophoneSelection.stillAcceptable(choice, now: hal.candidate(device))
            {
                inbox.markFormatChanged()
            }
        }
    }

    private func observe(
        _ object: AudioObjectID, _ property: AudioObjectPropertyAddress, _ changed: @escaping @Sendable () -> Void
    ) throws {
        switch listeners.add(object, property, changed) {
        case .added:
            return
        case .notSupported:
            return
        case .failed(let status):
            try requireSuccess(status, "Observe Core Audio property")
            throw RecorderError("Core Audio returned no property listener.")
        }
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
