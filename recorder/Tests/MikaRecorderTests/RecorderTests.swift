import AVFoundation
import Darwin
import Foundation
import XCTest
@testable import MikaRecorder

final class RecorderTests: XCTestCase {
    private func withDirectory(_ test: (URL) throws -> Void) throws {
        let root = try XCTUnwrap(ProcessInfo.processInfo.environment["TMPDIR"])
        let directory = URL(fileURLWithPath: root, isDirectory: true)
            .appendingPathComponent("mika-recorder-tests-\(UUID().uuidString)", isDirectory: true)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: false)
        defer { try? FileManager.default.removeItem(at: directory) }
        try test(directory)
    }

    private func options(_ directory: URL, _ rotation: String = "60") throws -> RecordOptions {
        try RecordOptions(["--source", "mic", "--out-dir", directory.path, "--rotate-seconds", rotation])
    }

    func testProcessExclusionsFollowCurrentBundleIdentities() throws {
        try withDirectory { directory in
            let args = ["--source", "both", "--out-dir", directory.path, "--mic-suspended"]
            let options = try RecordOptions(args + [
                "--exclude-bundle-id", "com.apple.Music", "--exclude-bundle-id", "com.spotify.client",
                "--exclude-bundle-prefix", "com.example.player.helper.",
            ])
            XCTAssertTrue(options.micSuspended)
            let rules = options.exclusions
            let bundles: [UInt32: String] = [
                2: "com.apple.music", 3: "com.example.player.helper.audio",
                4: "com.apple.MusicPlus", 5: "com.google.Chrome", 6: "com.spotify.client",
            ]
            let first = rules.resolve(own: 1, processes: [2, 3, 4, 5, 6], previous: []) { bundles[$0] }
            XCTAssertEqual(first, [1, 2, 3, 6])
            let second = rules.resolve(own: 1, processes: [2, 3, 6, 7], previous: first) {
                [2: "", 6: "com.example.meeting", 7: "com.apple.Music"][$0]
            }
            XCTAssertEqual(second, [1, 2, 3, 7])
            XCTAssertEqual(rules.resolve(own: 1, processes: [5], previous: second) { _ in nil }, [1])
            XCTAssertThrowsError(try RecordOptions(args + ["--exclude-bundle-prefix", ""]))
            XCTAssertThrowsError(try RecordOptions(args + ["--mic-suspended"]))
            XCTAssertThrowsError(try RecordOptions(["--source", "mic", "--out-dir", directory.path, "--mic-suspended"]))
        }
    }

    func testJSONLinesControlSurvivesPartialAndInvalidLines() {
        var input = ControlInput()
        func feed(_ text: String) -> Bool { input.consume(Array(text.utf8)[...]) }
        XCTAssertFalse(feed("garbage\n{\"v\":9,\"cmd\":\"stop\"}\n"))
        XCTAssertFalse(feed(String(repeating: "X", count: 4097) + "{\"cmd\":\"stop\"}\n"))
        XCTAssertFalse(feed("{\"v\":1,\"cmd\":\"suspend_"))
        XCTAssertTrue(input.takeSuspensions().isEmpty)
        XCTAssertFalse(feed("mic\",\"request_id\":\"test\"}\n{\"cmd\":\"suspend_mic\"}\n"))
        XCTAssertEqual(input.takeSuspensions(), ["test", nil])
        XCTAssertTrue(input.takeSuspensions().isEmpty)
        XCTAssertTrue(feed("{\"cmd\":\"stop\"}\n"))
    }

    func testSilenceUsesCumulativeHostFramesAcrossRotations() throws {
        try withDirectory { directory in
            var segments: [[String: Any]] = []
            let writer = TrackWriter(.mic, options: try self.options(directory, "1")) { segments.append($0) }
            let start = CaptureClock(wallTime: 1234, continuousTime: 100)
            var silence = MicSilence(clock: start, nextSample: nil)
            for seconds in [0.000023, 0.0029, 0.76, 1.0, 1.3, 6.25] {
                try silence.fill(until: 100 + AVAudioTime.hostTime(forSeconds: seconds), writer: writer)
            }
            try writer.finish()
            XCTAssertEqual(segments.compactMap { $0["frames"] as? Int }, [16000,16000,16000,16000,16000,16000,4000])
            for (index, segment) in segments.enumerated() {
                XCTAssertEqual(segment["started_at"] as? Double, 1234 + Double(index))
                let name = try XCTUnwrap(segment["path"] as? String)
                let pcm = try Data(contentsOf: directory.appendingPathComponent(name)).dropFirst(44)
                XCTAssertTrue(pcm.allSatisfy { $0 == 0 })
            }
        }
    }

    private func push(
        _ channels: [[Float]], into inbox: AudioInbox, interleaved: Bool = false, hostTime: UInt64? = nil
    ) throws {
        let frames = channels[0].count
        let layout = try XCTUnwrap(AVAudioChannelLayout(
            layoutTag: kAudioChannelLayoutTag_DiscreteInOrder | UInt32(channels.count)
        ))
        let format = AVAudioFormat(
            commonFormat: .pcmFormatFloat32, sampleRate: inbox.rate,
            interleaved: interleaved, channelLayout: layout
        )
        let buffer = try XCTUnwrap(AVAudioPCMBuffer(pcmFormat: format, frameCapacity: AVAudioFrameCount(frames)))
        buffer.frameLength = AVAudioFrameCount(frames)
        let planes = try XCTUnwrap(buffer.floatChannelData)
        for channel in channels.indices {
            for frame in 0..<frames {
                if interleaved {
                    planes[0][frame * channels.count + channel] = channels[channel][frame]
                } else {
                    planes[channel][frame] = channels[channel][frame]
                }
            }
        }
        var time = AudioTimeStamp()
        if let hostTime {
            time.mFlags = .hostTimeValid
            time.mHostTime = hostTime
        }
        inbox.copy(buffer.audioBufferList, time: &time)
    }

    func testHighRateCaptureKeepsLongBuffersAndContinuousTimestamps() throws {
        for rate in [96_000.0, 192_000.0] {
            for track in [Track.mic, .system] {
                let system = track == .system
                let inbox = try AudioInbox(track: track, rate: rate, channels: system ? 2 : 1)
                let clock = CaptureClock()
                let firstHostTime = mach_absolute_time()
                let frameCounts = [0.1, 0.2, 0.3, 0.4].map { Int(rate * $0) }
                var inputFrames = 0
                for (index, frames) in frameCounts.enumerated() {
                    let sample = Float(index + 1) / 8
                    let channels = [[Float]](repeating: [Float](repeating: sample, count: frames), count: system ? 2 : 1)
                    let elapsed = Double(inputFrames) / rate
                    try push(
                        channels, into: inbox, interleaved: system,
                        hostTime: firstHostTime + AVAudioTime.hostTime(forSeconds: elapsed)
                    )
                    inputFrames += frames
                }

                var expectedStart: Double?
                for (index, frames) in frameCounts.enumerated() {
                    let batch = try XCTUnwrap(inbox.pop(clock: clock), "\(track) at \(rate) Hz")
                    XCTAssertEqual(batch.samples, [Float](repeating: Float(index + 1) / 8, count: frames))
                    XCTAssertFalse(batch.droppedBefore)
                    if let expectedStart {
                        XCTAssertEqual(batch.startedAt, expectedStart, accuracy: 0.001)
                    }
                    expectedStart = batch.startedAt + Double(frames) / rate
                }
                XCTAssertEqual(inbox.droppedFrames, 0)
                XCTAssertNil(inbox.pop(clock: clock))
            }
        }
    }

    func testSystemRingFitsLargerReportedIOBuffer() throws {
        let inbox = try AudioInbox(track: .system, rate: 48_000, channels: 2, deviceBufferFrames: 32_768)
        let input = [Float](repeating: 0.25, count: 32_768)
        try push([input, input], into: inbox, interleaved: true)
        XCTAssertEqual(inbox.pop(clock: CaptureClock())?.samples, input)
        XCTAssertEqual(inbox.droppedFrames, 0)
    }

    func testRingMemoryFollowsBufferedDurationNotSlotCount() throws {
        // 96 kHz with 18 channels: 32 slots of half a second each took about 110 MB.
        let wide = try AudioInbox(track: .mic, rate: 96_000, channels: 18)
        XCTAssertLessThanOrEqual(wide.storageBytes, 30_000_000)
        let mono = try AudioInbox(track: .mic, rate: 48_000, channels: 1)
        XCTAssertLessThanOrEqual(mono.storageBytes, 1_000_000)
    }

    func testRingHoldsSecondsOfSmallBatches() throws {
        // 10 ms callbacks: two seconds of them wait without a drop.
        let inbox = try AudioInbox(track: .system, rate: 48_000, channels: 2)
        for index in 0..<200 {
            let batch = [Float](repeating: Float(index), count: 480)
            try push([batch, batch], into: inbox, interleaved: true)
        }
        XCTAssertEqual(inbox.droppedFrames, 0)
        let clock = CaptureClock()
        for index in 0..<200 {
            XCTAssertEqual(inbox.pop(clock: clock)?.samples, [Float](repeating: Float(index), count: 480))
        }
        XCTAssertNil(inbox.pop(clock: clock))
    }

    func testRingWrapsAroundWithMixedBatchSizes() throws {
        // 4,800 frames shared by batches of up to 2,400 frames: it wraps and drops often.
        let inbox = try AudioInbox(
            track: .mic, rate: 48_000, channels: 1, capacity: 8, maxFrames: 2_400, totalFrames: 4_800
        )
        let clock = CaptureClock()
        var next: Float = 1
        var expected: [[Float]] = []
        var acceptedFrames = 0
        for round in 0..<300 {
            let frames = [100, 2_400, 700, 1_500, 30][round % 5]
            let batch = (0..<frames).map { next + Float($0) / 10_000 }
            next += 1
            let before = inbox.droppedFrames
            try push([batch], into: inbox)
            if inbox.droppedFrames == before {
                expected.append(batch)
                acceptedFrames += frames
            }
            // Popping one batch every other round keeps the ring partly full, so new
            // batches wrap around behind unread ones, and some do not fit.
            if round % 2 == 1, let popped = inbox.pop(clock: clock) {
                XCTAssertEqual(popped.samples, expected.removeFirst())
            }
        }
        while let popped = inbox.pop(clock: clock) {
            XCTAssertEqual(popped.samples, expected.removeFirst())
        }
        XCTAssertTrue(expected.isEmpty)
        XCTAssertGreaterThan(inbox.droppedFrames, 0)
        XCTAssertGreaterThan(acceptedFrames, 10 * 4_800)  // wrapped many times
    }

    func testRingPreservesOrderAndMarksFirstBatchAfterOverflow() throws {
        let inbox = try AudioInbox(track: .mic, rate: 48_000, channels: 1, capacity: 2, maxFrames: 4)
        try push([[1, 2]], into: inbox)
        try push([[3, 4]], into: inbox)
        try push([[5, 6, 7]], into: inbox)
        XCTAssertEqual(inbox.droppedFrames, 3)

        let clock = CaptureClock()
        XCTAssertEqual(inbox.pop(clock: clock)?.samples, [1, 2])
        try push([[8, 9]], into: inbox)
        let beforeLoss = try XCTUnwrap(inbox.pop(clock: clock))
        XCTAssertEqual(beforeLoss.samples, [3, 4])
        XCTAssertFalse(beforeLoss.droppedBefore)
        let afterLoss = try XCTUnwrap(inbox.pop(clock: clock))
        XCTAssertEqual(afterLoss.samples, [8, 9])
        XCTAssertTrue(afterLoss.droppedBefore)
        XCTAssertNil(inbox.pop(clock: clock))

        try push([[0, 1, 2, 3, 4]], into: inbox)
        XCTAssertEqual(inbox.droppedFrames, 8)
        XCTAssertFalse(inbox.formatChanged)
        XCTAssertNil(inbox.pop(clock: clock))
    }

    func testRingWithConcurrentProducerAndConsumer() throws {
        let inbox = try AudioInbox(track: .mic, rate: 48_000, channels: 1, capacity: 13, maxFrames: 1)
        let done = DispatchSemaphore(value: 0)
        let count = 10_000
        DispatchQueue.global().async {
            var sample: Float = 0
            var time = AudioTimeStamp()
            withUnsafeMutablePointer(to: &sample) { sample in
                var list = AudioBufferList(
                    mNumberBuffers: 1,
                    mBuffers: AudioBuffer(mNumberChannels: 1, mDataByteSize: 4, mData: sample)
                )
                for number in 1...count {
                    sample.pointee = Float(number)
                    inbox.copy(&list, time: &time)
                }
            }
            done.signal()
        }

        let clock = CaptureClock()
        var received = 0
        var previous: Float = 0
        func consume() {
            while let batch = inbox.pop(clock: clock) {
                XCTAssertGreaterThan(batch.samples[0], previous)
                XCTAssertEqual(batch.droppedBefore, batch.samples[0] != previous + 1)
                previous = batch.samples[0]
                received += 1
            }
        }
        repeat {
            consume()
        } while done.wait(timeout: .now() + .milliseconds(1)) == .timedOut
        consume()
        XCTAssertGreaterThan(received, 0)
        XCTAssertEqual(received + Int(inbox.droppedFrames), count)
    }

    func testDownmixesSystemStereoAndPreservesStrongestMicChannel() throws {
        for interleaved in [false, true] {
            let stereo = try AudioInbox(track: .system, rate: 48_000, channels: 2)
            try push([[1, -1], [0.5, 1]], into: stereo, interleaved: interleaved)
            XCTAssertEqual(stereo.pop(clock: CaptureClock())?.samples, [0.75, 0])

            let mic = try AudioInbox(track: .mic, rate: 48_000, channels: 4)
            try push([[0, 0], [0.25, 0.25], [1, -0.5], [0.5, 0]], into: mic, interleaved: interleaved)
            XCTAssertEqual(mic.pop(clock: CaptureClock())?.samples, [1, -0.5])
        }
    }

    func testUnexpectedLayoutLeavesOldBatchesAvailableForFinalization() throws {
        let inbox = try AudioInbox(track: .mic, rate: 48_000, channels: 1)
        try push([[1]], into: inbox)
        try push([[2], [3]], into: inbox)
        try push([[4]], into: inbox)
        XCTAssertTrue(inbox.formatChanged)
        XCTAssertEqual(inbox.droppedFrames, 0)
        XCTAssertEqual(inbox.pop(clock: CaptureClock())?.samples, [1])
        XCTAssertNil(inbox.pop(clock: CaptureClock()))
    }

    func testClockBridgesSleepAndEstimatesMissingHostTimestamp() {
        let tick: (Double) -> UInt64 = AVAudioTime.hostTime(forSeconds:)
        // Twenty seconds of sleep between callback and drain moved continuous time and wall time.
        let clock = CaptureClock(wallTime: 1020.5, continuousTime: tick(120.5))
        func startedAt(_ host: UInt64, _ arrival: Double) -> Double {
            clock.startedAt(hostTime: host, arrivalHost: tick(100), arrivalContinuous: tick(arrival), duration: 0.1)
        }
        XCTAssertEqual(startedAt(tick(99.75), 100), 999.75, accuracy: 0.000_001)
        XCTAssertEqual(startedAt(tick(99.75), 120), 1019.75, accuracy: 0.000_001)
        XCTAssertEqual(startedAt(0, 120), 1019.9, accuracy: 0.000_001)
    }

    func testWatchdogWarnsOnceUntilAudioReturns() {
        let tick: (Double) -> UInt64 = AVAudioTime.hostTime(forSeconds:)
        var watchdog = CaptureWatchdog(now: tick(100))
        XCTAssertFalse(watchdog.stalled(at: tick(104.9)))
        XCTAssertTrue(watchdog.stalled(at: tick(105.1)))
        XCTAssertFalse(watchdog.stalled(at: tick(110)))
        watchdog.received(at: tick(111))
        XCTAssertFalse(watchdog.stalled(at: tick(114)))
        XCTAssertTrue(watchdog.stalled(at: tick(116.1)))
    }

    func testCaptureReopenWaitsBetweenAttemptsAndWarnsOnce() throws {
        let tick: (Double) -> UInt64 = AVAudioTime.hostTime(forSeconds:)
        var reopen = CaptureReopen(now: tick(100))
        var attempts = 0
        func start() throws -> UInt64 {
            attempts += 1
            if attempts < 3 { throw CaptureFormatUnavailable(track: .mic) }
            return tick(100.22)
        }
        XCTAssertEqual(try reopen.poll(at: tick(100), open: start), .stalled)
        XCTAssertEqual(try reopen.poll(at: tick(100.05), open: start), .waiting)
        XCTAssertEqual(attempts, 1)
        XCTAssertEqual(try reopen.poll(at: tick(100.11), open: start), .waiting)
        XCTAssertEqual(attempts, 2)
        XCTAssertEqual(try reopen.poll(at: tick(100.22), open: start), .reopened)
        XCTAssertEqual(attempts, 3)
    }

    func testCaptureReopenFailsAtDeadlineOrOnPermanentError() throws {
        let tick: (Double) -> UInt64 = AVAudioTime.hostTime(forSeconds:)
        var reopen = CaptureReopen(now: tick(100))
        func unavailable() throws -> UInt64 { throw CaptureFormatUnavailable(track: .system) }
        XCTAssertEqual(try reopen.poll(at: tick(100), open: unavailable), .stalled)
        XCTAssertEqual(try reopen.poll(at: tick(104.99), open: unavailable), .waiting)
        XCTAssertThrowsError(try reopen.poll(at: tick(105)) { XCTFail("Reopened after the deadline"); return 0 }) {
            XCTAssertEqual(($0 as? CaptureFormatUnavailable)?.track, .system)
        }

        reopen = CaptureReopen(now: tick(200))
        XCTAssertThrowsError(try reopen.poll(at: tick(200)) { throw RecorderError("Device failure") }) {
            XCTAssertEqual($0.localizedDescription, "Device failure")
        }
    }

    func testConverts48kHzAndKeepsContinuousSegmentTimes() throws {
        try withDirectory { directory in
            var events: [[String: Any]] = []
            let writer = TrackWriter(.mic, options: try options(directory, "1")) { events.append($0) }
            let converter = try PCMConverter(rate: 48_000, writer: writer)
            let block = [Float](repeating: 0.25, count: 480)
            for batch in 0..<200 {
                try converter.append(AudioBatch(samples: block, startedAt: 1_000 + Double(batch) / 100))
            }
            try converter.finish()
            try writer.finish()

            XCTAssertEqual(events.compactMap { $0["event"] as? String }, ["segment", "segment"])
            XCTAssertEqual(events.compactMap { $0["frames"] as? Int }, [16_000, 16_000])
            XCTAssertEqual(events.compactMap { $0["started_at"] as? Double }, [1_000, 1_001])
        }
    }

    func testGapAndShortOverrunFlushAndReanchorConverter() throws {
        try withDirectory { directory in
            var events: [[String: Any]] = []
            let writer = TrackWriter(.mic, options: try options(directory)) { events.append($0) }
            let converter = try PCMConverter(rate: 48_000, writer: writer)
            let samples = [Float](repeating: 0.25, count: 48_000)
            try converter.append(AudioBatch(samples: samples, startedAt: 1_000))
            try converter.append(AudioBatch(samples: samples, startedAt: 1_010))
            try converter.append(AudioBatch(samples: samples, startedAt: 1_011.025, droppedBefore: true))
            try converter.finish()
            try writer.finish()

            XCTAssertEqual(events.compactMap { $0["event"] as? String }, ["segment", "warning", "segment", "segment"])
            XCTAssertEqual(events.compactMap { $0["code"] as? String }, ["gap"])
            XCTAssertEqual(events.compactMap { $0["frames"] as? Int }, [16_000, 16_000, 16_000])
            XCTAssertEqual(events.compactMap { $0["started_at"] as? Double }, [1_000, 1_010, 1_011.025])
        }
    }

    func testFilenameAndEventUseSameRoundedMilliseconds() throws {
        try withDirectory { directory in
            var events: [[String: Any]] = []
            let writer = TrackWriter(.mic, options: try options(directory)) { events.append($0) }
            try writer.append([1], startedAt: 1_765_180_800.9997)
            try writer.finish()
            XCTAssertEqual(events.first?["path"] as? String, "mic-1765180801000-000001.wav")
            XCTAssertEqual(events.first?["started_at"] as? Double, 1_765_180_801)
        }
    }

    func testOutputStaysInOpenedDirectoryAfterPathReplacement() throws {
        try withDirectory { root in
            let directory = root.appendingPathComponent("audio")
            let moved = root.appendingPathComponent("pinned")
            let replacement = root.appendingPathComponent("replacement")
            try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: false)
            try FileManager.default.createDirectory(at: replacement, withIntermediateDirectories: false)
            let writer = TrackWriter(.mic, options: try options(directory)) { _ in }
            try writer.append([1], startedAt: 1_000)
            try FileManager.default.moveItem(at: directory, to: moved)
            try FileManager.default.createSymbolicLink(at: directory, withDestinationURL: replacement)
            try writer.finish()
            try writer.append([2], startedAt: 1_001)
            try writer.finish()
            XCTAssertEqual(try FileManager.default.contentsOfDirectory(atPath: moved.path).sorted(), [
                "mic-1000000-000001.wav", "mic-1001000-000002.wav",
            ])
            XCTAssertEqual(try FileManager.default.contentsOfDirectory(atPath: replacement.path), [])
        }
    }

    func testRotationRange() throws {
        try withDirectory { directory in
            XCTAssertEqual(try options(directory, "1").rotationFrames, 16_000)
            XCTAssertEqual(try options(directory, "86400").rotationFrames, 16_000 * 86_400)
            for invalid in ["0", "-1", "86401", "100000000000000000000", "1.5"] {
                XCTAssertThrowsError(try options(directory, invalid), invalid)
            }
        }
    }
}
