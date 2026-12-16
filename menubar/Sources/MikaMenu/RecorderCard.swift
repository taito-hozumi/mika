import MikaMenuCore
import SwiftUI

extension Color {
  static let mikaMint = Color(red: 0.18, green: 0.83, blue: 0.75)
  static let mikaInk = Color(red: 0.05, green: 0.09, blue: 0.17)
  static let mikaAccent = Color(
    nsColor: NSColor(name: nil) { appearance in
      appearance.bestMatch(from: [.darkAqua, .aqua]) == .darkAqua
        ? NSColor(srgbRed: 0.18, green: 0.83, blue: 0.75, alpha: 1)
        : NSColor(srgbRed: 0.01, green: 0.43, blue: 0.39, alpha: 1)
    })
}

extension View {
  func control(_ id: String, _ label: String) -> some View {
    accessibilityIdentifier("mika." + id).accessibilityLabel(label)
  }

  func surface(radius: CGFloat = 12) -> some View {
    let shape = RoundedRectangle(cornerRadius: radius, style: .continuous)
    return background(.regularMaterial, in: shape)
      .overlay(shape.strokeBorder(.primary.opacity(0.09), lineWidth: 1).allowsHitTesting(false))
  }
}

// A decorative activity indicator. Mika does not read the input's audio levels.
private struct ActivityWave: View {
  let live: Bool
  let visible: Bool
  @Environment(\.accessibilityReduceMotion) private var reduceMotion

  var body: some View {
    let animate = live && visible && !reduceMotion
    TimelineView(.animation(minimumInterval: 1 / 15, paused: !animate)) { time in
      Canvas { context, size in
        let phase = animate ? time.date.timeIntervalSinceReferenceDate * 4 : 0
        let colors: [Color] =
          live
          ? [Color.pink, Color(red: 1, green: 0.53, blue: 0.47), .pink]
          : [
            .mikaMint, Color(red: 0.45, green: 0.89, blue: 0.96),
            Color(red: 0.59, green: 0.59, blue: 1),
          ]
        var bars = Path()
        for i in 0..<55 {
          let x = Double(i) / 54
          let peaks = exp(-pow((x - 0.3) * 8, 2)) + 0.85 * exp(-pow((x - 0.69) * 7, 2))
          let rhythm =
            0.62 + 0.23 * sin(Double(i) * 1.8 + phase)
            + 0.15 * cos(Double(i) * 0.86 - phase)
          let height = 3 + (size.height - 3) * peaks * rhythm
          bars.addRoundedRect(
            in: CGRect(
              x: (size.width - 3) * x, y: (size.height - height) / 2,
              width: 3, height: height), cornerSize: CGSize(width: 1.5, height: 1.5))
        }
        context.fill(
          bars,
          with: .linearGradient(
            Gradient(colors: colors), startPoint: .zero,
            endPoint: CGPoint(x: size.width, y: 0)))
      }
    }
    .accessibilityHidden(true)
  }
}

struct RecorderCard: View {
  let model: MenuModel
  let start: () -> Void
  let setup: () -> Void

  private var unconfigured: Bool { model.configuration.executable.isEmpty }
  private var live: Bool { model.capturing }
  private var busy: Bool {
    [.checking, .starting, .stopping, .saving].contains(model.phase) || model.working
      || (model.status?.processingChunks ?? 0) > 0
  }
  private var indicator: Color {
    if live { return Color(red: 1, green: 0.34, blue: 0.4) }
    if unconfigured || model.hasProblem { return .orange }
    return .mikaMint
  }

  var body: some View {
    VStack(spacing: 6) {
      HStack {
        Text("mika").font(.system(size: 21, weight: .bold, design: .rounded)).tracking(-0.7)
        if model.viewOnly {
          Label("閲覧専用", systemImage: "eye").font(.caption).foregroundStyle(Color.mikaMint)
        }
        Spacer()
        if busy && !live {
          Image(systemName: "hourglass").font(.caption).foregroundStyle(Color.mikaMint)
        } else {
          Circle().fill(indicator).frame(width: 7, height: 7)
            .shadow(color: indicator.opacity(0.7), radius: 4)
        }
        Text(model.headline).font(.system(size: 12, weight: .medium))
          .lineLimit(1).minimumScaleFactor(0.85)
      }
      if unconfigured {
        Text("Mika 本体がまだ接続されていません")
          .font(.headline).fixedSize(horizontal: false, vertical: true).padding(.vertical, 6)
        Button(action: setup) { Label("設定を開く", systemImage: "gearshape") }
          .buttonStyle(TransportButton()).control("setup", "Mika の接続設定を開く")
      } else if model.status != nil || model.phase != .idle || model.paused {
        ActivityWave(live: live, visible: model.visible).frame(height: 32)
        if live && model.micSuspended {
          yieldNotice
        }
        HStack {
          // An external session has no local timer or stop control.
          if model.paused {
            Text("残り").font(.caption)
            Text(model.clock).font(.title2.monospacedDigit())
              .accessibilityLabel("再開まで残り " + model.clock)
          } else if model.phase == .idle, model.status?.recording.state == .external {
            if let timestamp = model.status?.lastAudioAt {
              let date = Date(timeIntervalSince1970: timestamp)
              TimelineView(.periodic(from: .now, by: 30)) { timeline in
                let minutes = floor(max(0, timeline.date.timeIntervalSince(date)) / 60)
                let age = minutes < 1 ? "1分以内" : "\(minutes.formatted())分前"
                Text("最終到着 \(age) ／ \(date, format: .dateTime.hour().minute().second())")
                  .font(.callout).monospacedDigit().lineLimit(1).minimumScaleFactor(0.8)
                  .help(date.formatted())
              }
            } else {
              Text("最初の音声を待っています").font(.callout)
            }
          } else if model.phase == .idle, model.status?.recording.source != nil {
            Label("外部で管理", systemImage: "lock.fill").font(.callout)
          } else if model.viewOnly {
            Label("状態を監視しています", systemImage: "eye").font(.callout)
          } else {
            Text(model.phase == .idle ? "00:00:00" : model.clock)
              .font(.system(size: 27, weight: .medium, design: .rounded)).monospacedDigit()
              .contentTransition(.numericText()).minimumScaleFactor(0.75).lineLimit(1)
              .accessibilityLabel("経過時間")
              .accessibilityValue(model.phase == .idle ? "00:00:00" : model.clock)
          }
          Spacer()
          action
        }
        .frame(height: 35)
      }
    }
    .foregroundStyle(.white)
    .padding(.horizontal, 16).padding(.vertical, 13)
    .background {
      ZStack {
        LinearGradient(
          colors: [
            .mikaInk,
            live
              ? Color(red: 0.29, green: 0.09, blue: 0.17)
              : Color(red: 0.07, green: 0.21, blue: 0.26),
          ],
          startPoint: .topLeading, endPoint: .bottomTrailing)
        Canvas { context, size in
          for r in stride(from: 38.0, through: 198, by: 23) {
            let rect = CGRect(
              x: size.width * 0.77 - r, y: size.height / 2 - r,
              width: 2 * r, height: 2 * r)
            context.stroke(Path(ellipseIn: rect), with: .color(.white.opacity(0.05)), lineWidth: 1)
          }
        }
      }
      .allowsHitTesting(false)
    }
    .clipShape(RoundedRectangle(cornerRadius: 16, style: .continuous))
    .shadow(color: .black.opacity(0.12), radius: 4, y: 2)
  }

  private var yieldNotice: some View {
    VStack(spacing: 5) {
      Text("他端末に譲っています（PC音声のみ録音中）")
        .font(.callout.weight(.semibold)).fixedSize(horizontal: false, vertical: true)
      if let reason = model.yieldReason, !reason.isEmpty {
        Text(reason).font(.caption).lineLimit(2).help(reason)
      }
      if !model.viewOnly && model.phase == .recording && model.source == .both {
        Button(action: model.overrideYield) {
          Label(model.overridePending ? "マイクを再開中" : "このMacで録る", systemImage: "play.fill")
        }
        .buttonStyle(TransportButton()).disabled(model.overridePending)
        .control("overrideYield", "このMacでマイク録音を再開")
      }
    }
    .multilineTextAlignment(.center).padding(.bottom, 5)
  }

  @ViewBuilder private var action: some View {
    if model.canStop {
      let recording = model.phase == .recording
      if recording {
        Menu {
          ForEach(PauseDuration.allCases, id: \.self) { duration in
            Button(duration.rawValue) { model.pause(duration) }
              .control("pause." + duration.rawValue, duration.rawValue + " 一時停止")
          }
        } label: {
          Image(systemName: "pause.fill").frame(width: 28, height: 32)
            .background(.white.opacity(0.16), in: Circle())
        }
        .menuStyle(.borderlessButton).menuIndicator(.hidden).fixedSize()
        .control("pause", "録音を一時停止する時間を選択").help("一時停止")
      }
      Button(action: model.stop) {
        Label(recording ? "停止" : "取り消す", systemImage: recording ? "stop.fill" : "xmark")
      }
      .buttonStyle(TransportButton(stop: true))
      .control("stop", "録音を停止または開始を取り消す")
    } else if !model.viewOnly && model.phase == .idle && (model.paused || model.status?.permitsStart == true) {
      Button(action: start) { Label(model.paused ? "今すぐ再開" : "録音開始", systemImage: "play.fill") }
        .buttonStyle(TransportButton()).disabled(!model.canStart)
        .control(model.paused ? "resume" : "start", model.paused ? "今すぐ録音を再開" : "選択した音源で録音開始")
    }
  }
}

private struct TransportButton: ButtonStyle {
  var stop = false
  @Environment(\.isEnabled) private var enabled

  func makeBody(configuration: ButtonStyleConfiguration) -> some View {
    configuration.label
      .font(.system(size: 13, weight: .semibold))
      .foregroundStyle(stop ? Color.white : Color.mikaInk)
      .padding(.horizontal, 10).frame(minWidth: stop ? 76 : 108, minHeight: 35)
      .background(
        stop ? Color(red: 0.86, green: 0.15, blue: 0.24) : .mikaMint, in: Capsule()
      )
      .contentShape(Capsule())
      .opacity(!enabled ? 0.48 : configuration.isPressed ? 0.75 : 1)
  }
}

private struct SourceButtonStyle: ButtonStyle {
  func makeBody(configuration: ButtonStyleConfiguration) -> some View {
    configuration.label.opacity(configuration.isPressed ? 0.75 : 1)
  }
}

struct SourceCards: View {
  let model: MenuModel
  private var current: Source {
    model.source ?? (model.status?.permitsStart == true ? model.selected : model.status?.recording.source)
      ?? model.selected
  }
  private var locked: Bool {
    !model.canQuit || model.paused
      || (model.status?.recording.source != nil && model.status?.permitsStart != true)
  }

  var body: some View {
    HStack(spacing: 8) {
      if current == .system {
        Label("Macの音のみ", systemImage: "speaker.wave.2.fill")
        Spacer()
        Image(systemName: "lock.fill")
      } else {
        card(.mic, "マイクのみ", "外部")
        card(.both, "マイク＋Macの音", "外部＋内部")
      }
    }
    .accessibilityElement(children: .contain)
    .control("mode", locked ? "録音する音源、変更不可" : "録音する音源")
  }

  private func card(_ source: Source, _ title: String, _ detail: String) -> some View {
    let chosen = source == current
    let shape = RoundedRectangle(cornerRadius: 12, style: .continuous)
    return Button {
      model.selected = source
    } label: {
      VStack(alignment: .leading, spacing: 6) {
        HStack(spacing: 4) {
          Image(systemName: "mic.fill")
          if source == .both { Image(systemName: "speaker.wave.2.fill") }
          Text(detail).font(.system(size: 10, weight: .medium))
          Spacer(minLength: 0)
          Image(systemName: chosen ? (locked ? "lock.fill" : "checkmark.circle.fill") : "circle")
            .foregroundStyle(chosen ? Color.mikaAccent : Color.secondary.opacity(0.45))
        }
        .font(.system(size: 13, weight: .semibold))
        .foregroundStyle(chosen ? Color.mikaAccent : .secondary)
        Text(title).font(.system(size: 13, weight: .semibold)).lineLimit(1).minimumScaleFactor(0.88)
      }
      .padding(.horizontal, 11).padding(.vertical, 10)
      .background(Color.mikaAccent.opacity(chosen ? 0.09 : 0), in: shape)
      .surface()
      .overlay(shape.strokeBorder(Color.mikaAccent.opacity(chosen ? 0.8 : 0), lineWidth: 1))
      .contentShape(shape)
    }
    .buttonStyle(SourceButtonStyle()).disabled(locked)
    .opacity(locked && !chosen ? 0.6 : 1)
    .control("mode." + source.rawValue, title + "、" + detail)
    .accessibilityAddTraits(chosen ? .isSelected : [])
  }
}
