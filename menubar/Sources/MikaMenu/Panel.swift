import AppKit
import MikaMenuCore
import SwiftUI

enum SettingsSection { case microphone, environment, diagnostics }

struct Panel: View {
  let model: MenuModel
  let login: Login
  @State private var settings: SettingsSection?
  private var expanded: Bool { model.previewExpanded }
  @State private var meetingPrompt = false
  @AppStorage("meetingConfirmed") private var confirmed = false
  @Environment(\.accessibilityReduceMotion) private var reduceMotion

  private var unconfigured: Bool { model.configuration.executable.isEmpty }
  private var animation: Animation? { reduceMotion ? nil : .easeInOut(duration: 0.18) }

  var body: some View {
    VStack(spacing: 0) {
      if let settings {
        SettingsView(model: model, login: login, section: settings) {
          withAnimation(animation) { self.settings = nil }
        }
        .transition(.opacity)
      } else {
        main.transition(.opacity)
      }
    }
    .background(.ultraThinMaterial)
    .onAppear {
      login.refresh()
      model.panel(true)
    }
    .onDisappear { model.panel(false) }
    .alert("マイクと Mac の音を録音しますか？", isPresented: $meetingPrompt) {
      Button("録音開始") {
        confirmed = true
        model.start()
      }.disabled(!model.canStart).control("meeting.confirm", "マイクと Mac の音の録音を開始")
      Button("キャンセル", role: .cancel) {}.control("meeting.cancel", "録音を取り消す")
    } message: {
      Text("マイクと Mac の再生音を別々に保存します。同席者の同意を得てから開始してください。")
    }
  }

  private func open(_ section: SettingsSection) {
    model.setPreviewExpanded(false)
    withAnimation(animation) { settings = section }
  }

  private var main: some View {
    VStack(spacing: 10) {
      RecorderCard(model: model) {
        if model.selected == .both && !confirmed { meetingPrompt = true } else { model.start() }
      } setup: {
        open(.environment)
      }
      if !unconfigured {
        let showInputs = !model.viewOnly && model.status != nil
          && (model.status?.recording.state != .external || model.status?.permitsStart == true
            || model.phase != .idle)
        if showInputs {
          SourceCards(model: model)
        }
        if let notice = model.notices.first {
          let disconnected = model.status == nil
          Button {
            open(disconnected ? .environment : .diagnostics)
          } label: {
            HStack {
              Image(systemName: "exclamationmark.triangle.fill").foregroundStyle(.orange)
              Text(notice).lineLimit(2).multilineTextAlignment(.leading)
              Spacer(minLength: 0)
              Image(systemName: "chevron.right")
            }
            .font(.caption).padding(9).background(.orange.opacity(0.1), in: .rect(cornerRadius: 9))
          }
          .buttonStyle(.plain).control("notice", notice + (disconnected ? "、接続設定を開く" : "、診断を開く"))
        }
        VStack(spacing: 0) {
          if showInputs { inputRow }
          if let status = model.status, status.setup == .ready {
            queueRow(status)
          }
          if !model.hidePreview, let status = model.status, status.setup == .ready {
            Divider()
            recent(status)
          }
        }.padding(.horizontal, 11).surface()
      }
      HStack {
        if !unconfigured {
          Button {
            open(.environment)
          } label: {
            Label("詳細設定", systemImage: "gearshape")
          }.control("settings", "詳細設定を開く")
        }
        Spacer()
        Button("終了") { NSApp.terminate(nil) }.control("quit", "Mika を終了")
      }
      .font(.callout).foregroundStyle(.secondary).buttonStyle(.plain)
      .padding(.horizontal, 5).padding(.vertical, 2)
    }
    .padding(12).frame(width: 324)
  }

  private var inputRow: some View {
    HStack(spacing: 5) {
      let missing = model.preferredMicUnavailable
      let mic = missing ? "指定マイク未接続" : (model.devices?.mic?.name ?? "マイク候補なし")
      let detail = missing ? mic : "開始候補 " + mic
      let external = model.phase == .idle && model.status?.recording.source != nil
      Button {
        open(.microphone)
      } label: {
        HStack(spacing: 5) {
          Image(systemName: "mic.fill").frame(width: 15)
          Text(!missing && (external || model.warning != nil) ? "候補 " + mic : mic)
            .lineLimit(1).truncationMode(.middle)
          Image(systemName: "chevron.right").font(.system(size: 9, weight: .medium))
          Spacer(minLength: 0)
        }.contentShape(Rectangle())
      }
      .buttonStyle(.plain).help(detail).control("input", "マイク入力、" + detail)
      if (model.status?.pendingChunks ?? 0) > 0 {
        Button("文字起こし") { model.processQueue() }
          .controlSize(.mini).fixedSize().disabled(!model.canStart)
          .control("worker", "全録音の未処理分を文字起こし").help("全録音の未処理分を文字起こし")
      }
    }
    .font(.callout).foregroundStyle(.secondary).frame(height: 35)
  }

  private func queueRow(_ status: Status) -> some View {
    let counts =
      "待ち \(status.pendingChunks) 件、処理中 \(status.processingChunks) 件、失敗 \(status.failedChunks) 件"
    return VStack(alignment: .leading, spacing: 7) {
      Button {
        open(.diagnostics)
      } label: {
        HStack(spacing: 6) {
          badge("待ち", status.pendingChunks, .secondary)
          badge("処理中", status.processingChunks, .mikaAccent)
          badge("失敗", status.failedChunks, .red)
          Spacer(minLength: 0)
          Image(systemName: "chevron.right").font(.caption).foregroundStyle(.secondary)
        }.contentShape(Rectangle())
      }
      .buttonStyle(.plain).control("queue", counts + "、診断を開く").help(counts)
      HStack {
        if let days = status.audioRetentionDays {
          Text(days == 0 ? "原音の自動削除なし" : "原音保持 \(days)日")
        }
        Spacer()
        if let count = status.externalActiveSessions, count > 0 {
          Text("外部録音 \(count)件")
        }
      }.font(.caption).foregroundStyle(.secondary)
    }.padding(.vertical, 9)
  }

  private func badge(_ name: String, _ count: Int, _ color: Color) -> some View {
    let tint = count == 0 ? Color.secondary : color
    return Text("\(name) \(count > 999 ? "999+" : String(count))")
      .font(.system(size: 11, weight: .medium)).monospacedDigit()
      .foregroundStyle(tint).padding(.horizontal, 6).padding(.vertical, 4)
      .background(tint.opacity(0.11), in: .rect(cornerRadius: 5))
  }

  private func recent(_ status: Status) -> some View {
    VStack(spacing: 0) {
      Button {
        withAnimation(animation) { model.setPreviewExpanded(!expanded) }
      } label: {
        HStack(spacing: 6) {
          Image(systemName: "text.alignleft").foregroundStyle(.secondary).frame(width: 15)
          Text("最近の文字起こし").font(.callout.weight(.medium))
          Spacer()
          Image(systemName: "chevron.right").font(.caption.weight(.semibold))
            .foregroundStyle(.secondary).rotationEffect(.degrees(expanded ? 90 : 0))
        }.frame(height: 35).contentShape(Rectangle())
      }.buttonStyle(.plain)
        .control("recent", "最近の文字起こし（全録音）を" + (expanded ? "折りたたむ" : "展開"))
      if expanded {
        VStack(alignment: .leading, spacing: 9) {
          if status.recentSegments.isEmpty {
            Text("文字起こしはまだありません").foregroundStyle(.secondary)
          }
          ForEach(status.recentSegments.prefix(5)) { segment in
            let date = Date(timeIntervalSince1970: segment.absoluteStart)
            HStack(spacing: 7) {
              Circle().fill(Color.mikaAccent).frame(width: 5, height: 5)
              Text(date, format: .dateTime.hour().minute()).monospacedDigit()
                .foregroundStyle(.secondary).fixedSize().help(date.formatted())
              Text(segment.text.replacingOccurrences(of: "\n", with: " ")).lineLimit(1)
            }
          }
        }
        .font(.callout).frame(maxWidth: .infinity, alignment: .leading)
        .padding(.leading, 5).padding(.bottom, 12)
      }
    }
  }
}

extension MenuModel {
  var notices: [String] {
    var items = [message, warning].compactMap { $0 }
    guard let status else {
      if checkedConnection { items.append("Mika 本体に接続できません。接続設定を確認してください。") }
      return items
    }
    if status.setup == .missing {
      items.append("導入ガイドに沿って Mika 本体の初期設定を完了してください。")
    } else if status.recording.state == .unknown {
      items.append(
        "終了を確認できない録音が \(status.activeSessions) 件あります。録音状態を確認してください。")
    } else if !viewOnly && phase == .idle && status.localRecordingAllowed == false
      && [.idle, .external].contains(status.recording.state)
    {
      items.append("この Mac では録音を開始できません。保存先の書き込み権限を確認してください。")
    }
    for item in status.warnings
    where item.code != "session_unverified" && !items.contains(item.message) {
      items.append(item.message)
    }
    if !status.transcribe { items.append("録音時の文字起こしはオフです") }
    return items
  }
}
