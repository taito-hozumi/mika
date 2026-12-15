import AppKit
import MikaMenuCore
import ServiceManagement
import SwiftUI

struct SettingsView: View {
  @Bindable var model: MenuModel
  let login: Login
  let section: SettingsSection
  let back: () -> Void
  @State private var draft: Configuration
  @State private var candidates: [Configuration] = []
  @State private var showPaths = false
  private let prefs = UserDefaults.standard

  init(model: MenuModel, login: Login, section: SettingsSection, back: @escaping () -> Void) {
    self.model = model
    self.login = login
    self.section = section
    self.back = back
    _draft = State(initialValue: model.configuration)
  }

  var body: some View {
    VStack(spacing: 0) {
      HStack {
        Button(action: back) { Label("戻る", systemImage: "chevron.left") }
          .control("settings", "メイン画面に戻る").buttonStyle(.plain)
        Spacer()
        if model.canStop {
          Button(model.phase == .recording ? "停止" : "取り消す", action: model.stop)
            .buttonStyle(.borderedProminent).tint(.red).controlSize(.small)
            .control("stop", "録音を停止または開始を取り消す")
        }
      }
      .overlay(Text("詳細設定").font(.headline))
      .padding(.horizontal, 16).frame(height: 44)
      Divider()
      ScrollViewReader { proxy in
        ScrollView {
          VStack(spacing: 14) {
            if !model.viewOnly {
              group("マイク入力", "mic.fill") { microphone }.id(SettingsSection.microphone)
            }
            group("アプリ動作", "switch.2") { behavior }
            group("環境", "terminal") { environment }.id(SettingsSection.environment)
            group("診断", "stethoscope") { diagnostics }.id(SettingsSection.diagnostics)
          }
          .padding(14)
        }
        .onAppear {
          candidates = model.configuration.candidates()
          if section != .microphone { proxy.scrollTo(section, anchor: .top) }
        }
        .onChange(of: model.diagnostics) { _, result in
          if result != nil { proxy.scrollTo("output", anchor: .bottom) }
        }
      }
    }
    .frame(width: 356, height: 490)
  }

  private func group<Content: View>(
    _ title: String, _ icon: String, @ViewBuilder content: () -> Content
  ) -> some View {
    VStack(alignment: .leading, spacing: 9) {
      Label(title, systemImage: icon).font(.headline).foregroundStyle(Color.mikaAccent)
      content()
    }
    .frame(maxWidth: .infinity, alignment: .leading)
    .padding(13).surface()
  }

  @ViewBuilder private var microphone: some View {
    HStack {
      Picker("優先マイク", selection: $model.preference) {
        Text("自動").tag("")
        let items = model.devices?.inputs ?? []
        if !model.preference.isEmpty && !items.contains(where: { $0.uid == model.preference }) {
          Text("指定マイクなし・再選択").tag(model.preference)
        }
        ForEach(items, id: \.uid) { item in
          Text(item.name + (item.usable ? "" : "（\(item.unusableReason ?? "利用不可")）"))
            .tag(item.uid).disabled(!item.usable)
        }
      }
      .lineLimit(1).control("microphone", "優先するマイク")
      .disabled(!model.canQuit || model.configuration.executable.isEmpty)
      .onChange(of: model.preference) { _, value in prefs.set(value, forKey: "microphone") }
      Spacer(minLength: 0)
      Button {
        model.refresh(devices: true)
      } label: {
        Image(systemName: "arrow.clockwise")
      }
      .help("再読込").control("refresh", "状態とマイクを再読込")
      .disabled(model.configuration.executable.isEmpty)
    }
    Text("自動では内蔵・有線を優先し、AirPods と iPhone の連係マイクを除外します。")
      .font(.caption).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
    Divider()
    if model.preferredMicUnavailable {
      Text("指定マイク未接続").font(.callout).foregroundStyle(.orange)
    } else if let mic = model.devices?.mic {
      HStack {
        Text("開始候補").foregroundStyle(.secondary).fixedSize()
        Spacer()
        Text(mic.name).multilineTextAlignment(.trailing)
      }.font(.callout)
      if mic.transport == "virt" {
        Text("仮想入力の音源は確認できません").font(.caption).foregroundStyle(.orange)
      }
    } else {
      Text("マイク候補なし。録音ヘルパーと入力機器を確認してください。")
        .font(.caption).foregroundStyle(.secondary)
    }
  }

  private func setting(_ title: String, isOn: Binding<Bool>) -> some View {
    Toggle(isOn: isOn) {
      Text(title).frame(maxWidth: .infinity, alignment: .leading)
    }
  }

  private var behavior: some View {
    VStack(alignment: .leading, spacing: 9) {
      if !model.viewOnly {
        setting("ひとことのお誘い（待機 60 分後）", isOn: $model.duckEnabled)
          .control("invite", "ひとことのお誘い")
          .onChange(of: model.duckEnabled) { _, value in prefs.set(value, forKey: "invite") }
        Divider()
      }
      setting(
        "ログイン時に起動",
        isOn: Binding(
          get: { login.status == .enabled || login.status == .requiresApproval },
          set: { login.toggle($0) })
      )
      .control("login", "ログイン時に起動")
      if login.status == .requiresApproval {
        Button("システム設定でログイン項目を承認") { SMAppService.openSystemSettingsLoginItems() }
          .control("approve", "システム設定のログイン項目を開く")
      }
      if login.error { Text("ログイン項目を変更できませんでした").foregroundStyle(.orange) }
      Divider()
      setting(
        "最近の文字起こしをプレビュー",
        isOn: Binding(
          get: { !model.hidePreview },
          set: { value in
            model.hidePreview = !value
            prefs.set(!value, forKey: "hidePreview")
          })
      )
      .control("preview", "最近の文字起こしの表示を切り替える")
    }
    .toggleStyle(.switch).controlSize(.small).tint(.mikaAccent)
  }

  private var valid: Bool {
    draft.valid
      && (!candidates.contains { $0.executable == draft.executable } || draft.trustedCandidate)
  }

  @ViewBuilder private var environment: some View {
    Text("Mika CLI（.venv/bin/mika）").font(.callout.weight(.medium))
    if !candidates.isEmpty {
      Text("候補を選び、保存先を確認してから保存してください。").font(.caption)
      ForEach(Array(candidates.enumerated()), id: \.offset) { index, candidate in
        Button {
          draft = candidate
          showPaths = !candidate.overrides.isEmpty
        } label: {
          Text(candidate.executable).font(.caption.monospaced())
            .multilineTextAlignment(.leading).fixedSize(horizontal: false, vertical: true)
        }
        .control("candidate.\(index)", "CLI 候補 \(index + 1) を選択 \(candidate.executable)")
      }
    }
    HStack {
      TextField("CLI の絶対パス", text: $draft.executable).control("path", "Mika CLI の絶対パス")
      Button("選択…") {
        let panel = NSOpenPanel()
        panel.showsHiddenFiles = true
        panel.canChooseDirectories = false
        NSApp.activate()
        if panel.runModal() == .OK, let path = panel.url?.path { draft.executable = path }
      }.control("choose", "Mika CLI を選択")
    }
    DisclosureGroup("カスタム環境変数", isExpanded: $showPaths) {
      ForEach(Configuration.keys, id: \.self) { key in
        VStack(alignment: .leading, spacing: 3) {
          Text(key).font(.caption.monospaced()).foregroundStyle(.secondary)
          TextField(
            "絶対パス（任意）",
            text: Binding(
              get: { draft.overrides[key] ?? "" }, set: { draft.overrides[key] = $0 })
          )
          .control("env." + key, key)
        }.padding(.top, 4)
      }
    }
    .font(.callout).accessibilityIdentifier("mika.environment")
    setting("閲覧専用", isOn: model.forcedViewOnly ? .constant(true) : $draft.viewOnly)
      .toggleStyle(.switch).controlSize(.small)
      .control("viewOnly", "閲覧専用モードを切り替える")
      .disabled(model.forcedViewOnly || !model.canQuit || model.diagnosing)
    Text(model.forcedViewOnly ? "MIKA_VIEW_ONLY により有効です。" : "保存すると録音操作と手動の文字起こしを無効にします。")
      .font(.caption).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
    if !valid && !draft.executable.isEmpty {
      Text("実行可能な CLI と、環境変数の絶対パスを確認してください。")
        .font(.caption).foregroundStyle(.orange)
    }
    Button("保存して状態を確認") {
      guard model.canQuit, !model.diagnosing, valid else { return }
      prefs.set(draft.executable, forKey: "cli")
      prefs.set(draft.overrides, forKey: "environment")
      prefs.set(draft.viewOnly, forKey: "viewOnly")
      model.configure(draft)
      back()
    }
    .control("apply", "CLI 設定を保存して状態を確認")
    .buttonStyle(.borderedProminent).disabled(!valid || model.diagnosing || !model.canQuit)
    Divider()
    Button {
      if let dir = model.status?.configDir { NSWorkspace.shared.open(URL(fileURLWithPath: dir)) }
    } label: {
      Label("設定フォルダを開く", systemImage: "folder")
    }
    .control("folder", "設定フォルダを開く").disabled(model.status == nil)
    if let dir = model.status?.configDir {
      Text(dir).font(.caption).foregroundStyle(.secondary).textSelection(.enabled)
        .fixedSize(horizontal: false, vertical: true)
    }
  }

  @ViewBuilder private var diagnostics: some View {
    if let status = model.status {
      Text(
        "待ち \(status.pendingChunks) 件　処理中 \(status.processingChunks) 件　失敗 \(status.failedChunks) 件"
      )
      .font(.callout).monospacedDigit()
    }
    if !model.configuration.executable.isEmpty {
      ForEach(Array(model.notices.enumerated()), id: \.offset) { _, item in
        Text(item).font(.callout).textSelection(.enabled).fixedSize(
          horizontal: false, vertical: true)
      }
    }
    if !model.viewOnly {
      HStack {
        Button("診断を実行") { model.diagnose() }.control("doctor", "診断を実行")
          .disabled(model.diagnosing || model.configuration.executable.isEmpty)
        if model.diagnosing { ProgressView().controlSize(.small) }
        Text("mika doctor").font(.caption.monospaced()).foregroundStyle(.secondary)
      }
    }
    if let result = model.diagnostics {
      Text("保存済みの設定での診断結果").font(.caption)
      ScrollView {
        Text(result).font(.caption.monospaced()).textSelection(.enabled)
          .frame(maxWidth: .infinity, alignment: .leading).padding(8)
      }
      .frame(height: 150).background(.background, in: .rect(cornerRadius: 8)).id("output")
    }
  }
}
