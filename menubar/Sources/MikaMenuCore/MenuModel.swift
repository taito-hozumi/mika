import CoreAudio
import Foundation
import Observation

public enum Phase: Sendable { case idle, checking, starting, recording, stopping, saving }

public struct RetentionChange: Equatable {
  public let current: Int
  public let days: Int
  public var shortens: Bool { days > 0 && (current == 0 || days < current) }

  public init(current: Int, days: Int) {
    self.current = current
    self.days = days
  }
}

@MainActor @Observable public final class MenuModel {
  public private(set) var configuration: Configuration
  public let forcedViewOnly: Bool
  public var viewOnly: Bool { forcedViewOnly || configuration.viewOnly }
  public private(set) var status: Status?
  public private(set) var checkedConnection = false
  public private(set) var devices: Devices?
  public private(set) var phase = Phase.idle
  public private(set) var source: Source?
  public private(set) var elapsed = 0
  public private(set) var message: String?
  public private(set) var warning: String?
  public private(set) var diagnostics: String?
  public private(set) var diagnosing = false
  public private(set) var working = false
  public private(set) var quitting = false
  public private(set) var visible = false
  private var policy: AlwaysOnPolicy
  public var selected: Source {
    get { policy.source }
    set { if canQuit && !viewOnly && !paused { policy.source = newValue } }
  }
  public var alwaysOn: Bool {
    get { policy.enabled }
    set {
      guard !viewOnly, policy.enabled != newValue else { return }
      policy.enabled = newValue
      if newValue {
        resumeIfDue()
      } else if startingAutomatically && (phase == .checking || phase == .starting) {
        stopCapture()
      }
    }
  }
  public var manuallyStopped: Bool { policy.manuallyStopped }
  public var autoResumeBlocked: Bool { policy.blocked && policy.enabled }
  public var paused: Bool { phase == .idle && policy.pauseUntil != nil && !viewOnly }
  public private(set) var remaining = 0
  public private(set) var savingRetention = false
  public private(set) var retentionError: String?
  public private(set) var overridePending = false
  private var micState: Event.MicState?
  private var micReason: String?
  private var currentRecording: Recording? {
    guard let recording = status?.recording else { return nil }
    return phase == .idle || recording.sessionId == session ? recording : nil
  }
  public var micSuspended: Bool {
    if let micState { return micState == .suspended }
    return currentRecording?.micSuspended == true
  }
  public var yieldReason: String? {
    guard micSuspended else { return nil }
    return micState == nil ? currentRecording?.yieldReason : micReason
  }
  private var preferredUID = ""
  public var preference: String {
    get { preferredUID }
    set {
      guard canQuit, newValue != preferredUID else { return }
      preferredUID = newValue
      guard !viewOnly else { return }
      devices = nil
      invalidate()
      refresh(devices: true)
    }
  }
  public var preferredMicUnavailable: Bool {
    !preference.isEmpty && devices?.mic?.uid != preference
  }
  public var hidePreview = true {
    didSet {
      if hidePreview { setPreviewExpanded(false) }
    }
  }
  public private(set) var previewExpanded = false

  public func setPreviewExpanded(_ expanded: Bool) {
    let show = expanded && visible && !hidePreview
    guard previewExpanded != show else { return }
    previewExpanded = show
    panelVersion += 1
    status?.recentSegments = []
    if show { refresh() }
  }

  public var canStart: Bool {
    !viewOnly && canQuit && !quitting && !sleeping
      && status?.permitsStart == true
  }
  public var canStop: Bool { !viewOnly && [.checking, .starting, .recording].contains(phase) }
  public var canQuit: Bool { phase == .idle && !working && !savingRetention }
  public var hasProblem: Bool {
    message != nil || warning != nil || status == nil || status?.setup != .ready
      || status?.recording.state == .unknown || (status?.failedChunks ?? 0) > 0
      || !(status?.warnings.isEmpty ?? true)
  }

  private let runner: any Runner
  private let now: @MainActor () -> TimeInterval
  private let wallTime: @MainActor () -> TimeInterval
  private let defaults: UserDefaults?
  private var readyTime: TimeInterval?
  private var stopTime: TimeInterval?
  private var sleeping = false
  private var generation = 0
  private var lastQuery = -Double.infinity
  private var panelVersion = 0
  private var querying = false
  private var pending = false
  private var needsDevices = false
  private var session: Int?
  private var sessionReady = false
  private var input: Pipe?
  private var lines = Lines()
  private var ended = false
  private var requestedStop = false
  private var startingAutomatically = false
  private static let micSwitchFailure = "マイクの切り替えができませんでした"

  public convenience init(configuration: Configuration, defaults: UserDefaults = .standard) {
    self.init(
      configuration: configuration, runner: ProcessRunner(),
      forcedViewOnly: Configuration.forcesViewOnly(ProcessInfo.processInfo.environment),
      defaults: defaults,
      now: { ProcessInfo.processInfo.systemUptime })
  }

  init(
    configuration: Configuration, runner: any Runner, forcedViewOnly: Bool = false,
    defaults: UserDefaults? = nil,
    wallTime: @escaping @MainActor () -> TimeInterval = { Date().timeIntervalSince1970 },
    now: @escaping @MainActor () -> TimeInterval
  ) {
    self.forcedViewOnly = forcedViewOnly
    self.configuration = configuration
    self.runner = runner
    self.now = now
    self.wallTime = wallTime
    self.defaults = defaults
    policy = AlwaysOnPolicy(defaults: defaults)
    updateRemaining()
  }

  private func invalidate() {
    generation += 1
    message = nil
    warning = nil
    diagnostics = nil
  }

  public func configure(_ value: Configuration) {
    guard canQuit, !diagnosing else { return }
    invalidate()
    setPreviewExpanded(false)
    configuration = value
    retentionError = nil
    checkedConnection = false
    status = nil
    devices = nil
    refresh(devices: true)
  }

  public func panel(_ open: Bool) {
    panelVersion += 1
    visible = open
    previewExpanded = false
    diagnostics = nil
    status?.recentSegments = []
    if open { refresh(devices: true) }
  }

  public func sleep() {
    sleeping = true
    stopCapture()
  }

  public func wake() {
    sleeping = false
    updateRemaining()
    if !resumeIfDue() { refresh(devices: visible) }
  }

  public func requestQuit() {
    quitting = true
    stopCapture()
  }

  private func updateRemaining() {
    guard let until = policy.pauseUntil else { return }
    remaining = Int(max(0, until - wallTime()).rounded(.up))
  }

  @discardableResult
  private func resumeIfDue() -> Bool {
    guard canQuit, !quitting, !sleeping, policy.due(at: wallTime()) else { return false }
    if viewOnly || configuration.executable.isEmpty {
      fail(viewOnly ? "閲覧専用のため自動録音できません" : "Mika 本体の接続を確認してください", permanent: true)
      return false
    }
    if selected == .both && defaults?.bool(forKey: "meetingConfirmed") == false {
      fail("Mac の音を含めるには「録音開始」で同意を確認してください", permanent: true)
      return false
    }
    beginCheck(automatic: policy.pauseUntil == nil)
    return true
  }

  public func tick() {
    if let readyTime { elapsed = max(0, Int(now() - readyTime)) }
    if let stopTime, now() - stopTime > 30 { message = "保存処理を待っています" }
    guard !sleeping && !quitting else { return }
    updateRemaining()
    if resumeIfDue() { return }
    let busy =
      viewOnly || working || (status?.activeSessions ?? 0) > 0
      || (status?.pendingChunks ?? 0) > 0 || (status?.processingChunks ?? 0) > 0
    if !querying && (visible || busy) && now() - lastQuery >= (visible ? 3 : 15) {
      refresh()
    }
  }

  private func microphoneArgs() -> [String] {
    preference.isEmpty ? [] : ["--mic-device=" + preference]
  }

  private func fail(_ detail: String, permanent: Bool = false) {
    let time = wallTime()
    policy.failed(at: time, permanent: permanent)
    if let retry = policy.retryAt {
      message = "\(detail)（\(Int(retry - time))秒後に再試行）"
    } else {
      message = detail + (permanent && alwaysOn ? "。自動再開を停止しました" : "")
    }
  }

  // Managed v1 reports fatal errors on stderr, including after capture_ended.
  private func permanentError(_ output: Output?) -> String? {
    guard let output, output.code != 0 else { return nil }
    if output.code == 2 { return "Mika 本体のバージョンを確認してください" }
    let text = String(decoding: output.stderr, as: UTF8.self).lowercased()
    if ["access was denied", "permission denied", "permission was denied", "not authorized",
        "operation not permitted", "access restricted", "core audio status \(kAudioDevicePermissionsError)"]
      .contains(where: text.contains) {
      return "録音または保存先のアクセス権限を確認してください"
    }
    if ["store changed", "store mismatch", "storage mismatch", "replaced or restored",
        "store_id mismatch", "read-only file system",
        "is not the one this recording started in", "read-only database", "readonly database",
        "could not publish recording state"].contains(where: text.contains) {
      return "録音の保存先が一致しないか、書き込めません。設定を確認してください"
    }
    if text.contains("view-only") || text.contains("unverified") {
      return "この Mac では録音を開始できません。閲覧専用設定と録音状態を確認してください"
    }
    return nil
  }

  // Coalesce panel, wake and timer requests. A start always queues its own fresh probe.
  public func refresh(devices probe: Bool = false) {
    guard !configuration.executable.isEmpty, !sleeping, !quitting else { return }
    needsDevices = !viewOnly && (needsDevices || probe)
    if querying {
      pending = true
      return
    }
    querying = true
    let token = generation
    let listing = needsDevices
    needsDevices = false
    let panel = panelVersion
    let recent = previewExpanded ? "5" : "0"
    let args =
      ["status", "--json", "--recent", recent]
      + (listing ? ["--devices"] + microphoneArgs() : [])
    let config = configuration
    Task {
      defer {
        querying = false
        lastQuery = now()
        if pending {
          pending = false
          refresh()
        }
      }
      let output = try? await runner.run(config, args, input: nil, receive: nil)
      guard token == generation, !quitting, !sleeping else { return }
      checkedConnection = true
      guard let output, output.code == 0, var snapshot = try? Status.parse(output.stdout) else {
        status = nil
        devices = nil
        if phase == .checking {
          cancelCheck()
          if let reason = permanentError(output) {
            fail(reason, permanent: true)
          } else {
            fail("Mika 本体の状態を確認できません")
          }
        }
        return
      }
      if panel != panelVersion || !previewExpanded { snapshot.recentSegments = [] }
      status = snapshot
      if listing { devices = snapshot.devices }
      if phase == .checking && listing {
        guard !viewOnly, snapshot.permitsStart else {
          cancelCheck()
          let denied = snapshot.setup == .missing
            || ([.idle, .external].contains(snapshot.recording.state)
              && snapshot.localRecordingAllowed != true)
          let unverified = snapshot.recording.state == .unknown
            && snapshot.warnings.contains { $0.code == "session_unverified" }
          if denied || unverified {
            fail("この Mac での録音が許可されていません。録音状態と保存先を確認してください", permanent: true)
          } else {
            fail("ほかの録音が終了するのを待っています")
          }
          return
        }
        // The managed CLI checks yield before opening a microphone. It can start
        // both tracks with a silent mic even if there is no current candidate.
        let canYield = source == .both && snapshot.recording.micSuspended == false
          && snapshot.localRecordingAllowed == true && devices != nil && devices?.mic == nil
        let matchingMic = devices?.mic.map { preference.isEmpty || preference == $0.uid } ?? false
        guard matchingMic || canYield else {
          cancelCheck()
          fail("使用できるマイクがありません")
          return
        }
        launch(token: token)
      }
    }
  }

  public func start() {
    guard canStart else { return }
    policy.startManually()
    beginCheck(automatic: false)
  }

  private func beginCheck(automatic: Bool) {
    invalidate()
    startingAutomatically = automatic
    source = selected
    phase = .checking
    elapsed = 0
    refresh(devices: true)
  }

  private func cancelCheck() {
    generation += 1
    source = nil
    phase = .idle
  }

  public func stop() {
    guard canStop else { return }
    policy.stopManually()
    stopCapture()
  }

  public func pause(_ duration: PauseDuration) {
    guard phase == .recording, !viewOnly else { return }
    let deadline = duration.deadline(from: Date(timeIntervalSince1970: wallTime()))
    policy.pause(until: deadline.timeIntervalSince1970)
    updateRemaining()
    stopCapture()
  }

  private func stopCapture() {
    guard canStop else { return }
    if phase == .checking {
      cancelCheck()
      return
    }
    requestedStop = true
    phase = .stopping
    stopTime = now()
    try? input?.fileHandleForWriting.close()
  }

  public func overrideYield() {
    guard !viewOnly, phase == .recording, source == .both, micSuspended,
      !overridePending, let writer = input?.fileHandleForWriting else { return }
    do {
      try writer.write(contentsOf: Data("{\"v\":1,\"cmd\":\"override_yield\"}\n".utf8))
      overridePending = true
    } catch {
      warning = "マイクの再開を要求できませんでした"
    }
  }

  private func launch(token: Int) {
    guard let source else { return }
    let pipe = Pipe()
    // Neither a status probe nor a worker may keep this writer alive after our death.
    let fd = pipe.fileHandleForWriting.fileDescriptor
    guard fcntl(fd, F_SETFD, FD_CLOEXEC) != -1, fcntl(fd, F_SETNOSIGPIPE, 1) != -1 else {
      cancelCheck()
      fail("録音の準備ができませんでした")
      return
    }
    input = pipe
    session = nil
    sessionReady = false
    ended = false
    requestedStop = false
    lines = Lines()
    phase = .starting
    let args = ["record", "--managed", "--source", source.rawValue] + microphoneArgs()
    let config = configuration
    Task {
      let result = try? await runner.run(config, args, input: pipe) { [weak self] bytes in
        self?.receive(bytes, token: token)
      }
      guard token == generation else { return }
      generation += 1
      let cancelledBeforeReady = requestedStop && !sessionReady
      readyTime = nil
      stopTime = nil
      input = nil
      session = nil
      micState = nil
      micReason = nil
      overridePending = false
      self.source = nil
      phase = .idle
      if let reason = permanentError(result) {
        fail(reason, permanent: true)
      } else if result?.code == 3 {
        let note = "音声は保存済みです。文字起こしに残件または失敗があります"
        if requestedStop { message = note } else { fail(note) }
      } else if result?.code != 0 {
        fail("録音または保存を確認できませんでした。診断を確認してください")
      } else if !lines.complete || (!cancelledBeforeReady && !ended) {
        fail("録音の終了を確認できませんでした")
      } else if !requestedStop {
        fail("録音が終了しました")
      } else {
        message = nil
      }
      if !resumeIfDue() { refresh() }
    }
  }

  private func receive(_ bytes: Data, token: Int) {
    guard generation == token else { return }
    do {
      for line in try lines.append(bytes) {
        let e = try Event.parse(line)
        guard !ended else { throw ProtocolError.invalid }
        switch e.event {
        case .starting:
          guard session == nil, let id = e.sessionId, id > 0, e.source == source
          else { throw ProtocolError.invalid }
          session = id
          sessionReady = false
        case .ready:
          guard session != nil, e.sessionId == session, e.source == source, e.readyAt != nil
          else { throw ProtocolError.invalid }
          sessionReady = true
          if phase == .starting {
            phase = .recording
            readyTime = now()
            policy.ready()
          }
        case .mic_state:
          guard session != nil, e.sessionId == session, let state = e.state
          else { throw ProtocolError.invalid }
          overridePending = false
          if state == .failed {
            warning = Self.micSwitchFailure
          } else {
            if state == .active && warning == Self.micSwitchFailure { warning = nil }
            micState = state
            micReason = state == .suspended ? e.yieldReason : nil
          }
        case .warning:
          guard let code = e.code, let description = e.message else { throw ProtocolError.invalid }
          warning = description
          if code == "mic_fallback" && !preference.isEmpty {
            stopCapture()
            fail("指定マイクが利用できません")
          }
        case .capture_ended:
          guard session != nil, e.sessionId == session else { throw ProtocolError.invalid }
          if e.restarting == true {
            session = nil
            sessionReady = false
            continue
          }
          ended = true
          phase = .saving
          readyTime = nil
          if stopTime == nil { stopTime = now() }
        }
      }
    } catch {
      warning = "録音状態を確認できないため停止します"
      stopCapture()
      fail("録音状態の形式を確認できません", permanent: true)
    }
  }

  public func setRetention(_ change: RetentionChange, confirmed: Bool = false) {
    guard !viewOnly, !quitting, !savingRetention, change.days >= 0,
      change.current == status?.audioRetentionDays, change.days != change.current,
      !change.shortens || confirmed else { return }
    retentionError = nil
    savingRetention = true
    let args = ["set-retention", String(change.days), "--expected-days", String(change.current)]
      + (change.shortens ? ["--confirm-shortening"] : [])
    Task {
      let output = try? await runner.run(configuration, args, input: nil, receive: nil)
      savingRetention = false
      if output?.code != 0 {
        retentionError = "保持期間を保存できませんでした。最新の設定と書き込み権限を確認してください。"
      }
      refresh()
    }
  }

  public func processQueue() {
    guard canStart, (status?.pendingChunks ?? 0) > 0 else { return }
    working = true
    Task {
      let output = try? await runner.run(
        configuration, ["worker", "--once"], input: nil, receive: nil)
      working = false
      message = output?.code == 0 ? nil : "文字起こしを開始できませんでした。ほかで処理中か、診断で確認してください。"
      refresh()
    }
  }

  public func diagnose() {
    guard !viewOnly, !diagnosing, !configuration.executable.isEmpty else { return }
    diagnosing = true
    let panel = panelVersion
    Task {
      let output = try? await runner.run(configuration, ["doctor"], input: nil, receive: nil)
      diagnosing = false
      guard visible && panel == panelVersion else { return }
      guard let output else {
        diagnostics = "診断を起動できませんでした"
        return
      }
      diagnostics =
        "終了値 \(output.code)\n" + String(decoding: output.stdout + output.stderr, as: UTF8.self)
    }
  }
}
