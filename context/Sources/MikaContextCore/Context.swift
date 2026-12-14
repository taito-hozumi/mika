import Foundation

package struct Rect: Hashable {
    package let x, y, width, height: Double

    package init(_ x: Double, _ y: Double, _ width: Double, _ height: Double) {
        self.x = x
        self.y = y
        self.width = width
        self.height = height
    }

    package var valid: Bool {
        width > 0 && height > 0 && [x, y, width, height, x + width, y + height].allSatisfy(\.isFinite)
    }

    // The first center >= each edge gives a half-open range of covered cells.
    func cells(on screen: Rect) -> (UInt64, Range<Int>) {
        func boundary(_ edge: Double, _ length: Double, _ count: Double) -> Int {
            Int(min(count, max(0, (edge / length * count - 0.5).rounded(.up))))
        }
        let left = boundary(x - screen.x, screen.width, 64)
        let right = boundary(x + width - screen.x, screen.width, 64)
        let top = boundary(y - screen.y, screen.height, 36)
        let bottom = boundary(y + height - screen.y, screen.height, 36)
        return ((UInt64.max << left) & ~(UInt64.max << right), top..<bottom)
    }
}

package struct Display: Equatable {
    package let id: UInt32
    package let bounds: Rect

    package init(_ id: UInt32, _ bounds: Rect) {
        self.id = id
        self.bounds = bounds
    }
}

package struct Layout {
    private var displays: [Display] = []
    package private(set) var number = 0
    package var screens: [Display] { Array(displays.prefix(4)) }
    package var truncated: Bool { displays.count > 4 }

    // CG returns the primary first. Mirrored displays share logical bounds.
    @discardableResult
    package mutating func update(_ active: [Display]) -> Bool {
        guard let main = active.first else { return false }
        var seen = Set([main.bounds])
        let others = active.dropFirst().sorted {
            ($0.bounds.x, $0.bounds.y, $0.id) < ($1.bounds.x, $1.bounds.y, $1.id)
        }
        let next = [main] + others.filter { seen.insert($0.bounds).inserted }
        guard next != displays else { return false }
        number += 1
        displays = next
        return true
    }

    package init() {}
}

package struct App: Encodable, Equatable {
    package let id, name: String

    package let pid: Int32
    package var withoutTitle: App {
        var app = self
        app.title = nil
        return app
    }
    var title: String?
    private enum CodingKeys: CodingKey { case id, name, title }

    package init?(_ id: String, _ name: String, pid: Int32 = 0) {
        self.pid = pid
        guard (1...255).contains(id.utf8.count),
              id.utf8.allSatisfy({ (48...57).contains($0) || (65...90).contains($0)
                  || (97...122).contains($0) || [45, 46, 95].contains($0) }) else { return nil }
        var clean = ""
        for character in name.unicodeScalars where !CharacterSet.controlCharacters.contains(character)
            && !CharacterSet.newlines.contains(character) {
            if clean.utf8.count + character.utf8.count > 128 { break }
            clean.unicodeScalars.append(character)
        }
        self.id = id
        self.name = clean.trimmingCharacters(in: .whitespacesAndNewlines)
        if self.name.isEmpty { return nil }
    }
}

package struct Window {
    let bounds: Rect
    let app: App?
    let alpha: Double
    let layer: Int
    let visible: Bool
    let owner: String

    package init(_ bounds: Rect, _ app: App?, alpha: Double = 1, layer: Int = 0,
                 visible: Bool = true, owner: String = "") {
        self.bounds = bounds
        self.app = app
        self.alpha = alpha
        self.layer = layer
        self.visible = visible
        self.owner = owner
    }
}

package struct Screen: Encodable {
    package let d: Int
    package var apps: [App]
    // Coordinates and process IDs never enter the wire format.
    let frontCandidates: Set<Rect>
    let targets: [Int: Rect]
    private enum CodingKeys: CodingKey { case d, apps }
}

package struct Policy {
    private let excluded: Set<String>
    private let auth = ["com.apple.securityagent", "com.apple.coreauthui",
                        "com.apple.localauthentication", "com.apple.authorizationhost",
                        "com.apple.loginwindow", "com.apple.screensaver.engine"]
    private let passwords = ["com.1password.1password", "com.agilebits.onepassword7",
                             "com.agilebits.onepassword7-helper", "com.agilebits.onepassword4-helper",
                             "com.1password.1password-launcher",
                             "com.agilebits.onepassword-osx", "com.agilebits.onepassword4",
                             "com.bitwarden.desktop", "com.apple.keychainaccess",
                             "com.apple.passwords", "com.apple.passwordsapp"]
    private let authNames = ["securityagent", "coreauthui", "authorizationhost",
                             "loginwindow", "screensaverengine", "screensaver"]
    private let system = ["com.apple.dock", "com.apple.controlcenter", "com.apple.systemuiserver",
                          "com.apple.notificationcenterui", "com.apple.windowmanager",
                          "io.github.taito-hozumi.mika.menu"]

    package init(excluding: [String]) {
        excluded = Set(excluding.map { $0.lowercased() })
    }

    private func matches(_ id: String, _ roots: [String]) -> Bool {
        roots.contains { id == $0 || id.hasPrefix($0 + ".") || id.hasPrefix($0 + "-") }
    }

    private func hidden(_ app: App, owner: String = "") -> Bool {
        let id = app.id.lowercased()
        return excluded.contains(id) || matches(id, passwords) || matches(id, auth)
            || matches(id, system) || [owner, app.name].contains { raw in
                let name = raw.lowercased()
                return authNames.contains(name) || name == "mika"
                    || ["1password", "bitwarden", "keychain access", "passwords"].contains {
                        name == $0 || name.hasPrefix($0 + " ")
                    }
            }
    }

    package func allowsFront(_ app: App) -> Bool { !hidden(app) }

    package func observe(front: App?, layout: Layout, windows: [Window]) -> [Screen]? {
        guard let front, allowsFront(front), layout.number > 0 else { return nil }
        let visible = windows.filter { $0.visible && $0.bounds.valid && $0.alpha > 0.05 }
        for window in visible {
            if authNames.contains(window.owner.lowercased())
                || authNames.contains(window.app?.name.lowercased() ?? "")
                || matches(window.app?.id.lowercased() ?? "", auth) { return nil }
        }
        return layout.screens.enumerated().map { offset, display in
            var covered = [UInt64](repeating: 0, count: 36)
            var frontCandidates = Set<Rect>()
            var best: [String: (area: Int, z: Int, app: App)] = [:]
            for (z, window) in visible.enumerated() {
                let (mask, rows) = window.bounds.cells(on: display.bounds)
                if mask == 0 { continue }
                var area = 0
                for row in rows {
                    area += (mask & ~covered[row]).nonzeroBitCount
                    if window.alpha >= 0.5 { covered[row] |= mask }
                }
                guard area * 20 >= 64 * 36, window.layer == 0,
                      window.bounds.width >= 80, window.bounds.height >= 60,
                      let app = window.app, !hidden(app, owner: window.owner) else { continue }
                if app.pid == front.pid && app.id == front.id { frontCandidates.insert(window.bounds) }
                let key = app.id.lowercased()
                if area > (best[key]?.area ?? 0) { best[key] = (area, z, app) }
            }
            let ranked = best.values.sorted {
                $0.area == $1.area ? $0.z < $1.z : $0.area > $1.area
            }
            let top = ranked.prefix(3)
            let nearest = top.indices.sorted { top[$0].z < top[$1].z }.prefix(2)
            let targets = Dictionary(uniqueKeysWithValues: nearest.map { ($0, visible[top[$0].z].bounds) })
            return Screen(d: offset + 1, apps: top.map(\.app),
                          frontCandidates: frontCandidates, targets: targets)
        }
    }
}

package struct Snapshot: Encodable {
    let v = 1
    let run: String
    package let seq: Int
    let at: Double
    let layout: Int
    var front: App
    var screens: [Screen]
    let truncated: Bool

    package init(run: String, seq: Int, at: Double, layout: Layout, front: App, screens: [Screen]) {
        self.run = run
        self.seq = seq
        self.at = at
        self.layout = layout.number
        self.front = front
        self.screens = screens
        self.truncated = layout.truncated
    }

    package func line() throws -> Data {
        var data = try JSONEncoder().encode(self)
        data.append(10)
        return data
    }
}

package struct Schedule {
    private var grid: Double
    private var pending: Double?
    private var last = -Double.infinity

    package init(start: Double) { grid = start }

    package mutating func request(_ now: Double, activation: Bool = false) {
        pending = now + (activation ? 0.25 : 0)
    }

    package mutating func due(_ now: Double) -> Bool {
        guard now - last >= 1, now >= grid || now >= (pending ?? .infinity) else { return false }
        if now >= grid { grid += (floor((now - grid) / 30) + 1) * 30 }
        if now >= (pending ?? .infinity) { pending = nil }
        last = now
        return true
    }
}

package struct SessionGate {
    package enum Block { case sleep, screens, session, lock, saver }
    private var blocked = Set<Block>()
    package private(set) var generation = 0
    package private(set) var active = false

    package init() {}

    package mutating func set(_ block: Block, paused: Bool) {
        if paused {
            blocked.insert(block)
            generation += 1
            active = false
        } else {
            blocked.remove(block)
        }
    }

    // A wake or unlock notification cannot by itself authorize a sample.
    package mutating func check(_ confirmed: Bool) -> Bool {
        if active && !confirmed { generation += 1 }
        active = blocked.isEmpty && confirmed
        return active
    }
}
