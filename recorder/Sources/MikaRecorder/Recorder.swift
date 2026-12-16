import AVFoundation
import Darwin
import Foundation
import RecorderSupport

protocol RecordingControl {
    func shouldStop(waitMilliseconds: Int32) throws -> Bool
    func authorizeMicrophone() throws -> Bool
    func takeSuspensions() -> [String?]
}

extension RecordingControl {
    func takeSuspensions() -> [String?] { [] }
}

final class StopControl: RecordingControl, @unchecked Sendable {
    private let lock = NSLock()
    private var micAuthorized: Bool?
    private var input = ControlInput()

    func takeSuspensions() -> [String?] { input.takeSuspensions() }

    init() {
        Thread.detachNewThread {
            let status = mika_wait_for_stop_signal()
            if status != 0 {
                diagnostic("Could not wait for recorder stop signals: \(String(cString: strerror(status))).")
                mika_request_stop()
            }
        }
    }

    private func latchStop() -> Bool {
        mika_request_stop()
        return true
    }

    // Only the recorder thread consumes stdin. EOF retains its original stop semantics.
    func shouldStop(waitMilliseconds: Int32 = 0) throws -> Bool {
        if mika_stop_requested() { return true }
        var descriptor = pollfd(fd: STDIN_FILENO, events: Int16(POLLIN), revents: 0)
        if poll(&descriptor, 1, waitMilliseconds) < 0 {
            if errno == EINTR { return mika_stop_requested() }
            throw RecorderError("Could not monitor standard input: \(String(cString: strerror(errno)))")
        }
        if descriptor.revents & Int16(POLLHUP | POLLNVAL) != 0 {
            return latchStop()
        }
        if descriptor.revents & Int16(POLLIN | POLLERR) != 0 {
            var bytes = [UInt8](repeating: 0, count: 4096)
            let count = read(STDIN_FILENO, &bytes, bytes.count)
            if count == 0 || (count < 0 && errno == EBADF) {
                return latchStop()
            }
            if count > 0, input.consume(bytes.prefix(count)) { return latchStop() }
            if count < 0 && errno != EINTR && errno != EAGAIN {
                throw RecorderError("Could not read standard input: \(String(cString: strerror(errno)))")
            }
        }
        return mika_stop_requested()
    }

    func authorizeMicrophone() throws -> Bool {
        if try shouldStop() { return false }
        switch AVCaptureDevice.authorizationStatus(for: .audio) {
        case .authorized:
            return true
        case .notDetermined:
            AVCaptureDevice.requestAccess(for: .audio) { [weak self] granted in
                guard let self else { return }
                self.lock.withLock { self.micAuthorized = granted }
            }
            // Allow termination or EOF while the user is responding to the prompt.
            while try !shouldStop(waitMilliseconds: 20) {
                if let authorized = lock.withLock({ micAuthorized }) {
                    if authorized { return true }
                    break
                }
            }
        default:
            break
        }
        if try shouldStop() { return false }
        throw RecorderError("Microphone access was denied or restricted in System Settings.")
    }
}

struct CaptureWatchdog {
    private var lastBatch: UInt64
    private var warned = false

    init(now: UInt64 = mach_continuous_time()) {
        lastBatch = now
    }

    mutating func received(at time: UInt64) {
        lastBatch = time
        warned = false
    }

    mutating func stalled(at time: UInt64) -> Bool {
        guard !warned, time >= lastBatch,
              AVAudioTime.seconds(forHostTime: time - lastBatch) >= 5
        else { return false }
        warned = true
        return true
    }
}

/// Reopening one track after its capture changed. The reopen has one deadline, five
/// seconds after the change that started it, which lasts until the reopened capture
/// delivers its first batch: retries after a failure that may clear
/// (`CaptureFormatUnavailable`), and a reopened capture that stops again (an abnormal stop,
/// another change) before any audio arrived, all share it instead of starting over. Past
/// the deadline the reopen fails with the last reason.
struct CaptureReopen {
    enum Result {
        case waiting, stalled, reopened
    }

    static let window = 5.0
    /// The least time a capture that has just started gets for its first batch, when it
    /// started close to the deadline. It counts from when its IO actually started.
    static let firstBatchGrace = 1.0

    let deadline: UInt64
    /// Whether the deadline also holds before the first attempt (the microphone): an attempt
    /// never starts after it. System audio keeps protocol v1, where only a failed attempt
    /// counts against it.
    let checksDeadlineBeforeOpening: Bool
    private var nextAttempt: UInt64
    private var failure: (any Error)?
    private var openedAt: UInt64?

    /// `now` is when the change was noticed, before the old capture was stopped and its
    /// files finalized.
    init(now: UInt64 = mach_continuous_time(), checksDeadlineBeforeOpening: Bool = false) {
        deadline = now + AVAudioTime.hostTime(forSeconds: Self.window)
        nextAttempt = now
        self.checksDeadlineBeforeOpening = checksDeadlineBeforeOpening
    }

    /// The one deadline check. Every attempt enters through it (`poll`), and so does every
    /// capture generation an attempt builds (`DeviceCapture.start(checkDeadline:)`) and every
    /// device-list retry when recording starts (`TrackSession.prepareForStart`): none starts after the
    /// deadline. A capture that started before it and was kept still gets its first-batch
    /// grace (`expiredBeforeAudio`).
    func checkDeadline(at time: UInt64) throws {
        if time >= deadline, failure != nil || checksDeadlineBeforeOpening {
            throw failure ?? RecorderError("The input could not be reopened within 5 seconds of the change.")
        }
    }

    /// A failure that may clear, to report when the deadline passes.
    mutating func failed(_ error: any Error) {
        failure = error
    }

    /// Opens when an attempt is due. `open` gets the deadline check for the generations it
    /// builds, and returns when the reopened capture's IO started (`DeviceCapture.startedAt`),
    /// so however long an attempt that began in time took, the first batch's grace counts
    /// from then.
    mutating func poll(clock: @escaping () -> UInt64, open: (_ checkDeadline: () throws -> Void) throws -> UInt64) throws -> Result {
        let time = clock()
        try checkDeadline(at: time)
        guard time >= nextAttempt else { return .waiting }
        let gate = self
        do {
            openedAt = try open { try gate.checkDeadline(at: clock()) }
            return .reopened
        } catch let error as CaptureFormatUnavailable {
            let firstFailure = failure == nil
            failure = error
            nextAttempt = time + AVAudioTime.hostTime(forSeconds: 0.1)
            return firstFailure ? .stalled : .waiting
        }
    }

    /// `poll` at a fixed time, for an `open` that builds one generation.
    mutating func poll(at time: UInt64, open: () throws -> UInt64) throws -> Result {
        try poll(clock: { time }) { _ in try open() }
    }

    /// The reopened capture changed again before delivering any audio: reopen again, within
    /// the same deadline.
    mutating func stoppedBeforeAudio(at time: UInt64) {
        failure = RecorderError("The input stopped again before delivering any audio.")
        nextAttempt = time
        openedAt = nil
    }

    /// Whether a reopened capture's first batch is too late at `time`: either the time it
    /// arrived, or now when none has arrived yet.
    func expiredBeforeAudio(at time: UInt64) -> Bool {
        guard let openedAt else { return false }
        return time >= max(deadline, openedAt + AVAudioTime.hostTime(forSeconds: Self.firstBatchGrace))
    }
}

/// One open capture generation of a track.
final class ActiveCapture {
    let device: any DeviceCapture
    let inbox: AudioInbox
    let converter: PCMConverter
    var watchdog: CaptureWatchdog
    var reportedDrops: UInt64 = 0
    var failed = false
    /// The reopen this microphone capture came from, until its first batch arrives.
    var recovery: CaptureReopen?

    init(device: any DeviceCapture, inbox: AudioInbox, converter: PCMConverter, now: UInt64) {
        self.device = device
        self.inbox = inbox
        self.converter = converter
        watchdog = CaptureWatchdog(now: now)
    }

    /// Starts the device and a converter for it. When either fails the device is stopped
    /// again; a device Core Audio did not confirm stopped throws that instead, so it is
    /// never retried.
    static func open(
        _ device: any DeviceCapture, writer: TrackWriter, checkDeadline: () throws -> Void = {}, now: () -> UInt64
    ) throws -> ActiveCapture {
        do {
            let inbox = try device.start(checkDeadline: checkDeadline)
            let converter = try PCMConverter(rate: inbox.rate, writer: writer)
            return ActiveCapture(device: device, inbox: inbox, converter: converter, now: now())
        } catch {
            try device.stop()
            throw error
        }
    }
}

/// One track while recording from devices: its open capture, or the reopen under way after
/// its configuration changed. The recorder steps each track in turn.
final class TrackSession {
    let track: Track
    let writer: TrackWriter
    private let clock: () -> UInt64
    private let makeDevice: () -> any DeviceCapture
    private let opened: (ActiveCapture) throws -> Void
    private(set) var capture: ActiveCapture?
    private(set) var reopening: CaptureReopen?

    init(
        track: Track, writer: TrackWriter, clock: @escaping () -> UInt64 = { mach_continuous_time() },
        device: @escaping () -> any DeviceCapture, opened: @escaping (ActiveCapture) throws -> Void = { _ in }
    ) {
        self.track = track
        self.writer = writer
        self.clock = clock
        makeDevice = device
        self.opened = opened
    }

    /// Preparation performs no IO. Only a failed device list or unresolved pin can wait.
    /// A stop while waiting cancels startup before any track has started.
    func prepareForStart(pause: () throws -> Bool) throws -> (any DeviceCapture)? {
        let device = makeDevice()
        guard track == .mic else { return device }
        var gate = CaptureReopen(now: clock(), checksDeadlineBeforeOpening: true)
        while true {
            try gate.checkDeadline(at: clock())
            do {
                try device.prepareForStart()
                return device
            } catch let error as CaptureFormatUnavailable where error.kind == .deviceList {
                gate.failed(error)
                if try pause() { return nil }
            }
        }
    }

    func start(_ device: any DeviceCapture) throws {
        let capture = try ActiveCapture.open(device, writer: writer, now: clock)
        self.capture = capture
        try opened(capture)
    }

    func step() throws {
        if var reopen = reopening {
            let result: CaptureReopen.Result
            do {
                result = try reopen.poll(clock: clock) { checkDeadline in
                    let capture = try ActiveCapture.open(
                        makeDevice(), writer: writer, checkDeadline: checkDeadline, now: clock
                    )
                    self.capture = capture
                    return capture.device.startedAt
                }
            } catch {
                throw RecorderError("Could not reopen \(track.rawValue) capture: \(error.localizedDescription)")
            }
            if result == .reopened {
                reopening = nil
                // Only the microphone keeps the reopen's deadline until its first batch.
                // System audio legitimately delivers nothing while no app plays, so it
                // stays on the watchdog's `stalled` warning as in protocol v1.
                if track == .mic { capture?.recovery = reopen }
                if let capture { try opened(capture) }
            } else {
                reopening = reopen
            }
            if result == .stalled {
                try writer.warn("stalled", "Waiting up to 5 seconds for the audio input format to return.")
            }
            return
        }
        guard let capture else { return }
        if (capture.device as? SystemCapture)?.takeExclusionWarning() == true {
            try writer.warn("exclusion_update_failed", "System audio exclusions may be incomplete.")
        }
        try drain(capture)
        // Read after the drain, as in protocol v1: writing the last batches may take long.
        let now = clock()
        if capture.inbox.formatChanged {
            // The reopen's five seconds start when the flag is seen, after the drain above
            // (which may take long), and include stopping the old capture and its files.
            try restart(capture, noticedAt: now)
        } else if let recovery = capture.recovery, recovery.expiredBeforeAudio(at: now),
                  !capture.inbox.hasPending
        {
            // A batch that arrived meanwhile is judged by its own arrival on the next step.
            throw noAudioAfterReopen()
        } else if capture.watchdog.stalled(at: now) {
            try writer.warn("stalled", "No audio batches have arrived for 5 seconds.")
        }
    }

    /// Acknowledge suspension only once the IOProc is released and the last
    /// buffered samples have been converted. Cancel even a pending reopen.
    func suspendMicrophone() throws {
        precondition(track == .mic)
        reopening = nil
        try capture?.device.stop()
        try drainRemaining()
        capture = nil
    }

    /// Stops the capture as the recording ends. A capture Core Audio did not confirm stopped
    /// was already reported on stderr and keeps its ring; the helper is exiting anyway.
    func stopCapture() {
        try? capture?.device.stop()
    }

    /// Drains and flushes what the capture still holds as the recording ends, unless it
    /// failed while converting. The reopen's deadline no longer matters then.
    func drainRemaining() throws {
        guard let capture, !capture.failed else { return }
        capture.recovery = nil
        try drain(capture)
        try capture.converter.finish()
    }

    private func noAudioAfterReopen() -> RecorderError {
        RecorderError(
            "Could not reopen \(track.rawValue) capture: no audio arrived from the reopened input within 5 seconds."
        )
    }

    private func restart(_ capture: ActiveCapture, noticedAt: UInt64) throws {
        // A capture Core Audio did not confirm stopped throws here and is never reopened: it
        // stays this track's capture, so the recorder drains and finalizes it as it ends.
        try capture.device.stop()
        try drain(capture)
        try capture.converter.finish()
        try writer.interrupt()
        self.capture = nil
        try writer.warn("device_changed", "Capture configuration changed. Reopening the audio input.")
        if var pending = capture.recovery {
            // Stopped again before any audio arrived: keep the deadline of the first change.
            pending.stoppedBeforeAudio(at: noticedAt)
            reopening = pending
        } else if track == .mic {
            // The five seconds run from when the change was noticed, not from after the old
            // capture stopped and its files were finalized, and bind the first attempt too.
            reopening = CaptureReopen(now: noticedAt, checksDeadlineBeforeOpening: true)
        } else {
            reopening = CaptureReopen(now: clock())
        }
    }

    private func drain(_ capture: ActiveCapture) throws {
        let clock = CaptureClock()
        for _ in 0..<capture.inbox.capacity {
            guard let batch = capture.inbox.pop(clock: clock) else { break }
            capture.watchdog.received(at: batch.arrivalTime)
            try write(batch, capture)
        }
        let dropped = capture.inbox.droppedFrames
        if dropped != capture.reportedDrops {
            let count = dropped - capture.reportedDrops
            capture.reportedDrops = dropped
            try writer.warn("overrun", "Capture buffer overran and dropped \(count) input frames.")
        }
    }

    private func write(_ batch: AudioBatch, _ capture: ActiveCapture) throws {
        // The first batch ends the reopen if it arrived in time. Its arrival counts, not
        // when the recorder got to it; a late one is kept, and the recording then ends.
        var late = false
        if let recovery = capture.recovery {
            capture.recovery = nil
            late = recovery.expiredBeforeAudio(at: batch.arrivalTime)
        }
        do {
            try capture.converter.append(batch)
        } catch {
            capture.failed = true
            throw error
        }
        if late { throw noAudioAfterReopen() }
    }
}

/// Prepare before any IO. System audio starts first so a permission prompt cannot
/// leave the microphone running. Starting the prepared microphone never selects again.
func startTracks(
    _ sessions: [TrackSession], shouldStop: () throws -> Bool,
    onMicFailure: () throws -> Void = {}, pause: () throws -> Bool
) throws -> Bool {
    var opening: Track?
    do {
        var prepared: [(TrackSession, any DeviceCapture)] = []
        let ioOrder = sessions.filter { $0.track == .system } + sessions.filter { $0.track == .mic }
        for session in ioOrder {
            if try shouldStop() { return false }
            opening = session.track
            guard let device = try session.prepareForStart(pause: pause) else { return false }
            prepared.append((session, device))
        }
        for (session, device) in prepared {
            if try shouldStop() { return false }
            opening = session.track
            try session.start(device)
        }
        opening = nil
        return try !shouldStop()
    } catch {
        if try shouldStop() { return false }
        if opening == .mic { try onMicFailure() }
        throw error
    }
}

/// Keep fractional frames across ticks. Both tracks use the same continuous
/// host clock and the same mapping to Unix time as the HAL callback batches.
struct MicSilence {
    private let anchor: CaptureClock
    private let start: Double
    private var written = 0

    init(clock: CaptureClock, nextSample: Double?) {
        anchor = clock
        if let nextSample, abs(nextSample - clock.wallTime) < 0.5 {
            start = nextSample
        } else {
            start = clock.wallTime
        }
    }

    mutating func fill(until now: UInt64, writer: TrackWriter) throws {
        guard now >= anchor.continuousTime else { return }
        let elapsed = AVAudioTime.seconds(forHostTime: now - anchor.continuousTime)
        let due = Int((elapsed + (anchor.wallTime - start)) * Double(sampleRate))
        while written < due {
            let count = min(due - written, 1600)
            try writer.append(
                [Int16](repeating: 0, count: count),
                startedAt: start + Double(written) / Double(sampleRate)
            )
            written += count
        }
    }
}

final class Recorder {
    private let options: RecordOptions
    private let emit: ([String: Any]) throws -> Void
    private let tracks: [Track]
    private let control: any RecordingControl
    private let writers: [Track: TrackWriter]
    private var sessions: [Track: TrackSession] = [:]
    private var readySent = false
    private var suspended: Bool
    private var silence: MicSilence?
    private var micNotice = MicrophoneNotice()

    convenience init(options: RecordOptions, output: EventOutput) {
        self.init(options: options, control: StopControl(), emit: output.emit) { track in
            switch track {
            case .mic: MicrophoneCapture(pinnedUID: options.micDevice)
            case .system: SystemCapture(exclusions: options.exclusions)
            }
        }
    }

    init(
        options: RecordOptions, control: any RecordingControl, emit: @escaping ([String: Any]) throws -> Void,
        device: @escaping (Track) -> any DeviceCapture
    ) {
        self.options = options
        suspended = options.micSuspended
        self.control = control
        self.emit = emit
        tracks = options.source.tracks
        writers = Dictionary(uniqueKeysWithValues: tracks.map {
            ($0, TrackWriter($0, options: options, event: emit))
        })
        for (track, writer) in writers {
            sessions[track] = TrackSession(
                track: track, writer: writer, device: { device(track) },
                opened: { [unowned self] in try announce($0) }
            )
        }
    }

    func run() throws {
        var failure: (any Error)?
        do {
            if let synthetic = options.synthetic {
                try ready()
                try runSynthetic(synthetic)
            } else if try startDevices() {
                try ready()
                try runDevices()
            }
        } catch {
            failure = error
        }

        for track in tracks {
            sessions[track]?.stopCapture()
        }
        for track in tracks {
            do {
                try sessions[track]?.drainRemaining()
            } catch {
                failure = failure ?? error
            }
            do {
                try writers[track]?.finish()
            } catch {
                failure = failure ?? error
            }
        }

        if let failure { throw failure }
        try emit(["event": "stopped"])
    }

    private func ready() throws {
        try emit([
            "event": "ready", "version": version,
            "tracks": tracks.map(\.rawValue), "synthetic": options.synthetic != nil,
        ])
        readySent = true
        if writers[.mic] != nil {
            try emitMicState(suspended ? "suspended" : "active")
        }
        try emitMicrophoneWarning()
    }

    private func emitMicState(_ state: String, request: String? = nil) throws {
        try emit([
            "event": "mic_state", "v": 1, "state": state,
            "request_id": request.map { $0 as Any } ?? NSNull(),
        ])
    }

    private func handleCommands() throws {
        for request in control.takeSuspensions() {
            guard options.source == .both, let writer = writers[.mic] else {
                try emitMicState("failed", request: request)
                continue
            }
            if !suspended {
                do {
                    try sessions[.mic]?.suspendMicrophone()
                } catch {
                    try emitMicState("failed", request: request)
                    throw error
                }
                suspended = true
                silence = MicSilence(clock: CaptureClock(), nextSample: writer.nextSampleTime)
            }
            try emitMicState("suspended", request: request)
        }
    }

    private func runSynthetic(_ synthetic: Synthetic) throws {
        if try control.shouldStop(waitMilliseconds: 0) { return }
        let wallStart = Date().timeIntervalSince1970
        let start = DispatchTime.now().uptimeNanoseconds
        let maximum = options.duration.map { Int($0 * Double(sampleRate)) } ?? Int.max
        let step = 2 * Double.pi * options.frequency / Double(sampleRate)
        var generated = 0

        repeat {
            let stop = try control.shouldStop(waitMilliseconds: 10)
            if !stop { try handleCommands() }
            let elapsed = Double(DispatchTime.now().uptimeNanoseconds - start) / 1e9
            let due = min(maximum, Int(elapsed * Double(sampleRate)))
            while generated < due {
                let count = min(due - generated, 1_600)
                let samples: [Int16]
                switch synthetic {
                case .sine:
                    samples = (generated..<(generated + count)).map { Int16(sin(Double($0) * step) * 16_000) }
                case .silence:
                    samples = [Int16](repeating: 0, count: count)
                }
                let timestamp = wallStart + Double(generated) / Double(sampleRate)
                for track in tracks {
                    let pcm = track == .mic && suspended ? [Int16](repeating: 0, count: count) : samples
                    try writers[track]?.append(pcm, startedAt: timestamp)
                }
                generated += count
            }
            if stop || mika_stop_requested() || generated == maximum { break }
        } while true
    }

    private func startDevices() throws -> Bool {
        if try control.shouldStop(waitMilliseconds: 0) { return false }
        if writers[.mic] != nil && !suspended {
            do {
                guard try control.authorizeMicrophone() else { return false }
            } catch {
                try emitMicState("failed")
                throw error
            }
        }
        let starting = tracks.filter { !suspended || $0 != .mic }
        let started = try startTracks(
            starting.compactMap { sessions[$0] },
            shouldStop: { try control.shouldStop(waitMilliseconds: 0) },
            onMicFailure: { try emitMicState("failed") },
            pause: { try control.shouldStop(waitMilliseconds: 100) }
        )
        if started && suspended {
            silence = MicSilence(clock: CaptureClock(), nextSample: nil)
        }
        return started
    }

    private func announce(_ capture: ActiveCapture) throws {
        guard let choice = (capture.device as? MicrophoneCapture)?.choice else { return }
        let device = choice.device
        diagnostic(
            "Microphone: \"\(device.name)\" [\(AudioTransport.describe(device.transport))], " +
                "\(device.inputChannels.map(String.init) ?? "unknown") channel(s), \(choice.reasonCode)."
        )
        micNotice.opened(choice)
        try emitMicrophoneWarning()
    }

    /// The `mic_fallback` warning goes out after `ready`, once per change of microphone.
    private func emitMicrophoneWarning() throws {
        guard readySent, let message = micNotice.take() else { return }
        try writers[.mic]?.warn("mic_fallback", message)
    }

    private func runDevices() throws {
        let start = DispatchTime.now().uptimeNanoseconds
        while true {
            let stop = try control.shouldStop(waitMilliseconds: 10)
            if !stop { try handleCommands() }
            if let writer = writers[.mic] {
                try silence?.fill(until: mach_continuous_time(), writer: writer)
            }
            if stop { return }
            for track in tracks where track != .mic || !suspended {
                if mika_stop_requested() { return }
                do {
                    try sessions[track]?.step()
                } catch {
                    if track == .mic { try emitMicState("failed") }
                    throw error
                }
            }
            let elapsed = Double(DispatchTime.now().uptimeNanoseconds - start) / 1e9
            if let duration = options.duration, elapsed >= duration { break }
        }
    }
}

/// Decides when the opened microphone deserves a `mic_fallback` warning: when it is not the
/// one the recorder would normally use, and only once while the same device stays in the
/// same warning state. Reopening the same device (for a format change, say) or a new reason
/// for the same fallback does not warn again.
struct MicrophoneNotice {
    private var lastUID: String?
    private var lastWarned = false
    private var pending: String?

    mutating func opened(_ choice: MicrophoneSelection.Choice) {
        let warned = choice.needsWarning
        if choice.device.uid != lastUID || warned != lastWarned {
            pending = warned ? choice.summary : nil
        }
        lastUID = choice.device.uid
        lastWarned = warned
    }

    mutating func take() -> String? {
        defer { pending = nil }
        return pending
    }
}
