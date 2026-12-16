import Foundation

public struct Configuration: Equatable, Sendable {
  public var executable: String
  public var overrides: [String: String]
  public var viewOnly: Bool

  public init(executable: String, overrides: [String: String] = [:], viewOnly: Bool = false) {
    self.executable = executable
    self.overrides = overrides
    self.viewOnly = viewOnly
  }

  public static func forcesViewOnly(_ environment: [String: String]) -> Bool {
    guard let value = environment["MIKA_VIEW_ONLY"] else { return false }
    return ["1", "true", "yes", "on"].contains(
      value.trimmingCharacters(in: .whitespacesAndNewlines).lowercased())
  }

  var environment: [String: String] {
    var env = [
      "HOME": ProcessInfo.processInfo.environment["HOME"] ?? NSHomeDirectory(),
      "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
      "HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1", "HF_HUB_DISABLE_TELEMETRY": "1",
      "LANG": "en_US.UTF-8", "PYTHONUTF8": "1",
    ]
    for key in Self.keys {
      if let path = overrides[key], !path.isEmpty { env[key] = path }
    }
    return env
  }
}

struct Output: Sendable {
  let code: Int32
  var stdout = Data()
  var stderr = Data()
}

typealias Receive = @MainActor @Sendable (Data) -> Void

protocol Runner: Sendable {
  func run(
    _ config: Configuration, _ args: [String], input: Pipe?,
    receive: Receive?
  ) async throws -> Output
}

actor ProcessRunner: Runner {
  // Only status/doctor have a deadline. Commands that save audio or drain a queue
  // must finish their own cleanup, even when the app is quitting.
  func run(
    _ config: Configuration, _ args: [String], input: Pipe? = nil,
    receive: Receive? = nil
  ) async throws -> Output {
    let viewOnly =
      config.viewOnly || Configuration.forcesViewOnly(ProcessInfo.processInfo.environment)
    guard !viewOnly || args.first == "status",
      config.executable.hasPrefix("/"),
      config.overrides.values.allSatisfy({ $0.isEmpty || $0.hasPrefix("/") })
    else { throw ProtocolError.invalid }
    let process = Process()
    process.executableURL = URL(fileURLWithPath: config.executable)
    process.environment = config.environment
    process.arguments = args
    let out = Pipe()
    let err = Pipe()
    process.standardOutput = out
    process.standardError = err
    if let input {
      process.standardInput = input
    } else {
      process.standardInput = FileHandle.nullDevice
    }

    let (exit, continuation) = AsyncStream<Int32>.makeStream()
    process.terminationHandler = { child in
      continuation.yield(child.terminationReason == .exit ? child.terminationStatus : -1)
      continuation.finish()
    }
    try process.run()
    async let stdout = Self.drain(out.fileHandleForReading, receive: receive)
    // Managed recordings can run for days. Keep the final diagnostics for retry decisions.
    async let stderr = Self.drain(err.fileHandleForReading, receive: nil, keepTail: receive != nil)
    let timeout = Task {
      guard args.first == "status" || args.first == "doctor" else { return }
      try await Task.sleep(for: .seconds(args.first == "status" ? 8 : 20))
      if process.isRunning {
        process.terminate()
        try await Task.sleep(for: .seconds(1))
        if process.isRunning { kill(process.processIdentifier, SIGKILL) }
      }
    }
    defer { timeout.cancel() }
    for await code in exit {
      return await Output(code: code, stdout: stdout, stderr: stderr)
    }
    throw CancellationError()
  }

  // Two independent blocking readers keep full stderr pipes from stalling JSONL.
  private static func drain(_ handle: FileHandle, receive: Receive?, keepTail: Bool = false) async -> Data {
    let (stream, chunks) = AsyncStream<Data>.makeStream()
    DispatchQueue.global(qos: .utility).async {
      defer { chunks.finish() }
      while true {
        let block = handle.availableData
        if block.isEmpty { return }
        chunks.yield(block)
      }
    }
    var data = Data()
    for await block in stream {
      if let receive {
        await receive(block)
      } else if keepTail {
        data.append(block)
        if data.count > 1_048_576 { data.removeFirst(data.count - 1_048_576) }
      } else if data.count < 1_048_576 {
        data.append(block)
      }
    }
    return data
  }
}
