import AVFoundation
import CoreAudio
import Foundation
import RecorderSupport
import XCTest
@testable import MikaRecorder

/// A synthetic HAL: devices, layouts, statuses and property listeners are plain values, and
/// nothing reaches Core Audio. The IOProc it "installs" is never called by anything but a test.
final class FakeMicrophoneHAL: MicrophoneHAL, @unchecked Sendable {
    final class Token {}

    struct State {
        var devices: [InputDevices.Device] = []
        var listFails = false
        /// A missing key means the property could not be read.
        var alive: [AudioObjectID: Bool] = [:]
        var uids: [AudioObjectID: String] = [:]
        var layouts: [AudioObjectID: HALInputLayout.Check] = [:]
        /// When not empty, each `layout` call takes the next one instead.
        var layoutSequence: [HALInputLayout.Check] = []
        /// When not empty, each `candidate` call takes the next one instead.
        var candidateSequence: [AudioInputCandidate?] = []
        /// Devices Core Audio resolves by UID that are not in the visible list (hidden ones).
        var resolvable: [String: AudioInputCandidate] = [:]
        /// Every direct UID lookup fails.
        var resolveFails = false
        /// How long each `layout` call takes (outside the lock), to widen timing windows.
        var layoutDelay = 0.0
        /// When not empty, each `visibleDevices` call takes the next answer (nil: the list
        /// could not be read) instead.
        var listSequence: [Bool] = []
        /// What `removeListener` returns.
        var removeStatus: OSStatus = noErr
        var startStatus: OSStatus = noErr
        var stopStatus: OSStatus = noErr
        var destroyStatus: OSStatus = noErr
        /// How long `AudioDeviceStart` takes, on the fake clock.
        var startSeconds = 0.0
        var clock: UInt64 = 0
        var calls: [String] = []
        var startedIDs: [AudioObjectID] = []
        var rings: [OpaquePointer] = []
        var listeners: [(token: Token, selector: AudioObjectPropertySelector, changed: @Sendable () -> Void)] = []
        var queue: DispatchQueue?
        /// Runs after a successful start, outside the lock, with the generation's ring.
        var onStart: ((OpaquePointer) -> Void)?
    }

    private let lock = NSLock()
    private var state = State()

    func with<T>(_ body: (inout State) -> T) -> T {
        lock.withLock { body(&state) }
    }

    func count(_ call: String) -> Int {
        with { $0.calls.filter { $0 == call }.count }
    }

    static let usbID: AudioObjectID = 100
    static let builtInID: AudioObjectID = 101

    static func layout(_ rate: Double, streamID: AudioObjectID = 500) -> HALInputLayout {
        HALInputLayout(sampleRate: rate, streams: [.init(id: streamID, format: StreamFormat(sampleRate: rate, channels: 1))])
    }

    /// One USB microphone, the default input, alive at 48 kHz.
    init(clock: UInt64 = AVAudioTime.hostTime(forSeconds: 100)) {
        with {
            $0.clock = clock
            $0.devices = [Self.device(Self.usbID, "usb", AudioTransport.usb, isDefault: true)]
            $0.alive[Self.usbID] = true
            $0.uids[Self.usbID] = "usb"
            $0.layouts[Self.usbID] = .usable(Self.layout(48_000))
        }
    }

    static func device(
        _ id: AudioObjectID, _ uid: String, _ transport: UInt32, channels: Int = 1, isDefault: Bool = false
    ) -> InputDevices.Device {
        InputDevices.Device(
            id: id,
            candidate: AudioInputCandidate(
                uid: uid, name: "Input \(uid)", transport: transport, inputChannels: channels, isDefault: isDefault
            ),
            isHidden: false
        )
    }

    func advance(_ seconds: Double) {
        with { $0.clock += AVAudioTime.hostTime(forSeconds: seconds) }
    }

    /// Calls the listeners of a property on their queue, as Core Audio would, and waits.
    func fire(_ selector: AudioObjectPropertySelector) {
        let (queue, callbacks) = with { state in
            (state.queue, state.listeners.filter { $0.selector == selector }.map(\.changed))
        }
        guard let queue else { return XCTFail("No listener queue") }
        queue.sync { callbacks.forEach { $0() } }
    }

    /// Waits for the listener queue to run everything queued so far.
    func settle() {
        with { $0.queue }?.sync {}
    }

    func visibleDevices() -> [InputDevices.Device]? {
        with {
            $0.calls.append("list")
            let fails = $0.listSequence.isEmpty ? $0.listFails : !$0.listSequence.removeFirst()
            return fails ? nil : $0.devices
        }
    }

    func deviceIDs() -> [AudioObjectID]? {
        with { $0.listFails ? nil : $0.devices.map(\.id) }
    }

    func isAlive(_ device: AudioObjectID) -> Bool? { with { $0.alive[device] } }
    func uid(_ device: AudioObjectID) -> String? { with { $0.uids[device] } }

    func candidate(_ device: AudioObjectID) -> AudioInputCandidate? {
        with { state in
            if !state.candidateSequence.isEmpty { return state.candidateSequence.removeFirst() }
            guard state.alive[device] == true else { return nil }
            return state.devices.first { $0.id == device }?.candidate
        }
    }

    func resolve(uid: String) -> PinnedLookup {
        with { state in
            if state.resolveFails { return .failed }
            let candidate = state.resolvable[uid] ?? state.devices.first {
                $0.candidate.uid == uid && state.alive[$0.id] == true
            }?.candidate
            guard let candidate else { return .absent }
            return .resolved(uid: uid, candidate: candidate)
        }
    }

    func layout(_ device: AudioObjectID) -> HALInputLayout.Check {
        let delay = with { $0.layoutDelay }
        if delay > 0 { Thread.sleep(forTimeInterval: delay) }
        return with {
            $0.calls.append("layout")
            if !$0.layoutSequence.isEmpty { return $0.layoutSequence.removeFirst() }
            return $0.layouts[device] ?? .unavailable
        }
    }

    func ioBufferFrames(_ device: AudioObjectID) -> UInt32 { 0 }

    func createIOProc(_ device: AudioObjectID, ring: OpaquePointer, _ ioProc: inout AudioDeviceIOProcID?) -> OSStatus {
        with {
            $0.calls.append("create")
            $0.rings.append(ring)
        }
        ioProc = mika_ring_ioproc
        return noErr
    }

    func disableOutputStreams(_ device: AudioObjectID, _ ioProc: AudioDeviceIOProcID) {}

    func start(_ device: AudioObjectID, _ ioProc: AudioDeviceIOProcID) -> OSStatus {
        let (status, hook, ring) = with { state in
            state.calls.append("start")
            state.startedIDs.append(device)
            state.clock += AVAudioTime.hostTime(forSeconds: state.startSeconds)
            return (state.startStatus, state.onStart, state.rings.last)
        }
        if status == noErr, let hook, let ring { hook(ring) }
        return status
    }

    func stop(_ device: AudioObjectID, _ ioProc: AudioDeviceIOProcID) -> OSStatus {
        with {
            $0.calls.append("stop")
            return $0.stopStatus
        }
    }

    func destroyIOProc(_ device: AudioObjectID, _ ioProc: AudioDeviceIOProcID) -> OSStatus {
        with {
            $0.calls.append("destroy")
            return $0.destroyStatus
        }
    }

    func addListener(
        _ object: AudioObjectID, _ address: AudioObjectPropertyAddress, queue: DispatchQueue,
        _ changed: @escaping @Sendable () -> Void
    ) -> PropertyListening {
        let token = Token()
        with {
            $0.queue = queue
            $0.listeners.append((token, address.mSelector, changed))
        }
        return .added(token)
    }

    /// A removal that fails leaves the listener registered, as Core Audio would.
    func removeListener(_ listener: AnyObject, queue: DispatchQueue) -> OSStatus {
        with { state in
            guard state.removeStatus == noErr else { return state.removeStatus }
            state.listeners.removeAll { $0.token === listener }
            return noErr
        }
    }

    /// Calls every listener still registered, on its queue, as Core Audio might.
    func fireAll() {
        let (queue, callbacks) = with { ($0.queue, $0.listeners.map(\.changed)) }
        queue?.sync { callbacks.forEach { $0() } }
    }

    func now() -> UInt64 { with { $0.clock } }
}

/// A capture without hardware for the recorder's track logic: a real ring, synthetic audio.
final class FakeCapture: DeviceCapture {
    let track: Track
    let clock: () -> UInt64
    var failUntil: UInt64 = 0
    /// How long opening takes before IO starts, on the test clock.
    var advanceOnStart: (() -> Void)?
    var onStart: ((AudioInbox) -> Void)?
    var stopError: (any Error)?
    /// How long stopping takes, on the test clock.
    var advanceOnStop: (() -> Void)?
    private(set) var startedAt: UInt64 = 0
    private(set) var stops = 0

    init(_ track: Track, clock: @escaping () -> UInt64) {
        self.track = track
        self.clock = clock
    }

    private(set) var starts = 0

    func start(checkDeadline: () throws -> Void) throws -> AudioInbox {
        try checkDeadline()
        starts += 1
        if clock() < failUntil { throw CaptureFormatUnavailable(track: track) }
        advanceOnStart?()
        startedAt = clock()
        let inbox = try AudioInbox(track: track, rate: 48_000, channels: track == .system ? 2 : 1)
        onStart?(inbox)
        return inbox
    }

    func stop() throws {
        stops += 1
        advanceOnStop?()
        if let stopError { throw stopError }
    }
}

final class TestClock: @unchecked Sendable {
    var now: UInt64

    init(_ now: UInt64) {
        self.now = now
    }

    func set(_ seconds: Double) {
        now = AVAudioTime.hostTime(forSeconds: seconds)
    }
}

final class Events {
    var all: [[String: Any]] = []
    /// Runs on each event as the writer emits it (while the recorder drains, say).
    var onEvent: (([String: Any]) -> Void)?

    var warnings: [String] { all.compactMap { $0["code"] as? String } }
    var segments: [[String: Any]] { all.filter { $0["event"] as? String == "segment" } }
}

/// Pushes mono or stereo audio into a ring as an IOProc would.
func pushAudio(_ inbox: AudioInbox, channels: Int = 1, frames: Int = 480, hostTime: UInt64? = nil) {
    var samples = [Float](repeating: 0.25, count: frames * channels)
    samples.withUnsafeMutableBytes { raw in
        var list = AudioBufferList(
            mNumberBuffers: 1,
            mBuffers: AudioBuffer(mNumberChannels: UInt32(channels), mDataByteSize: UInt32(raw.count), mData: raw.baseAddress)
        )
        var time = AudioTimeStamp()
        time.mFlags = .hostTimeValid
        time.mHostTime = hostTime ?? mach_absolute_time()
        inbox.copy(&list, time: &time)
    }
}

func waitUntil(_ timeout: Double = 3, _ condition: () -> Bool) -> Bool {
    let end = Date().addingTimeInterval(timeout)
    while Date() < end {
        if condition() { return true }
        Thread.sleep(forTimeInterval: 0.005)
    }
    return condition()
}

private func tick(_ seconds: Double) -> UInt64 {
    AVAudioTime.hostTime(forSeconds: seconds)
}

final class MicrophoneCaptureTests: XCTestCase {
    private let unspecified = OSStatus(kAudioHardwareUnspecifiedError)

    // MARK: Releasing a generation

    func testCleanReleaseFreesTheRing() throws {
        let hal = FakeMicrophoneHAL()
        // The check `start` queues takes a while, as it may on a loaded machine.
        hal.with { $0.layoutDelay = 0.05 }
        let capture = MicrophoneCapture(hal: hal)
        weak var ring: AudioInbox?
        try autoreleasepool {
            ring = try capture.start()
        }
        XCTAssertNotNil(ring)
        // The check `start` queued holds the generation until it runs: let it run first.
        hal.settle()
        try capture.stop()
        hal.settle()
        XCTAssertNil(ring, "a confirmed stop and destroy frees the ring")
        XCTAssertEqual(hal.with { $0.calls.filter { ["stop", "destroy"].contains($0) } }, ["stop", "destroy"])
        XCTAssertTrue(hal.with { $0.listeners.isEmpty })
    }

    func testStopAndDestroyFailingKeepsTheRingAndNeverCallsCoreAudioAgain() throws {
        for (stop, destroy) in [(unspecified, unspecified), (unspecified, noErr), (noErr, unspecified)] {
            let label = "stop \(stop), destroy \(destroy)"
            let hal = FakeMicrophoneHAL()
            hal.with {
                $0.stopStatus = stop
                $0.destroyStatus = destroy
            }
            var capture: MicrophoneCapture? = MicrophoneCapture(hal: hal)
            weak var ring: AudioInbox?
            try autoreleasepool {
                ring = try capture?.start()
            }
            XCTAssertThrowsError(try capture?.stop(), label) { error in
                let failure = error as? CaptureReleaseFailed
                XCTAssertEqual(failure?.stopStatus, stop, label)
                XCTAssertEqual(failure?.destroyStatus, destroy, label)
                XCTAssertTrue(error.localizedDescription.contains("not reopened"), label)
            }
            // Again: the same failure, without touching Core Audio, and no new generation.
            XCTAssertThrowsError(try capture?.stop(), label) { XCTAssertTrue($0 is CaptureReleaseFailed, label) }
            XCTAssertThrowsError(try capture?.start(), label) { XCTAssertTrue($0 is CaptureReleaseFailed, label) }
            XCTAssertEqual(hal.count("stop"), 1, label)
            XCTAssertEqual(hal.count("destroy"), 1, label)
            XCTAssertEqual(hal.count("create"), 1, label)
            // Every owner is gone, yet the ring stays: Core Audio may still call the IOProc.
            capture = nil
            let kept = try XCTUnwrap(ring, label)
            let pointer = try XCTUnwrap(hal.with { $0.rings.first }, label)
            XCTAssertEqual(pointer, kept.ring, label)
            pushAudio(kept)  // what a late callback would do: still valid memory
            XCTAssertNotNil(kept.pop(clock: CaptureClock()), label)
        }
    }

    func testStartFailureThatCannotBeReleasedIsNotRetried() throws {
        // The start fails with a status that is normally retried, and the IOProc cannot be
        // destroyed: the release failure wins, so the reopen ends instead of retrying.
        let hal = FakeMicrophoneHAL()
        hal.with {
            $0.startStatus = OSStatus(kAudioHardwareNotRunningError)
            $0.destroyStatus = unspecified
        }
        let capture = MicrophoneCapture(hal: hal)
        XCTAssertThrowsError(try capture.start()) { XCTAssertTrue($0 is CaptureReleaseFailed) }
        XCTAssertEqual(hal.count("stop"), 0, "IO never started")
        XCTAssertEqual(hal.count("destroy"), 1)

        var reopen = CaptureReopen(now: tick(100))
        let second = MicrophoneCapture(hal: hal)
        XCTAssertThrowsError(try reopen.poll(at: tick(100)) { _ = try second.start(); return second.startedAt }) {
            XCTAssertTrue($0 is CaptureReleaseFailed)
        }
        // Without the destroy failure the same start is retried like an unusable format.
        hal.with { $0.destroyStatus = noErr }
        reopen = CaptureReopen(now: tick(100))
        let third = MicrophoneCapture(hal: hal)
        XCTAssertEqual(try reopen.poll(at: tick(100)) { _ = try third.start(); return third.startedAt }, .stalled)
    }

    // MARK: Opening

    func testStartTimeIsReadAfterTheDeviceStarted() throws {
        let hal = FakeMicrophoneHAL(clock: tick(104.8))
        hal.with { $0.startSeconds = 0.7 }
        let capture = MicrophoneCapture(hal: hal)
        _ = try capture.start()
        XCTAssertEqual(capture.startedAt, tick(105.5))
        try capture.stop()
    }

    func testUnreadableDeviceListAtStartIsRetriedNotEmpty() throws {
        let hal = FakeMicrophoneHAL()
        hal.with { $0.listFails = true }
        XCTAssertThrowsError(try MicrophoneCapture(hal: hal).start()) {
            XCTAssertEqual(($0 as? CaptureFormatUnavailable)?.detail, MicrophoneSelection.deviceListUnreadableMessage)
        }
        XCTAssertEqual(hal.count("create"), 0)
    }

    func testUnsettledDeviceIsNotOpenedAndNotPassedOver() throws {
        let hal = FakeMicrophoneHAL()
        hal.with {
            $0.devices = [
                InputDevices.Device(
                    id: FakeMicrophoneHAL.usbID,
                    candidate: AudioInputCandidate(
                        uid: "usb", name: "Input usb", transport: AudioTransport.usb, inputChannels: 1,
                        isDefault: true, format: .unsettled
                    ),
                    isHidden: false
                ),
                FakeMicrophoneHAL.device(FakeMicrophoneHAL.builtInID, "builtin", AudioTransport.builtIn),
            ]
        }
        XCTAssertThrowsError(try MicrophoneCapture(hal: hal).start()) {
            XCTAssertEqual(($0 as? CaptureFormatUnavailable)?.detail, MicrophoneSelection.unsettledMessage("Input usb"))
        }
        XCTAssertEqual(hal.count("create"), 0)
        // `devices` says the same, with the same decision.
        let report = inputDeviceReport(hal.with { $0.devices.map(\.candidate) }, pinnedUID: nil)
        XCTAssertTrue(report["mic"] is NSNull)
        XCTAssertEqual(report["message"] as? String, MicrophoneSelection.unsettledMessage("Input usb"))
    }

    func testLayoutChangedRightBeforeStartRebuildsTheRing() throws {
        let hal = FakeMicrophoneHAL()
        let old = HALInputLayout.Check.usable(FakeMicrophoneHAL.layout(48_000))
        let new = HALInputLayout.Check.usable(FakeMicrophoneHAL.layout(44_100))
        // Sized at 48 kHz, then 44.1 kHz right before IO: rebuilt, started once at 44.1 kHz.
        hal.with {
            $0.layoutSequence = [old, new]
            $0.layouts[FakeMicrophoneHAL.usbID] = new
        }
        let capture = MicrophoneCapture(hal: hal)
        let inbox = try capture.start()
        XCTAssertEqual(inbox.rate, 44_100)
        XCTAssertEqual(hal.count("create"), 2)
        XCTAssertEqual(hal.count("start"), 1)
        XCTAssertEqual(hal.count("stop"), 0, "the first generation never started")
        XCTAssertEqual(hal.count("destroy"), 1)
        try capture.stop()
    }

    func testLayoutChangedRightAfterStartDropsWhatItCaptured() throws {
        let hal = FakeMicrophoneHAL()
        let old = HALInputLayout.Check.usable(FakeMicrophoneHAL.layout(48_000))
        let new = HALInputLayout.Check.usable(FakeMicrophoneHAL.layout(44_100))
        // Open and the check before start see 48 kHz; right after start the device reports 44.1 kHz.
        hal.with {
            $0.layoutSequence = [old, old, new]
            $0.layouts[FakeMicrophoneHAL.usbID] = new
            // Each generation's IOProc delivers a batch as soon as it starts: the first one's
            // (480 frames) at the wrong rate, the second one's 240 frames.
            var generation = 0
            $0.onStart = { ring in
                generation += 1
                var samples = [Float](repeating: 0.5, count: generation == 1 ? 480 : 240)
                samples.withUnsafeMutableBytes { raw in
                    var list = AudioBufferList(
                        mNumberBuffers: 1,
                        mBuffers: AudioBuffer(mNumberChannels: 1, mDataByteSize: UInt32(raw.count), mData: raw.baseAddress)
                    )
                    var time = AudioTimeStamp()
                    mika_ring_push(ring, &list, &time)
                }
            }
        }
        let capture = MicrophoneCapture(hal: hal)
        let inbox = try capture.start()
        XCTAssertEqual(inbox.rate, 44_100)
        XCTAssertEqual(hal.count("start"), 2)
        XCTAssertEqual(hal.count("stop"), 1, "the first generation was stopped and destroyed")
        XCTAssertEqual(hal.count("destroy"), 1)
        let rings = hal.with { $0.rings }
        XCTAssertEqual(rings.count, 2)
        XCTAssertEqual(inbox.ring, rings.last)
        // The returned ring holds only its own generation's batch, never the dropped one's.
        XCTAssertEqual(inbox.pop(clock: CaptureClock())?.samples.count, 240)
        XCTAssertNil(inbox.pop(clock: CaptureClock()))
        try capture.stop()
    }

    func testLayoutThatKeepsChangingIsRetriedLikeAnUnsettledFormat() throws {
        let hal = FakeMicrophoneHAL()
        let a = HALInputLayout.Check.usable(FakeMicrophoneHAL.layout(48_000))
        let b = HALInputLayout.Check.usable(FakeMicrophoneHAL.layout(44_100))
        hal.with { $0.layoutSequence = Array(repeating: [a, b], count: MicrophoneCapture.startAttempts).flatMap { $0 } }
        XCTAssertThrowsError(try MicrophoneCapture(hal: hal).start()) { XCTAssertTrue($0 is CaptureFormatUnavailable) }
        XCTAssertEqual(hal.count("create"), MicrophoneCapture.startAttempts)
        XCTAssertEqual(hal.count("destroy"), MicrophoneCapture.startAttempts)
        XCTAssertEqual(hal.count("start"), 0)
    }

    // MARK: The device list

    func testUnreadableDeviceListDoesNotMoveTheMicrophone() throws {
        let hal = FakeMicrophoneHAL()
        let capture = MicrophoneCapture(hal: hal, requeryDelay: 0.01, requeryLimit: 3)
        let inbox = try capture.start()
        defer { try? capture.stop() }
        hal.settle()

        // The list cannot be read, but the device itself is alive with the same UID.
        hal.with { $0.listFails = true }
        hal.fire(kAudioHardwarePropertyDevices)
        hal.settle()
        XCTAssertFalse(inbox.formatChanged)
        // Its own properties changing while the list cannot be read: asked the same way.
        hal.fire(kAudioDevicePropertyNominalSampleRate)
        XCTAssertFalse(inbox.formatChanged)

        // The ID now belongs to another device: that is a change.
        hal.with { $0.uids[FakeMicrophoneHAL.usbID] = "other" }
        hal.fire(kAudioHardwarePropertyDevices)
        XCTAssertTrue(inbox.formatChanged)
    }

    func testUnconfirmedPresenceIsAskedAgainThenReopened() throws {
        // Neither the list nor the device answers: asked again; once the list is back
        // without the device, it is gone.
        var hal = FakeMicrophoneHAL()
        var capture = MicrophoneCapture(hal: hal, requeryDelay: 0.01, requeryLimit: 50)
        var inbox = try capture.start()
        hal.settle()
        hal.with {
            $0.listFails = true
            $0.alive[FakeMicrophoneHAL.usbID] = nil
        }
        hal.fire(kAudioHardwarePropertyDevices)
        XCTAssertFalse(inbox.formatChanged, "not decided on a failed read")
        hal.with {
            $0.listFails = false
            $0.devices = []
        }
        XCTAssertTrue(waitUntil { inbox.formatChanged })
        try capture.stop()

        // The same, but the device answers again: it stays.
        hal = FakeMicrophoneHAL()
        capture = MicrophoneCapture(hal: hal, requeryDelay: 0.01, requeryLimit: 50)
        inbox = try capture.start()
        hal.settle()
        hal.with {
            $0.listFails = true
            $0.alive[FakeMicrophoneHAL.usbID] = nil
        }
        hal.fire(kAudioHardwarePropertyDevices)
        hal.with { $0.alive[FakeMicrophoneHAL.usbID] = true }
        Thread.sleep(forTimeInterval: 0.1)
        hal.settle()
        XCTAssertFalse(inbox.formatChanged)
        try capture.stop()

        // Never answered within the limit: reopened rather than kept on a guess.
        hal = FakeMicrophoneHAL()
        capture = MicrophoneCapture(hal: hal, requeryDelay: 0.01, requeryLimit: 3)
        inbox = try capture.start()
        hal.settle()
        hal.with {
            $0.listFails = true
            $0.alive[FakeMicrophoneHAL.usbID] = nil
        }
        hal.fire(kAudioHardwarePropertyDevices)
        XCTAssertTrue(waitUntil { inbox.formatChanged })
        try capture.stop()
    }

    // MARK: Round 3

    func testNotificationBurstJoinsOneRequeryTimer() throws {
        // Eleven notifications within 100 ms while neither the list nor the device answers:
        // one timer, re-queries counted only when made, so the second of grace is not used up.
        let hal = FakeMicrophoneHAL()
        let capture = MicrophoneCapture(hal: hal, requeryDelay: 0.1, requeryLimit: 10)
        let inbox = try capture.start()
        defer { try? capture.stop() }
        hal.settle()
        hal.with {
            $0.listFails = true
            $0.alive[FakeMicrophoneHAL.usbID] = nil
        }
        for _ in 0..<11 {
            hal.fire(kAudioHardwarePropertyDevices)
        }
        XCTAssertFalse(inbox.formatChanged)
        // Two timer periods later, still unanswered: two re-queries made, not eleven.
        Thread.sleep(forTimeInterval: 0.25)
        hal.settle()
        XCTAssertFalse(inbox.formatChanged)
        // The device answers again: it stays.
        hal.with { $0.alive[FakeMicrophoneHAL.usbID] = true }
        Thread.sleep(forTimeInterval: 0.3)
        hal.settle()
        XCTAssertFalse(inbox.formatChanged)
    }

    func testChannelsOfADeviceCoreAudioCannotReadAreUnknownNotZero() {
        // A read-only query on an object that does not exist: both reads fail.
        let missing = AudioObjectID(0x7FFF_FFF0)
        XCTAssertNil(InputDevices.inputStreamChannels(missing))
        XCTAssertNil(InputDevices.inputChannelCount(missing))
    }

    func testUnreadableInputChannelsAreNotNoChannels() throws {
        // The default USB microphone's channels cannot be read for a moment: not another
        // microphone, but none now, with the reason; `devices` says the same.
        let hal = FakeMicrophoneHAL()
        hal.with {
            $0.devices = [
                InputDevices.Device(
                    id: FakeMicrophoneHAL.usbID,
                    candidate: AudioInputCandidate(
                        uid: "usb", name: "Input usb", transport: AudioTransport.usb, inputChannels: nil, isDefault: true
                    ),
                    isHidden: false
                ),
                FakeMicrophoneHAL.device(FakeMicrophoneHAL.builtInID, "builtin", AudioTransport.builtIn),
            ]
            $0.alive[FakeMicrophoneHAL.builtInID] = true
        }
        let message = MicrophoneSelection.channelsUnreadableMessage("Input usb")
        XCTAssertThrowsError(try MicrophoneCapture(hal: hal).start()) {
            XCTAssertEqual(($0 as? CaptureFormatUnavailable)?.detail, message)
        }
        XCTAssertEqual(hal.count("create"), 0)
        let report = inputDeviceReport(hal.with { $0.devices.map(\.candidate) }, pinnedUID: nil)
        XCTAssertTrue(report["mic"] is NSNull)
        XCTAssertEqual(report["message"] as? String, message)
        let inputs = try XCTUnwrap(report["inputs"] as? [[String: Any]])
        XCTAssertEqual(inputs.count, 2)
        XCTAssertTrue(inputs[0]["input_channels"] is NSNull)
        // Pinned, the same.
        XCTAssertEqual(
            inputDeviceReport(hal.with { $0.devices.map(\.candidate) }, pinnedUID: "usb")["message"] as? String, message
        )
    }

    func testDeviceChangedRightAfterStartIsDroppedWithWhatItCaptured() throws {
        // The layout stays, but right after IO starts Core Audio cannot confirm the device
        // (nil), or reports another transport under the same UID: the generation is dropped,
        // and its first batch is never read.
        let moved = AudioInputCandidate(
            uid: "usb", name: "Input usb", transport: AudioTransport.thunderbolt, inputChannels: 1, isDefault: true
        )
        // Same UID and transport, but not openable now: channels unreadable, or formats unsettled.
        let unknownChannels = AudioInputCandidate(
            uid: "usb", name: "Input usb", transport: AudioTransport.usb, inputChannels: nil, isDefault: true
        )
        let unsettled = AudioInputCandidate(
            uid: "usb", name: "Input usb", transport: AudioTransport.usb, inputChannels: 1, isDefault: true,
            format: .unsettled
        )
        for answer in [nil, moved, unknownChannels, unsettled] as [AudioInputCandidate?] {
            let hal = FakeMicrophoneHAL()
            var generation = 0
            hal.with {
                $0.onStart = { ring in
                    generation += 1
                    if generation == 1 { hal.with { $0.candidateSequence = [answer] } }
                    var samples = [Float](repeating: 0.5, count: generation == 1 ? 480 : 240)
                    samples.withUnsafeMutableBytes { raw in
                        var list = AudioBufferList(
                            mNumberBuffers: 1,
                            mBuffers: AudioBuffer(mNumberChannels: 1, mDataByteSize: UInt32(raw.count), mData: raw.baseAddress)
                        )
                        var time = AudioTimeStamp()
                        mika_ring_push(ring, &list, &time)
                    }
                }
            }
            let capture = MicrophoneCapture(hal: hal)
            let inbox = try capture.start()
            let label = String(describing: answer)
            XCTAssertEqual(hal.count("start"), 2, label)
            XCTAssertEqual(hal.count("stop"), 1, label)
            XCTAssertEqual(hal.count("destroy"), 1, label)
            XCTAssertEqual(inbox.pop(clock: CaptureClock())?.samples.count, 240, label)
            XCTAssertNil(inbox.pop(clock: CaptureClock()), label)
            try capture.stop()
        }
    }

    func testPinnedHiddenAggregateOrOwnUIDIsRefused() throws {
        let hal = FakeMicrophoneHAL()
        hal.with {
            $0.resolvable["hidden-agg"] = AudioInputCandidate(
                uid: "hidden-agg", name: "Hidden", transport: AudioTransport.aggregate, inputChannels: 2
            )
        }
        for uid in ["hidden-agg", MicrophoneSelection.privateDeviceUIDPrefix + "anything"] {
            XCTAssertThrowsError(try MicrophoneCapture(pinnedUID: uid, hal: hal).start(), uid) {
                XCTAssertEqual($0.localizedDescription, MicrophoneSelection.aggregateMessage, uid)
            }
        }
        XCTAssertEqual(hal.count("create"), 0)
    }

    func testListenerThatCannotBeRemovedHoldsNoRing() throws {
        let hal = FakeMicrophoneHAL()
        hal.with { $0.removeStatus = OSStatus(kAudioHardwareUnspecifiedError) }
        let capture = MicrophoneCapture(hal: hal)
        weak var ring: AudioInbox?
        try autoreleasepool {
            ring = try capture.start()
        }
        hal.settle()
        try capture.stop()  // IO stopped and the IOProc destroyed; the listeners stay registered
        hal.settle()
        XCTAssertFalse(hal.with { $0.listeners.isEmpty })
        XCTAssertNil(ring, "the listeners Core Audio still holds no longer reach the ring")
        hal.fireAll()  // and calling them does nothing
    }

    // MARK: Round 4

    func testPinnedOwnUIDIsRefusedBeforeTheDeviceList() throws {
        let hal = FakeMicrophoneHAL()
        hal.with { $0.listFails = true }
        let uid = MicrophoneSelection.privateDeviceUIDPrefix + "x"
        XCTAssertThrowsError(try MicrophoneCapture(pinnedUID: uid, hal: hal).start()) {
            XCTAssertFalse($0 is CaptureFormatUnavailable, "refused, not retried")
            XCTAssertEqual($0.localizedDescription, MicrophoneSelection.aggregateMessage)
        }
        XCTAssertEqual(hal.count("list"), 0)
        // `devices`: the same refusal whether or not the list can be read.
        var listed = 0
        for readable in [false, true] {
            let report = try devicesReport(pinnedUID: uid, list: {
                listed += 1
                return readable ? hal.with { $0.devices } : nil
            }, resolve: { _ in XCTFail("looked up"); return .absent })
            XCTAssertTrue(report["mic"] is NSNull)
            XCTAssertEqual(report["message"] as? String, MicrophoneSelection.aggregateMessage)
            XCTAssertEqual((report["inputs"] as? [[String: Any]])?.count, readable ? 1 : 0)
        }
        // Any other UID with an unreadable list is an error, as before.
        XCTAssertThrowsError(try devicesReport(pinnedUID: "usb", list: { nil }, resolve: { _ in .absent }))
    }

    func testOneOpenabilityDecision() throws {
        // The selection, the checks before and after IO starts, the open device's listeners and
        // `devices` all decide with `openability`: a device is kept open exactly when it could
        // be chosen and opened now.
        let base = AudioInputCandidate(uid: "usb", name: "Input usb", transport: AudioTransport.usb, inputChannels: 1, isDefault: true)
        guard case .use(let choice) = MicrophoneSelection.choose(from: [base]) else { return XCTFail("not chosen") }
        var variants: [AudioInputCandidate] = []
        for channels in [nil, 0, 1, 2] as [Int?] {
            for format in [AudioInputCandidate.Format.supported, .unsettled, .unsupported] {
                var variant = base
                variant.inputChannels = channels
                variant.format = format
                variants.append(variant)
            }
        }
        for variant in variants {
            let label = "\(String(describing: variant.inputChannels)) \(variant.format)"
            let openable = MicrophoneSelection.openability(variant, as: .defaultInput) == .openable
            XCTAssertEqual(openable, (variant.inputChannels ?? 0) > 0 && variant.format == .supported, label)
            XCTAssertEqual(MicrophoneSelection.stillAcceptable(choice, now: variant), openable, label)
            if case .use = MicrophoneSelection.choose(from: [variant]) {
                XCTAssertTrue(openable, label)
            } else {
                XCTAssertFalse(openable, label)
            }
            XCTAssertEqual(inputDeviceReport([variant], pinnedUID: nil)["mic"] is NSNull, !openable, label)
        }
    }

    func testSystemListenersThatCannotBeRemovedHoldNoInbox() throws {
        final class FakeListeners: @unchecked Sendable {
            var callbacks: [@Sendable () -> Void] = []
        }
        let fake = FakeListeners()
        let api = PropertyListenerAPI(
            add: { _, _, _, changed in
                fake.callbacks.append(changed)
                return .added(FakeMicrophoneHAL.Token())
            },
            remove: { _, _ in OSStatus(kAudioHardwareUnspecifiedError) }
        )
        let capture = SystemCapture(listenerAPI: api)
        weak var ring: AudioInbox?
        try autoreleasepool {
            let inbox = try AudioInbox(track: .system, rate: 48_000, channels: 2)
            ring = inbox
            try capture.observe(1, InputDevices.address(kAudioDevicePropertyNominalSampleRate), inbox: inbox)
            try capture.observe(1, InputDevices.address(kAudioDevicePropertyDeviceIsAlive), inbox: inbox)
        }
        XCTAssertNotNil(ring, "the listeners hold the inbox while observing")
        capture.stop()  // Core Audio refuses to remove them
        XCTAssertEqual(fake.callbacks.count, 2, "still registered")
        XCTAssertNil(ring, "but they no longer reach the inbox")
        fake.callbacks.forEach { $0() }
    }

    // MARK: Round 5

    func testPinnedLookupFailureIsNotNotConnected() throws {
        // A pinned UID that is not listed, and that Core Audio cannot look up: unavailable for
        // now (retried), never "not connected" followed by another microphone.
        let builtin = AudioInputCandidate(
            uid: "builtin", name: "Input builtin", transport: AudioTransport.builtIn, inputChannels: 1, isDefault: true
        )
        XCTAssertEqual(
            MicrophoneSelection.choose(from: [builtin], pinnedUID: "hidden", pinnedLookup: .failed),
            .unavailable(MicrophoneSelection.pinnedLookupFailedMessage)
        )
        guard case .use(let absent) = MicrophoneSelection.choose(from: [builtin], pinnedUID: "hidden", pinnedLookup: .absent)
        else { return XCTFail("not chosen") }
        XCTAssertEqual(absent.pinnedNote, "The selected microphone is not connected.")
        // A listed pinned device does not need the lookup.
        guard case .use(let listed) = MicrophoneSelection.choose(from: [builtin], pinnedUID: "builtin", pinnedLookup: .failed)
        else { return XCTFail("not chosen") }
        XCTAssertEqual(listed.reason, .pinned)

        let hal = FakeMicrophoneHAL()
        hal.with { $0.resolveFails = true }
        XCTAssertThrowsError(try MicrophoneCapture(pinnedUID: "hidden", hal: hal).start()) {
            XCTAssertEqual(($0 as? CaptureFormatUnavailable)?.kind, .deviceList)
            XCTAssertEqual($0.localizedDescription, MicrophoneSelection.pinnedLookupFailedMessage)
        }
        XCTAssertEqual(hal.count("create"), 0)
        let report = try devicesReport(pinnedUID: "hidden", list: { hal.with { $0.devices } }, resolve: { _ in .failed })
        XCTAssertTrue(report["mic"] is NSNull)
        XCTAssertEqual(report["message"] as? String, MicrophoneSelection.pinnedLookupFailedMessage)
    }

    func testResolvedPinWithUnreadableTransportDoesNotMeanAbsent() throws {
        let hal = FakeMicrophoneHAL()
        let hidden = AudioInputCandidate(uid: "hidden", name: "Hidden", transport: nil, inputChannels: 1)
        hal.with { $0.resolvable[hidden.uid] = hidden }
        XCTAssertEqual(hal.resolve(uid: hidden.uid), .failed)
        XCTAssertEqual(hal.resolve(uid: "missing"), .absent)
        let report = try devicesReport(pinnedUID: hidden.uid, list: hal.visibleDevices, resolve: hal.resolve)
        XCTAssertTrue(report["mic"] is NSNull)
        XCTAssertEqual(report["message"] as? String, MicrophoneSelection.pinnedLookupFailedMessage)
        XCTAssertThrowsError(try MicrophoneCapture(pinnedUID: hidden.uid, hal: hal).prepareForStart()) {
            XCTAssertEqual($0.localizedDescription, MicrophoneSelection.pinnedLookupFailedMessage)
        }
        XCTAssertEqual(hal.count("start"), 0, "the visible default was not substituted")
    }
}

private extension TrackSession {
    @discardableResult
    func start(pause: () throws -> Bool = { false }) throws -> Bool {
        try startTracks([self], shouldStop: { false }, pause: pause)
    }
}

final class TrackSessionTests: XCTestCase {
    private func withSession(
        _ track: Track, clock: TestClock, rotate: String = "60", now: (() -> UInt64)? = nil,
        device: @escaping () -> any DeviceCapture,
        _ test: (TrackSession, Events) throws -> Void
    ) throws {
        let now = now ?? { clock.now }
        let root = try XCTUnwrap(ProcessInfo.processInfo.environment["TMPDIR"])
        let directory = URL(fileURLWithPath: root, isDirectory: true)
            .appendingPathComponent("mika-recorder-tests-\(UUID().uuidString)", isDirectory: true)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: false)
        defer { try? FileManager.default.removeItem(at: directory) }
        let events = Events()
        let options = try RecordOptions(["--source", "both", "--out-dir", directory.path, "--rotate-seconds", rotate])
        let writer = TrackWriter(track, options: options) { event in
            events.all.append(event)
            events.onEvent?(event)
        }
        let session = TrackSession(track: track, writer: writer, clock: now, device: device)
        try test(session, events)
    }

    /// Changes the open capture and steps until it reopened: returns the reopened capture.
    private func reopen(_ session: TrackSession, clock: TestClock, at seconds: Double) throws -> ActiveCapture {
        clock.set(seconds)
        let old = try XCTUnwrap(session.capture)
        old.inbox.markFormatChanged()
        try session.step()
        XCTAssertNil(session.capture)
        XCTAssertNotNil(session.reopening)
        try session.step()
        let reopened = try XCTUnwrap(session.capture)
        XCTAssertFalse(reopened === old)
        return reopened
    }

    func testSuspensionReleasesMicrophoneAndCancelsReopen() throws {
        for changing in [false, true] {
            let clock = TestClock(0)
            let hal = FakeMicrophoneHAL()
            try withSession(.mic, clock: clock, device: { MicrophoneCapture(hal: hal) }) { session, events in
                try session.start()
                let inbox = try XCTUnwrap(session.capture?.inbox)
                pushAudio(inbox, frames: 4800)
                if changing {
                    inbox.markFormatChanged()
                    try session.step()
                    XCTAssertNotNil(session.reopening)
                }
                try session.suspendMicrophone()
                try session.suspendMicrophone()
                clock.set(15)
                try session.step()
                try session.writer.finish()
                XCTAssertNil(session.reopening)
                XCTAssertNil(session.capture)
                XCTAssertEqual(hal.count("start"), 1)
                XCTAssertEqual(hal.count("stop"), 1)
                XCTAssertEqual(hal.count("destroy"), 1)
                XCTAssertEqual(events.segments.first?["frames"] as? Int, 1600)
                XCTAssertFalse(events.warnings.contains("stalled"))
            }
        }
    }

    func testSystemReopenWithoutAudioOnlyWarnsStalled() throws {
        // Protocol v1: system audio delivers nothing while no app plays. A reopened system
        // track that stays silent past the reopen's five seconds warns `stalled` and goes on.
        let clock = TestClock(AVAudioTime.hostTime(forSeconds: 100))
        try withSession(.system, clock: clock, device: { FakeCapture(.system) { clock.now } }) { session, events in
            try session.start()
            let reopened = try reopen(session, clock: clock, at: 101)
            XCTAssertNil(reopened.recovery)
            clock.set(105.9)
            try session.step()
            clock.set(107)
            XCTAssertNoThrow(try session.step())
            XCTAssertEqual(events.warnings, ["device_changed", "stalled"])
            clock.set(120)
            XCTAssertNoThrow(try session.step())
            XCTAssertTrue(session.capture === reopened)
        }
    }

    func testMicrophoneReopenWithoutAudioEndsAtTheDeadline() throws {
        let clock = TestClock(AVAudioTime.hostTime(forSeconds: 100))
        try withSession(.mic, clock: clock, device: { FakeCapture(.mic) { clock.now } }) { session, events in
            try session.start()
            let reopened = try reopen(session, clock: clock, at: 101)
            XCTAssertNotNil(reopened.recovery)
            clock.set(105.9)
            XCTAssertNoThrow(try session.step())
            clock.set(106)
            XCTAssertThrowsError(try session.step()) {
                XCTAssertTrue($0.localizedDescription.contains("no audio arrived"))
            }
            XCTAssertEqual(events.warnings, ["device_changed"])
        }
    }

    func testFirstBatchThatArrivedInTimeCountsEvenWhenReadLate() throws {
        // Times relative to the real clock, which stamps each batch's arrival.
        let base = mach_continuous_time()
        let clock = TestClock(base - AVAudioTime.hostTime(forSeconds: 6))
        try withSession(.mic, clock: clock, device: { FakeCapture(.mic) { clock.now } }) { session, events in
            try session.start()
            // Reopened 4 s before now: the deadline is 1 s from now.
            clock.now = base - AVAudioTime.hostTime(forSeconds: 4)
            let old = try XCTUnwrap(session.capture)
            old.inbox.markFormatChanged()
            try session.step()
            try session.step()
            let reopened = try XCTUnwrap(session.capture)
            pushAudio(reopened.inbox)
            // The recorder gets to it only after the deadline.
            clock.now = base + AVAudioTime.hostTime(forSeconds: 2)
            XCTAssertNoThrow(try session.step())
            XCTAssertNil(reopened.recovery)
            XCTAssertEqual(events.warnings, ["device_changed"])
        }
    }

    func testFirstBatchThatArrivedLateEndsTheRecordingAndIsKept() throws {
        let base = mach_continuous_time()
        let clock = TestClock(base - AVAudioTime.hostTime(forSeconds: 12))
        try withSession(.mic, clock: clock, device: { FakeCapture(.mic) { clock.now } }) { session, events in
            try session.start()
            // Reopened 10 s ago: the deadline passed 5 s ago.
            clock.now = base - AVAudioTime.hostTime(forSeconds: 10)
            let old = try XCTUnwrap(session.capture)
            old.inbox.markFormatChanged()
            try session.step()
            try session.step()
            let reopened = try XCTUnwrap(session.capture)
            pushAudio(reopened.inbox, frames: 4_800)
            // The recorder's own clock still reads before the deadline: the arrival decides.
            clock.now = base - AVAudioTime.hostTime(forSeconds: 6)
            XCTAssertThrowsError(try session.step()) {
                XCTAssertTrue($0.localizedDescription.contains("no audio arrived"))
            }
            // The late audio itself is still written when the recording ends.
            session.stopCapture()
            try session.drainRemaining()
            try session.writer.finish()
            XCTAssertEqual(events.segments.count, 1)
        }
    }

    func testOpenThatTakesLongGetsItsGraceFromTheStart() throws {
        let clock = TestClock(AVAudioTime.hostTime(forSeconds: 100))
        try withSession(.mic, clock: clock, device: {
            let capture = FakeCapture(.mic) { clock.now }
            capture.failUntil = AVAudioTime.hostTime(forSeconds: 104.8)
            capture.advanceOnStart = { clock.now += AVAudioTime.hostTime(forSeconds: 0.7) }
            return capture
        }) { session, events in
            clock.set(104.8)
            try session.start()  // opens at once, at 104.8 + 0.7
            clock.set(100)
            session.capture?.inbox.markFormatChanged()
            try session.step()  // the reopen starts at 100; each new device fails until 104.8
            try session.step()  // .stalled: not open yet
            XCTAssertNil(session.capture)
            clock.set(104.8)
            try session.step()  // opens; IO starts at 105.5
            let reopened = try XCTUnwrap(session.capture)
            XCTAssertEqual(reopened.device.startedAt, AVAudioTime.hostTime(forSeconds: 105.5))
            clock.set(106.4)
            XCTAssertNoThrow(try session.step(), "one second from the start, not from the attempt")
            clock.set(106.5)
            XCTAssertThrowsError(try session.step())
            XCTAssertEqual(events.warnings, ["device_changed", "stalled"])
        }
    }

    func testReleaseFailureOnReopenEndsTheRecordingWithoutReopening() throws {
        let hal = FakeMicrophoneHAL()
        let clock = TestClock(0)
        var opened = 0
        try withSession(.mic, clock: clock, device: {
            opened += 1
            return MicrophoneCapture(hal: hal)
        }) { session, events in
            clock.now = hal.now()
            try session.start()
            let capture = try XCTUnwrap(session.capture)
            pushAudio(capture.inbox, frames: 4_800)
            hal.with {
                $0.stopStatus = OSStatus(kAudioHardwareUnspecifiedError)
                $0.destroyStatus = OSStatus(kAudioHardwareUnspecifiedError)
            }
            capture.inbox.markFormatChanged()
            XCTAssertThrowsError(try session.step()) { XCTAssertTrue($0 is CaptureReleaseFailed) }
            XCTAssertTrue(session.capture === capture, "kept for the final drain")
            XCTAssertNil(session.reopening)
            XCTAssertEqual(events.warnings, [])
            XCTAssertEqual(opened, 1)
            // As the recording ends: no second stop reaches Core Audio, and the audio is written.
            session.stopCapture()
            XCTAssertEqual(hal.count("stop"), 1)
            XCTAssertEqual(hal.count("destroy"), 1)
            try session.drainRemaining()
            try session.writer.finish()
            XCTAssertEqual(events.segments.count, 1)
            XCTAssertEqual(opened, 1)
        }
    }

    func testUnreadableDeviceListDoesNotSplitTheRecording() throws {
        let hal = FakeMicrophoneHAL()
        let clock = TestClock(0)
        try withSession(.mic, clock: clock, device: {
            MicrophoneCapture(hal: hal, requeryDelay: 0.01, requeryLimit: 50)
        }) { session, events in
            clock.now = hal.now()
            try session.start()
            let capture = try XCTUnwrap(session.capture)
            hal.settle()
            hal.with { $0.listFails = true }
            hal.fire(kAudioHardwarePropertyDevices)
            pushAudio(capture.inbox)
            try session.step()
            XCTAssertTrue(session.capture === capture)
            XCTAssertEqual(events.warnings, [])

            // Once the list reads again without the device, the track reopens.
            hal.with {
                $0.alive[FakeMicrophoneHAL.usbID] = nil
            }
            hal.fire(kAudioHardwarePropertyDevices)
            hal.with {
                $0.listFails = false
                $0.devices = [FakeMicrophoneHAL.device(FakeMicrophoneHAL.builtInID, "builtin", AudioTransport.builtIn)]
                $0.alive[FakeMicrophoneHAL.builtInID] = true
                $0.layouts[FakeMicrophoneHAL.builtInID] = .usable(FakeMicrophoneHAL.layout(48_000, streamID: 600))
            }
            XCTAssertTrue(waitUntil { capture.inbox.formatChanged })
            try session.step()
            XCTAssertEqual(events.warnings, ["device_changed"])
            try session.step()
            XCTAssertEqual((session.capture?.device as? MicrophoneCapture)?.choice?.device.uid, "builtin")
            session.stopCapture()
        }
    }

    // MARK: Round 3

    func testDeviceListUnreadableAtStartIsRetriedUntilReady() throws {
        let hal = FakeMicrophoneHAL()
        let clock = TestClock(0)
        var pauses = 0
        try withSession(.mic, clock: clock, device: { MicrophoneCapture(hal: hal) }) { session, _ in
            clock.now = hal.now()
            hal.with { $0.listSequence = [false, true] }  // fails once, then lists
            let started = try startTracks([session], shouldStop: { false }) {
                pauses += 1
                clock.now += AVAudioTime.hostTime(forSeconds: 0.1)
                return false
            }
            XCTAssertTrue(started, "the recorder emits ready")
            XCTAssertNotNil(session.capture)
            XCTAssertEqual(pauses, 1)
            XCTAssertEqual(hal.count("list"), 2)
            session.stopCapture()
        }
    }

    func testOnlyAnUnreadableDeviceListIsRetriedAtStart() throws {
        // A list that stays unreadable ends the start after five seconds.
        var hal = FakeMicrophoneHAL()
        let clock = TestClock(0)
        try withSession(.mic, clock: clock, device: { MicrophoneCapture(hal: hal) }) { session, _ in
            clock.now = hal.now()
            hal.with { $0.listFails = true }
            XCTAssertThrowsError(try session.start {
                clock.now += AVAudioTime.hostTime(forSeconds: 0.1)
                return false
            }) { XCTAssertEqual(($0 as? CaptureFormatUnavailable)?.kind, .deviceList) }
            // Every 100 ms for five seconds (the 50th step may land a tick short of the deadline).
            XCTAssertTrue((50...51).contains(hal.count("list")), "\(hal.count("list"))")
        }
        // A format not settled is not retried at start.
        hal = FakeMicrophoneHAL()
        hal.with { $0.layouts[FakeMicrophoneHAL.usbID] = .unavailable }
        try withSession(.mic, clock: clock, device: { MicrophoneCapture(hal: hal) }) { session, _ in
            XCTAssertThrowsError(try session.start { XCTFail("retried"); return false })
            XCTAssertEqual(hal.count("list"), 1)
        }
        // A stop requested while waiting ends the start without a capture.
        hal = FakeMicrophoneHAL()
        hal.with { $0.listFails = true }
        try withSession(.mic, clock: clock, device: { MicrophoneCapture(hal: hal) }) { session, _ in
            XCTAssertFalse(try session.start { true })
            XCTAssertNil(session.capture)
        }
    }

    func testMicrophoneReopenDeadlineRunsFromTheChangeAndBindsTheFirstAttempt() throws {
        let clock = TestClock(AVAudioTime.hostTime(forSeconds: 100))
        var opened = 0
        try withSession(.mic, clock: clock, device: {
            opened += 1
            let capture = FakeCapture(.mic) { clock.now }
            capture.advanceOnStop = { clock.now += AVAudioTime.hostTime(forSeconds: 2) }  // a slow stop
            return capture
        }) { session, events in
            try session.start()
            session.capture?.inbox.markFormatChanged()
            try session.step()  // noticed at 100; stopping takes until 102
            XCTAssertEqual(session.reopening?.deadline, AVAudioTime.hostTime(forSeconds: 105))
            // The next step comes only after the deadline: no attempt starts.
            clock.set(106)
            XCTAssertThrowsError(try session.step()) { XCTAssertTrue($0.localizedDescription.contains("within 5 seconds")) }
            XCTAssertEqual(opened, 1)
            XCTAssertEqual(events.warnings, ["device_changed"])
        }
    }

    func testSystemReopenKeepsProtocolV1Timing() throws {
        // System audio: the window starts after the old capture stopped, and a first attempt
        // made late still opens, as in protocol v1.
        let clock = TestClock(AVAudioTime.hostTime(forSeconds: 100))
        try withSession(.system, clock: clock, device: {
            let capture = FakeCapture(.system) { clock.now }
            capture.advanceOnStop = { clock.now += AVAudioTime.hostTime(forSeconds: 2) }
            return capture
        }) { session, events in
            try session.start()
            session.capture?.inbox.markFormatChanged()
            try session.step()
            XCTAssertEqual(session.reopening?.deadline, AVAudioTime.hostTime(forSeconds: 107))
            clock.set(108)
            XCTAssertNoThrow(try session.step())
            XCTAssertNotNil(session.capture)
            XCTAssertEqual(events.warnings, ["device_changed"])
        }
    }

    // MARK: Round 4: one deadline, checked at every entry

    func testGenerationDroppedAfterTheDeadlineIsNotFollowedByAnother() throws {
        // The reopen's attempt starts at 104.9, IO takes until 106, and the layout then turns
        // out changed: that generation is dropped, and no other starts after 105.
        let hal = FakeMicrophoneHAL()
        try withSession(.mic, clock: TestClock(0), now: { hal.now() }, device: { MicrophoneCapture(hal: hal) }) { session, events in
            try session.start()
            session.capture?.inbox.markFormatChanged()
            try session.step()  // noticed at 100: deadline 105
            XCTAssertEqual(session.reopening?.deadline, tick(105))
            hal.settle()  // the first capture's queued check must not take the layouts below
            hal.with {
                $0.clock = tick(104.9)
                $0.startSeconds = 1.1
                let old = HALInputLayout.Check.usable(FakeMicrophoneHAL.layout(48_000))
                $0.layoutSequence = [old, old, .usable(FakeMicrophoneHAL.layout(44_100))]
            }
            XCTAssertThrowsError(try session.step()) {
                XCTAssertTrue($0.localizedDescription.contains("within 5 seconds"), $0.localizedDescription)
            }
            XCTAssertEqual(hal.count("start"), 2, "the first recording, then the dropped generation only")
            XCTAssertEqual(hal.count("create"), 2)
            XCTAssertEqual(events.warnings, ["device_changed"])
        }
    }

    func testGenerationStartedBeforeTheDeadlineKeepsItsGrace() throws {
        let hal = FakeMicrophoneHAL()
        try withSession(.mic, clock: TestClock(0), now: { hal.now() }, device: { MicrophoneCapture(hal: hal) }) { session, _ in
            try session.start()
            session.capture?.inbox.markFormatChanged()
            try session.step()
            hal.with {
                $0.clock = tick(104.9)
                $0.startSeconds = 1.1
            }
            try session.step()  // starts at 104.9, IO runs from 106: kept
            let reopened = try XCTUnwrap(session.capture)
            XCTAssertEqual(reopened.device.startedAt, tick(106))
            hal.with { $0.clock = tick(106.9) }
            XCTAssertNoThrow(try session.step())
            hal.with { $0.clock = tick(107) }
            XCTAssertThrowsError(try session.step())
        }
    }

    func testReopenDeadlineStartsWhenTheChangeIsSeenAfterALongDrain() throws {
        // Draining takes six seconds (a segment is finalized), and the change arrives at its
        // end: the five seconds start when the flag is seen, so the reopen still runs.
        let clock = TestClock(tick(100))
        var opened = 0
        try withSession(.mic, clock: clock, rotate: "1", device: {
            opened += 1
            return FakeCapture(.mic) { clock.now }
        }) { session, events in
            try session.start()
            let capture = try XCTUnwrap(session.capture)
            for _ in 0..<3 { pushAudio(capture.inbox, frames: 24_000) }
            var drained = false
            events.onEvent = { event in
                // Only the drain before the flag is seen takes six seconds; finalizing the
                // file after it counts against the deadline like any other part of the reopen.
                guard event["event"] as? String == "segment", !drained else { return }
                drained = true
                clock.now += tick(6)
                capture.inbox.markFormatChanged()
            }
            try session.step()
            events.onEvent = nil
            XCTAssertEqual(session.reopening?.deadline, tick(111))
            XCTAssertNoThrow(try session.step())
            XCTAssertEqual(opened, 2)
            XCTAssertNotNil(session.capture)
        }
    }

    func testDeviceListRetryAtStartChecksTheDeadlineAfterEachPause() throws {
        // Fails at 100 and at 104.95; the pause ends at 105.05: no third attempt.
        var hal = FakeMicrophoneHAL()
        var clock = TestClock(tick(100))
        var pauses = [104.95, 105.05]
        try withSession(.mic, clock: clock, device: { MicrophoneCapture(hal: hal) }) { session, _ in
            hal.with { $0.listSequence = [false, false, true] }
            XCTAssertThrowsError(try session.start {
                clock.set(pauses.removeFirst())
                return false
            }) { XCTAssertEqual(($0 as? CaptureFormatUnavailable)?.kind, .deviceList) }
            XCTAssertEqual(hal.count("list"), 2)
            XCTAssertNil(session.capture)
        }
        // Within the five seconds the third attempt runs and the track opens.
        hal = FakeMicrophoneHAL()
        clock = TestClock(tick(100))
        pauses = [104.9, 104.95]
        try withSession(.mic, clock: clock, device: { MicrophoneCapture(hal: hal) }) { session, _ in
            hal.with { $0.listSequence = [false, false, true] }
            XCTAssertTrue(try session.start {
                clock.set(pauses.removeFirst())
                return false
            })
            XCTAssertEqual(hal.count("list"), 3)
            session.stopCapture()
        }
    }

    /// Use the same microphone preparation and startup as the recorder, on a fake HAL.
    private func withSystemAndMicrophone(
        _ hal: FakeMicrophoneHAL, pinnedUID: String? = nil, systemStartSeconds: Double = 0,
        _ test: (TrackSession, TrackSession, FakeCapture) throws -> Void
    ) throws {
        let clock = TestClock(0)
        let system = FakeCapture(.system) { hal.now() }
        system.advanceOnStart = {
            // Microphone IO must not run while system audio is still starting.
            XCTAssertEqual(hal.count("start"), 0, "microphone IO opened before system audio started")
            hal.advance(systemStartSeconds)
        }
        try withSession(.system, clock: clock, now: { hal.now() }, device: { system }) { systemSession, _ in
            try withSession(
                .mic, clock: clock, now: { hal.now() },
                device: { MicrophoneCapture(pinnedUID: pinnedUID, hal: hal) }
            ) { micSession, _ in
                try test(systemSession, micSession, system)
                micSession.stopCapture()
            }
        }
    }

    func testMicrophoneIsChosenBeforeSystemAudioStarts() throws {
        // `--source both`: the microphone's device-list retries (its choice, no IO) happen
        // before any IO starts; then system audio IO, then microphone IO.
        let hal = FakeMicrophoneHAL()
        try withSystemAndMicrophone(hal) { systemSession, micSession, system in
            hal.with { $0.listSequence = [false, true] }
            var pauses = 0
            XCTAssertTrue(try startTracks([micSession, systemSession], shouldStop: { false }) {
                pauses += 1
                XCTAssertEqual(system.starts, 0, "system audio not started while the microphone is chosen")
                XCTAssertEqual(hal.count("start"), 0, "no microphone IO while it is chosen")
                hal.advance(0.1)
                return false
            })
            XCTAssertEqual(pauses, 1)
            XCTAssertEqual(system.starts, 1)
            XCTAssertEqual(hal.count("start"), 1)
            XCTAssertEqual(hal.count("list"), 2, "only the two attempts before system IO")
        }
        // A choice that fails ends the start before any IO opened.
        let refusing = FakeMicrophoneHAL()
        try withSystemAndMicrophone(refusing, pinnedUID: MicrophoneSelection.privateDeviceUIDPrefix + "x") { systemSession, micSession, system in
            XCTAssertThrowsError(try startTracks([systemSession, micSession], shouldStop: { false }) { false })
            XCTAssertEqual(system.starts, 0)
            XCTAssertEqual(refusing.count("create"), 0)
        }
    }

    func testSlowSystemStartLeavesNoMicrophoneAudioUnread() throws {
        // System audio takes 30 s to start (a permission dialog, say): microphone IO starts
        // only after it, so no microphone audio piles up unread meanwhile.
        let hal = FakeMicrophoneHAL(clock: tick(100))
        try withSystemAndMicrophone(hal, systemStartSeconds: 30) { systemSession, micSession, system in
            XCTAssertTrue(try startTracks([micSession, systemSession], shouldStop: { false }) { false })
            XCTAssertEqual(system.starts, 1)
            XCTAssertEqual(system.startedAt, tick(130))
            let mic = try XCTUnwrap(micSession.capture)
            XCTAssertEqual(mic.device.startedAt, tick(130), "microphone IO started after system audio, not before")
            XCTAssertNil(mic.inbox.pop(clock: CaptureClock()), "nothing waited in the microphone ring")
        }
    }

    private final class StartupControl: RecordingControl {
        var authorized = false
        var cancelled = false

        func authorizeMicrophone() -> Bool {
            authorized = true
            return true
        }

        func shouldStop(waitMilliseconds: Int32) -> Bool {
            XCTAssertNotEqual(waitMilliseconds, 100, "unexpected device list retry")
            return cancelled || waitMilliseconds != 0  // stop at the first recording loop tick
        }
    }

    /// Run the recorder through its normal ready and shutdown paths, using only fake inputs.
    private func withRecorder(
        _ hal: FakeMicrophoneHAL,
        _ test: (Recorder, StartupControl, FakeCapture, Events) throws -> Void
    ) throws {
        let directory = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: false)
        defer { try? FileManager.default.removeItem(at: directory) }
        let options = try RecordOptions(["--source", "both", "--out-dir", directory.path])
        let system = FakeCapture(.system, clock: hal.now)
        let control = StartupControl()
        let events = Events()
        system.advanceOnStart = {
            XCTAssertTrue(control.authorized)
            XCTAssertEqual(hal.count("list"), 1)
            XCTAssertEqual(hal.count("layout"), 1)
            XCTAssertEqual(hal.count("create"), 0)
            XCTAssertEqual(hal.count("start"), 0)
        }
        system.onStart = { pushAudio($0, channels: 2, frames: 9_600) }
        let recorder = Recorder(options: options, control: control, emit: { events.all.append($0) }) { track in
            switch track {
            case .mic: MicrophoneCapture(hal: hal)
            case .system: system
            }
        }
        try test(recorder, control, system, events)
    }

    func testSuspendedStartupDoesNotAuthorizeOrSelectMicrophone() throws {
        let directory = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: false)
        defer { try? FileManager.default.removeItem(at: directory) }
        let options = try RecordOptions(["--mic-suspended", "--source", "both", "--out-dir", directory.path])
        let control = StartupControl()
        let system = FakeCapture(.system, clock: { mach_continuous_time() })
        var states: [String] = []
        let recorder = Recorder(options: options, control: control, emit: {
            if let state = $0["state"] as? String { states.append(state) }
        }) { track in
            XCTAssertEqual(track, .system)
            return system
        }
        try recorder.run()
        XCTAssertEqual(system.starts, 1)
        XCTAssertEqual(system.stops, 1)
        XCTAssertFalse(control.authorized)
        XCTAssertEqual(states, ["suspended"])
    }

    func testStartupDoesNotListAgainAfterSystemStarts() throws {
        let hal = FakeMicrophoneHAL()
        try withRecorder(hal) { recorder, _, system, events in
            hal.with { $0.listSequence = [true, false] }
            try recorder.run()
            XCTAssertEqual(hal.count("list"), 1)
            XCTAssertEqual(hal.count("start"), 1)
            XCTAssertEqual(hal.count("stop"), 1)
            XCTAssertEqual(system.stops, 1)
            XCTAssertEqual(events.all.compactMap { $0["event"] as? String }, ["ready", "mic_state", "segment", "stopped"])
            XCTAssertEqual(events.segments.first?["frames"] as? Int, 3_200)
        }
    }

    private let forbidden: [UInt32?] = [
        AudioTransport.continuityCaptureWireless, AudioTransport.continuityCaptureWired,
        AudioTransport.continuityCapture, AudioTransport.aggregate, AudioTransport.autoAggregate,
        nil, 0, AudioTransport.fourCC("zzzz"),
    ]

    func testForbiddenTransportNeverStartsFromSelectionOrReopen() throws {
        for transport in forbidden {
            let hal = FakeMicrophoneHAL()
            let candidate = AudioInputCandidate(
                uid: "usb", name: "Input", transport: transport, inputChannels: 1, isDefault: true
            )
            hal.with { $0.devices = [.init(id: FakeMicrophoneHAL.usbID, candidate: candidate, isHidden: false)] }
            for pin in [nil, "usb"] as [String?] {
                let mic = MicrophoneCapture(pinnedUID: pin, hal: hal)
                XCTAssertThrowsError(try mic.prepareForStart())
                XCTAssertThrowsError(try mic.start())
                XCTAssertTrue(inputDeviceReport([candidate], pinnedUID: pin)["mic"] is NSNull)
            }
            try withRecorder(hal) { recorder, _, system, events in
                XCTAssertThrowsError(try recorder.run())
                XCTAssertEqual(system.starts, 0)
                XCTAssertEqual(events.all.compactMap { $0["event"] as? String }, ["mic_state"])
                XCTAssertEqual(events.all.first?["state"] as? String, "failed")
            }
            XCTAssertEqual(hal.count("start"), 0, AudioTransport.describe(transport))
        }
    }

    func testFallbackAndReopenNeverStartTheForbiddenDefault() throws {
        for transport in forbidden {
            let hal = FakeMicrophoneHAL()
            let local = FakeMicrophoneHAL.builtInID
            let candidate = AudioInputCandidate(
                uid: "usb", name: "Input", transport: transport, inputChannels: 1, isDefault: true
            )
            hal.with {
                $0.devices = [
                    .init(id: FakeMicrophoneHAL.usbID, candidate: candidate, isHidden: false),
                    FakeMicrophoneHAL.device(local, "local", AudioTransport.builtIn),
                ]
                $0.alive[local] = true
                $0.layouts[local] = .usable(FakeMicrophoneHAL.layout(48_000))
            }
            let clock = TestClock(hal.now())
            try withSession(.mic, clock: clock, device: { MicrophoneCapture(hal: hal) }) { session, _ in
                try session.start()
                _ = try reopen(session, clock: clock, at: 101)
                session.stopCapture()
                XCTAssertEqual(hal.with { $0.startedIDs }, [local, local], AudioTransport.describe(transport))
            }
        }
    }

    func testChangedPreparedDeviceAbortsWithoutReadyAndFinalizesSystemAudio() throws {
        let base = FakeMicrophoneHAL.device(FakeMicrophoneHAL.usbID, "usb", AudioTransport.usb).candidate
        var replaced = base
        replaced.uid = "replacement"
        var changedChannels = base
        changedChannels.inputChannels = 2
        var changes: [AudioInputCandidate?] = [nil, replaced, changedChannels]
        for transport in forbidden + [AudioTransport.thunderbolt] {
            var changed = base
            changed.transport = transport
            changes.append(changed)
        }
        for changed in changes {
            let hal = FakeMicrophoneHAL()
            try withRecorder(hal) { recorder, _, system, events in
                hal.with { $0.candidateSequence = [changed] }
                XCTAssertThrowsError(try recorder.run()) { XCTAssertTrue($0 is CaptureFormatUnavailable) }
                XCTAssertEqual(hal.count("list"), 1)
                XCTAssertEqual(hal.count("start"), 0)
                XCTAssertEqual(hal.count("destroy"), 1)
                XCTAssertTrue(hal.with { $0.listeners.isEmpty })
                XCTAssertEqual(system.stops, 1)
                XCTAssertEqual(events.all.compactMap { $0["event"] as? String }, ["mic_state", "segment"])
                XCTAssertEqual(events.all.first?["state"] as? String, "failed")
                XCTAssertEqual(events.segments.first?["track"] as? String, "system")
                XCTAssertEqual(events.segments.first?["frames"] as? Int, 3_200)
            }
        }
    }

    func testLayoutChangeBeforeOrAfterStartNeverReselectsOrEmitsReady() throws {
        let old = HALInputLayout.Check.usable(FakeMicrophoneHAL.layout(48_000))
        let changed = HALInputLayout.Check.usable(FakeMicrophoneHAL.layout(48_000, streamID: 501))
        for afterStart in [false, true] {
            let hal = FakeMicrophoneHAL()
            try withRecorder(hal) { recorder, _, system, events in
                hal.with { $0.layoutSequence = afterStart ? [old, old, changed] : [old, changed] }
                XCTAssertThrowsError(try recorder.run()) { XCTAssertTrue($0 is CaptureFormatUnavailable) }
                XCTAssertEqual(hal.count("list"), 1)
                XCTAssertEqual(hal.count("start"), afterStart ? 1 : 0)
                XCTAssertEqual(hal.count("stop"), afterStart ? 1 : 0)
                XCTAssertEqual(hal.count("destroy"), 1)
                XCTAssertTrue(hal.with { $0.listeners.isEmpty })
                XCTAssertEqual(system.stops, 1)
                XCTAssertEqual(events.all.compactMap { $0["event"] as? String }, ["mic_state", "segment"])
                XCTAssertEqual(events.all.first?["state"] as? String, "failed")
                XCTAssertEqual(events.segments.first?["track"] as? String, "system")
            }
        }
    }

    func testStopDuringSystemStartCancelsPreparedMicrophone() throws {
        let hal = FakeMicrophoneHAL()
        try withRecorder(hal) { recorder, control, system, events in
            system.onStart = { _ in control.cancelled = true }
            try recorder.run()
            XCTAssertEqual(hal.count("create"), 0)
            XCTAssertEqual(hal.count("start"), 0)
            XCTAssertEqual(system.stops, 1)
            XCTAssertEqual(events.all.compactMap { $0["event"] as? String }, ["stopped"])
        }
    }

    func testStalledIsJudgedAfterTheDrain() throws {
        // Writing the last batches takes six seconds; audio would resume before the next round.
        // As in protocol v1 the five seconds are measured after the drain: `stalled` is emitted.
        let base = mach_continuous_time()
        let clock = TestClock(base)
        try withSession(.system, clock: clock, rotate: "1", device: { FakeCapture(.system) { clock.now } }) { session, events in
            try session.start()
            let inbox = try XCTUnwrap(session.capture?.inbox)
            let host = mach_absolute_time()
            for index in 0..<3 {
                pushAudio(inbox, channels: 2, frames: 24_000, hostTime: host + AVAudioTime.hostTime(forSeconds: Double(index) * 0.5))
            }
            var slow = true
            events.onEvent = { event in
                guard slow, event["event"] as? String == "segment" else { return }
                slow = false
                clock.now += AVAudioTime.hostTime(forSeconds: 6)
            }
            try session.step()
            XCTAssertEqual(events.warnings, ["stalled"])
        }
    }
}
