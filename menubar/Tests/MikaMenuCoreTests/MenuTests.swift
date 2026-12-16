import Foundation
import Testing

@testable import MikaMenuCore

private let idle = """
  {"schema_version":1,"setup":"ready","config_dir":"/tmp/demo","transcribe":true,
   "active_sessions":0,"recording":{"state":"idle","is_recording":false,"source":null,"session_id":null,"ready_at":null},
   "pending_chunks":0,"processing_chunks":0,"failed_chunks":0,
   "recent_segments":[{"id":1,"recording_id":1,"absolute_start":12.5,"text":"合成"}],
   "devices":{"inputs":[{"uid":"a","name":"Mic","transport":"bltn","input_channels":1,"default":true,"usable":true}],
   "mic":{"uid":"a","name":"Mic","transport":"bltn","reason":"default","message":"Mic"},"message":null},
   "warnings":[],"future":true}
  """
private let external =
  idle
  .replacingOccurrences(of: "\"active_sessions\":0", with: "\"active_sessions\":1")
  .replacingOccurrences(
    of: "\"idle\",\"is_recording\":false,\"source\":null,\"session_id\":null,\"ready_at\":null",
    with:
      "\"recording\",\"is_recording\":true,\"source\":\"both\",\"session_id\":2,\"ready_at\":4.5")
private let ingested = """
  {"schema_version":1,"setup":"ready","config_dir":"/tmp/demo","transcribe":true,
   "active_sessions":2,"external_active_sessions":2,"local_recording_allowed":false,
   "last_audio_at":1234.5,"audio_retention_days":10,
   "recording":{"state":"external","is_recording":true,"source":"external","session_id":null,"ready_at":null},
   "pending_chunks":2,"processing_chunks":1,"failed_chunks":0,
   "recent_segments":[],"devices":null,"warnings":[]}
  """
private let started = """
  {"v":1,"event":"starting","session_id":1,"source":"mic"}
  {"v":1,"event":"ready","session_id":1,"source":"mic","ready_at":12}

  """
private let ended = "{\"v\":1,\"event\":\"capture_ended\",\"session_id\":1}\n"
private let fallback =
  "{\"v\":1,\"event\":\"warning\",\"code\":\"mic_fallback\",\"track\":\"mic\",\"message\":\"別の入力\"}\n"

@MainActor private final class Fake: Runner {
  var time: Double = 0
  var reply = idle
  var calls: [[String]] = []
  var commands: [[String]] { calls.filter { $0.first == "record" } }
  var emit: Receive?
  var input: Pipe?
  var exit: CheckedContinuation<Output, Never>?
  var delay = false
  var blocked: CheckedContinuation<Void, Never>?
  lazy var model = MenuModel(
    configuration: .init(executable: "/tmp/fake"), runner: self,
    now: { [unowned self] in self.time })

  func run(_ config: Configuration, _ args: [String], input: Pipe?, receive: Receive?) async throws
    -> Output
  {
    calls.append(args)
    if args.first == "record" {
      self.input = input
      emit = receive
      return await withCheckedContinuation { exit = $0 }
    }
    let body = Data(reply.utf8)
    if delay { await withCheckedContinuation { blocked = $0 } }
    return Output(code: 0, stdout: body)
  }

  func open() async throws {
    model.panel(true)
    try await wait { self.model.status != nil }
  }
  func finish(_ code: Int32 = 0) async throws {
    exit?.resume(returning: Output(code: code))
    exit = nil
    try await wait { self.model.phase == .idle }
  }
}

@MainActor private func wait(_ predicate: () -> Bool) async throws {
  let deadline = ContinuousClock.now + .seconds(3)
  while !predicate() {
    guard ContinuousClock.now < deadline else { throw ProtocolError.timeout }
    try await Task.sleep(for: .milliseconds(2))
  }
}

@Suite @MainActor struct MenuTests {
  @Test func externalStatusAndLegacyFallback() throws {
    let old = try Status.parse(Data(idle.utf8))
    #expect(old.permitsStart && old.lastAudioAt == nil && old.audioRetentionDays == nil)
    let status = try Status.parse(Data(ingested.utf8))
    #expect(status.recording.state == .external && status.recording.source == .external)
    #expect(!status.permitsStart && status.localRecordingAllowed == false)
    #expect(status.externalActiveSessions == 2 && status.audioRetentionDays == 10)
    #expect(status.lastAudioAt == 1234.5)
    for bad in [
      ingested.replacingOccurrences(of: "sessions\":2,\"local", with: "sessions\":1,\"local"),
      ingested.replacingOccurrences(of: "allowed\":false", with: "allowed\":true"),
      ingested.replacingOccurrences(of: "days\":10", with: "days\":-1"),
      ingested.replacingOccurrences(of: "source\":\"external\"", with: "source\":\"mic\""),
      ingested.replacingOccurrences(of: "1234.5", with: "\"yesterday\""),
    ] {
      #expect(throws: (any Error).self) { try Status.parse(Data(bad.utf8)) }
    }
  }

  @Test func blockedPermissionAtPreflightAndExternalCannotLaunch() async throws {
    let denied = idle.replacingOccurrences(
      of: "\"future\":true", with: "\"local_recording_allowed\":false")
    for blocked in [ingested, denied] {
      let f = Fake()
      try await f.open()
      #expect(f.model.canStart)
      f.reply = blocked
      f.model.start()
      try await wait { f.model.phase == .idle }
      #expect(f.model.status != nil && !f.model.canStart && !f.model.canStop)
      f.model.start()
      f.model.processQueue()
      f.model.stop()
      #expect(f.model.canQuit && f.calls.allSatisfy { $0.first == "status" })
    }
  }

  @Test func viewOnlyAllowsOnlyStatusAndNoDeviceProbes() async throws {
    #expect(Configuration.forcesViewOnly(["MIKA_VIEW_ONLY": "1"]))
    #expect(Configuration.forcesViewOnly(["MIKA_VIEW_ONLY": "True"]))
    #expect(!Configuration.forcesViewOnly(["MIKA_VIEW_ONLY": "0"]))
    for forced in [false, true] {
      let f = Fake()
      f.reply = idle.replacingOccurrences(of: "\"pending_chunks\":0", with: "\"pending_chunks\":1")
      let cfg = Configuration(executable: "/tmp/fake", viewOnly: !forced)
      let m = MenuModel(configuration: cfg, runner: f, forcedViewOnly: forced, now: { f.time })
      m.panel(true)
      try await wait { m.status != nil }
      #expect(m.viewOnly && !m.canStart && !m.canStop && m.canQuit)
      m.start()
      m.stop()
      m.processQueue()
      m.diagnose()
      m.panel(false)
      f.time = 15
      m.tick()
      try await wait { f.calls.count == 2 }
      #expect(f.calls.allSatisfy { $0 == ["status", "--json", "--recent", "0"] })
      m.configure(.init(executable: "/tmp/fake"))
      try await wait { m.status != nil }
      #expect(m.viewOnly == forced && m.canStart != forced)
    }
  }

  @Test func schemaAndSplitLines() throws {
    #expect(try Status.parse(Data(idle.utf8)).devices?.inputs.first?.uid == "a")
    for bad in [
      idle.replacingOccurrences(of: "\"schema_version\":1", with: "\"schema_version\":2"),
      idle.replacingOccurrences(of: "\"source\":null,", with: ""),
      idle.replacingOccurrences(of: "\"pending_chunks\":0", with: "\"pending_chunks\":-1"),
      idle.replacingOccurrences(of: "\"idle\"", with: "\"other\""),
      idle.replacingOccurrences(of: "\"is_recording\":false", with: "\"is_recording\":true"),
    ] {
      #expect(throws: (any Error).self) { try Status.parse(Data(bad.utf8)) }
    }
    var lines = Lines()
    var events: [Event] = []
    for byte in (started + fallback).utf8 {
      events += try lines.append(Data([byte])).map(Event.parse)
    }
    #expect(lines.complete && events.last?.message == "別の入力" && events.count == 3)
    #expect(try lines.append(Data(started.utf8)).count == 2)
  }

  @Test func doubleClickWarningsQuitAndOldChild() async throws {
    let f = Fake()
    try await f.open()
    let m = f.model
    m.start()
    m.start()
    try await wait { f.exit != nil }
    #expect(f.commands == [["record", "--managed", "--source", "mic"]])
    let old = try #require(f.emit)
    old(Data(started.utf8))
    f.time = 8
    m.tick()
    old(Data((started.components(separatedBy: "\n")[1] + "\n" + fallback).utf8))
    #expect(m.phase == .recording && m.warning == "別の入力" && m.elapsed == 8)
    f.reply = external
    m.refresh()
    try await wait { m.status?.activeSessions == 1 }
    #expect(m.source == .mic && m.canStop)
    f.reply = "{"
    m.refresh()
    try await wait { m.status == nil }
    #expect(m.canStop)
    m.requestQuit()
    m.stop()
    #expect(!m.canQuit && m.phase == .stopping)
    #expect(f.input?.fileHandleForReading.availableData.isEmpty == true)
    old(Data(ended.utf8))
    f.time += 40
    m.tick()
    #expect(m.phase == .saving && !m.canQuit && m.elapsed == 8)
    try await f.finish(3)
    old(Data(started.utf8))
    #expect(m.canQuit && m.phase == .idle && m.message?.contains("文字起こし") == true)
  }

  @Test func externalBlocksStartAndStalePreflightIsDiscarded() async throws {
    let f = Fake()
    try await f.open()
    f.reply = external
    f.model.start()
    try await wait { f.model.phase == .idle }
    #expect(!f.model.canStart && !f.model.canStop && f.commands.isEmpty)
    f.reply = idle
    f.model.refresh()
    try await wait { f.model.canStart }
    f.delay = true
    f.model.start()
    try await wait { f.blocked != nil }
    f.model.stop()
    f.delay = false
    f.blocked?.resume()
    f.model.panel(false)
    #expect(f.model.status?.recentSegments.isEmpty == true)
    f.model.panel(true)
    f.model.hidePreview = false
    f.model.setPreviewExpanded(true)
    try await wait { f.model.status?.recentSegments.count == 1 }
    #expect(f.commands.isEmpty)
  }

  @Test func sleepStopsRecordingAndWakeOnlyChecksStatus() async throws {
    let f = Fake()
    try await f.open()
    let m = f.model
    m.panel(false)
    m.selected = .both
    m.start()
    try await wait { f.exit != nil }
    f.emit?(Data(started.replacingOccurrences(of: "mic", with: "both").utf8))
    #expect(m.phase == .recording && m.source == .both)
    m.sleep()
    #expect(m.phase == .stopping)
    f.emit?(Data(ended.utf8))
    try await f.finish()
    let beforeWake = f.calls.count
    f.reply = external
    m.wake()
    try await wait { m.status?.activeSessions == 1 }
    #expect(f.calls.count == beforeWake + 1 && f.calls.last?.first == "status")
    #expect(!m.canStart && !m.canStop && f.commands.count == 1)
  }

  @Test func preferredFallbackStopsAndFailureClearsPreview() async throws {
    let f = Fake()
    try await f.open()
    f.model.preference = "missing"
    try await wait { f.model.devices?.mic != nil }
    #expect(f.model.preferredMicUnavailable)
    f.reply = idle.replacingOccurrences(of: "\"a\"", with: "\"-a\"")
    f.model.preference = "-a"
    f.model.start()
    try await wait { f.exit != nil }
    #expect(!f.model.preferredMicUnavailable)
    #expect(f.calls.contains { $0.first == "status" && $0.contains("--mic-device=-a") })
    #expect(f.commands[0].last == "--mic-device=-a")
    f.model.preference = ""
    #expect(f.model.preference == "-a")
    f.emit?(Data((started + fallback).utf8))
    #expect(f.model.phase == .stopping && f.model.warning != nil)
    f.reply = "not a status"
    try await f.finish(1)
    try await wait { f.model.status == nil }
    #expect(!f.model.canStart)
  }

  @Test func workerIsExplicitAndSingle() async throws {
    let f = Fake()
    f.reply = idle.replacingOccurrences(of: "\"pending_chunks\":0", with: "\"pending_chunks\":1")
    try await f.open()
    f.time = 5000
    f.model.tick()
    #expect(f.calls.allSatisfy { $0.first == "status" })
    f.model.processQueue()
    f.model.processQueue()
    try await wait { !f.model.working }
    #expect(f.calls.filter { $0.first == "worker" } == [["worker", "--once"]])
  }

  @Test func panelPrivacyAndBackgroundPolling() async throws {
    let f = Fake()
    f.reply = idle.replacingOccurrences(of: "\"pending_chunks\":0", with: "\"pending_chunks\":1")
    try await f.open()
    #expect(f.calls == [["status", "--json", "--recent", "0", "--devices"]])
    #expect(f.model.hidePreview && f.model.status?.recentSegments.isEmpty == true)
    f.model.setPreviewExpanded(true)
    #expect(!f.model.previewExpanded)
    f.model.hidePreview = false
    f.time = 3
    f.model.tick()
    try await wait { f.calls.count == 2 }
    #expect(f.calls.last == ["status", "--json", "--recent", "0"])
    f.model.setPreviewExpanded(true)
    try await wait { f.model.status?.recentSegments.count == 1 }
    #expect(f.calls.last == ["status", "--json", "--recent", "5"])
    f.model.panel(false)
    #expect(f.model.status?.recentSegments.isEmpty == true)
    f.time += 14
    f.model.tick()
    #expect(f.calls.count == 3)
    f.time += 1
    f.model.tick()
    try await wait { f.calls.count == 4 }
    #expect(f.calls.last == ["status", "--json", "--recent", "0"])
    #expect(f.model.status?.recentSegments.isEmpty == true)
  }

  @Test func hiddenPreviewDiscardsInFlightSegmentsAndRequestsZero() async throws {
    let f = Fake()
    try await f.open()
    let m = f.model
    m.hidePreview = false
    m.setPreviewExpanded(true)
    try await wait { m.status?.recentSegments.count == 1 }
    f.delay = true
    m.refresh()
    try await wait { f.blocked != nil }
    m.hidePreview = true
    m.refresh()
    #expect(m.status?.recentSegments.isEmpty == true)
    f.delay = false
    f.blocked?.resume()
    try await wait { f.calls.count == 4 }
    #expect(f.calls.last == ["status", "--json", "--recent", "0"])
    #expect(m.status?.recentSegments.isEmpty == true)
    m.hidePreview = false
    m.setPreviewExpanded(true)
    try await wait { m.status?.recentSegments.count == 1 }
    #expect(f.calls.last == ["status", "--json", "--recent", "5"])
  }

  @Test func externalSystemAudioCannotBeControlledFromPanel() async throws {
    let f = Fake()
    f.reply = external.replacingOccurrences(of: "both", with: "system")
    try await f.open()
    let m = f.model
    #expect(m.status?.recording.source == .system && m.source == nil)
    #expect(!m.canStart && !m.canStop)
    m.start()
    m.stop()
    m.requestQuit()
    #expect(m.canQuit && f.commands.isEmpty && m.status?.recording.state == .recording)
  }

  @Test func meetingAndCancellationBeforeReady() async throws {
    let f = Fake()
    try await f.open()
    f.model.selected = .both
    f.model.start()
    try await wait { f.exit != nil }
    #expect(f.commands == [["record", "--managed", "--source", "both"]])
    f.emit?(
      Data(started.replacingOccurrences(of: "mic", with: "both").prefix(while: { $0 != "\n" }).utf8)
    )
    f.emit?(Data([10]))
    f.model.stop()
    try await f.finish()
    #expect(f.model.message == nil && f.model.canQuit)
  }
}

// Tests running real subprocesses share the parent environment.
@Suite(.serialized) @MainActor struct ProcessRunnerTests {
  @Test func environmentForcesViewOnlyAtLaunch() async throws {
    let previous = ProcessInfo.processInfo.environment["MIKA_VIEW_ONLY"]
    defer {
      if let previous { setenv("MIKA_VIEW_ONLY", previous, 1) }
      else { unsetenv("MIKA_VIEW_ONLY") }
    }
    let runner = ProcessRunner()
    let config = Configuration(executable: "/usr/bin/true", viewOnly: false)
    try #require(setenv("MIKA_VIEW_ONLY", "1", 1) == 0)
    for command in ["record", "stop", "worker", "doctor"] {
      await #expect(throws: ProtocolError.invalid) {
        try await runner.run(config, [command])
      }
    }
    let status = try await runner.run(config, ["status", "--json"])
    #expect(status.code == 0)
  }

  @Test func drainsLargeStderrWhileWaitingForEOF() async throws {
    let runner = ProcessRunner()
    let pipe = Pipe()
    let script =
      "dd if=/dev/zero bs=65536 count=40 >&2 2>/dev/null; echo ready; cat >/dev/null; echo done"
    var data = Data()
    let result = try await runner.run(.init(executable: "/bin/sh"), ["-c", script], input: pipe) {
      block in
      data.append(block)
      if data.count == 6 { try? pipe.fileHandleForWriting.close() }
    }
    #expect(result.code == 0 && result.stderr.count >= 1_048_576)
    #expect(String(decoding: data, as: UTF8.self) == "ready\ndone\n")
  }
}

@Test @MainActor func manualCandidatesRespectTrustAndExplicitSelection() async throws {
  let fm = FileManager.default
  let home = fm.temporaryDirectory.appendingPathComponent(UUID().uuidString)
  defer { try? fm.removeItem(at: home) }
  let app = home.appendingPathComponent("checkout/menubar/.build/Mika.app")
  let file = home.appendingPathComponent("Library/Application Support/Mika/cli.json")
  let hint = home.appendingPathComponent("テスト env/bin/mika")
  let checkout = home.appendingPathComponent("checkout/.venv/bin/mika")
  let tool = home.appendingPathComponent(".local/bin/mika")
  let manifest = home.appendingPathComponent("checkout/menubar/Package.swift")
  for path in [file, hint, checkout, tool, manifest] {
    try fm.createDirectory(
      at: path.deletingLastPathComponent(), withIntermediateDirectories: true,
      attributes: [.posixPermissions: 0o700])
    try Data().write(to: path)
    try fm.setAttributes([.posixPermissions: 0o700], ofItemAtPath: path.path)
  }
  func write(_ environment: [String: String], mode: Int = 0o600, viewOnly: Bool? = nil) throws {
    var suggestion: [String: Any] = ["cli": hint.path, "environment": environment]
    if let viewOnly { suggestion["view_only"] = viewOnly }
    try JSONSerialization.data(withJSONObject: suggestion)
      .write(to: file)
    try fm.setAttributes([.posixPermissions: mode], ofItemAtPath: file.path)
  }
  // uv tool links often point into a separate private environment.
  try fm.removeItem(at: tool)
  try fm.createSymbolicLink(at: tool, withDestinationURL: hint)
  let overrides = ["MIKA_DATA_DIR": home.path]
  try write(overrides)
  let empty = Configuration(executable: "")
  let list = empty.candidates(home: home, app: app)
  #expect(list.map(\.executable) == [hint.path, checkout.path, tool.path])
  let first = try #require(list.first)
  #expect(first.overrides == overrides)
  #expect(!first.viewOnly)
  try write(overrides, viewOnly: true)
  let monitor = try #require(empty.candidates(home: home, app: app).first)
  #expect(monitor.viewOnly && monitor.overrides == overrides)
  #expect(first.environment["HF_HUB_OFFLINE"] == "1")
  #expect(first.environment["HF_HUB_DISABLE_TELEMETRY"] == "1")
  #expect(Configuration(executable: "/missing").candidates(home: home, app: app).isEmpty)
  let fake = Fake()
  let model = MenuModel(configuration: empty, runner: fake, now: { 0 })
  model.refresh(devices: true)
  await Task.yield()
  #expect(fake.calls.isEmpty)
  model.configure(first)
  for _ in 0..<100 where fake.calls.isEmpty { await Task.yield() }
  #expect(fake.calls.first?.contains("--devices") == true)
  #expect(fake.calls.first?.first == "status")
  model.configure(monitor)
  try await wait { model.status != nil }
  #expect(model.viewOnly && !model.canStart && fake.calls.last?.contains("--devices") == false)
  try write(["DYLD_INSERT_LIBRARIES": "/invalid"])
  #expect(empty.candidates(home: home, app: app).first?.executable == checkout.path)
  try write(["MIKA_CONFIG": "relative"])
  #expect(empty.candidates(home: home, app: app).count == 2)
  try write(overrides, mode: 0o644)
  try fm.setAttributes([.posixPermissions: 0o600], ofItemAtPath: checkout.path)
  #expect(empty.candidates(home: home, app: app).map(\.executable) == [tool.path])
  try fm.removeItem(at: file)
  try fm.createSymbolicLink(at: file, withDestinationURL: checkout)
  #expect(empty.candidates(home: home, app: app).count == 1)
}

@MainActor private struct LaunchFixture {
  let home = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
  let suite = "MikaMenuTests." + UUID().uuidString
  let defaults: UserDefaults
  var file: URL { home.appendingPathComponent("Library/Application Support/Mika/cli.json") }
  var cli: URL { home.appendingPathComponent("env/bin/mika") }
  var overrides: [String: String] {
    ["MIKA_HOME": home.path, "MIKA_CONFIG": home.appendingPathComponent("demo.toml").path]
  }

  init() throws {
    defaults = try #require(UserDefaults(suiteName: suite))
    for path in [file, cli] {
      try FileManager.default.createDirectory(
        at: path.deletingLastPathComponent(), withIntermediateDirectories: true,
        attributes: [.posixPermissions: 0o700])
    }
    try Data().write(to: cli)
    try FileManager.default.setAttributes([.posixPermissions: 0o700], ofItemAtPath: cli.path)
  }

  func writeHint(viewOnly: Bool? = nil, mode: Int = 0o600) throws {
    var hint: [String: Any] = ["cli": cli.path, "environment": overrides]
    if let viewOnly { hint["view_only"] = viewOnly }
    try JSONSerialization.data(withJSONObject: hint).write(to: file)
    try FileManager.default.setAttributes([.posixPermissions: mode], ofItemAtPath: file.path)
  }

  func launch() -> Configuration { .atLaunch(defaults: defaults, home: home) }

  func cleanUp() {
    defaults.removePersistentDomain(forName: suite)
    try? FileManager.default.removeItem(at: home)
  }
}

@Suite @MainActor struct LaunchTests {
  @Test(arguments: [false, true])
  func firstLaunchSavesHintAndChecksStatus(viewOnly: Bool) async throws {
    let fixture = try LaunchFixture()
    defer { fixture.cleanUp() }
    try fixture.writeHint(viewOnly: viewOnly ? true : nil)
    let config = fixture.launch()
    #expect(config == Configuration(
      executable: fixture.cli.path, overrides: fixture.overrides, viewOnly: viewOnly))
    let fake = Fake()
    let model = MenuModel(configuration: config, runner: fake, now: { 0 })
    #expect(!model.checkedConnection)
    model.refresh(devices: true)
    try await wait { model.checkedConnection }
    #expect(model.status != nil && model.viewOnly == viewOnly && model.canStart != viewOnly)
    let expected = ["status", "--json", "--recent", "0"] + (viewOnly ? [] : ["--devices"])
    #expect(fake.calls == [expected])
    try fixture.writeHint(viewOnly: !viewOnly)
    #expect(fixture.launch() == config)
  }

  @Test func failedStatusKeepsTheConnectionForRetry() async throws {
    let fixture = try LaunchFixture()
    defer { fixture.cleanUp() }
    try fixture.writeHint(viewOnly: true)
    let fake = Fake()
    fake.reply = "invalid"
    let model = MenuModel(configuration: fixture.launch(), runner: fake, now: { 0 })
    model.refresh(devices: true)
    try await wait { model.checkedConnection }
    #expect(model.status == nil && model.viewOnly && !model.canStart)
    #expect(model.configuration.executable == fixture.cli.path)
    fake.reply = ingested
    model.refresh(devices: true)
    try await wait { model.status?.recording.state == .external }
    #expect(model.viewOnly && !model.canStop && fake.calls.count == 2)
    #expect(fake.calls.allSatisfy { $0 == ["status", "--json", "--recent", "0"] })
  }

  @Test func existingSelectionWinsEvenWhenUnavailable() throws {
    let fixture = try LaunchFixture()
    defer { fixture.cleanUp() }
    let saved = Configuration(executable: "/missing", overrides: ["MIKA_HOME": fixture.home.path])
    saved.save(to: fixture.defaults)
    try fixture.writeHint(viewOnly: true)
    #expect(fixture.launch() == saved)
  }

  @Test func missingOrUntrustedHintNeverRunsOtherCandidates() async throws {
    let fixture = try LaunchFixture()
    defer { fixture.cleanUp() }
    let fm = FileManager.default
    let tool = fixture.home.appendingPathComponent(".local/bin/mika")
    try fm.createDirectory(at: tool.deletingLastPathComponent(), withIntermediateDirectories: true)
    try fm.copyItem(at: fixture.cli, to: tool)
    let empty = Configuration(executable: "")
    #expect(empty.candidates(home: fixture.home, app: fixture.home).first?.executable == tool.path)
    #expect(fixture.launch() == empty)
    try fixture.writeHint(mode: 0o644)
    #expect(fixture.launch() == empty)
    try fixture.writeHint()
    try Data("{".utf8).write(to: fixture.file)
    #expect(fixture.launch() == empty)
    try fixture.writeHint()
    try fm.setAttributes([.posixPermissions: 0o722], ofItemAtPath: fixture.cli.path)
    let config = fixture.launch()
    #expect(config == empty && fixture.defaults.object(forKey: "cli") == nil)
    let fake = Fake()
    let model = MenuModel(configuration: config, runner: fake, now: { 0 })
    model.refresh(devices: true)
    model.panel(true)
    await Task.yield()
    #expect(fake.calls.isEmpty && !model.canStart && !model.checkedConnection)
  }
}
