import AppKit
import MikaMenuCore
import ServiceManagement
import SwiftUI

@main
struct MikaMenuApp: App {
  @NSApplicationDelegateAdaptor(AppDelegate.self) private var delegate
  var body: some Scene {
    MenuBarExtra {
      Panel(model: delegate.model, login: delegate.login)
    } label: {
      let model = delegate.model
      HStack(spacing: 3) {
        Image(systemName: model.symbol)
        if model.invited { Text("🐤") }
        if model.capturing && model.hasProblem { Image(systemName: "exclamationmark.triangle") }
        if model.phase == .recording {
          Text(model.clock).monospacedDigit()
        } else if model.phase != .idle {
          Text(model.headline)
        }
      }
      .accessibilityLabel("Mika \(model.headline)")
      .accessibilityIdentifier("mika.menu")
    }
    .menuBarExtraStyle(.window)
  }
}

@MainActor @Observable final class Login {
  var status = SMAppService.mainApp.status
  var error = false

  func toggle(_ value: Bool) {
    Task {
      do {
        if value {
          try SMAppService.mainApp.register()
        } else {
          try await SMAppService.mainApp.unregister()
        }
        error = false
      } catch { self.error = true }
      refresh()
    }
  }

  func refresh() { status = SMAppService.mainApp.status }
}

@MainActor final class AppDelegate: NSObject, NSApplicationDelegate {
  let model: MenuModel
  let login = Login()
  private var waiting = false

  override init() {
    let prefs = UserDefaults.standard
    let config = Configuration(
      executable: prefs.string(forKey: "cli") ?? "",
      overrides: prefs.dictionary(forKey: "environment") as? [String: String] ?? [:],
      viewOnly: prefs.bool(forKey: "viewOnly"))
    model = MenuModel(configuration: config)
    super.init()
    model.preference = prefs.string(forKey: "microphone") ?? ""
    model.duckEnabled = prefs.bool(forKey: "invite")
    model.hidePreview = prefs.object(forKey: "hidePreview") as? Bool ?? true
  }

  func applicationDidFinishLaunching(_ notification: Notification) {
    let center = NSWorkspace.shared.notificationCenter
    center.addObserver(
      self, selector: #selector(willSleep), name: NSWorkspace.willSleepNotification, object: nil)
    center.addObserver(
      self, selector: #selector(didWake), name: NSWorkspace.didWakeNotification, object: nil)
    model.refresh(devices: true)
    Task {
      while true {
        try await Task.sleep(for: .seconds(1))
        model.tick()
        if waiting && model.canQuit {
          waiting = false
          NSApp.reply(toApplicationShouldTerminate: true)
          return
        }
      }
    }
  }

  @objc private func willSleep() { model.sleep() }
  @objc private func didWake() { model.wake() }

  func applicationDidBecomeActive(_ notification: Notification) { login.refresh() }

  func applicationShouldTerminate(_ sender: NSApplication) -> NSApplication.TerminateReply {
    model.requestQuit()
    waiting = !model.canQuit
    return waiting ? .terminateLater : .terminateNow
  }
}

extension MenuModel {
  var clock: String {
    String(format: "%02d:%02d:%02d", elapsed / 3600, elapsed / 60 % 60, elapsed % 60)
  }
  var capturing: Bool {
    phase == .recording || (phase == .idle && status?.recording.isRecording == true)
  }
  var symbol: String {
    if capturing { return "record.circle.fill" }
    if phase != .idle { return "hourglass" }
    if hasProblem { return "exclamationmark.triangle" }
    if working || (status?.processingChunks ?? 0) > 0 { return "waveform" }
    return "mic"
  }
  var headline: String {
    switch phase {
    case .checking, .starting: return "開始中"
    case .recording: return "録音中"
    case .stopping: return "停止中"
    case .saving: return "保存処理中"
    case .idle:
      guard let status else { return "状態不明" }
      if status.setup == .missing { return "初期設定が必要です" }
      switch status.recording.state {
      case .idle:
        if working || status.processingChunks > 0 { return "文字起こし中" }
        return status.pendingChunks > 0 ? "文字起こし待ち" : "待機中"
      case .external: return "外部録音中"
      case .recording: return "別の CLI で録音中"
      case .starting: return "外部で開始中"
      case .stopping: return "外部で停止中"
      case .unknown: return "録音状態不明"
      }
    }
  }
}
