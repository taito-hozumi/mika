import XCTest
@testable import MikaContextCore

final class ContextTests: XCTestCase {
    let editor = App("org.editor", "Editor")!
    let notes = App("org.notes", "Notes")!
    let full = Rect(0, 0, 640, 360)
    let policy = Policy(excluding: ["org.SECRET"])

    var single: Layout {
        var layout = Layout()
        layout.update([Display(1, full)])
        return layout
    }

    func apps(_ windows: [Window]) -> [App]? {
        policy.observe(front: editor, layout: single, windows: windows)?.first?.apps
    }

    func testMirrorsNegativeOriginsAndSpanning() throws {
        var layout = Layout()
        let left = Display(2, Rect(-1280, 0, 1280, 720))
        let main = Display(5, full)
        let screens = [main, Display(3, Rect(0, -360, 640, 360)), left, Display(7, full)]
        XCTAssertTrue(layout.update(screens))
        XCTAssertEqual(layout.screens.map(\.id), [5, 2, 3])
        XCTAssertFalse(layout.update([main, left, screens[1]]))
        let spanning = Window(Rect(-200, 0, 300, 300), notes)
        let sample = try XCTUnwrap(policy.observe(front: editor, layout: layout, windows: [spanning]))
        XCTAssertEqual(sample.map(\.apps), [[notes], [notes], []])
        XCTAssertTrue(layout.update(screens + [Display(4, Rect(640, 0, 640, 360)),
                                               Display(6, Rect(1280, 0, 640, 360))]))
        XCTAssertEqual(layout.number, 2)
        XCTAssertTrue(layout.truncated)
        XCTAssertEqual(layout.screens.count, 4)
    }

    func testCoverageAndThresholds() {
        let behind = Window(full, notes)
        XCTAssertEqual(apps([Window(full, editor, alpha: 0.5), behind]), [editor])
        XCTAssertEqual(apps([Window(full, editor, alpha: 0.49), behind]), [editor, notes])
        XCTAssertEqual(apps([Window(full, editor, alpha: 0.05), behind]), [notes])
        XCTAssertEqual(apps([Window(full, editor, visible: false), behind]), [notes])
        XCTAssertEqual(apps([Window(full, editor, layer: 2), behind]), [])
        XCTAssertEqual(apps([Window(full, nil), behind]), [])
        XCTAssertEqual(apps([Window(Rect(0, 0, 0, 10), editor), behind]), [notes])
        XCTAssertEqual(apps([Window(Rect(0, 0, 79, 360), editor)]), [])
        XCTAssertEqual(apps([Window(Rect(0, 0, 640, 59), editor)]), [])
        XCTAssertEqual(apps([Window(Rect(0, 0, 80, 140), editor)]), [])
        XCTAssertEqual(apps([Window(Rect(0, 0, 80, 150), editor)]), [editor])
        XCTAssertEqual(apps([Window(Rect(0, 0, 610, 360), editor), behind]), [editor])
    }

    func testMaximumWindowNotSumAndFrontTieBreak() {
        let third = App("org.third", "Third")!
        let fourth = App("org.fourth", "Fourth")!
        XCTAssertEqual(apps([
            Window(Rect(0, 0, 100, 360), editor), Window(Rect(100, 0, 110, 360), editor),
            Window(Rect(210, 0, 120, 360), notes), Window(Rect(330, 0, 120, 360), third),
            Window(Rect(450, 0, 190, 360), fourth)
        ]), [fourth, notes, third])
    }

    func testExclusionsAndAuthentication() {
        XCTAssertNil(policy.observe(front: nil, layout: single, windows: []))
        for id in ["org.Secret", "com.1password.1password.helper", "com.bitwarden.desktop",
                   "com.apple.KeychainAccess", "com.apple.Passwords"] {
            let secret = App(id, "Hidden")!
            XCTAssertNil(policy.observe(front: secret, layout: single, windows: []))
            XCTAssertEqual(apps([Window(full, secret), Window(full, notes)]), [])
        }
        XCTAssertNil(apps([Window(full, nil, layer: 5, owner: "SecurityAgent")]))
        XCTAssertNil(apps([Window(full, App("com.apple.CoreAuthUI", "Auth"))]))
    }

    func testLockAtStartupAndIndependentResume() {
        var gate = SessionGate()
        XCTAssertFalse(gate.active)
        XCTAssertFalse(gate.check(false))
        gate.set(.lock, paused: true)
        gate.set(.sleep, paused: true)
        gate.set(.sleep, paused: false)
        XCTAssertFalse(gate.check(true))
        gate.set(.lock, paused: false)
        XCTAssertFalse(gate.active)
        XCTAssertTrue(gate.check(true))
        let token = gate.generation
        XCTAssertFalse(gate.check(false))
        XCTAssertNotEqual(token, gate.generation)
        gate.set(.saver, paused: true)
        XCTAssertFalse(gate.check(true))
    }

    func testGridDebounceAndJump() {
        var clock = Schedule(start: 10)
        XCTAssertTrue(clock.due(10))
        clock.request(11, activation: true)
        clock.request(11.1, activation: true)
        XCTAssertFalse(clock.due(11.3))
        XCTAssertTrue(clock.due(11.35))
        clock.request(11.4)
        XCTAssertFalse(clock.due(12))
        XCTAssertTrue(clock.due(12.35))
        XCTAssertTrue(clock.due(40))
        XCTAssertTrue(clock.due(500))
        XCTAssertFalse(clock.due(501))
        XCTAssertTrue(clock.due(520))
    }

    func testWire() throws {
        let front = try XCTUnwrap(App("org.editor", "\nEd\u{202e}itor"))
        XCTAssertEqual(front, editor)
        XCTAssertLessThanOrEqual(App("org.app", String(repeating: "あ", count: 90))!.name.utf8.count, 128)
        let screens = try XCTUnwrap(policy.observe(front: front, layout: single, windows: []))
        let data = try Snapshot(run: "test", seq: 3, at: 42.25, layout: single,
                                front: front, screens: screens).line()
        XCTAssertEqual(data.last, 10)
        let obj = try XCTUnwrap(JSONSerialization.jsonObject(with: data) as? [String: Any])
        XCTAssertEqual(Set(obj.keys), ["v", "run", "seq", "at", "layout", "front", "screens", "truncated"])
        XCTAssertEqual(obj["front"] as? [String: String], ["id": "org.editor", "name": "Editor"])
        XCTAssertEqual(obj["v"] as? Int, 1)
    }
}
