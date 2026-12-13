import MikaMicPolicy
import XCTest

final class MicPolicyTests: XCTestCase {
    private typealias T = AudioTransport
    private let policy = MicPolicy(privateDeviceUIDPrefix: "test.private.")
    private let local = AudioInputCandidate(uid: "mac", name: "Mac", transport: T.builtIn, inputChannels: 1)
    private let usb = AudioInputCandidate(uid: "usb", name: "USB", transport: T.usb, inputChannels: 2)

    private func chosen(
        _ devices: [AudioInputCandidate], pin: String? = nil, lookup: PinnedLookup = .absent
    ) throws -> MicPolicy.Choice {
        let result = policy.choose(from: devices, pinnedUID: pin, pinnedLookup: lookup)
        guard case .use(let choice) = result else {
            XCTFail("Expected a choice, got \(result)")
            throw Failure.noChoice
        }
        return choice
    }

    private enum Failure: Error { case noChoice }

    func testAirPodsDefaultPinAndClear() throws {
        for transport in [T.bluetooth, T.bluetoothLE] {
            let pods = AudioInputCandidate(
                uid: "pods", name: "AirPods", transport: transport, inputChannels: 1, isDefault: true
            )
            let devices = [pods, usb, local]
            let automatic = try chosen(devices)
            XCTAssertEqual(automatic.device.uid, "mac")
            XCTAssertEqual(automatic.reason, .defaultNotUsable("AirPods", .bluetoothRequiresPin))
            XCTAssertEqual(automatic.reasonCode, "unusable_default")
            let pinned = try chosen(devices, pin: "pods")
            XCTAssertEqual(pinned.device, pods)
            XCTAssertEqual(pinned.reasonCode, "pinned")
            XCTAssertFalse(pinned.needsWarning)
            XCTAssertEqual(try chosen(devices, pin: ""), automatic)
            XCTAssertEqual(try chosen(devices, pin: nil), automatic)
            XCTAssertEqual(policy.choose(from: [pods]), .unavailable(.noUsableMicrophone))
        }
    }

    func testContinuityEvenWhenPinned() throws {
        for transport in [T.continuityCaptureWireless, T.continuityCaptureWired, T.continuityCapture] {
            let phone = AudioInputCandidate(
                uid: "phone", name: "iPhone", transport: transport, inputChannels: 1, isDefault: true
            )
            let choice = try chosen([phone, usb], pin: "phone")
            XCTAssertEqual(choice.device, usb)
            XCTAssertEqual(choice.reasonCode, "continuity_default")
            XCTAssertEqual(choice.pinIssue, .rejected("iPhone", .continuity))
        }
    }

    func testVisibleAndHiddenAggregateRefusedBeforeChannelCheck() {
        for transport in [T.aggregate, T.autoAggregate] {
            for channels: Int? in [nil, 0, 2] {
                let group = AudioInputCandidate(uid: "g", name: "Group", transport: transport, inputChannels: channels)
                XCTAssertEqual(policy.choose(from: [local, group], pinnedUID: "g"), .refused(.aggregate))
                XCTAssertEqual(
                    policy.choose(from: [local], pinnedUID: "g", pinnedLookup: .found(group)), .refused(.aggregate)
                )
            }
        }
        XCTAssertEqual(policy.choose(from: [], pinnedUID: "test.private.1", pinnedLookup: .failed), .refused(.aggregate))
    }

    func testUnpluggedUSBAndRevalidation() throws {
        let choice = try chosen([local, usb], pin: "usb")
        XCTAssertEqual(choice.device, usb)
        XCTAssertFalse(policy.stillAcceptable(choice, now: nil))
        var changed = usb
        changed.isDefault = true
        XCTAssertTrue(policy.stillAcceptable(choice, now: changed))
        changed.transport = T.bluetooth
        XCTAssertFalse(policy.stillAcceptable(choice, now: changed))
        let next = try chosen([local], pin: "usb")
        XCTAssertEqual(next.device, local)
        XCTAssertEqual(next.pinIssue, .absent)
        XCTAssertEqual(next.reasonCode, "no_usable_default")
        XCTAssertTrue(next.needsWarning)
    }

    func testFailedLookupIsNotAbsence() throws {
        XCTAssertEqual(policy.choose(from: [local], pinnedUID: "usb", pinnedLookup: .failed),
                       .unavailable(.pinnedLookupFailed))
        XCTAssertEqual(PinnedLookup.resolved(uid: "usb", candidate: local), .failed)
        var unreadable = usb
        unreadable.transport = nil
        XCTAssertEqual(PinnedLookup.resolved(uid: "usb", candidate: unreadable), .failed)
        XCTAssertEqual(try chosen([local, usb], pin: "usb", lookup: .failed).device, usb)
        XCTAssertEqual(try chosen([local], pin: "usb", lookup: .found(usb)).pinIssue, .hidden)
    }

    func testUnreadableChannelsAreNotZero() throws {
        var input = local
        input.inputChannels = nil
        XCTAssertEqual(policy.choose(from: [usb, input]), .unavailable(.channelsUnreadable("Mac")))
        input.isDefault = true
        XCTAssertEqual(policy.choose(from: [usb, input]), .unavailable(.channelsUnreadable("Mac")))
        input.inputChannels = 0
        XCTAssertEqual(try chosen([usb, input], pin: "mac").pinIssue, .rejected("Mac", .noInputChannels))
    }

    func testUnsettledAndUnsupportedFormats() throws {
        var input = usb
        input.isDefault = true
        input.format = .unsettled
        for pin: String? in [nil, "usb"] {
            XCTAssertEqual(policy.choose(from: [local, input], pinnedUID: pin), .unavailable(.unsettledFormat("USB")))
        }
        input.format = .unsupported
        let choice = try chosen([local, input], pin: "usb")
        XCTAssertEqual(choice.device, local)
        XCTAssertEqual(choice.pinIssue, .rejected("USB", .unsupportedFormat))
    }

    func testDefaultThenBuiltInThenWiredInListOrder() throws {
        var wired = usb
        wired.uid = "second"
        wired.isDefault = true
        let choice = try chosen([usb, local, wired])
        XCTAssertEqual(choice.device, wired)
        XCTAssertEqual(choice.reasonCode, "default")
        wired.isDefault = false
        XCTAssertEqual(try chosen([usb, wired, local]).device, local)
        XCTAssertEqual(try chosen([usb, wired]).device, usb)
    }
}
