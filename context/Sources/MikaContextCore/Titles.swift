import Foundation

package struct TitlePolicy {
    private static let browsers = [
        "com.apple.safari", "com.apple.safaritechnologypreview", "com.apple.safariviewservice",
        "com.apple.webkit", "com.google.chrome", "com.google.chromefortesting", "org.chromium.chromium",
        "company.thebrowser.dia", "company.thebrowser.browser", "company.thebrowser.arc",
        "org.mozilla.firefox", "org.mozilla.firefoxdeveloperedition", "org.mozilla.nightly",
        "org.mozilla.plugincontainer", "org.mozilla.firefoxbeta",
        "com.microsoft.edgemac", "com.microsoft.edge", "com.brave.browser",
        "com.operasoftware.opera", "com.operasoftware.operagx", "com.vivaldi.vivaldi",
        "com.operasoftware.operanext", "com.operasoftware.operadeveloper",
        "com.kagi.kagimacos", "com.kagi.orion", "com.duckduckgo.macos.browser",
        "org.torproject.torbrowser", "app.zen-browser.zen",
    ]
    private static let forbidden = try! NSRegularExpression(
        pattern: #"incognito|private\s*(?:browsing|window|mode|tab)|inprivate|シークレット|プライベート"#
            + #"|://|[^\s@]@[^\s@.]+\.[^\s@]|sk-|gh[pousr]_|github_pat_|xox[bpars]-|AIza|AKIA"#
            + #"|Bearer\s|-----BEGIN [^-\r\n]*PRIVATE KEY-----"#
            + #"|(?:password|passwd|token|secret|api[_-]?key)\s*[:=]"#,
        options: .caseInsensitive
    )
    private let allowed: Set<String>
    private let patterns: [NSRegularExpression]

    package init?(enabled: Bool, allow: [String], patterns: [String]) {
        guard enabled, (1...32).contains(allow.count), patterns.count <= 32,
              patterns.allSatisfy({ !$0.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
                  && $0.unicodeScalars.count <= 128 }),
              let compiled = try? patterns.map({ try NSRegularExpression(pattern: $0) })
        else { return nil }
        self.patterns = [Self.forbidden] + compiled
        allowed = Set(allow.map { $0.lowercased() }.filter { id in
            !Self.browsers.contains { id == $0 || id.hasPrefix($0 + ".") || id.hasPrefix($0 + "-") }
        })
        if allowed.isEmpty { return nil }
    }

    func allows(_ app: App) -> Bool { allowed.contains(app.id.lowercased()) && app.pid > 0 }

    private func clean(_ text: String) -> String {
        var result = ""
        var space = false
        for scalar in text.unicodeScalars {
            if scalar.properties.isWhitespace {
                space = !result.isEmpty
            } else if !CharacterSet.controlCharacters.contains(scalar) {
                if space { result.append(" ") }
                result.unicodeScalars.append(scalar)
                space = false
            }
        }
        return result
    }

    func sanitize(_ value: Any?) -> String? {
        guard let raw = value as? String, (1...4096).contains(raw.utf8.count) else { return nil }
        let normalized = clean(raw.precomposedStringWithCompatibilityMapping)
        let cleaned = clean(raw)
        func blocked(_ text: String) -> Bool {
            let range = NSRange(text.startIndex..., in: text)
            return patterns.contains { $0.firstMatch(in: text, range: range) != nil }
        }
        guard !cleaned.isEmpty, !blocked(raw), !blocked(normalized), !blocked(cleaned) else { return nil }
        var title = ""
        for character in cleaned.prefix(120) {
            if title.utf8.count + character.utf8.count > 512 { break }
            title.append(character)
        }
        title = clean(title)
        guard !title.isEmpty, !blocked(title), !blocked(clean(title.precomposedStringWithCompatibilityMapping))
        else { return nil }
        return title
    }
}

package enum AXFailure: Error { case timeout, unavailable }

package protocol AXSource {
    associatedtype Element: Equatable
    var trusted: Bool { get }
    func setTimeout(_ seconds: Float) -> Bool
    func focused(_ pid: Int32) throws -> Element?
    func windows(_ pid: Int32, limit: Int) throws -> [Element]
    func geometry(_ element: Element) throws -> (pid: Int32, minimized: Bool, bounds: Rect)?
    func title(_ element: Element) throws -> Any?
}

private extension Rect {
    func matches(_ other: Rect) -> Bool {
        abs(x - other.x) <= 4 && abs(y - other.y) <= 4
            && abs(x + width - other.x - other.width) <= 4
            && abs(y + height - other.y - other.height) <= 4
    }
}

// All state here belongs to one serial worker. Never cache a title across samples.
package final class AXReader<Source: AXSource> {
    let source: Source
    let policy: TitlePolicy
    let clock: () -> Double
    private var configured: Bool?
    private var paused = [Int32: Double]()

    package init(_ source: Source, policy: TitlePolicy, clock: @escaping () -> Double) {
        self.source = source
        self.policy = policy
        self.clock = clock
    }

    func read(_ base: Snapshot, windows: [Window], deadline: Double,
              current: (App) -> Bool) -> Snapshot {
        let frontRects = Set(base.screens.flatMap(\.frontCandidates))
        var targets = [Int32: App]()
        if !frontRects.isEmpty && policy.allows(base.front) { targets[base.front.pid] = base.front }
        for screen in base.screens {
            for index in screen.targets.keys {
                let app = screen.apps[index]
                if policy.allows(app) { targets[app.pid] = app }
            }
        }
        guard !targets.isEmpty, source.trusted else { return base }
        if configured == nil { configured = source.setTimeout(0.08) }
        guard configured == true else { return base }
        var result = base
        paused = paused.filter { $0.value > clock() }
        let order = [base.front.pid] + targets.keys.filter { $0 != base.front.pid }.sorted()
        for pid in order {
            guard let app = targets[pid], paused[pid] == nil, current(app) else { continue }
            func call<T>(_ operation: () throws -> T) throws -> T {
                guard source.trusted, clock() + 0.08 <= deadline else { throw AXFailure.unavailable }
                let start = clock()
                let result = Result { try operation() }
                if clock() - start >= 0.08 { throw AXFailure.timeout }
                return try result.get()
            }
            do {
                let isFront = pid == base.front.pid && !frontRects.isEmpty
                let focused = isFront ? try call { try source.focused(pid) } : nil
                let listed = try call { try source.windows(pid, limit: 12) }.prefix(12)
                var elements = Array(listed)
                if let focused, !listed.contains(focused) { elements.append(focused) }
                var candidates = [(element: Source.Element, bounds: Rect)]()
                for element in elements {
                    if let info = try call({ try source.geometry(element) }),
                       info.pid == pid, !info.minimized, info.bounds.valid {
                        candidates.append((element, info.bounds))
                    }
                }
                let cg = windows.filter { $0.app?.pid == pid && $0.visible && $0.bounds.valid }
                for (element, bounds) in candidates {
                    let matches = cg.filter { $0.bounds.matches(bounds) }
                    guard matches.count == 1, let rect = matches.first?.bounds,
                          candidates.filter({ $0.bounds.matches(rect) }).count == 1 else { continue }
                    let front = element == focused && frontRects.contains(rect)
                    var positions = [(Int, Int)]()
                    if listed.contains(element) {
                        for (i, screen) in base.screens.enumerated() {
                            for (j, target) in screen.targets
                                where target == rect && screen.apps[j].pid == pid {
                                positions.append((i, j))
                            }
                        }
                    }
                    guard front || !positions.isEmpty, current(app),
                          let title = try policy.sanitize(call { try source.title(element) })
                    else { continue }
                    if front { result.front.title = title }
                    for (i, j) in positions { result.screens[i].apps[j].title = title }
                }
            } catch AXFailure.timeout {
                paused[pid] = clock() + 60
            } catch {
                continue
            }
        }
        guard source.trusted, clock() < deadline else { return base }
        return result
    }
}

// Submission and delivery are on the main queue. A timeout releases the sample,
// but the worker stays busy until the outstanding synchronous call actually returns.
package final class TitleWorker<Source: AXSource> {
    private let queue = DispatchQueue(label: "mika.context.ax")
    private let reader: AXReader<Source>
    private var busy = false

    package init(_ reader: AXReader<Source>) { self.reader = reader }

    package func submit(_ base: Snapshot, windows: [Window], current: @escaping (App) -> Bool,
                        deliver: @escaping (Snapshot) -> Void) {
        guard !busy, reader.source.trusted else { deliver(base); return }
        busy = true
        let deadline = reader.clock() + 0.4
        var delivered = false
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.4) {
            guard !delivered else { return }
            delivered = true
            deliver(base)
        }
        queue.async { [self] in
            let result = reader.read(base, windows: windows, deadline: deadline) { app in
                DispatchQueue.main.sync { current(app) }
            }
            DispatchQueue.main.async { [self] in
                busy = false
                guard !delivered else { return }
                delivered = true
                let apps = [result.front] + result.screens.flatMap(\.apps)
                let valid = apps.allSatisfy { $0.title == nil || current($0) }
                deliver(valid && reader.source.trusted && reader.clock() < deadline ? result : base)
            }
        }
    }
}
