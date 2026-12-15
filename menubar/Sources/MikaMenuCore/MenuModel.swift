import Foundation
import Observation

public enum Phase: Sendable { case idle, checking, starting, recording, stopping, saving }

struct Duck {
  var since: TimeInterval?
  var invited = false
  mutating func reset() { self = Duck() }

  mutating func update(now: TimeInterval, eligible: Bool, verified: Bool) -> Bool {
    guard eligible else {
      reset()
      return false
    }
    if since == nil { since = now }
    guard !invited, now - (since ?? now) >= 3600 else { return false }
    if verified { invited = true }
    return !invited
  }
}

@MainActor @Observable public final class MenuModel {
  public private(set) var configuration: Configuration
  public let forcedViewOnly: Bool
  public var viewOnly: Bool { forcedViewOnly || configuration.viewOnly }
  public private(set) var status: Status?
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
  public var selected: Source = .mic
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

  public var duckEnabled = false { didSet { later() } }
  public var invited: Bool { duck.invited }
  public var canStart: Bool {
    !viewOnly && phase == .idle && !quitting && !sleeping && !working
      && status?.permitsStart == true
  }
  public var canStop: Bool { !viewOnly && [.checking, .starting, .recording].contains(phase) }
  public var canQuit: Bool { phase == .idle && !working }
  public var hasProblem: Bool {
    message != nil || warning != nil || status == nil || status?.setup != .ready
      || status?.recording.state == .unknown || (status?.failedChunks ?? 0) > 0
      || !(status?.warnings.isEmpty ?? true)
  }

  private let runner: any Runner
  private let now: @MainActor () -> TimeInterval
  private var readyTime: TimeInterval?
  private var stopTime: TimeInterval?
  private var duck = Duck()
  private var sleeping = false
  private var generation = 0
  private var lastQuery = -Double.infinity
  private var panelVersion = 0
  private var querying = false
  private var pending = false
  private var needsDevices = false
  private var session: Int?
  private var input: Pipe?
  private var lines = Lines()
  private var fromDuck = false
  private var ended = false

  public convenience init(configuration: Configuration) {
    self.init(
      configuration: configuration, runner: ProcessRunner(),
      forcedViewOnly: Configuration.forcesViewOnly(ProcessInfo.processInfo.environment),
      now: { ProcessInfo.processInfo.systemUptime })
  }

  init(
    configuration: Configuration, runner: any Runner, forcedViewOnly: Bool = false,
    now: @escaping @MainActor () -> TimeInterval
  ) {
    self.forcedViewOnly = forcedViewOnly
    self.configuration = configuration
    self.runner = runner
    self.now = now
  }

  private func invalidate() {
    generation += 1
    duck.reset()
    message = nil
    warning = nil
    diagnostics = nil
  }

  public func configure(_ value: Configuration) {
    guard canQuit, !diagnosing else { return }
    invalidate()
    setPreviewExpanded(false)
    configuration = value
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
    duck.reset()
    stop()
  }

  public func wake() {
    sleeping = false
    duck.reset()
    refresh(devices: visible)
  }

  public func requestQuit() {
    quitting = true
    duck.reset()
    stop()
  }

  public func later() {
    duck.reset()
    checkDuck(verified: false)
  }

  private var quiet: Bool {
    !hasProblem && status?.pendingChunks == 0 && status?.processingChunks == 0
      && devices?.mic != nil && !preferredMicUnavailable
  }

  private func checkDuck(verified: Bool) {
    if duck.update(now: now(), eligible: duckEnabled && canStart && quiet, verified: verified),
      !querying
    {
      refresh(devices: true)
    }
  }

  public func tick() {
    if let readyTime { elapsed = max(0, Int(now() - readyTime)) }
    if let stopTime, now() - stopTime > 30 { message = "保存処理を待っています" }
    guard !sleeping && !quitting else { return }
    checkDuck(verified: false)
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
      guard let output, output.code == 0, var snapshot = try? Status.parse(output.stdout) else {
        status = nil
        devices = nil
        duck.reset()
        if phase == .checking { cancelCheck() }
        return
      }
      if panel != panelVersion || !previewExpanded { snapshot.recentSegments = [] }
      status = snapshot
      if listing { devices = snapshot.devices }
      if phase == .checking && listing {
        guard !viewOnly, snapshot.permitsStart,
          let mic = devices?.mic, preference.isEmpty || preference == mic.uid,
          !fromDuck || quiet
        else {
          cancelCheck()
          message = "開始できません。録音状態とマイク候補を確認してください。"
          return
        }
        launch(token: token)
      }
      checkDuck(verified: listing)
    }
  }

  public func start(duck useDuck: Bool = false) {
    guard canStart, !useDuck || invited, selected == .mic || selected == .both else { return }
    invalidate()
    source = useDuck ? .mic : selected
    fromDuck = useDuck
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
    if phase == .checking {
      cancelCheck()
      return
    }
    phase = .stopping
    stopTime = now()
    try? input?.fileHandleForWriting.close()
  }

  private func launch(token: Int) {
    guard let source else { return }
    let pipe = Pipe()
    // Neither a status probe nor a worker may keep this writer alive after our death.
    guard fcntl(pipe.fileHandleForWriting.fileDescriptor, F_SETFD, FD_CLOEXEC) != -1 else {
      cancelCheck()
      message = "録音用のパイプを開けませんでした"
      return
    }
    input = pipe
    session = nil
    ended = false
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
      let cancelledBeforeReady = phase == .stopping && readyTime == nil
      readyTime = nil
      stopTime = nil
      input = nil
      self.source = nil
      phase = .idle
      switch result?.code {
      case 0:
        message =
          !lines.complete || (!cancelledBeforeReady && !ended)
          ? "録音の終了を確認できませんでした" : nil
      case 2: message = "CLI のバージョンを確認してください"
      case 3: message = "音声は保存済みです。文字起こしに残件または失敗があります"
      default: message = "録音または保存を確認できませんでした。診断を確認してください"
      }
      refresh()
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
        case .ready:
          guard session != nil, e.sessionId == session, e.source == source, e.readyAt != nil
          else { throw ProtocolError.invalid }
          if phase == .starting {
            phase = .recording
            readyTime = now()
          }
        case .warning:
          guard let code = e.code, let description = e.message else { throw ProtocolError.invalid }
          warning = description
          if code == "mic_fallback" && !preference.isEmpty { stop() }
        case .capture_ended:
          guard session != nil, e.sessionId == session else { throw ProtocolError.invalid }
          ended = true
          phase = .saving
          readyTime = nil
          if stopTime == nil { stopTime = now() }
        }
      }
    } catch {
      warning = "録音イベントを読み取れないため停止します"
      stop()
    }
  }

  public func processQueue() {
    guard canStart, (status?.pendingChunks ?? 0) > 0 else { return }
    working = true
    duck.reset()
    Task {
      let output = try? await runner.run(
        configuration, ["worker", "--once"], input: nil, receive: nil)
      working = false
      message = output?.code == 0 ? nil : "別の worker の稼働状況と診断を確認してください"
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
