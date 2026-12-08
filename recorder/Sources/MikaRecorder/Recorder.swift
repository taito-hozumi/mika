import AVFoundation
import Darwin
import Foundation
import RecorderSupport

final class StopControl: @unchecked Sendable {
    private let lock = NSLock()
    private var micAuthorized: Bool?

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

    // stdin belongs to the caller. Consume any data to continue monitoring for EOF.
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

struct CaptureReopen {
    enum Result {
        case waiting, stalled, reopened
    }

    private let deadline: UInt64
    private var nextAttempt: UInt64
    private var unavailable: CaptureFormatUnavailable?

    init(now: UInt64 = mach_continuous_time()) {
        deadline = now + AVAudioTime.hostTime(forSeconds: 5)
        nextAttempt = now
    }

    mutating func poll(at time: UInt64, open: () throws -> Void) throws -> Result {
        if let unavailable, time >= deadline { throw unavailable }
        guard time >= nextAttempt else { return .waiting }
        do {
            try open()
            return .reopened
        } catch let error as CaptureFormatUnavailable {
            let firstFailure = unavailable == nil
            unavailable = error
            nextAttempt = time + AVAudioTime.hostTime(forSeconds: 0.1)
            return firstFailure ? .stalled : .waiting
        }
    }
}

final class Recorder {
    private final class ActiveCapture {
        let device: any DeviceCapture
        let inbox: AudioInbox
        let converter: PCMConverter
        var watchdog = CaptureWatchdog()
        var reportedDrops: UInt64 = 0
        var failed = false

        init(device: any DeviceCapture, inbox: AudioInbox, converter: PCMConverter) {
            self.device = device
            self.inbox = inbox
            self.converter = converter
        }
    }

    private let options: RecordOptions
    private let output: EventOutput
    private let tracks: [Track]
    private let control = StopControl()
    private let writers: [Track: TrackWriter]
    private var captures: [Track: ActiveCapture] = [:]
    private var reopening: [Track: CaptureReopen] = [:]

    init(options: RecordOptions, output: EventOutput) {
        self.options = options
        self.output = output
        tracks = options.source.tracks
        writers = Dictionary(uniqueKeysWithValues: tracks.map {
            ($0, TrackWriter($0, options: options, event: output.emit))
        })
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

        for capture in captures.values {
            capture.device.stop()
        }
        for track in tracks {
            if let capture = captures[track], let writer = writers[track], !capture.failed {
                do {
                    try drain(capture, writer: writer)
                    try capture.converter.finish()
                } catch {
                    failure = failure ?? error
                }
            }
            do {
                try writers[track]?.finish()
            } catch {
                failure = failure ?? error
            }
        }

        if let failure { throw failure }
        try output.emit(["event": "stopped"])
    }

    private func ready() throws {
        try output.emit([
            "event": "ready", "version": version,
            "tracks": tracks.map(\.rawValue), "synthetic": options.synthetic != nil,
        ])
    }

    private func runSynthetic(_ synthetic: Synthetic) throws {
        if try control.shouldStop() { return }
        let wallStart = Date().timeIntervalSince1970
        let start = DispatchTime.now().uptimeNanoseconds
        let maximum = options.duration.map { Int($0 * Double(sampleRate)) } ?? Int.max
        let step = 2 * Double.pi * options.frequency / Double(sampleRate)
        var generated = 0

        repeat {
            let stop = try control.shouldStop(waitMilliseconds: 10)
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
                    try writers[track]?.append(samples, startedAt: timestamp)
                }
                generated += count
            }
            if stop || mika_stop_requested() || generated == maximum { break }
        } while true
    }

    private func startDevices() throws -> Bool {
        if try control.shouldStop() { return false }
        if writers[.mic] != nil {
            guard try control.authorizeMicrophone() else { return false }
        }
        for track in [Track.system, .mic] where writers[track] != nil {
            if try control.shouldStop() { return false }
            do {
                try startCapture(track)
            } catch {
                if try control.shouldStop() { return false }
                throw error
            }
        }
        return true
    }

    private func startCapture(_ track: Track) throws {
        guard let writer = writers[track] else { return }
        let device: any DeviceCapture = track == .mic ? MicrophoneCapture() : SystemCapture()
        do {
            let inbox = try device.start()
            let converter = try PCMConverter(rate: inbox.rate, writer: writer)
            captures[track] = ActiveCapture(device: device, inbox: inbox, converter: converter)
        } catch {
            device.stop()
            throw error
        }
    }

    private func runDevices() throws {
        let start = DispatchTime.now().uptimeNanoseconds
        while try !control.shouldStop(waitMilliseconds: 10) {
            for track in tracks {
                if mika_stop_requested() { return }
                guard let writer = writers[track] else { continue }
                if var reopen = reopening[track] {
                    let result: CaptureReopen.Result
                    do {
                        result = try reopen.poll(at: mach_continuous_time()) { try startCapture(track) }
                    } catch {
                        throw RecorderError("Could not reopen \(track.rawValue) capture: \(error.localizedDescription)")
                    }
                    reopening[track] = result == .reopened ? nil : reopen
                    if result == .stalled {
                        try writer.warn("stalled", "Waiting up to 5 seconds for the audio input format to return.")
                    }
                    continue
                }
                guard let capture = captures[track] else { continue }
                try drain(capture, writer: writer)
                if capture.inbox.formatChanged {
                    try restart(track, capture: capture, writer: writer)
                } else if capture.watchdog.stalled(at: mach_continuous_time()) {
                    try writer.warn("stalled", "No audio batches have arrived for 5 seconds.")
                }
            }
            let elapsed = Double(DispatchTime.now().uptimeNanoseconds - start) / 1e9
            if let duration = options.duration, elapsed >= duration { break }
        }
    }

    private func restart(_ track: Track, capture: ActiveCapture, writer: TrackWriter) throws {
        capture.device.stop()
        try drain(capture, writer: writer)
        try capture.converter.finish()
        try writer.interrupt()
        captures[track] = nil
        try writer.warn("device_changed", "Capture configuration changed. Reopening the audio input.")
        reopening[track] = CaptureReopen()
    }

    private func drain(_ capture: ActiveCapture, writer: TrackWriter) throws {
        let clock = CaptureClock()
        for _ in 0..<capture.inbox.capacity {
            guard let batch = capture.inbox.pop(clock: clock) else { break }
            capture.watchdog.received(at: batch.arrivalTime)
            do {
                try capture.converter.append(batch)
            } catch {
                capture.failed = true
                throw error
            }
        }
        let dropped = capture.inbox.droppedFrames
        if dropped != capture.reportedDrops {
            let count = dropped - capture.reportedDrops
            capture.reportedDrops = dropped
            try writer.warn("overrun", "Capture buffer overran and dropped \(count) input frames.")
        }
    }
}
