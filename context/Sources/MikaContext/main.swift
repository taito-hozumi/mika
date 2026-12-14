import AppKit
import CoreGraphics
import MikaContextCore

struct Settings: Decodable {
    let run: String
    let exclude_bundle_ids: [String]
    let titles_enabled: Bool?
    let title_allow_bundle_ids: [String]?
    let exclude_title_patterns: [String]?
}

func uptime() -> Double { ProcessInfo.processInfo.systemUptime }

// Independent of the main run loop, including a blocked WindowServer call or stdout pipe.
DispatchQueue.global().async {
    var input = pollfd(fd: STDIN_FILENO, events: Int16(POLLIN), revents: 0)
    var bytes = Data()
    var configured = false
    var deadline = uptime() + 15
    while uptime() < deadline {
        let result = poll(&input, 1, 500)
        if result == 0 || (result < 0 && errno == EINTR) { continue }
        var byte: UInt8 = 0
        guard result > 0, read(STDIN_FILENO, &byte, 1) == 1 else { _exit(0) }
        if byte != 10 {
            guard bytes.count < (configured ? 16384 : 49152) else { _exit(1) }
            bytes.append(byte)
            continue
        }
        if !configured {
            guard let settings = try? JSONDecoder().decode(Settings.self, from: bytes),
                  !settings.run.isEmpty, settings.run.utf8.count <= 64,
                  settings.exclude_bundle_ids.count <= 32 else { _exit(1) }
            DispatchQueue.main.async { Observer(settings).start() }
            configured = true
        } else if bytes != Data("ping".utf8) {
            _exit(0) // stop or invalid control word
        }
        bytes.removeAll()
        deadline = uptime() + 15
    }
    _exit(0)
}

func displays() -> [Display]? {
    var count: UInt32 = 0
    guard CGGetActiveDisplayList(0, nil, &count) == .success, count > 0 else { return nil }
    var ids = [CGDirectDisplayID](repeating: 0, count: Int(count) + 1)
    guard CGGetActiveDisplayList(UInt32(ids.count), &ids, &count) == .success,
          count > 0, count < ids.count else { return nil }
    var result: [Display] = []
    for id in ids.prefix(Int(count)) {
        let rect = CGDisplayBounds(id)
        let bounds = Rect(rect.minX, rect.minY, rect.width, rect.height)
        guard bounds.valid, CGDisplayIsAsleep(id) == 0 else { return nil }
        result.append(Display(id, bounds))
    }
    return result
}

func sessionActive() -> Bool {
    guard let session = CGSessionCopyCurrentDictionary() as? [String: Any],
          session[kCGSessionOnConsoleKey] as? Bool == true,
          session[kCGSessionLoginDoneKey] as? Bool == true,
          session[kCGSessionUserIDKey] as? UInt32 == getuid() else { return false }
    // The lock marker can be absent on an unlocked desktop. Also require an active
    // foreground process and reject login/saver overlays and pending lock notifications.
    if let locked = session["CGSSessionScreenIsLocked"], locked as? Bool != false { return false }
    return !NSWorkspace.shared.runningApplications.contains {
        $0.bundleIdentifier?.lowercased() == "com.apple.screensaver.engine"
            || $0.localizedName == "ScreenSaverEngine"
    }
}

func application(_ process: NSRunningApplication?, before: Date) -> App? {
    guard let process, !process.isTerminated, let id = process.bundleIdentifier,
          let name = process.localizedName, let launch = process.launchDate,
          launch <= before else { return nil }
    return App(id, name, pid: process.processIdentifier)
}

func windows(before: Date) -> [Window]? {
    guard let list = CGWindowListCopyWindowInfo(
        [.optionOnScreenOnly, .excludeDesktopElements], kCGNullWindowID
    ) as? [NSDictionary] else { return nil }
    var result: [Window] = []
    for info in list {
        guard let bounds = info[kCGWindowBounds as String] as? [String: Any],
              let rect = CGRect(dictionaryRepresentation: bounds as CFDictionary),
              let layer = info[kCGWindowLayer as String] as? Int,
              let alpha = info[kCGWindowAlpha as String] as? Double else { return nil }
        let pid = info[kCGWindowOwnerPID as String] as? Int32
        let process = pid.flatMap { NSRunningApplication(processIdentifier: $0) }
        result.append(Window(Rect(rect.minX, rect.minY, rect.width, rect.height),
                             application(process, before: before), alpha: alpha, layer: layer,
                             visible: info[kCGWindowIsOnscreen as String] as? Bool ?? true,
                             owner: info[kCGWindowOwnerName as String] as? String ?? ""))
    }
    return result
}

final class Observer {
    let run: String
    let policy: Policy
    let titles: TitleWorker<Accessibility>?
    var gate = SessionGate()
    var schedule = Schedule(start: uptime())
    var layout = Layout()
    var sequence = 0

    init(_ settings: Settings) {
        run = settings.run
        policy = Policy(excluding: settings.exclude_bundle_ids)
        titles = TitlePolicy(enabled: settings.titles_enabled ?? false,
                             allow: settings.title_allow_bundle_ids ?? [],
                             patterns: settings.exclude_title_patterns ?? []).map {
            TitleWorker(AXReader(Accessibility(), policy: $0, clock: uptime))
        }
    }

    func start() {
        let workspace = NSWorkspace.shared.notificationCenter
        let distributed = DistributedNotificationCenter.default()
        func observe(_ center: NotificationCenter, _ name: Notification.Name,
                     _ action: @escaping () -> Void) {
            _ = center.addObserver(forName: name, object: nil, queue: .main) { _ in action() }
        }
        func guardPair(_ center: NotificationCenter, _ block: SessionGate.Block,
                       _ off: Notification.Name, _ on: Notification.Name) {
            observe(center, off) {
                self.gate.set(block, paused: true)
                self.sequence += 1 // leave a gap even for a brief lock between samples
            }
            observe(center, on) {
                self.gate.set(block, paused: false)
                self.schedule.request(uptime())
            }
        }
        guardPair(workspace, .sleep, NSWorkspace.willSleepNotification, NSWorkspace.didWakeNotification)
        guardPair(workspace, .screens, NSWorkspace.screensDidSleepNotification,
                  NSWorkspace.screensDidWakeNotification)
        guardPair(workspace, .session, NSWorkspace.sessionDidResignActiveNotification,
                  NSWorkspace.sessionDidBecomeActiveNotification)
        guardPair(distributed, .lock, .init("com.apple.screenIsLocked"), .init("com.apple.screenIsUnlocked"))
        guardPair(distributed, .saver, .init("com.apple.screensaver.didstart"),
                  .init("com.apple.screensaver.didstop"))
        observe(workspace, NSWorkspace.didActivateApplicationNotification) {
            self.schedule.request(uptime(), activation: true)
        }
        observe(.default, NSApplication.didChangeScreenParametersNotification) {
            self.schedule.request(uptime())
        }
        Timer.scheduledTimer(withTimeInterval: 0.05, repeats: true) { _ in
            if self.schedule.due(uptime()) { self.sample() }
        }.tolerance = 0.01
    }

    func sample() {
        sequence += 1
        let generation = gate.generation
        let now = Date()
        let workspace = NSWorkspace.shared
        guard gate.check(sessionActive()), let active = displays(),
              let process = workspace.frontmostApplication, process.isActive,
              let front = application(process, before: now), policy.allowsFront(front),
              let list = windows(before: now) else { return }
        layout.update(active)
        guard let screens = policy.observe(front: front, layout: layout, windows: list) else { return }
        let snapshot = Snapshot(run: run, seq: sequence, at: now.timeIntervalSince1970,
                                layout: layout, front: front, screens: screens)
        func current(_ target: App) -> Bool {
            guard self.sequence == snapshot.seq, self.gate.generation == generation,
                  self.gate.check(sessionActive()), active == displays(),
                  !process.isTerminated, process.isActive,
                  workspace.frontmostApplication == process else { return false }
            let running = NSRunningApplication(processIdentifier: target.pid)
            return application(running, before: now) == target.withoutTitle
        }
        func send(_ result: Snapshot) {
            guard current(front), let line = try? result.line() else { return }
            do { try FileHandle.standardOutput.write(contentsOf: line) } catch { _exit(1) }
        }
        // Allow pending session notifications to invalidate this acquisition.
        DispatchQueue.main.async {
            guard current(front) else { return }
            if let titles = self.titles {
                titles.submit(snapshot, windows: list, current: current, deliver: send)
            } else {
                send(snapshot)
            }
        }
    }
}

NSApplication.shared.setActivationPolicy(.prohibited)
NSApplication.shared.run()
