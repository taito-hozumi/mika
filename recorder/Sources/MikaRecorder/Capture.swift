import AVFoundation
import CoreAudio
import Darwin
import Foundation
import RecorderSupport

struct AudioBatch {
    let samples: [Float]
    let startedAt: Double
    var droppedBefore = false
    var arrivalTime: UInt64 = 0
}

struct CaptureClock {
    let wallTime: Double
    let continuousTime: UInt64

    init(wallTime: Double = Date().timeIntervalSince1970, continuousTime: UInt64 = mach_continuous_time()) {
        self.wallTime = wallTime
        self.continuousTime = continuousTime
    }

    func startedAt(hostTime: UInt64, arrivalHost: UInt64, arrivalContinuous: UInt64, duration: Double) -> Double {
        // The capture timestamp is in absolute host time, which pauses in sleep.
        // Bridge the two clocks at callback arrival, then anchor to current wall time.
        let arrival = Self.secondsBetween(arrivalContinuous, continuousTime)
        let sample = hostTime == 0 ? -duration : Self.secondsBetween(hostTime, arrivalHost)
        return wallTime + (arrival + sample)
    }

    private static func secondsBetween(_ end: UInt64, _ start: UInt64) -> Double {
        if end >= start { return AVAudioTime.seconds(forHostTime: end - start) }
        return -AVAudioTime.seconds(forHostTime: start - end)
    }
}

enum AudioMix {
    static func mono(_ slot: MikaAudioSlot, track: Track, channels: Int) -> [Float] {
        let frames = Int(slot.frames)
        let widths = UnsafeBufferPointer(start: slot.group_widths, count: Int(slot.groups))
        var samples = [Float](repeating: 0, count: frames)
        var groupOffset = 0
        switch track {
        case .system:
            let scale = 1 / Float(channels)
            for groupWidth in widths {
                let width = Int(groupWidth)
                for frame in samples.indices {
                    for channel in 0..<width {
                        samples[frame] += slot.samples[groupOffset + frame * width + channel] * scale
                    }
                }
                groupOffset += frames * width
            }
        case .mic:
            // Audio interfaces often provide several channels with only one mic attached.
            // Select the strongest channel at its original gain. Ties keep the first channel.
            var strongestEnergy = -1.0
            var strongestOffset = 0
            var strongestWidth = 1
            for groupWidth in widths {
                let width = Int(groupWidth)
                for channel in 0..<width {
                    let offset = groupOffset + channel
                    var energy = 0.0
                    for frame in samples.indices {
                        let sample = Double(slot.samples[offset + frame * width])
                        energy += sample * sample
                    }
                    if energy > strongestEnergy {
                        strongestEnergy = energy
                        strongestOffset = offset
                        strongestWidth = width
                    }
                }
                groupOffset += frames * width
            }
            for frame in samples.indices {
                samples[frame] = slot.samples[strongestOffset + frame * strongestWidth]
            }
        }
        return samples
    }
}

// Each device generation has one callback producer and one recorder-thread consumer.
final class AudioInbox: @unchecked Sendable {
    let rate: Double
    let capacity: Int
    private let channels: Int
    private let track: Track
    private let ring: OpaquePointer
    private var consumedDrops: UInt64 = 0

    /// How much audio the ring holds while the recorder thread is busy (writing or
    /// finalizing a file). The memory follows this duration, not the slot count.
    static let bufferedSeconds = 4.0
    /// Batches (callbacks) that can wait; each costs only its metadata.
    static let slots: UInt32 = 256

    init(
        track: Track, rate: Double, channels: Int, capacity: UInt32 = AudioInbox.slots,
        maxFrames: UInt32? = nil, totalFrames: UInt32? = nil, deviceBufferFrames: UInt32 = 0
    ) throws {
        // AVAudioEngine taps may deliver up to 400 ms in one callback. Size the
        // ring before installing the callback, with headroom for a half second per batch
        // and room for at least two of the largest batches.
        guard let halfSecond = UInt32(exactly: ceil(rate / 2)),
              let buffered = UInt32(exactly: ceil(rate * Self.bufferedSeconds)),
              let channelCount = UInt32(exactly: channels)
        else {
            throw RecorderError("Could not allocate the \(track.rawValue) capture buffer.")
        }
        let largest = maxFrames ?? max(8_192, halfSecond, deviceBufferFrames)
        let (twoLargest, overflow) = largest.multipliedReportingOverflow(by: 2)
        guard !overflow,
              let ring = mika_ring_create(
                  capacity, largest, totalFrames ?? max(buffered, twoLargest), channelCount
              )
        else {
            throw RecorderError("Could not allocate the \(track.rawValue) capture buffer.")
        }
        self.ring = ring
        self.track = track
        self.rate = rate
        self.channels = channels
        self.capacity = Int(capacity)
    }

    /// Bytes the ring keeps resident for samples and channel layouts.
    var storageBytes: Int { mika_ring_storage_bytes(ring) }

    deinit { mika_ring_destroy(ring) }

    func copy(_ list: UnsafePointer<AudioBufferList>, time: UnsafePointer<AudioTimeStamp>) {
        mika_ring_push(ring, list, time)
    }

    var formatChanged: Bool { mika_ring_changed(ring) }
    var droppedFrames: UInt64 { mika_ring_dropped(ring) }

    func markFormatChanged() { mika_ring_mark_changed(ring) }

    func pop(clock: CaptureClock) -> AudioBatch? {
        guard let pointer = mika_ring_peek(ring) else { return nil }
        let slot = pointer.pointee
        defer { mika_ring_pop(ring) }
        let batch = AudioBatch(
            samples: AudioMix.mono(slot, track: track, channels: channels),
            startedAt: clock.startedAt(
                hostTime: slot.host_time, arrivalHost: slot.arrival_host_time,
                arrivalContinuous: slot.arrival_continuous_time, duration: Double(slot.frames) / rate
            ),
            droppedBefore: slot.dropped_frames != consumedDrops,
            arrivalTime: slot.arrival_continuous_time
        )
        consumedDrops = slot.dropped_frames
        return batch
    }
}

protocol DeviceCapture: AnyObject {
    func start() throws -> AudioInbox
    func stop()
}

struct CaptureFormatUnavailable: LocalizedError {
    let track: Track

    var errorDescription: String? {
        "The \(track.rawValue) input reports no usable sample rate or channel count."
    }
}

final class MicrophoneCapture: DeviceCapture {
    private let engine = AVAudioEngine()
    private var tappedInput: AVAudioInputNode?
    private var observer: NSObjectProtocol?

    func start() throws -> AudioInbox {
        var outputFormat: AVAudioFormat?
        var failure: NSString?
        guard let input = mika_microphone_input(engine, &outputFormat, &failure), let format = outputFormat else {
            throw RecorderError("Could not read the microphone format: \(failure ?? "No audio input is available.")")
        }
        let channels = Int(format.channelCount)
        let rate = format.sampleRate
        guard channels > 0, rate.isFinite, rate > 0 else {
            throw CaptureFormatUnavailable(track: .mic)
        }
        guard format.commonFormat == .pcmFormatFloat32,
              format.streamDescription.pointee.mFormatFlags & kAudioFormatFlagIsBigEndian == 0
        else {
            throw RecorderError("The microphone did not provide a usable PCM format.")
        }

        let inbox = try AudioInbox(track: .mic, rate: rate, channels: channels)
        observer = NotificationCenter.default.addObserver(
            forName: .AVAudioEngineConfigurationChange, object: engine, queue: nil
        ) { _ in
            inbox.markFormatChanged()
        }

        let installError = mika_install_microphone_tap(input) { buffer, timestamp in
            let format = buffer.format
            guard format.sampleRate == rate, format.channelCount == channels,
                  format.commonFormat == .pcmFormatFloat32,
                  format.streamDescription.pointee.mFormatFlags & kAudioFormatFlagIsBigEndian == 0
            else {
                inbox.markFormatChanged()
                return
            }
            var time = timestamp.audioTimeStamp
            inbox.copy(buffer.audioBufferList, time: &time)
        }
        if let installError {
            throw RecorderError("Could not install the microphone tap: \(installError)")
        }
        tappedInput = input
        if let startError = mika_start_microphone_engine(engine) {
            throw RecorderError("Could not start the microphone: \(startError)")
        }
        return inbox
    }

    func stop() {
        if let observer {
            NotificationCenter.default.removeObserver(observer)
            self.observer = nil
        }
        if let tappedInput {
            engine.stop()
            tappedInput.removeTap(onBus: 0)
            self.tappedInput = nil
            engine.reset()
        }
    }
}

final class SystemCapture: DeviceCapture {
    private var tap = AudioObjectID(kAudioObjectUnknown)
    private var device = AudioObjectID(kAudioObjectUnknown)
    private var ioProc: AudioDeviceIOProcID?
    private var running = false

    private let queue = DispatchQueue(label: "mika.system-capture.properties")
    private var listeners: [OpaquePointer] = []

    func start() throws -> AudioInbox {
        var pid = getpid()
        var ownProcess = AudioObjectID(kAudioObjectUnknown)
        var address = Self.address(kAudioHardwarePropertyTranslatePIDToProcessObject)
        var size = UInt32(MemoryLayout<AudioObjectID>.size)
        try requireSuccess(
            AudioObjectGetPropertyData(
                AudioObjectID(kAudioObjectSystemObject), &address,
                UInt32(MemoryLayout<pid_t>.size), &pid, &size, &ownProcess
            ), "Resolve the recorder's Core Audio process"
        )
        guard ownProcess != kAudioObjectUnknown else {
            throw RecorderError("Core Audio returned no process object for the recorder.")
        }

        let description = CATapDescription(stereoGlobalTapButExcludeProcesses: [ownProcess])
        description.name = "Mika system audio"
        description.isPrivate = true
        description.muteBehavior = .unmuted
        try requireSuccess(AudioHardwareCreateProcessTap(description, &tap), "Create process tap")

        var stream = AudioStreamBasicDescription()
        address = Self.address(kAudioTapPropertyFormat)
        size = UInt32(MemoryLayout<AudioStreamBasicDescription>.size)
        try requireSuccess(
            AudioObjectGetPropertyData(tap, &address, 0, nil, &size, &stream), "Read process tap format"
        )
        guard stream.mSampleRate.isFinite, stream.mSampleRate > 0, stream.mChannelsPerFrame > 0 else {
            throw CaptureFormatUnavailable(track: .system)
        }
        guard let format = AVAudioFormat(streamDescription: &stream),
              format.commonFormat == .pcmFormatFloat32,
              stream.mFormatFlags & kAudioFormatFlagIsBigEndian == 0,
              format.channelCount == 2
        else {
            throw RecorderError("The process tap did not provide stereo Float32 PCM.")
        }

        // A tap-only aggregate keeps hardware microphone streams out of the IOProc.
        let composition: [String: Any] = [
            kAudioAggregateDeviceNameKey: "Mika system audio",
            kAudioAggregateDeviceUIDKey: UUID().uuidString,
            kAudioAggregateDeviceIsPrivateKey: true,
            kAudioAggregateDeviceTapListKey: [[
                kAudioSubTapUIDKey: description.uuid.uuidString,
                kAudioSubTapDriftCompensationKey: true,
            ]],
        ]
        try requireSuccess(
            AudioHardwareCreateAggregateDevice(composition as CFDictionary, &device),
            "Create the process tap's aggregate device"
        )
        let inbox = try AudioInbox(
            track: .system, rate: format.sampleRate, channels: 2,
            deviceBufferFrames: max(
                bufferFrameCount(kAudioDevicePropertyBufferFrameSize),
                bufferFrameCount(kAudioDevicePropertyUsesVariableBufferFrameSizes)
            )
        )
        try observe(tap, Self.address(kAudioTapPropertyFormat), inbox: inbox)
        try observe(device, Self.address(kAudioDevicePropertyDeviceIsAlive), inbox: inbox)
        try observe(device, Self.address(kAudioDevicePropertyNominalSampleRate), inbox: inbox)
        try observeInputStreams(inbox: inbox)
        try requireSuccess(
            AudioDeviceCreateIOProcIDWithBlock(&ioProc, device, nil) { _, input, inputTime, _, _ in
                inbox.copy(input, time: inputTime)
            }, "Install aggregate device IOProc"
        )
        try requireSuccess(AudioDeviceStart(device, ioProc), "Start system audio recording")
        running = true
        return inbox
    }

    func stop() {
        for listener in listeners {
            reportCleanup(mika_remove_property_listener(listener, queue), "remove Core Audio property listener")
        }
        listeners.removeAll()
        if running {
            reportCleanup(AudioDeviceStop(device, ioProc), "stop aggregate IO")
            running = false
        }
        if let ioProc {
            reportCleanup(AudioDeviceDestroyIOProcID(device, ioProc), "destroy aggregate IOProc")
            self.ioProc = nil
        }
        if device != kAudioObjectUnknown {
            reportCleanup(AudioHardwareDestroyAggregateDevice(device), "destroy aggregate device")
            device = AudioObjectID(kAudioObjectUnknown)
        }
        if tap != kAudioObjectUnknown {
            reportCleanup(AudioHardwareDestroyProcessTap(tap), "destroy process tap")
            tap = AudioObjectID(kAudioObjectUnknown)
        }
    }

    private func bufferFrameCount(_ selector: AudioObjectPropertySelector) -> UInt32 {
        var address = Self.address(selector)
        guard AudioObjectHasProperty(device, &address) else { return 0 }
        var frames: UInt32 = 0
        var size = UInt32(MemoryLayout<UInt32>.size)
        let status = AudioObjectGetPropertyData(device, &address, 0, nil, &size, &frames)
        return status == noErr && size == MemoryLayout<UInt32>.size ? frames : 0
    }

    private func observeInputStreams(inbox: AudioInbox) throws {
        var address = Self.address(kAudioDevicePropertyStreams)
        address.mScope = kAudioObjectPropertyScopeInput
        guard AudioObjectHasProperty(device, &address) else { return }
        try observe(device, address, inbox: inbox)
        var size: UInt32 = 0
        try requireSuccess(
            AudioObjectGetPropertyDataSize(device, &address, 0, nil, &size),
            "Inspect aggregate device input streams"
        )
        guard size > 0 else { return }
        var streams = [AudioObjectID](repeating: 0, count: Int(size) / MemoryLayout<AudioObjectID>.size)
        try requireSuccess(
            streams.withUnsafeMutableBytes { bytes in
                AudioObjectGetPropertyData(device, &address, 0, nil, &size, bytes.baseAddress!)
            },
            "Read aggregate device input streams"
        )
        for stream in streams.prefix(Int(size) / MemoryLayout<AudioObjectID>.size) {
            try observe(stream, Self.address(kAudioStreamPropertyVirtualFormat), inbox: inbox)
            try observe(stream, Self.address(kAudioStreamPropertyPhysicalFormat), inbox: inbox)
        }
    }

    private func observe(
        _ object: AudioObjectID, _ property: AudioObjectPropertyAddress, inbox: AudioInbox
    ) throws {
        var property = property
        guard AudioObjectHasProperty(object, &property) else { return }
        var status: OSStatus = noErr
        let listener = mika_add_property_listener(object, &property, queue, { _, _ in
            inbox.markFormatChanged()
        }, &status)
        try requireSuccess(status, "Observe Core Audio property")
        guard let listener else {
            throw RecorderError("Core Audio returned no property listener.")
        }
        listeners.append(listener)
    }

    private static func address(_ selector: AudioObjectPropertySelector) -> AudioObjectPropertyAddress {
        AudioObjectPropertyAddress(
            mSelector: selector, mScope: kAudioObjectPropertyScopeGlobal,
            mElement: kAudioObjectPropertyElementMain
        )
    }

    private func requireSuccess(_ status: OSStatus, _ operation: String) throws {
        if status != noErr {
            throw RecorderError("\(operation) failed (Core Audio status \(status)).")
        }
    }

    private func reportCleanup(_ status: OSStatus, _ operation: String) {
        if status != noErr {
            diagnostic("Could not \(operation) (Core Audio status \(status)).")
        }
    }
}

final class PCMConverter {
    // The synchronous AVAudioConverter call owns the only consumer of this buffer.
    private final class Input: @unchecked Sendable {
        private let lock = NSLock()
        private var pending: AVAudioPCMBuffer?
        private let emptyStatus: AVAudioConverterInputStatus

        init(_ buffer: AVAudioPCMBuffer?) {
            pending = buffer
            emptyStatus = buffer == nil ? .endOfStream : .noDataNow
        }

        func take(status: UnsafeMutablePointer<AVAudioConverterInputStatus>) -> AVAudioPCMBuffer? {
            lock.withLock {
                let buffer = pending
                pending = nil
                status.pointee = buffer == nil ? emptyStatus : .haveData
                return buffer
            }
        }
    }

    private let inputFormat: AVAudioFormat
    private let outputFormat: AVAudioFormat
    private let converter: AVAudioConverter
    private var firstSample: Double?
    private var inputFrames = 0
    private var outputFrames = 0
    private let writer: TrackWriter

    init(rate: Double, writer: TrackWriter) throws {
        guard let input = AVAudioFormat(standardFormatWithSampleRate: rate, channels: 1),
              let output = AVAudioFormat(
                  commonFormat: .pcmFormatInt16, sampleRate: Double(sampleRate),
                  channels: 1, interleaved: false
              ),
              let converter = AVAudioConverter(from: input, to: output)
        else {
            throw RecorderError("Could not initialize the 16 kHz PCM converter.")
        }
        inputFormat = input
        outputFormat = output
        converter.dither = false
        self.converter = converter
        self.writer = writer
    }

    func append(_ batch: AudioBatch) throws {
        if let firstSample {
            let expected = firstSample + Double(inputFrames) / inputFormat.sampleRate
            let gap = batch.startedAt - expected
            if batch.droppedBefore || abs(gap) > 0.5 {
                try finish()
                try writer.interrupt()
                if abs(gap) > 0.5 {
                    try writer.warn("gap", "Input timing shifted by \(String(format: "%.3f", gap)) seconds.")
                }
            }
        }
        if firstSample == nil {
            firstSample = batch.startedAt
        }
        let frames = AVAudioFrameCount(batch.samples.count)
        guard let buffer = AVAudioPCMBuffer(pcmFormat: inputFormat, frameCapacity: frames),
              let channel = buffer.floatChannelData?[0]
        else {
            throw RecorderError("Could not allocate PCM converter input.")
        }
        buffer.frameLength = frames
        batch.samples.withUnsafeBufferPointer { samples in
            if let base = samples.baseAddress {
                channel.update(from: base, count: samples.count)
            }
        }
        try convert(buffer)
        inputFrames += batch.samples.count
    }

    func finish() throws {
        guard firstSample != nil else { return }
        defer {
            converter.reset()
            firstSample = nil
            inputFrames = 0
            outputFrames = 0
        }
        try convert(nil)
    }

    private func convert(_ input: AVAudioPCMBuffer?) throws {
        let expected = ceil(Double(input?.frameLength ?? 0) * outputFormat.sampleRate / inputFormat.sampleRate)
        guard let output = AVAudioPCMBuffer(
            pcmFormat: outputFormat, frameCapacity: AVAudioFrameCount(expected + 1024)
        ), let firstSample else {
            throw RecorderError("Could not allocate PCM converter output.")
        }

        let feed = Input(input)
        while true {
            var error: NSError?
            output.frameLength = 0
            let status = converter.convert(to: output, error: &error) { _, inputStatus in
                feed.take(status: inputStatus)
            }
            guard status != .error else {
                throw error ?? RecorderError("16 kHz PCM conversion failed.")
            }
            if output.frameLength > 0, let channel = output.int16ChannelData?[0] {
                let samples = Array(UnsafeBufferPointer(start: channel, count: Int(output.frameLength)))
                let startedAt = firstSample + Double(outputFrames) / Double(sampleRate)
                try writer.append(samples, startedAt: startedAt)
                outputFrames += samples.count
            }
            if status != .haveData || output.frameLength == 0 {
                break
            }
        }
    }
}
