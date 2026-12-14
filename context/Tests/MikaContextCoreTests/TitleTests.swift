import XCTest
@testable import MikaContextCore

private final class FakeAX: AXSource {
    var trusted = true
    var timeoutOK = true
    var timeout: Float?
    var now = 0.0
    var focus: Int? = 1
    var listed: [Int32: [Int]] = [1: [1]]
    var info: [Int: (Int32, Bool, Rect)] = [1: (1, false, Rect(0, 0, 640, 360))]
    var values: [Int: Any] = [1: "Draft"]
    var probes = [Int]()
    var reads = [Int]()
    var onRead: () throws -> Void = {}

    func setTimeout(_ seconds: Float) -> Bool {
        timeout = seconds
        return timeoutOK
    }
    func focused(_ pid: Int32) -> Int? { focus }
    func windows(_ pid: Int32, limit: Int) -> [Int] {
        XCTAssertEqual(limit, 12)
        return listed[pid] ?? []
    }
    func geometry(_ element: Int) -> (pid: Int32, minimized: Bool, bounds: Rect)? {
        probes.append(element)
        return info[element]
    }
    func title(_ element: Int) throws -> Any? {
        reads.append(element)
        try onRead()
        return values[element]
    }
}

final class TitleTests: XCTestCase {
    private let ax = FakeAX()
    private let editor = App("org.Editor", "Editor", pid: 1)!
    private let full = Rect(0, 0, 640, 360)
    private let policy = TitlePolicy(enabled: true, allow: ["ORG.EDITOR", "org.second", "org.third"],
                                     patterns: ["Internal\\d+", "RAW  ONLY"])!
    private lazy var reader = AXReader(ax, policy: policy, clock: { [ax] in ax.now })

    private func snapshot(_ windows: [Window], front: App? = nil) -> Snapshot? {
        var layout = Layout()
        layout.update([Display(1, full)])
        let app = front ?? editor
        let filter = Policy(excluding: ["org.excluded"])
        guard let screens = filter.observe(front: app, layout: layout, windows: windows) else { return nil }
        return Snapshot(run: "test", seq: 1, at: 100, layout: layout, front: app, screens: screens)
    }

    private func read(_ windows: [Window]? = nil, current: Bool = true) -> Snapshot {
        let list = windows ?? [Window(full, editor)]
        return reader.read(snapshot(list)!, windows: list, deadline: ax.now + 0.4) { _ in current }
    }

    func testDeniedRevokedOrPaused() {
        ax.trusted = false
        XCTAssertNil(read().front.title)
        XCTAssertNil(ax.timeout)
        ax.trusted = true
        XCTAssertNil(read(current: false).front.title)
        XCTAssertTrue(ax.probes.isEmpty)
        ax.onRead = { [ax] in ax.trusted = false }
        let result = read()
        XCTAssertNil(result.front.title)
        XCTAssertNil(result.screens[0].apps[0].title)
        XCTAssertEqual(ax.timeout, 0.08)
        XCTAssertEqual(ax.reads, [1])
    }

    func testTimeoutConfigurationFailureDisablesAX() {
        ax.timeoutOK = false
        XCTAssertNil(read().front.title)
        ax.timeoutOK = true
        XCTAssertNil(read().front.title)
        XCTAssertTrue(ax.probes.isEmpty)
    }

    func testTimeoutPausesOnlyThatPID() {
        ax.onRead = { throw AXFailure.timeout }
        XCTAssertNil(read().front.title)
        ax.onRead = {}
        ax.now = 59.99
        let second = App("org.second", "Second", pid: 2)!
        ax.listed[2] = [2]
        ax.info[2] = (2, false, full)
        ax.values[2] = "Notes"
        XCTAssertNil(read().front.title)
        XCTAssertEqual(read([Window(full, second)]).screens[0].apps[0].title, "Notes")
        XCTAssertEqual(ax.reads, [1, 2])
        ax.now = 60
        XCTAssertEqual(read().front.title, "Draft")
        ax.onRead = { [ax] in ax.now += 0.09 }
        XCTAssertNil(read().front.title)
        ax.onRead = {}
        ax.now = 120
        XCTAssertNil(read().front.title)
        ax.now = 121
        XCTAssertEqual(read().front.title, "Draft")
    }

    func testDeadlineAndNoQueueWhileBlocked() {
        let list = [Window(full, editor)]
        let base = snapshot(list)!
        let worker = TitleWorker(AXReader(ax, policy: policy, clock: { ProcessInfo.processInfo.systemUptime }))
        let done = expectation(description: "deadline")
        let finished = expectation(description: "late call returned")
        let release = DispatchSemaphore(value: 0)
        ax.onRead = {
            _ = release.wait(timeout: .now() + 2)
            finished.fulfill()
        }
        var deliveries = 0
        worker.submit(base, windows: list, current: { _ in true }) { result in
            deliveries += 1
            XCTAssertNil(result.front.title)
            worker.submit(base, windows: list, current: { _ in true }) { second in
                XCTAssertNil(second.front.title)
                deliveries += 1
            }
            release.signal()
            done.fulfill()
        }
        wait(for: [done, finished], timeout: 1.5)
        RunLoop.current.run(until: Date().addingTimeInterval(0.05))
        XCTAssertEqual(deliveries, 2)
        XCTAssertEqual(ax.reads, [1])
    }

    func testRecheckBeforeDelivery() {
        let list = [Window(full, editor)]
        let worker = TitleWorker(reader)
        let done = expectation(description: "process changed")
        worker.submit(snapshot(list)!, windows: list, current: { $0.title == nil }) { result in
            XCTAssertNil(result.front.title)
            XCTAssertNil(result.screens[0].apps[0].title)
            done.fulfill()
        }
        wait(for: [done], timeout: 1)
        XCTAssertEqual(ax.reads, [1])
    }

    func testNoFallbackOrCopyBetweenWindows() throws {
        let small = Rect(0, 0, 200, 360)
        let large = Rect(200, 0, 440, 360)
        let list = [Window(small, editor), Window(large, editor)]
        ax.listed[1] = [1, 2]
        ax.info = [1: (1, false, small), 2: (1, false, large)]
        ax.values[2] = "Second"
        let result = read(list)
        XCTAssertEqual(result.front.title, "Draft")
        XCTAssertEqual(result.screens[0].apps[0].title, "Second")
        let json = String(decoding: try result.line(), as: UTF8.self)
        for key in ["pid", "targets", "bounds", "frontCandidates"] { XCTAssertFalse(json.contains(key)) }
        ax.values[2] = nil
        XCTAssertNil(read(list).screens[0].apps[0].title)
        ax.focus = nil
        XCTAssertNil(read(list).front.title)
    }

    func testGeometryAmbiguityAndEnumerationBound() {
        for info in [(Int32(2), false, full), (1, true, full), (1, false, Rect(4, 0, 641, 360))] {
            ax.info[1] = info
            XCTAssertNil(read().front.title)
        }
        ax.info[1] = (1, false, full)
        ax.info[2] = ax.info[1]
        ax.listed[1] = [1, 2]
        XCTAssertNil(read().front.title)
        ax.listed[1] = [1]
        XCTAssertNil(read([Window(full, editor), Window(full, editor)]).front.title)
        XCTAssertTrue(ax.reads.isEmpty)
        ax.listed[1] = Array(3...15)
        ax.info[1] = (1, false, Rect(-4, 4, 648, 352))
        ax.probes = []
        let result = read()
        XCTAssertEqual(result.front.title, "Draft")
        XCTAssertNil(result.screens[0].apps[0].title)
        XCTAssertFalse(ax.probes.contains(15))
        ax.listed[1] = [1]
        ax.reads = []
        XCTAssertEqual(read().screens[0].apps[0].title, "Draft")
        XCTAssertEqual(ax.reads, [1])
    }

    func testZOrderAmongTopThree() {
        let second = App("org.second", "Second", pid: 2)!
        let third = App("org.third", "Third", pid: 3)!
        let rects = [Rect(0, 0, 100, 360), Rect(100, 0, 200, 360), Rect(300, 0, 340, 360)]
        let apps = [second, third, editor]
        for (i, app) in apps.enumerated() {
            let index = Int(app.pid)
            ax.info[index] = (app.pid, false, rects[i])
            ax.listed[app.pid] = [index]
            ax.values[index] = app.name
        }
        let result = read(zip(rects, apps).map { Window($0, $1) })
        XCTAssertEqual(result.front.title, "Editor")
        XCTAssertEqual(result.screens[0].apps.map(\.title), [nil, "Third", "Second"])
    }

    func testSpanningWindowReadOnceAndNoBrowserOrExcludedProbes() throws {
        var layout = Layout()
        layout.update([Display(1, full), Display(2, Rect(640, 0, 640, 360))])
        let spanning = Rect(400, 0, 400, 360)
        let browser = App("company.thebrowser.Dia", "Dia", pid: 2)!
        let excluded = App("org.excluded", "Excluded", pid: 3)!
        let list = [Window(spanning, editor), Window(full, browser),
                    Window(Rect(640, 0, 640, 360), excluded)]
        let screens = try XCTUnwrap(Policy(excluding: [excluded.id]).observe(
            front: editor, layout: layout, windows: list))
        let base = Snapshot(run: "test", seq: 1, at: 1, layout: layout, front: editor, screens: screens)
        let titles = try XCTUnwrap(TitlePolicy(enabled: true,
            allow: [editor.id, excluded.id, browser.id], patterns: []))
        ax.info[1] = (1, false, spanning)
        ax.listed[2] = [2]
        ax.listed[3] = [3]
        let reader = AXReader(ax, policy: titles, clock: { 0 })
        let result = reader.read(base, windows: list, deadline: 0.4) { _ in true }
        XCTAssertEqual(result.screens[0].apps.map(\.title), [nil, "Draft"])
        XCTAssertEqual(result.screens[1].apps.map(\.title), ["Draft"])
        XCTAssertEqual(ax.probes, [1])
        XCTAssertEqual(ax.reads, [1])
    }

    func testExclusionsAndBadSettings() {
        for id in ["com.apple.Safari", "com.apple.SafariTechnologyPreview", "com.google.Chrome.canary",
                   "org.chromium.Chromium", "company.thebrowser.Dia", "company.thebrowser.Browser",
                   "org.mozilla.Firefox", "com.microsoft.edgemac", "com.brave.Browser",
                   "com.operasoftware.OperaGX", "com.vivaldi.Vivaldi", "com.kagi.kagimacos"] {
            for suffix in ["", ".helper", "-helper"] {
                XCTAssertNil(TitlePolicy(enabled: true, allow: [id + suffix], patterns: []))
            }
        }
        for id in ["com.apple.Passwords", "org.excluded", "com.1password.1password.helper"] {
            let app = App(id, "Hidden", pid: 2)!
            XCTAssertNil(snapshot([], front: app))
            XCTAssertTrue(read([Window(full, app)]).screens[0].apps.isEmpty)
        }
        XCTAssertNil(snapshot([Window(full, nil, owner: "SecurityAgent")]))
        XCTAssertNil(read([Window(full, App("org.editor.helper", "Helper", pid: 2))]).front.title)
        XCTAssertTrue(ax.probes.isEmpty)
        XCTAssertNil(TitlePolicy(enabled: false, allow: [editor.id], patterns: []))
        XCTAssertNil(TitlePolicy(enabled: true, allow: [], patterns: []))
        XCTAssertNil(TitlePolicy(enabled: true, allow: Array(repeating: editor.id, count: 33), patterns: []))
        for bad in [["ok", "["], [String(repeating: "a", count: 129)], [""],
                    Array(repeating: "a", count: 33)] {
            XCTAssertNil(TitlePolicy(enabled: true, allow: [editor.id], patterns: bad))
        }
    }

    func testFocusedWithoutWindowList() {
        ax.listed = [:]
        XCTAssertEqual(read().front.title, "Draft")
    }

    func testPrivateHelperPrefixes() {
        for suffix in [".helper", "-helper"] {
            let app = App("com.apple.Passwords" + suffix, "Helper", pid: 2)!
            XCTAssertNil(snapshot([Window(full, app)], front: app))
        }
    }

    func testScalarWhitespaceAndRedaction() {
        let filter = TitlePolicy(enabled: true, allow: [editor.id], patterns: [#"Confidential\sProject"#])!
        XCTAssertNil(filter.sanitize("Be\u{200B}arer\tSecretToken"))
        XCTAssertNil(filter.sanitize("Confiden\u{200B}tial\nProject"))
        XCTAssertEqual(filter.sanitize("a  \u{0301}b"), "a \u{0301}b")
        XCTAssertEqual(filter.sanitize("a\r\n\u{85}\u{2028}\u{2029}\u{a0}b"), "a b")
        let prefix = String(repeating: "a", count: 119)
        XCTAssertEqual(filter.sanitize(prefix + " b"), prefix)
    }

    func testSanitizeBeforeTruncatingAndEncoding() throws {
        let prefix = String(repeating: "a", count: 130)
        let blocked: [Any] = [123, "", " \u{202e} ", String(repeating: "あ", count: 1366),
                              "INCOGNITO", "private Browsing", "INPRIVATE", "シークレット",
                              "プライベート", "scheme://test", "demo@example.invalid", "ｓｋ－",
                              "g\u{202e}hp_", "gho_", "github_pat_", "xoxb-", "xoxp-", "AIza",
                              "AKIA", "Bearer Dummy", "-----BEGIN RSA PRIVATE KEY-----",
                              "password=", "secret =", "token=", "RAW  ONLY", "Ｉｎｔｅｒｎａｌ１",
                              prefix + "token=DummyConfidential", prefix + "Internal123"]
        for value in blocked {
            ax.values[1] = value
            let line = String(decoding: try read().line(), as: UTF8.self)
            XCTAssertFalse(line.contains("title"))
            XCTAssertFalse(line.contains("DummyConfidential"))
        }
        XCTAssertEqual(policy.sanitize("  File\u{202e}   A  "), "File A")
        XCTAssertEqual(policy.sanitize(String(repeating: "e\u{301}", count: 121))?.count, 120)
        XCTAssertEqual(policy.sanitize(String(repeating: "🇯🇵", count: 65))?.utf8.count, 512)
        XCTAssertEqual(policy.sanitize(String(repeating: "a", count: 4096))?.count, 120)
    }
}
