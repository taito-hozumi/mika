import Foundation

public enum Source: String, Codable, Sendable {
  case mic, both, system, external
}

public enum Capture: String, Decodable, Sendable {
  case idle, starting, recording, stopping, external, unknown
}

// A required JSON key whose value may explicitly be null.
@propertyWrapper public struct Nullable<T: Decodable & Sendable>: Decodable, Sendable {
  public let wrappedValue: T?
  public init(from decoder: Decoder) throws {
    let value = try decoder.singleValueContainer()
    wrappedValue = value.decodeNil() ? nil : try value.decode(T.self)
  }
}

public struct Recording: Decodable, Sendable {
  public let state: Capture
  public let micSuspended: Bool?
  public let yieldReason: String?
  @Nullable public var isRecording: Bool?
  @Nullable public var source: Source?
  @Nullable public var sessionId: Int?
  @Nullable public var readyAt: Double?
}

public struct Segment: Identifiable, Decodable, Sendable {
  public let id, recordingId: Int
  public let absoluteStart: Double
  public let text: String
}

public struct Warning: Decodable, Sendable {
  public let code, message: String
  @Nullable public var track: Source?
}

public struct Devices: Decodable, Sendable {
  public struct Input: Decodable, Sendable {
    public let uid, name: String
    @Nullable public var transport: String?
    @Nullable public var inputChannels: Int?
    public let usable: Bool
    let `default`: Bool
    public let unusableReason: String?
  }

  public struct Candidate: Decodable, Sendable {
    public let uid, name, reason, message: String
    @Nullable public var transport: String?
  }

  public let inputs: [Input]
  @Nullable public var mic: Candidate?
  @Nullable public var message: String?
}

enum ProtocolError: Error { case invalid, timeout }

public struct Status: Decodable, Sendable {
  public enum Setup: String, Decodable, Sendable { case missing, ready }
  let schemaVersion: Int
  public let setup: Setup
  public let configDir: String
  public let transcribe: Bool
  public let activeSessions, pendingChunks, processingChunks, failedChunks: Int
  public let externalActiveSessions, audioRetentionDays: Int?
  public let localRecordingAllowed: Bool?
  public let lastAudioAt: Double?
  public let recording: Recording
  public var recentSegments: [Segment]
  @Nullable public var devices: Devices?
  public let warnings: [Warning]

  // Older schema 1 CLIs have no permission field. Never infer permission from a
  // partially upgraded response, or let a stray true override an active session.
  public var permitsStart: Bool {
    let legacy = externalActiveSessions == nil && audioRetentionDays == nil && lastAudioAt == nil
    guard setup == .ready else { return false }
    if recording.state == .external { return localRecordingAllowed == true }
    return recording.state == .idle && activeSessions == 0 && (localRecordingAllowed ?? legacy)
  }

  static func parse(_ data: Data) throws -> Status {
    let decoder = JSONDecoder()
    decoder.keyDecodingStrategy = .convertFromSnakeCase
    let s = try decoder.decode(Self.self, from: data)
    let r = s.recording
    let counts = [s.activeSessions, s.pendingChunks, s.processingChunks, s.failedChunks]
    guard s.schemaVersion == 1, s.configDir.hasPrefix("/"), counts.allSatisfy({ $0 >= 0 }),
      s.recentSegments.count <= 5,
      s.recentSegments.allSatisfy({ $0.id > 0 && $0.recordingId > 0 && !$0.text.isEmpty }),
      (0...s.activeSessions).contains(s.externalActiveSessions ?? 0),
      (s.audioRetentionDays ?? 0) >= 0,
      r.micSuspended != true || r.source == .both,
      s.warnings.allSatisfy({ $0.track != .both && $0.track != .external && !$0.code.isEmpty }),
      s.devices?.mic?.uid.isEmpty != true,
      s.devices?.inputs.allSatisfy({ !$0.uid.isEmpty && ($0.inputChannels ?? 1) > 0 }) != false
    else { throw ProtocolError.invalid }
    if s.setup == .missing {
      guard r.state == .unknown, counts.allSatisfy({ $0 == 0 }), s.recentSegments.isEmpty
      else { throw ProtocolError.invalid }
    }
    switch r.state {
    case .idle, .unknown:
      guard r.source == nil, r.sessionId == nil, r.readyAt == nil,
        r.isRecording == (r.state == .idle ? false : nil),
        r.state != .idle || s.activeSessions == 0
      else { throw ProtocolError.invalid }
    case .external:
      guard s.activeSessions > 0, s.externalActiveSessions == s.activeSessions,
        r.source == .external, r.isRecording == true, r.sessionId == nil, r.readyAt == nil,
        s.localRecordingAllowed == false
          || (r.micSuspended == false && s.localRecordingAllowed == true)
      else { throw ProtocolError.invalid }
    case .starting, .recording, .stopping:
      guard s.activeSessions - (s.externalActiveSessions ?? 0) == 1,
        s.localRecordingAllowed != true,
        (r.sessionId ?? 0) > 0, r.source != nil, r.source != .external,
        r.isRecording == (r.state == .recording ? true : nil),
        r.state != .recording || r.readyAt != nil,
        r.state != .starting || r.readyAt == nil
      else { throw ProtocolError.invalid }
    }
    return s
  }
}

struct Event: Decodable, Sendable {
  enum Kind: String, Decodable { case starting, ready, warning, capture_ended, mic_state }
  enum MicState: String, Decodable { case active, suspended, failed }
  let state: MicState?
  let yieldReason: String?
  let v: Int
  let event: Kind
  let restarting: Bool?
  let sessionId: Int?
  let source: Source?
  let readyAt: Double?
  let code, message: String?

  static func parse(_ line: Data) throws -> Event {
    let decoder = JSONDecoder()
    decoder.keyDecodingStrategy = .convertFromSnakeCase
    let e = try decoder.decode(Self.self, from: line)
    guard e.v == 1 else { throw ProtocolError.invalid }
    return e
  }
}

struct Lines {
  private var buffer = Data()

  mutating func append(_ bytes: Data) throws -> [Data] {
    buffer.append(bytes)
    var lines: [Data] = []
    while let end = buffer.firstIndex(of: 10) {
      lines.append(Data(buffer[..<end]))
      buffer.removeSubrange(...end)
    }
    guard buffer.count < 65536 else { throw ProtocolError.invalid }
    return lines
  }

  var complete: Bool { buffer.isEmpty }
}
