import AppKit
import MikaMenuCore
import ServiceManagement
import SwiftUI

extension View {
  fileprivate func control(_ id: String, _ label: String) -> some View {
    accessibilityIdentifier("mika." + id).accessibilityLabel(label)
  }
}

struct Panel: View {
  @Bindable var model: MenuModel
  let login: Login
  @State private var settings = false
  @State private var draft: Configuration

  init(model: MenuModel, login: Login) {
    self.model = model
    self.login = login
    _draft = State(initialValue: model.configuration)
  }
  @State private var meetingPrompt = false
  @AppStorage("meetingConfirmed") private var confirmed = false
  private let prefs = UserDefaults.standard

  var body: some View {
    VStack(alignment: .leading, spacing: 12) {
      HStack {
        Image(systemName: model.symbol).foregroundStyle(model.capturing ? .red : .secondary)
        Text(model.headline).font(.headline)
        if model.phase == .recording { Text(model.clock).monospacedDigit() }
        if [.starting, .checking, .stopping, .saving].contains(model.phase) {
          ProgressView().controlSize(.small)
        }
        Spacer()
        if model.canStop {
          Button(model.phase == .recording ? "停止" : "取り消す") { model.stop() }
            .control("stop", "録音を停止または開始を取り消す")
        } else if model.phase == .idle {
          Button("録音開始") {
            if model.selected == .both && !confirmed { meetingPrompt = true } else { model.start() }
          }
          .buttonStyle(.borderedProminent).disabled(!model.canStart)
          .control("start", "選択したモードで録音開始")
        }
      }
      if model.invited && !settings {
        GroupBox {
          VStack(alignment: .leading) {
            Text("今なに考えてる？　ひとこと残す？")
            HStack {
              Button("マイクだけで開始") { model.start(duck: true) }
                .control("duck.start", "マイクだけでひとことを録音")
              Button("あとで") { model.later() }.control("duck.later", "ひとことはあとで")
            }
          }.frame(maxWidth: .infinity, alignment: .leading)
        }
      }
      if settings || model.configuration.executable.isEmpty {
        configuration
      } else {
        recording
        if let status = model.status {
          summary(status)
        } else {
          Text("状態を取得できません。設定で CLI の場所を確認してください。")
        }
        if let text = model.diagnostics {
          Text("設定上の音源の診断結果").font(.caption)
          ScrollView { Text(text).textSelection(.enabled).font(.caption.monospaced()) }
            .frame(maxHeight: 125)
        }
      }
      if let warning = model.warning { Text(warning).foregroundStyle(.orange) }
      if let message = model.message { Text(message).foregroundStyle(.orange) }
      Divider()
      HStack {
        Button("診断") { model.diagnose() }.control("doctor", "診断を実行")
          .disabled(model.diagnosing || settings || model.configuration.executable.isEmpty)
        Button("設定フォルダ") {
          if let dir = model.status?.configDir {
            NSWorkspace.shared.open(URL(fileURLWithPath: dir))
          }
        }.control("folder", "設定フォルダを開く").disabled(model.status == nil)
        Button(settings ? "戻る" : "設定") {
          draft = model.configuration
          settings.toggle()
        }.control("settings", "設定を切り替える").disabled(
          !model.canQuit || model.configuration.executable.isEmpty)
        Spacer()
        Button("終了") { NSApp.terminate(nil) }.control("quit", "Mika を終了")
      }
    }
    .padding(16).frame(width: 410)
    .onAppear {
      login.refresh()
      model.panel(true)
    }
    .onDisappear { model.panel(false) }
    .alert("会議モードを開始しますか？", isPresented: $meetingPrompt) {
      Button("開始") {
        confirmed = true
        model.start()
      }.control("meeting.confirm", "会議録音を開始")
      Button("キャンセル", role: .cancel) {}.control("meeting.cancel", "会議録音を取り消す")
    } message: {
      Text("マイクと Mac の再生音を別々に保存します。同席者の同意を得てから開始してください。")
    }
  }

  @ViewBuilder private var recording: some View {
    if let source = model.source ?? model.status?.recording.source {
      Text(source == .both ? "会議（マイク＋Mac の音）" : source == .mic ? "ひとりごと（マイクのみ）" : "Mac の音のみ")
    } else {
      Picker("モード", selection: $model.selected) {
        Text("ひとりごと（マイクのみ）").tag(Source.mic)
        Text("会議（マイク＋Mac の音）").tag(Source.both)
      }.labelsHidden().pickerStyle(.segmented).control("mode", "録音モード")
        .disabled(!model.canQuit)
    }
    HStack {
      Picker("指定マイク（優先）", selection: $model.preference) {
        Text("自動").tag("")
        let items = model.devices?.inputs ?? []
        if !model.preference.isEmpty && !items.contains(where: { $0.uid == model.preference }) {
          Text("指定マイクなし・再選択").tag(model.preference)
        }
        ForEach(items, id: \.uid) { item in
          Text(item.name + (item.usable ? "" : "（\(item.unusableReason ?? "利用不可")）"))
            .tag(item.uid).disabled(!item.usable)
        }
      }.control("microphone", "優先するマイク").disabled(!model.canQuit)
        .onChange(of: model.preference) { _, value in prefs.set(value, forKey: "microphone") }
      Button("再読込") { model.refresh(devices: true) }.control("refresh", "状態とマイクを再読込")
    }
    if let mic = model.devices?.mic {
      Text("開始候補　\(mic.name)" + (mic.transport == "virt" ? "（仮想入力の音源は確認できません）" : ""))
        .font(.caption)
    } else {
      Text("マイク候補なし。対応する録音ヘルパーと入力機器を確認してください。").font(.caption)
    }
  }

  @ViewBuilder private func summary(_ status: Status) -> some View {
    Text("設定先　" + status.configDir).font(.caption).foregroundStyle(.secondary)
      .lineLimit(1).truncationMode(.middle).help(status.configDir)
    if status.setup == .missing {
      Text("導入手順に従って mika setup を実行してください。")
    } else if status.recording.state == .unknown {
      Text("未終了 \(status.activeSessions) 件。診断後、mika worker または mika setup で中断分の回復を確認してください。")
    }
    ForEach(Array(status.warnings.enumerated()), id: \.offset) { _, warning in
      if warning.code != "session_unverified" {
        Text(warning.message).font(.caption).foregroundStyle(.orange)
      }
    }
    Divider()
    Text(
      "待ち \(status.pendingChunks) 件　処理中 \(status.processingChunks) 件　失敗 \(status.failedChunks) 件"
    )
    .monospacedDigit()
    if !status.transcribe { Text("録音時の文字起こしはオフです").font(.caption) }
    if status.pendingChunks > 0 {
      Button("未処理分を文字起こし（全録音）") { model.processQueue() }
        .control("worker", "全録音の未処理分を文字起こし").disabled(!model.canStart)
    }
    HStack {
      Text("最近の文字起こし（全録音）").font(.headline)
      Spacer()
      Button(model.hidePreview ? "表示" : "隠す") {
        model.hidePreview.toggle()
        prefs.set(model.hidePreview, forKey: "hidePreview")
      }.control("preview", "最近の文字起こしの表示を切り替える")
    }
    if !model.hidePreview {
      if status.recentSegments.isEmpty { Text("文字起こしはまだありません").foregroundStyle(.secondary) }
      ForEach(status.recentSegments) { segment in
        HStack {
          Text(Date(timeIntervalSince1970: segment.absoluteStart), style: .time)
            .font(.caption.monospacedDigit()).foregroundStyle(.secondary)
          Text(segment.text.replacingOccurrences(of: "\n", with: " ")).lineLimit(1)
        }
      }
    }
  }

  @ViewBuilder private var configuration: some View {
    Text("セットアップ済みの .venv/bin/mika を選択").font(.headline)
    HStack {
      TextField("CLI の絶対パス", text: $draft.executable).control("path", "Mika CLI の絶対パス")
      Button("選択…") {
        let panel = NSOpenPanel()
        panel.showsHiddenFiles = true
        if panel.runModal() == .OK, let path = panel.url?.path { draft.executable = path }
      }.control("choose", "Mika CLI を選択")
    }
    Text("カスタム環境のみ指定（絶対パス）").font(.caption)
    ForEach(["MIKA_HOME", "MIKA_CONFIG", "MIKA_DATA_DIR", "MIKA_RECORDER"], id: \.self) { key in
      TextField(
        key,
        text: Binding(
          get: { draft.overrides[key] ?? "" },
          set: { draft.overrides[key] = $0 })
      )
      .control("env." + key, key)
    }
    if let folder = model.status?.configDir { Text("設定先　" + folder).font(.caption) }
    Button("保存して状態を確認") {
      prefs.set(draft.executable, forKey: "cli")
      prefs.set(draft.overrides, forKey: "environment")
      model.configure(draft)
      settings = false
    }.control("apply", "CLI 設定を保存して状態を確認")
      .disabled(
        !draft.executable.hasPrefix("/")
          || !FileManager.default.isExecutableFile(atPath: draft.executable)
          || draft.overrides.values.contains { !$0.isEmpty && !$0.hasPrefix("/") }
          || model.diagnosing)
    Divider()
    Toggle("ひとことのお誘い（待機60分後）", isOn: $model.duckEnabled)
      .control("invite", "ひとことのお誘い")
      .onChange(of: model.duckEnabled) { _, value in prefs.set(value, forKey: "invite") }
    Toggle("ログイン時に起動", isOn: Binding(get: { login.status == .enabled }, set: { login.toggle($0) }))
      .control("login", "ログイン時に起動")
    if login.status == .requiresApproval {
      Button("システム設定でログイン項目を承認") { SMAppService.openSystemSettingsLoginItems() }
        .control("approve", "システム設定のログイン項目を開く")
    }
    if login.error { Text("ログイン項目を変更できませんでした") }
  }
}
