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
private let bothStarted = started.replacingOccurrences(of: "mic", with: "both")
private let suspended = """
  {"v":1,"event":"mic_state","session_id":1,"state":"suspended","yield_reason":"busy","request_id":null}

  """
private let allowed = idle.replacingOccurrences(
  of: "\"future\":true", with: "\"local_recording_allowed\":true,\"audio_retention_days\":10")
private let fallback =
  "{\"v\":1,\"event\":\"warning\",\"code\":\"mic_fallback\",\"track\":\"mic\",\"message\":\"別の入力\"}\n"

@MainActor private final class Fake: Runner {
  var time: Double = 0
  var wall: Double = 1_700_000_000
  var defaults: UserDefaults?
  var reply = idle
  var calls: [[String]] = []
  var commands: [[String]] { calls.filter { $0.first == "record" } }
  var emit: Receive?
  var input: Pipe?
  var exit: CheckedContinuation<Output, Never>?
  var delay = false
  var blocked: CheckedContinuation<Void, Never>?
  lazy var model = MenuModel(
    configuration: .init(executable: "/tmp/fake"), runner: self, defaults: defaults,
    wallTime: { [unowned self] in self.wall },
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
  func complete(_ code: Int32 = 0, error: String = "") {
    exit?.resume(returning: Output(code: code, stderr: Data(error.utf8)))
    exit = nil
  }
  func finish(_ code: Int32 = 0, error: String = "") async throws {
    complete(code, error: error)
    try await wait { self.model.phase == .idle }
  }

  func begin(alwaysOn: Bool = true) async throws {
    reply = allowed
    try await open()
    if alwaysOn { model.alwaysOn = true } else { model.start() }
    try await wait { self.exit != nil }
    emit?(Data((model.selected == .both ? bothStarted : started).utf8))
    try #require(model.phase == .recording)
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
  @Test func externalLocalSlotAndSuspensionStatus() async throws {
    let f = Fake()
    f.reply = allowed
      .replacingOccurrences(of: "\"active_sessions\":0", with: "\"active_sessions\":2,\"external_active_sessions\":2")
      .replacingOccurrences(of: "\"idle\",\"is_recording\":false,\"source\":null",
        with: "\"external\",\"is_recording\":true,\"source\":\"external\",\"mic_suspended\":false")
    try await f.open()
    #expect(f.model.canStart && !f.model.canStop)
    f.model.start()
    try await wait { f.exit != nil }
    f.model.stop()
    try await f.finish()
    f.reply = external.replacingOccurrences(of: "\"ready_at\":4.5",
      with: "\"ready_at\":4.5,\"mic_suspended\":true,\"yield_reason\":\"another device\"")
    f.model.refresh()
    try await wait { f.model.micSuspended }
    #expect(f.model.yieldReason == "another device" && !f.model.canStop)
    f.model.overrideYield()
    #expect(!f.model.overridePending && f.commands.count == 1)
  }

  @Test func manualStopPersistsEvenWhenAlwaysOnIsToggled() async throws {
    let fixture = try LaunchFixture()
    defer { fixture.cleanUp() }
    fixture.defaults.set(true, forKey: "meetingConfirmed")
    let f = Fake()
    f.defaults = fixture.defaults
    #expect(!f.model.alwaysOn && !f.model.manuallyStopped)
    f.model.selected = .both
    try await f.begin()
    f.model.stop()
    #expect(AlwaysOnPolicy(defaults: fixture.defaults).manuallyStopped)
    f.emit?(Data(ended.utf8))
    try await f.finish()
    let next = Fake()
    next.defaults = UserDefaults(suiteName: fixture.suite)
    let m = next.model
    #expect(m.alwaysOn && m.manuallyStopped && m.selected == .both)
    m.alwaysOn = false
    m.alwaysOn = true
    try await next.open()
    m.sleep()
    m.wake()
    next.wall += 86400
    m.tick()
    #expect(m.phase == .idle && next.commands.isEmpty)
    m.start()
    try await wait { next.exit != nil }
    #expect(!AlwaysOnPolicy(defaults: fixture.defaults).manuallyStopped)
    #expect(next.commands.first?.last == "both")
    m.requestQuit()
    try await next.finish()
    #expect(!AlwaysOnPolicy(defaults: fixture.defaults).manuallyStopped)
  }

  @Test func morningMeansTheNextSix() throws {
    var calendar = Calendar(identifier: .gregorian)
    calendar.timeZone = try #require(TimeZone(identifier: "Asia/Tokyo"))
    for (hour, minute, expectedDay) in [(0, 0, 7), (5, 59, 7), (6, 0, 8), (23, 59, 8)] {
      let date = try #require(calendar.date(from: DateComponents(
        year: 2026, month: 3, day: 7, hour: hour, minute: minute)))
      let target = calendar.date(from: DateComponents(year: 2026, month: 3, day: expectedDay, hour: 6))
      #expect(PauseDuration.morning.deadline(from: date, calendar: calendar) == target)
    }
  }

  @Test func deadlinesUseLocalTomorrowAcrossDaylightSaving() throws {
    var calendar = Calendar(identifier: .gregorian)
    calendar.timeZone = try #require(TimeZone(identifier: "America/Los_Angeles"))
    let date = try #require(calendar.date(from: DateComponents(year: 2026, month: 3, day: 7, hour: 22)))
    let deadlines = PauseDuration.allCases.map { $0.deadline(from: date, calendar: calendar) }
    #expect(deadlines.map { $0.timeIntervalSince(date) } == [1800, 3600, 7200, 10800, 25200])
    #expect(calendar.component(.hour, from: deadlines[4]) == 6)
  }

  @Test(arguments: [true, false])
  func pauseSurvivesRelaunchAndConsumesOneDeadline(alwaysOn: Bool) async throws {
    let fixture = try LaunchFixture()
    defer { fixture.cleanUp() }
    let f = Fake()
    f.defaults = fixture.defaults
    try await f.begin(alwaysOn: alwaysOn)
    f.model.pause(.halfHour)
    f.emit?(Data(ended.utf8))
    try await f.finish()
    #expect(f.model.paused && f.model.remaining == 1800 && !f.model.manuallyStopped)
    f.model.requestQuit()
    let next = Fake()
    next.defaults = fixture.defaults
    next.wall += 1799
    let m = next.model
    m.tick()
    #expect(m.paused && m.remaining == 1 && next.commands.isEmpty)
    m.sleep()
    next.wall += 5
    m.tick()
    #expect(m.phase == .idle)
    m.wake()
    m.wake()
    m.tick()
    try await wait { next.exit != nil }
    next.emit?(Data(started.utf8))
    #expect(!m.paused && AlwaysOnPolicy(defaults: fixture.defaults).pauseUntil == nil)
    m.tick()
    #expect(next.commands.count == 1)
    m.requestQuit()
    next.emit?(Data(ended.utf8))
    try await next.finish()
    #expect(AlwaysOnPolicy(defaults: fixture.defaults).due(at: next.wall) == alwaysOn)
  }

  @Test func manualResumeClearsDeadlineAndCannotRestartTwice() async throws {
    let f = Fake()
    try await f.begin(alwaysOn: false)
    f.model.pause(.hour)
    f.emit?(Data(ended.utf8))
    try await f.finish()
    f.wall += 1
    f.model.tick()
    #expect(f.model.remaining == 3599)
    f.model.start()
    f.model.start()
    try await wait { f.exit != nil }
    f.emit?(Data(started.utf8))
    f.model.sleep()
    f.emit?(Data(ended.utf8))
    try await f.finish()
    f.wall += 5000
    f.model.wake()
    f.model.tick()
    #expect(!f.model.paused && f.model.phase == .idle && f.commands.count == 2)
  }

  @Test func expiredPauseAtLaunchSurvivesInterruptedStartup() async throws {
    let fixture = try LaunchFixture()
    defer { fixture.cleanUp() }
    let f = Fake()
    f.defaults = fixture.defaults
    var policy = AlwaysOnPolicy(defaults: fixture.defaults)
    policy.pause(until: f.wall - 1)
    let m = f.model
    m.tick()
    m.tick()
    try await wait { f.exit != nil }
    #expect(m.phase == .starting && f.commands.count == 1)
    m.sleep()
    m.wake()
    #expect(m.phase == .stopping && !m.manuallyStopped)
    f.complete()
    try await wait { f.exit != nil && f.commands.count == 2 }
    f.emit?(Data(started.utf8))
    #expect(AlwaysOnPolicy(defaults: fixture.defaults).pauseUntil == nil)
    m.sleep()
    f.emit?(Data(ended.utf8))
    try await f.finish()
    m.wake()
    m.tick()
    #expect(m.phase == .idle && f.commands.count == 2)
  }

  @Test func disablingAlwaysOnCancelsPendingAutomaticCheck() async throws {
    let f = Fake()
    f.delay = true
    f.model.alwaysOn = true
    try await wait { f.blocked != nil }
    f.model.alwaysOn = false
    f.delay = false
    f.blocked?.resume()
    f.model.wake()
    try await wait { f.model.status != nil }
    #expect(f.commands.isEmpty && !f.model.manuallyStopped)
  }

  @Test func managedBothCanStartSuspendedWithoutMicCandidate() async throws {
    let f = Fake()
    f.reply = allowed
      .replacingOccurrences(of: "\"state\":\"idle\"", with: "\"state\":\"idle\",\"mic_suspended\":false")
      .replacingOccurrences(of: #""mic":{"uid":"a","name":"Mic","transport":"bltn","reason":"default","message":"Mic"}"#,
        with: #""mic":null"#)
    try await f.open()
    #expect(f.model.devices?.mic == nil)
    f.model.selected = .both
    f.model.start()
    try await wait { f.exit != nil }
    f.emit?(Data((bothStarted + suspended).utf8))
    #expect(f.model.phase == .recording && f.model.micSuspended)
    f.model.stop()
    f.emit?(Data(ended.utf8))
    try await f.finish()
  }

  @Test func wakeWaitsForManagedExitAndIgnoresOldEvents() async throws {
    let f = Fake()
    try await f.begin()
    let old = try #require(f.emit)
    let m = f.model
    m.sleep()
    m.wake()
    m.wake()
    #expect(f.input?.fileHandleForReading.availableData.isEmpty == true)
    #expect(!m.manuallyStopped && m.phase == .stopping)
    old(Data(ended.utf8))
    m.tick()
    #expect(m.phase == .saving && f.commands.count == 1)
    f.complete()
    try await wait { f.commands.count == 2 && f.exit != nil }
    old(Data(ended.utf8))
    f.emit?(Data(started.utf8))
    m.tick()
    #expect(m.phase == .recording && f.commands.count == 2)
    m.requestQuit()
    f.emit?(Data(ended.utf8))
    try await f.finish()
    #expect(m.canQuit && !m.manuallyStopped)
  }

  @Test func sleepCancelsPendingCheckAndWakeRechecks() async throws {
    let f = Fake()
    f.delay = true
    f.model.alwaysOn = true
    try await wait { f.blocked != nil }
    f.model.sleep()
    f.model.wake()
    f.delay = false
    f.blocked?.resume()
    try await wait { f.exit != nil }
    #expect(f.calls.filter { $0.first == "status" }.count == 2 && f.commands.count == 1)
    f.model.stop()
    try await f.finish()
  }

  @Test(arguments: ["starting", "recording", "stopping"])
  func localContentionPreservesExpiredPause(state: String) async throws {
    let f = Fake()
    try await f.begin(alwaysOn: false)
    f.model.pause(.halfHour)
    f.emit?(Data(ended.utf8))
    try await f.finish()
    f.reply = external
      .replacingOccurrences(of: "\"state\":\"recording\"", with: "\"state\":\"\(state)\"")
      .replacingOccurrences(of: "\"is_recording\":true",
        with: "\"is_recording\":\(state == "recording" ? "true" : "null")")
      .replacingOccurrences(of: "\"ready_at\":4.5",
        with: "\"ready_at\":\(state == "starting" ? "null" : "4.5")")
      .replacingOccurrences(of: "\"future\":true", with: "\"local_recording_allowed\":false")
    f.wall += 1800
    f.model.tick()
    try await wait { f.model.message != nil }
    #expect(f.model.paused && f.model.status?.recording.state.rawValue == state)
    f.reply = allowed
    f.wall += 29
    f.model.tick()
    #expect(f.model.phase == .idle)
    f.wall += 1
    f.model.tick()
    try await wait { f.exit != nil }
    try await f.finish(1, error: "a local recording session is already open")
    #expect(f.model.paused && f.model.message?.contains("60秒") == true)
    f.wall += 60
    f.model.tick()
    try await wait { f.exit != nil }
    f.emit?(Data(started.utf8))
    #expect(f.model.phase == .recording && !f.model.paused)
    f.model.stop()
    f.emit?(Data(ended.utf8))
    try await f.finish()
  }

  @Test(arguments: [true, false])
  func recoverableSessionPermitsWorkerAndStart(automatic: Bool) async throws {
    let f = Fake()
    f.reply = allowed.replacingOccurrences(of: "\"pending_chunks\":0",
      with: "\"recoverable_sessions\":1,\"pending_chunks\":1")
    try await f.open()
    #expect(f.model.canStart)
    f.model.processQueue()
    try await wait { !f.model.working }
    #expect(f.calls.contains(["worker", "--once"]))
    if automatic { f.model.alwaysOn = true } else { f.model.start() }
    try await wait { f.exit != nil }
    #expect(f.commands == [["record", "--managed", "--source", "mic"]])
    f.model.stop()
    try await f.finish()
  }

  @Test func unverifiedSessionBlocksBeforeAndAfterLaunch() async throws {
    let f = Fake()
    f.reply = allowed
      .replacingOccurrences(of: "\"idle\",\"is_recording\":false", with: "\"unknown\",\"is_recording\":null")
      .replacingOccurrences(of: "\"local_recording_allowed\":true", with: "\"local_recording_allowed\":false")
      .replacingOccurrences(of: "\"warnings\":[]",
        with: #""warnings":[{"code":"session_unverified","track":null,"message":"unverified"}]"#)
    f.model.alwaysOn = true
    try await wait { f.model.message != nil }
    #expect(!f.model.canStart && f.model.autoResumeBlocked && f.commands.isEmpty)
    f.reply = allowed
    f.model.refresh()
    try await wait { f.model.canStart }
    f.model.start()
    try await wait { f.exit != nil }
    try await f.finish(1, error: "a local recording session is already open or unverified")
    #expect(f.model.autoResumeBlocked)
  }

  @Test(arguments: [false, true])
  func sleepDuringRestartRequiresEndOnlyAfterNewReady(ready: Bool) async throws {
    let f = Fake()
    try await f.begin()
    let restart = ended.replacingOccurrences(of: "}", with: ",\"restarting\":true}")
    let next = started.replacingOccurrences(of: "\"session_id\":1", with: "\"session_id\":2")
    f.emit?(Data((restart + (ready ? next : String(next.prefix { $0 != "\n" }) + "\n")).utf8))
    f.model.sleep()
    try await f.finish()
    #expect((f.model.message != nil) == ready)
    f.model.wake()
    if ready {
      #expect(f.model.phase == .idle && f.commands.count == 1)
    } else {
      try await wait { f.exit != nil }
      #expect(f.commands.count == 2)
      f.model.stop()
      try await f.finish()
    }
  }

  @Test func quitAlertActivatesMenuAppBeforeModal() throws {
    // Exercise the call order without taking focus or displaying an actual modal in CI.
    let root = URL(fileURLWithPath: #filePath).deletingLastPathComponent()
      .deletingLastPathComponent().deletingLastPathComponent()
    let source = try String(contentsOf: root.appendingPathComponent("Sources/MikaMenu/App.swift"),
      encoding: .utf8)
    let quit = try #require(source.range(of: "func applicationShouldTerminate("))
    let lines = source[quit.upperBound...].split(separator: "\n").map {
      $0.trimmingCharacters(in: .whitespaces)
    }
    let modal = try #require(lines.firstIndex { $0.contains("alert.runModal()") })
    #expect(modal > 0 && lines[modal - 1] == "NSApp.activate()")
  }

  @Test func transientErrorsBackOffAndPermanentErrorsHalt() async throws {
    let f = Fake()
    f.model.alwaysOn = true
    for seconds in [30, 60, 120, 240, 480, 600, 600] {
      try await wait { f.exit != nil }
      try await f.finish(1, error: "device changed")
      f.wall += Double(seconds) - 1
      f.model.tick()
      #expect(f.model.phase == .idle)
      f.wall += 1
      f.model.tick()
    }
    try await wait { f.exit != nil }
    try await f.finish(1, error: "the recording store changed between sessions")
    f.wall += 86400
    f.model.wake()
    #expect(f.model.message?.contains("保存先") == true && f.model.phase == .idle)
    f.model.start()
    try await wait { f.exit != nil }
    try await f.finish(1, error: "Microphone access was denied or restricted in System Settings.")
    f.wall += 86400
    f.model.tick()
    #expect(f.model.message?.contains("権限") == true && f.model.phase == .idle)
  }

  @Test func noAutomaticRecordingWhenDisallowedOrViewOnly() async throws {
    let f = Fake()
    f.reply = ingested
    f.model.alwaysOn = true
    try await wait { f.model.message != nil }
    f.reply = allowed
    f.model.wake()
    try await wait { f.model.canStart }
    f.model.tick()
    #expect(f.model.phase == .idle && f.commands.isEmpty)
    let fixture = try LaunchFixture()
    defer { fixture.cleanUp() }
    var policy = AlwaysOnPolicy(defaults: fixture.defaults)
    policy.enabled = true
    let monitor = MenuModel(configuration: .init(executable: "/tmp/fake"), runner: f,
      forcedViewOnly: true, defaults: fixture.defaults, now: { 0 })
    monitor.wake()
    monitor.tick()
    try await wait { monitor.status != nil }
    monitor.setRetention(.init(current: 10, days: 0))
    #expect(monitor.message?.contains("閲覧専用") == true && !monitor.canStart)
    #expect(f.calls.allSatisfy { $0.first == "status" })
  }

  @Test func yieldOverrideAndRestartsKeepOneContinuousTimer() async throws {
    let f = Fake()
    let m = f.model
    m.selected = .both
    try await f.begin()
    f.time = 9
    f.emit?(Data(suspended.utf8))
    #expect(m.micSuspended && m.yieldReason == "busy")
    m.overrideYield()
    m.overrideYield()
    let input = try #require(f.input)
    #expect(input.fileHandleForReading.availableData == Data("{\"v\":1,\"cmd\":\"override_yield\"}\n".utf8))
    #expect(m.micSuspended && m.overridePending)
    f.emit?(Data(suspended.replacingOccurrences(of: "suspended", with: "failed").utf8))
    #expect(m.micSuspended && !m.overridePending && m.warning != nil)
    let restart = ended.replacingOccurrences(of: "}", with: ",\"restarting\":true}")
    f.emit?(Data(restart.utf8))
    m.tick()
    #expect(m.phase == .recording && m.elapsed == 9 && m.micSuspended)
    func nextSession(_ events: String) -> Data {
      Data(events.replacingOccurrences(of: "\"session_id\":1", with: "\"session_id\":2").utf8)
    }
    f.emit?(nextSession(bothStarted + suspended))
    m.overrideYield()
    #expect(m.overridePending)
    f.emit?(nextSession(restart))
    f.emit?(Data((bothStarted + suspended.replacingOccurrences(of: "suspended", with: "active")).utf8))
    f.time += 5
    m.tick()
    #expect(m.phase == .recording && m.elapsed == 14 && f.commands.count == 1)
    #expect(!m.micSuspended && m.yieldReason == nil && !m.overridePending)
    m.stop()
    f.emit?(Data(ended.utf8))
    try await f.finish()
  }

  @Test func retentionRequiresConfirmationAndExpectedValue() async throws {
    #expect(RetentionChange(current: 0, days: 30).shortens)
    #expect(!RetentionChange(current: 7, days: 0).shortens)
    #expect(!RetentionChange(current: 7, days: 14).shortens)
    let f = Fake()
    f.reply = allowed
    try await f.open()
    let shorter = RetentionChange(current: 10, days: 7)
    f.model.setRetention(shorter)
    f.model.setRetention(.init(current: 14, days: 7), confirmed: true)
    #expect(!f.model.savingRetention)
    f.model.setRetention(shorter, confirmed: true)
    f.model.setRetention(shorter, confirmed: true)
    #expect(f.model.savingRetention && !f.model.canQuit)
    try await wait { !f.model.savingRetention }
    #expect(f.calls.filter { $0.first == "set-retention" } ==
      [["set-retention", "7", "--expected-days", "10", "--confirm-shortening"]])
  }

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
      "dd if=/dev/zero bs=65536 count=40 >&2 2>/dev/null; echo ready; cat >/dev/null; echo done; echo tail >&2"
    var data = Data()
    let result = try await runner.run(.init(executable: "/bin/sh"), ["-c", script], input: pipe) {
      block in
      data.append(block)
      if data.count == 6 { try? pipe.fileHandleForWriting.close() }
    }
    #expect(result.code == 0 && result.stderr.count >= 1_048_576)
    #expect(result.stderr.suffix(5) == Data("tail\n".utf8))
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
