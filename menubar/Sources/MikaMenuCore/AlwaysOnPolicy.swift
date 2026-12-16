import Foundation

public enum PauseDuration: String, CaseIterable, Sendable {
  case halfHour = "30分"
  case hour = "1時間"
  case twoHours = "2時間"
  case threeHours = "3時間"
  case morning = "翌朝6時"

  func deadline(from date: Date, calendar: Calendar = .current) -> Date {
    switch self {
    case .halfHour: return date.addingTimeInterval(1800)
    case .hour: return date.addingTimeInterval(3600)
    case .twoHours: return date.addingTimeInterval(7200)
    case .threeHours: return date.addingTimeInterval(10800)
    case .morning:
      let todaySix = calendar.date(bySettingHour: 6, minute: 0, second: 0, of: date)!
      if date < todaySix { return todaySix }
      let tomorrow = calendar.date(byAdding: .day, value: 1, to: todaySix)!
      return calendar.date(bySettingHour: 6, minute: 0, second: 0, of: tomorrow)!
    }
  }
}

// Only user intent survives relaunch. Sleep and process teardown never count as a manual stop.
struct AlwaysOnPolicy {
  private struct Intent: Codable, Equatable {
    var enabled = false
    var source = Source.mic
    var manuallyStopped = false
    var pauseUntil: TimeInterval?
  }

  private static let key = "recordingIntent"
  private let defaults: UserDefaults?
  private var intent: Intent {
    didSet {
      if intent != oldValue, let defaults, let data = try? JSONEncoder().encode(intent) {
        defaults.set(data, forKey: Self.key)
      }
    }
  }
  private(set) var retryAt: TimeInterval?
  private(set) var blocked = false
  private var delay: TimeInterval = 30

  init(defaults: UserDefaults? = nil) {
    self.defaults = defaults
    if let data = defaults?.data(forKey: Self.key),
      let saved = try? JSONDecoder().decode(Intent.self, from: data),
      saved.source == .mic || saved.source == .both
    {
      intent = saved
    } else {
      intent = Intent()
    }
  }

  var enabled: Bool {
    get { intent.enabled }
    set {
      guard newValue != enabled else { return }
      intent.enabled = newValue
      resetRetry()
    }
  }

  var source: Source {
    get { intent.source }
    set { if newValue == .mic || newValue == .both { intent.source = newValue } }
  }

  var manuallyStopped: Bool { intent.manuallyStopped }
  var pauseUntil: TimeInterval? { intent.pauseUntil }

  func due(at time: TimeInterval) -> Bool {
    guard !manuallyStopped, !blocked, enabled || pauseUntil != nil else { return false }
    return time >= (pauseUntil ?? 0) && time >= (retryAt ?? 0)
  }

  mutating func stopManually() {
    intent.manuallyStopped = true
    intent.pauseUntil = nil
    resetRetry()
  }

  mutating func pause(until deadline: TimeInterval) {
    intent.pauseUntil = deadline
    resetRetry()
  }

  mutating func startManually() {
    intent.pauseUntil = nil
    intent.manuallyStopped = false
    resetRetry()
  }

  mutating func ready() {
    // A one-shot resume is consumed only once capture has actually started.
    intent.pauseUntil = nil
    resetRetry()
  }

  mutating func failed(at time: TimeInterval, permanent: Bool) {
    if permanent {
      blocked = true
      retryAt = nil
      intent.pauseUntil = nil
    } else if due(at: time) {
      retryAt = time + delay
      delay = min(delay * 2, 600)
    }
  }

  private mutating func resetRetry() {
    retryAt = nil
    blocked = false
    delay = 30
  }
}
