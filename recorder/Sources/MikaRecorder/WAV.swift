import Darwin
import Foundation

final class RecordDirectory {
    let descriptor: Int32

    init(path: String) throws {
        // A trailing slash or "/." would make the kernel follow a final symlink.
        var path = path
        while path.count > 1 {
            if path.hasSuffix("/") {
                path.removeLast()
            } else if path.hasSuffix("/.") {
                path.removeLast(2)
            } else {
                break
            }
        }
        let fd = open(path.isEmpty ? "/" : path, O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC)
        guard fd >= 0 else {
            throw RecorderError(
                "--out-dir must be an existing directory and cannot be a symbolic link (\(String(cString: strerror(errno))))."
            )
        }
        descriptor = fd
    }

    deinit { _ = close(descriptor) }
}

final class WAVSegment {
    private static let frameLimit = (Int(UInt32.max) - 36) / 2
    let name: String
    let startedAt: Double
    private(set) var frames = 0
    private let partial: String
    private let directory: RecordDirectory
    private let file: FileHandle

    init(track: Track, directory: RecordDirectory, startedAt: Double, sequence: Int) throws {
        let milliseconds = Int64((startedAt * 1000).rounded())
        self.startedAt = Double(milliseconds) / 1000
        name = "\(track.rawValue)-\(milliseconds)-\(String(format: "%06d", sequence)).wav"
        partial = ".\(name).partial"
        self.directory = directory
        let descriptor = openat(
            directory.descriptor, partial, O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW | O_CLOEXEC, 0o600
        )
        guard descriptor >= 0 else {
            throw RecorderError("Cannot create .\(name).partial: \(String(cString: strerror(errno)))")
        }
        file = FileHandle(fileDescriptor: descriptor, closeOnDealloc: true)
        do {
            try file.write(contentsOf: Self.header(frames: 0))
        } catch {
            try? file.close()
            _ = unlinkat(directory.descriptor, partial, 0)
            throw error
        }
    }

    func append(_ samples: ArraySlice<Int16>) throws {
        guard samples.count <= Self.frameLimit - frames else {
            throw RecorderError("\(name) reached the RIFF size limit.")
        }
        // The supported Apple Silicon target stores Int16 in little-endian order.
        try samples.withUnsafeBytes { bytes in
            try file.write(contentsOf: Data(bytes))
        }
        frames += samples.count
    }

    func publish() throws {
        guard frames > 0 else {
            try file.close()
            _ = unlinkat(directory.descriptor, partial, 0)
            return
        }
        // Restore the known-good length if the last write failed partway through.
        try file.truncate(atOffset: UInt64(44 + frames * 2))
        try file.seek(toOffset: 0)
        try file.write(contentsOf: Self.header(frames: frames))
        while fsync(file.fileDescriptor) != 0 {
            if errno != EINTR {
                throw RecorderError("Cannot sync \(name): \(String(cString: strerror(errno)))")
            }
        }
        try file.close()
        let fd = directory.descriptor
        guard renameatx_np(fd, partial, fd, name, UInt32(RENAME_EXCL)) == 0 else {
            throw RecorderError("Cannot publish \(name): \(String(cString: strerror(errno)))")
        }
    }

    private static func header(frames: Int) -> Data {
        var data = Data()
        func append<T: FixedWidthInteger>(_ value: T) {
            var littleEndian = value.littleEndian
            withUnsafeBytes(of: &littleEndian) { data.append(contentsOf: $0) }
        }

        let byteCount = UInt32(frames * 2)
        data.append(contentsOf: "RIFF".utf8)
        append(UInt32(36) + byteCount)
        data.append(contentsOf: "WAVEfmt ".utf8)
        append(UInt32(16))
        append(UInt16(1)) // PCM
        append(UInt16(1))
        append(UInt32(sampleRate))
        append(UInt32(sampleRate * 2))
        append(UInt16(2))
        append(UInt16(16))
        data.append(contentsOf: "data".utf8)
        append(byteCount)
        return data
    }
}

final class TrackWriter {
    private let track: Track
    private let options: RecordOptions
    private let event: ([String: Any]) throws -> Void
    private var segment: WAVSegment?
    private var sequence = 0
    private var silentFrames = 0
    private var warned = false
    private var writtenFrames = 0
    private(set) var nextSampleTime: Double?

    init(_ track: Track, options: RecordOptions, event: @escaping ([String: Any]) throws -> Void) {
        self.track = track
        self.options = options
        self.event = event
    }

    func append(_ samples: [Int16], startedAt: Double) throws {
        let limit = options.duration.map { Int($0 * Double(sampleRate)) } ?? Int.max
        let count = min(samples.count, limit - writtenFrames)
        var offset = 0
        while offset < count {
            let active: WAVSegment
            if let segment {
                active = segment
            } else {
                guard sequence < 999_999 else {
                    throw RecorderError("\(track.rawValue) reached the six-digit segment limit.")
                }
                sequence += 1
                active = try WAVSegment(
                    track: track, directory: options.directory,
                    startedAt: startedAt + Double(offset) / Double(sampleRate),
                    sequence: sequence
                )
                segment = active
            }

            let end = offset + min(count - offset, options.rotationFrames - active.frames)
            let slice = samples[offset..<end]
            try active.append(slice)
            writtenFrames += slice.count
            nextSampleTime = startedAt + Double(end) / Double(sampleRate)
            if track == .system && !warned {
                try measureSilence(slice)
            }
            offset = end
            if active.frames == options.rotationFrames {
                try finish()
            }
        }
    }

    private func measureSilence(_ samples: ArraySlice<Int16>) throws {
        for sample in samples {
            silentFrames = sample == 0 ? silentFrames + 1 : 0
            if silentFrames == sampleRate * 10 {
                warned = true
                try warn(
                    "silent",
                    "System audio has been silent for 10 seconds. Check playback and system audio recording permission."
                )
                break
            }
        }
    }

    func warn(_ code: String, _ message: String) throws {
        try event(["event": "warning", "track": track.rawValue, "code": code, "message": message])
    }

    func interrupt() throws {
        silentFrames = 0
        try finish()
    }

    func finish() throws {
        guard let segment else { return }
        self.segment = nil
        try segment.publish()
        if segment.frames > 0 {
            try event([
                "event": "segment", "track": track.rawValue, "path": segment.name,
                "started_at": segment.startedAt, "frames": segment.frames, "sample_rate": sampleRate,
            ])
        }
    }
}
