import AVFoundation
import CoreAudio
import Foundation
import RecorderSupport
import XCTest
@testable import MikaRecorder

final class MicrophoneSelectionTests: XCTestCase {
    private typealias T = AudioTransport

    private func device(
        _ uid: String, _ transport: UInt32?, channels: Int = 1, isDefault: Bool = false,
        format: AudioInputCandidate.Format = .supported
    ) -> AudioInputCandidate {
        AudioInputCandidate(
            uid: uid, name: "Input \(uid)", transport: transport, inputChannels: channels, isDefault: isDefault,
            format: format
        )
    }

    private func chosen(
        _ devices: [AudioInputCandidate], pinned: String? = nil,
        file: StaticString = #filePath, line: UInt = #line
    ) throws -> MicrophoneSelection.Choice {
        guard case .use(let choice) = MicrophoneSelection.choose(from: devices, pinnedUID: pinned) else {
            XCTFail("No microphone chosen", file: file, line: line)
            throw RecorderError("No microphone chosen")
        }
        return choice
    }

    func testFourCharacterCodes() {
        XCTAssertEqual(T.code(T.usb), "usb ")
        XCTAssertEqual(T.code(T.continuityCaptureWireless), "ccwl")
        XCTAssertEqual(T.code(0), "0x00000000")
        XCTAssertEqual(T.code(0x0102_0304), "0x01020304")
        for transport in [T.continuityCaptureWired, T.continuityCaptureWireless, T.continuityCapture] {
            XCTAssertEqual(T.kind(transport), .continuity)
        }
        XCTAssertEqual(T.kind(T.fourCC("zzzz")), .unknown)
        XCTAssertEqual(T.kind(nil), .unknown)
        XCTAssertEqual(T.describe(nil), "unknown")
        XCTAssertEqual(T.describe(T.builtIn), "bltn")
    }

    func testUsesUsableDefaultInput() throws {
        let devices = [device("builtin", T.builtIn), device("usb", T.usb, isDefault: true)]
        let choice = try chosen(devices)
        XCTAssertEqual(choice.device.uid, "usb")
        XCTAssertEqual(choice.reason, .systemDefault)
        XCTAssertFalse(choice.needsWarning)
    }

    func testContinuityDefaultFallsBackToBuiltInThenWired() throws {
        for transport in [T.continuityCaptureWireless, T.continuityCaptureWired, T.continuityCapture] {
            let phone = device("phone", transport, isDefault: true)
            // Built-in wins over wired even when listed later.
            var choice = try chosen([phone, device("usb", T.usb), device("builtin", T.builtIn)])
            XCTAssertEqual(choice.device.uid, "builtin", T.code(transport))
            XCTAssertEqual(choice.reason, .defaultIsContinuity("Input phone"))
            XCTAssertTrue(choice.needsWarning)
            XCTAssertTrue(choice.summary.contains("Continuity"))

            choice = try chosen([phone, device("usb", T.usb)])
            XCTAssertEqual(choice.device.uid, "usb", T.code(transport))
        }
    }

    func testWiredOnlyMacUsesItsUSBMicrophone() throws {
        // A desktop Mac without a built-in microphone.
        let usb = device("usb", T.usb, channels: 2)
        XCTAssertEqual(try chosen([usb]).device.uid, "usb")
        XCTAssertEqual(try chosen([usb]).reason, .noUsableDefault)
        XCTAssertEqual(try chosen([usb, device("tablet", T.continuityCaptureWireless, isDefault: true)]).device.uid, "usb")
        XCTAssertEqual(try chosen([device("usb", T.usb, isDefault: true)]).reason, .systemDefault)
    }

    func testOtherWiredTransportsAreFallbacks() throws {
        for transport in [T.thunderbolt, T.fireWire, T.pci, T.avb] {
            let devices = [device("phone", T.continuityCaptureWired, isDefault: true), device("wired", transport)]
            XCTAssertEqual(try chosen(devices).device.uid, "wired", T.code(transport))
        }
    }

    func testBluetoothDefaultFallsBackToBuiltInThenWired() throws {
        let builtin = device("builtin", T.builtIn)
        let usb = device("usb", T.usb)
        for transport in [T.bluetooth, T.bluetoothLE] {
            let headset = device("headset", transport, isDefault: true)
            for (devices, expected) in [([headset, usb, builtin], builtin), ([headset, usb], usb)] {
                let choice = try chosen(devices)
                XCTAssertEqual(choice.device, expected)
                XCTAssertEqual(choice.reasonCode, "unusable_default")
                XCTAssertTrue(choice.summary.contains("Bluetooth"))
                XCTAssertTrue(choice.summary.contains("--mic-device"))
                var notice = MicrophoneNotice()
                notice.opened(choice)
                XCTAssertEqual(notice.take(), choice.summary)

                let report = inputDeviceReport(devices, pinnedUID: nil)
                let mic = try XCTUnwrap(report["mic"] as? [String: Any])
                XCTAssertEqual(mic["uid"] as? String, expected.uid)
                XCTAssertEqual(mic["reason"] as? String, choice.reasonCode)
                XCTAssertEqual(mic["message"] as? String, choice.summary)
            }
            XCTAssertEqual(try chosen([headset, usb], pinned: "missing").device, usb)
        }
    }

    func testBluetoothRequiresMatchingPin() throws {
        for transport in [T.bluetooth, T.bluetoothLE] {
            let headset = device("headset", transport, isDefault: true)
            XCTAssertNil(MicrophoneSelection.fallbackRank(headset))
            XCTAssertEqual(MicrophoneSelection.choose(from: [headset]), .unavailable(MicrophoneSelection.unavailableMessage))
            let report = inputDeviceReport([headset], pinnedUID: nil)
            XCTAssertTrue(report["mic"] is NSNull)
            XCTAssertTrue(try XCTUnwrap(report["message"] as? String).contains("--mic-device"))
            let inputs = try XCTUnwrap(report["inputs"] as? [[String: Any]])
            XCTAssertEqual(inputs.first?["usable"] as? Bool, true)

            let choice = try chosen([headset], pinned: headset.uid)
            XCTAssertEqual(choice.reason, .pinned)
            XCTAssertFalse(choice.needsWarning)
            XCTAssertTrue(MicrophoneSelection.stillAcceptable(choice, now: headset))
            let pinned = inputDeviceReport([headset], pinnedUID: headset.uid)
            let mic = try XCTUnwrap(pinned["mic"] as? [String: Any])
            XCTAssertEqual(mic["uid"] as? String, headset.uid)
            XCTAssertEqual(mic["reason"] as? String, "pinned")
        }
    }

    func testContinuityDefaultNeverFallsBackToBluetooth() throws {
        let headset = device("headset", T.bluetooth)
        let phone = device("phone", T.continuityCaptureWireless, isDefault: true)
        XCTAssertEqual(try chosen([phone, headset, device("builtin", T.builtIn)]).device.uid, "builtin")
        XCTAssertEqual(
            MicrophoneSelection.choose(from: [phone, headset]),
            .unavailable(MicrophoneSelection.unavailableMessage)
        )
    }

    func testUnknownOrUnreadableTransportIsNeverOpened() throws {
        let builtin = device("builtin", T.builtIn)
        for transport in [nil, 0, T.fourCC("zzzz")] as [UInt32?] {
            let label = T.describe(transport)
            // As the default: not used, the built-in microphone instead.
            var choice = try chosen([device("odd", transport, isDefault: true), builtin])
            XCTAssertEqual(choice.device.uid, "builtin", label)
            guard case .defaultNotUsable("Input odd", _) = choice.reason else {
                return XCTFail("\(label): \(choice.reason)")
            }
            XCTAssertTrue(choice.needsWarning, label)
            // Pinned: not used either.
            choice = try chosen([device("odd", transport), device("builtin", T.builtIn, isDefault: true)], pinned: "odd")
            XCTAssertEqual(choice.device.uid, "builtin", label)
            XCTAssertNotNil(choice.pinnedNote, label)
            XCTAssertFalse(MicrophoneSelection.isUsable(device("odd", transport)), label)
            // Alone: nothing to record from.
            XCTAssertEqual(
                MicrophoneSelection.choose(from: [device("odd", transport, isDefault: true)], pinnedUID: "odd"),
                .unavailable(MicrophoneSelection.unavailableMessage), label
            )
        }
    }

    func testAggregateIsNeverOpenedAsDefault() throws {
        for transport in [T.aggregate, T.autoAggregate] {
            let label = T.code(transport)
            let aggregate = device("agg", transport, channels: 2, isDefault: true)
            // As the default: the automatic fallback, built-in first, then wired, with a warning.
            var choice = try chosen([aggregate, device("usb", T.usb), device("builtin", T.builtIn)])
            XCTAssertEqual(choice.device.uid, "builtin", label)
            guard case .defaultNotUsable("Input agg", let why) = choice.reason else {
                return XCTFail("\(label): \(choice.reason)")
            }
            XCTAssertTrue(why.message.contains("aggregate"), label)
            XCTAssertTrue(why.message.contains("Continuity"), label)
            XCTAssertEqual(choice.reasonCode, "unusable_default", label)
            XCTAssertTrue(choice.needsWarning, label)
            choice = try chosen([aggregate, device("usb", T.usb)])
            XCTAssertEqual(choice.device.uid, "usb", label)
            XCTAssertTrue(choice.needsWarning, label)
            // Never a fallback, and nothing else to record from.
            XCTAssertEqual(
                MicrophoneSelection.choose(from: [aggregate]), .unavailable(MicrophoneSelection.unavailableMessage), label
            )
            XCTAssertEqual(
                MicrophoneSelection.choose(from: [device("phone", T.continuityCaptureWireless, isDefault: true), device("agg", transport)]),
                .unavailable(MicrophoneSelection.unavailableMessage), label
            )
            XCTAssertFalse(MicrophoneSelection.isUsable(aggregate), label)
        }
    }

    func testPinnedAggregateIsAnError() {
        for transport in [T.aggregate, T.autoAggregate] {
            let devices = [device("agg", transport, channels: 2), device("builtin", T.builtIn, isDefault: true)]
            XCTAssertEqual(
                MicrophoneSelection.choose(from: devices, pinnedUID: "agg"),
                .refused(MicrophoneSelection.aggregateMessage), T.code(transport)
            )
            // Even as the default input it is refused when pinned.
            XCTAssertEqual(
                MicrophoneSelection.choose(from: [device("agg", transport, isDefault: true)], pinnedUID: "agg"),
                .refused(MicrophoneSelection.aggregateMessage), T.code(transport)
            )
        }
        XCTAssertTrue(MicrophoneSelection.aggregateMessage.contains("Pass the physical device instead."))
    }

    func testPinnedAggregateIsRefusedWhateverItsInputChannels() {
        // Input channels 0, or unreadable (listed as 0): still refused, never "not connected"
        // followed by another microphone.
        for transport in [T.aggregate, T.autoAggregate] {
            for channels in [0, 2] {
                let devices = [device("agg", transport, channels: channels), device("builtin", T.builtIn, isDefault: true)]
                XCTAssertEqual(
                    MicrophoneSelection.choose(from: devices, pinnedUID: "agg"),
                    .refused(MicrophoneSelection.aggregateMessage), "\(T.code(transport)) \(channels)"
                )
                let report = inputDeviceReport(devices, pinnedUID: "agg")
                XCTAssertTrue(report["mic"] is NSNull)
                XCTAssertEqual(report["message"] as? String, MicrophoneSelection.aggregateMessage)
            }
        }
        // A pinned device without input channels that is not an aggregate: the automatic
        // choice, with a note saying why.
        let speaker = device("speaker", T.usb, channels: 0)
        guard case .use(let choice) = MicrophoneSelection.choose(
            from: [speaker, device("builtin", T.builtIn, isDefault: true)], pinnedUID: "speaker"
        ) else { return XCTFail("No microphone chosen") }
        XCTAssertEqual(choice.device.uid, "builtin")
        XCTAssertTrue(choice.pinnedNote?.contains("no input channels") ?? false)
        // `devices` lists only devices with input channels as inputs.
        let report = inputDeviceReport([speaker, device("builtin", T.builtIn, isDefault: true)], pinnedUID: nil)
        XCTAssertEqual((report["inputs"] as? [[String: Any]])?.compactMap { $0["uid"] as? String }, ["builtin"])
    }

    func testUnreadableChannelsAndDirectlyResolvedPins() throws {
        let builtin = device("builtin", T.builtIn, isDefault: true)
        var unknown = device("usb", T.usb, isDefault: true)
        unknown.inputChannels = nil
        // Unknown channels: not "no input channels", not passed over, not opened now.
        XCTAssertNil(MicrophoneSelection.rejection(unknown, as: .defaultInput))
        XCTAssertEqual(
            MicrophoneSelection.choose(from: [unknown, device("builtin", T.builtIn)]),
            .unavailable(MicrophoneSelection.channelsUnreadableMessage("Input usb"))
        )
        // Known 0 is still no input channels.
        XCTAssertEqual(try chosen([device("usb", T.usb, channels: 0, isDefault: true), device("builtin", T.builtIn)]).device.uid, "builtin")
        // The recorder's own UID prefix is refused without being listed.
        XCTAssertEqual(
            MicrophoneSelection.choose(from: [builtin], pinnedUID: MicrophoneSelection.privateDeviceUIDPrefix + "x"),
            .refused(MicrophoneSelection.aggregateMessage)
        )
        // A hidden aggregate Core Audio resolves by UID is refused, not "not connected".
        let hidden = device("hidden", T.aggregate, channels: 0)
        XCTAssertEqual(
            MicrophoneSelection.choose(from: [builtin], pinnedUID: "hidden", pinnedLookup: .found(hidden)),
            .refused(MicrophoneSelection.aggregateMessage)
        )
        XCTAssertEqual(
            inputDeviceReport([builtin], pinnedUID: "hidden", pinnedLookup: .found(hidden))["message"] as? String,
            MicrophoneSelection.aggregateMessage
        )
        // Only an absent UID is disconnected. A resolved hidden input stays out of selection.
        let choice = try chosen([builtin], pinned: "hidden")
        XCTAssertEqual(choice.device.uid, "builtin")
        guard case .use(let resolvedChoice) = MicrophoneSelection.choose(
            from: [builtin], pinnedUID: "hidden", pinnedLookup: .found(device("hidden", T.usb))
        ) else { return XCTFail("No microphone chosen") }
        XCTAssertEqual(resolvedChoice.pinnedNote, "The selected microphone is not in the list of visible inputs.")
        // The open device keeps its transport: the same UID under another transport is another device.
        XCTAssertFalse(MicrophoneSelection.stillAcceptable(choice, now: device("builtin", T.usb)))
    }

    func testDevicesReportMakesTheSameDecisionAsRecord() throws {
        // `devices` reports exactly what `MicrophoneSelection.choose` (used by `record` when it
        // starts and reopens) decides, for every kind of state.
        let cases: [([AudioInputCandidate], String?)] = [
            ([device("usb", T.usb, isDefault: true), device("builtin", T.builtIn)], nil),
            ([device("usb", T.usb, isDefault: true, format: .unsettled), device("builtin", T.builtIn)], nil),
            ([device("usb", T.usb, format: .unsettled), device("builtin", T.builtIn, isDefault: true)], "usb"),
            ([device("phone", T.continuityCaptureWireless, isDefault: true), device("builtin", T.builtIn, format: .unsettled)], nil),
            ([device("agg", T.aggregate, channels: 0), device("builtin", T.builtIn, isDefault: true)], "agg"),
            ([device("phone", T.continuityCaptureWireless, isDefault: true)], nil),
        ]
        for (index, (devices, pinned)) in cases.enumerated() {
            let report = inputDeviceReport(devices, pinnedUID: pinned)
            switch MicrophoneSelection.choose(from: devices, pinnedUID: pinned) {
            case .use(let choice):
                XCTAssertEqual((report["mic"] as? [String: Any])?["uid"] as? String, choice.device.uid, "case \(index)")
                XCTAssertNotEqual(choice.device.format, .unsettled, "case \(index)")
            case .unavailable(let message), .refused(let message):
                XCTAssertTrue(report["mic"] is NSNull, "case \(index)")
                XCTAssertEqual(report["message"] as? String, message, "case \(index)")
            }
        }
    }

    func testUnsupportedFormatIsPassedOver() throws {
        // A default input whose stream format the ring cannot take: the next candidate.
        var choice = try chosen([
            device("usbdefault", T.usb, isDefault: true, format: .unsupported), device("builtin", T.builtIn),
        ])
        XCTAssertEqual(choice.device.uid, "builtin")
        guard case .defaultNotUsable(_, let why) = choice.reason else { return XCTFail("\(choice.reason)") }
        XCTAssertTrue(why.message.contains("format"))
        // A built-in microphone in such a format is passed over for a wired one.
        choice = try chosen([
            device("phone", T.continuityCaptureWireless, isDefault: true),
            device("builtin", T.builtIn, format: .unsupported), device("usb", T.usb),
        ])
        XCTAssertEqual(choice.device.uid, "usb")
        // Pinned: the automatic choice, with a note, as for any pinned device that does not qualify.
        choice = try chosen(
            [device("usb", T.usb, format: .unsupported), device("builtin", T.builtIn, isDefault: true)], pinned: "usb"
        )
        XCTAssertEqual(choice.device.uid, "builtin")
        XCTAssertEqual(choice.reason, .systemDefault)
        XCTAssertTrue(choice.pinnedNote?.contains("format") ?? false)
        XCTAssertTrue(choice.needsWarning)
        XCTAssertFalse(MicrophoneSelection.isUsable(device("usb", T.usb, format: .unsupported)))
        // A device still settling is not passed over for another microphone, but it cannot be
        // opened now either: no microphone (a reopen retries; `record` cannot start).
        XCTAssertEqual(
            MicrophoneSelection.choose(from: [
                device("usb", T.usb, isDefault: true, format: .unsettled), device("builtin", T.builtIn),
            ]),
            .unavailable(MicrophoneSelection.unsettledMessage("Input usb"))
        )
        // The format is read without opening anything, from the stream formats.
        XCTAssertEqual(HALInputLayout.candidateFormat(.unsupported), .unsupported)
        XCTAssertEqual(HALInputLayout.candidateFormat(.unavailable), .unsettled)
        XCTAssertEqual(
            HALInputLayout.candidateFormat(.usable(HALInputLayout(sampleRate: 48_000, streams: []))), .supported
        )
    }

    func testVirtualDeviceOnlyWhenPinned() throws {
        let builtin = device("builtin", T.builtIn)
        var choice = try chosen([device("loop", T.virtual, channels: 2, isDefault: true), builtin])
        XCTAssertEqual(choice.device.uid, "builtin")
        XCTAssertEqual(choice.reasonCode, "unusable_default")
        XCTAssertTrue(choice.summary.contains("--mic-device"))
        XCTAssertTrue(choice.needsWarning)

        choice = try chosen([device("loop", T.virtual, channels: 2, isDefault: true), builtin], pinned: "loop")
        XCTAssertEqual(choice.device.uid, "loop")
        XCTAssertEqual(choice.reason, .pinned)
        XCTAssertTrue(MicrophoneSelection.isUsable(device("loop", T.virtual)))

        // Never a fallback, and the default alone is not enough.
        XCTAssertEqual(
            MicrophoneSelection.choose(from: [device("loop", T.virtual, isDefault: true)]),
            .unavailable(MicrophoneSelection.unavailableMessage)
        )
    }

    func testDisplayRoutesOnlyAsDefault() throws {
        XCTAssertEqual(try chosen([device("hdmi", T.hdmi, isDefault: true)]).device.uid, "hdmi")
        XCTAssertEqual(
            MicrophoneSelection.choose(from: [device("phone", T.continuityCaptureWireless, isDefault: true), device("hdmi", T.hdmi)]),
            .unavailable(MicrophoneSelection.unavailableMessage)
        )
    }

    func testOnlyContinuityMicrophonesFail() {
        let devices = [
            device("phone", T.continuityCaptureWireless, isDefault: true),
            device("tablet", T.continuityCaptureWired),
        ]
        XCTAssertEqual(MicrophoneSelection.choose(from: devices), .unavailable(MicrophoneSelection.unavailableMessage))
        XCTAssertEqual(
            MicrophoneSelection.choose(from: devices, pinnedUID: "phone"),
            .unavailable(MicrophoneSelection.unavailableMessage)
        )
        XCTAssertEqual(MicrophoneSelection.choose(from: []), .unavailable(MicrophoneSelection.unavailableMessage))
    }

    func testPinnedDeviceIsUsedWhilePresent() throws {
        let devices = [
            device("builtin", T.builtIn, isDefault: true), device("usb", T.usb), device("headset", T.bluetooth),
        ]
        var choice = try chosen(devices, pinned: "usb")
        XCTAssertEqual(choice.device.uid, "usb")
        XCTAssertEqual(choice.reason, .pinned)
        XCTAssertFalse(choice.needsWarning)
        XCTAssertEqual(try chosen(devices, pinned: "headset").device.uid, "headset")

        // Gone: the automatic choice, with a note.
        choice = try chosen(devices.filter { $0.uid != "usb" }, pinned: "usb")
        XCTAssertEqual(choice.device.uid, "builtin")
        XCTAssertEqual(choice.reason, .systemDefault)
        XCTAssertNotNil(choice.pinnedNote)
        XCTAssertTrue(choice.needsWarning)

        // An empty pin means none.
        XCTAssertNil(try chosen(devices, pinned: "").pinnedNote)
    }

    func testPinnedContinuityOrPrivateDeviceIsNeverOpened() throws {
        let phone = device("phone", T.continuityCaptureWireless)
        let own = device(MicrophoneSelection.privateDeviceUIDPrefix + "1", T.aggregate, channels: 2)
        let builtin = device("builtin", T.builtIn, isDefault: true)
        var choice = try chosen([phone, builtin], pinned: "phone")
        XCTAssertEqual(choice.device.uid, "builtin")
        XCTAssertTrue(choice.pinnedNote?.contains("Continuity") ?? false)

        // The recorder's own private aggregate is an aggregate: pinning it is refused too.
        XCTAssertEqual(
            MicrophoneSelection.choose(from: [own, builtin], pinnedUID: own.uid),
            .refused(MicrophoneSelection.aggregateMessage)
        )

        // The recorder's own aggregate is not used even as the default.
        let ownDefault = device(own.uid, T.aggregate, channels: 2, isDefault: true)
        choice = try chosen([ownDefault, device("usb", T.usb)])
        XCTAssertEqual(choice.device.uid, "usb")
        XCTAssertEqual(choice.reason, .noUsableDefault)
    }

    func testDefaultWithoutInputChannelsIsNotUsed() throws {
        let choice = try chosen([device("silent", T.usb, channels: 0, isDefault: true), device("builtin", T.builtIn)])
        XCTAssertEqual(choice.device.uid, "builtin")
        XCTAssertEqual(choice.reason, .noUsableDefault)
    }

    func testOpenMicrophoneSurvivesDefaultInputChanges() throws {
        let airpods = device("airpods", T.bluetooth, isDefault: true)
        let phone = device("phone", T.continuityCaptureWireless, isDefault: true)
        func stillOpen(_ choice: MicrophoneSelection.Choice, _ devices: [AudioInputCandidate]) -> Bool {
            MicrophoneSelection.stillAcceptable(choice, now: devices.first { $0.uid == choice.device.uid })
        }

        // Recording from the built-in default, then macOS moves the default to AirPods as they
        // connect, or to an iPhone as they leave: the open microphone stays.
        let builtinDefault = try chosen([device("builtin", T.builtIn, isDefault: true), device("usb", T.usb)])
        for now in [airpods, phone, device("usb", T.usb, isDefault: true)] {
            XCTAssertTrue(stillOpen(builtinDefault, [device("builtin", T.builtIn), device("usb", T.usb), now]), now.uid)
        }
        // Recording from pinned AirPods: the default moving elsewhere keeps them open.
        let headset = try chosen([airpods, device("builtin", T.builtIn)], pinned: airpods.uid)
        XCTAssertEqual(headset.device.uid, "airpods")
        XCTAssertTrue(stillOpen(headset, [device("airpods", T.bluetooth), device("builtin", T.builtIn, isDefault: true)]))
        XCTAssertTrue(stillOpen(headset, [device("airpods", T.bluetooth), phone]))
        // A fallback stays open when the default comes back or changes again.
        let fallback = try chosen([phone, device("builtin", T.builtIn)])
        XCTAssertEqual(fallback.device.uid, "builtin")
        XCTAssertTrue(stillOpen(fallback, [device("builtin", T.builtIn), airpods]))
        // A pinned device stays open whatever the default does.
        let pinned = try chosen([device("usb", T.usb), device("builtin", T.builtIn, isDefault: true)], pinned: "usb")
        XCTAssertTrue(stillOpen(pinned, [device("usb", T.usb), phone]))

        // Only the open device itself ends it: gone, or now in a format the ring cannot take.
        XCTAssertFalse(stillOpen(builtinDefault, [airpods]))
        XCTAssertFalse(stillOpen(builtinDefault, [device("builtin", T.builtIn, format: .unsupported)]))
        XCTAssertTrue(stillOpen(builtinDefault, [device("builtin", T.builtIn, channels: 2)]))
    }

    func testMicrophoneNoticeWarnsOncePerFallback() throws {
        var notice = MicrophoneNotice()
        let normal = try chosen([device("builtin", T.builtIn, isDefault: true)])
        notice.opened(normal)
        XCTAssertNil(notice.take())

        let fallback = try chosen([device("phone", T.continuityCaptureWireless, isDefault: true), device("builtin", T.builtIn)])
        notice.opened(fallback)
        XCTAssertEqual(notice.take(), fallback.summary)
        XCTAssertNil(notice.take())
        notice.opened(fallback)  // reopened on the same microphone for the same reason
        XCTAssertNil(notice.take())

        notice.opened(normal)
        notice.opened(fallback)
        XCTAssertEqual(notice.take(), fallback.summary)

        // The same fallback microphone reopened after its format changed (other channels), or
        // for another reason: no second warning.
        let wider = try chosen([device("phone", T.continuityCaptureWireless, isDefault: true), device("builtin", T.builtIn, channels: 2)])
        XCTAssertNotEqual(wider, fallback)
        notice.opened(wider)
        XCTAssertNil(notice.take())
        let noDefault = try chosen([device("builtin", T.builtIn, channels: 2)])
        XCTAssertEqual(noDefault.reason, .noUsableDefault)
        notice.opened(noDefault)
        XCTAssertNil(notice.take())
        // Another fallback microphone warns.
        let usb = try chosen([device("phone", T.continuityCaptureWireless, isDefault: true), device("usb", T.usb)])
        notice.opened(usb)
        XCTAssertEqual(notice.take(), usb.summary)
    }

    func testDevicesReport() throws {
        let devices = [
            device("phone", T.continuityCaptureWireless, isDefault: true),
            device("builtin", T.builtIn),
        ]
        let report = inputDeviceReport(devices, pinnedUID: nil)
        let data = try JSONSerialization.data(withJSONObject: report, options: [.sortedKeys])
        let decoded = try XCTUnwrap(JSONSerialization.jsonObject(with: data) as? [String: Any])
        XCTAssertEqual(decoded["event"] as? String, "devices")
        let inputs = try XCTUnwrap(decoded["inputs"] as? [[String: Any]])
        XCTAssertEqual(inputs.map { $0["transport"] as? String }, ["ccwl", "bltn"])
        XCTAssertEqual(inputs.map { $0["usable"] as? Bool }, [false, true])
        XCTAssertEqual(inputs.map { $0["default"] as? Bool }, [true, false])
        let mic = try XCTUnwrap(decoded["mic"] as? [String: Any])
        XCTAssertEqual(mic["uid"] as? String, "builtin")
        XCTAssertEqual(mic["reason"] as? String, "continuity_default")

        let odd = inputDeviceReport(
            [
                device("odd", nil), device("agg", T.aggregate, channels: 2),
                device("wide", T.usb, format: .unsupported), device("builtin", T.builtIn, isDefault: true),
            ],
            pinnedUID: nil
        )
        let oddInputs = try XCTUnwrap(odd["inputs"] as? [[String: Any]])
        XCTAssertTrue(oddInputs[0]["transport"] is NSNull)
        XCTAssertEqual(oddInputs[1]["transport"] as? String, "grup")
        XCTAssertEqual(oddInputs.map { $0["usable"] as? Bool }, [false, false, false, true])
        XCTAssertTrue((oddInputs[1]["unusable_reason"] as? String)?.contains("aggregate") ?? false)
        XCTAssertTrue((oddInputs[2]["unusable_reason"] as? String)?.contains("format") ?? false)
        XCTAssertNil(oddInputs[3]["unusable_reason"])
        XCTAssertNil(oddInputs[1]["sub_device_transports"])

        // The microphone reported is the one `record` would open: formats included.
        let formats = inputDeviceReport(
            [device("wide", T.usb, isDefault: true, format: .unsupported), device("builtin", T.builtIn)], pinnedUID: nil
        )
        let formatMic = try XCTUnwrap(formats["mic"] as? [String: Any])
        XCTAssertEqual(formatMic["uid"] as? String, "builtin")
        XCTAssertEqual(formatMic["reason"] as? String, "unusable_default")

        // Pinning an aggregate is an error.
        let pinnedAggregate = inputDeviceReport([device("agg", T.aggregate), device("builtin", T.builtIn, isDefault: true)], pinnedUID: "agg")
        XCTAssertTrue(pinnedAggregate["mic"] is NSNull)
        XCTAssertEqual(pinnedAggregate["message"] as? String, MicrophoneSelection.aggregateMessage)

        let none = inputDeviceReport([devices[0]], pinnedUID: nil)
        XCTAssertTrue(none["mic"] is NSNull)
        XCTAssertEqual(none["message"] as? String, MicrophoneSelection.unavailableMessage)
    }

    func testMicDeviceOption() throws {
        XCTAssertNil(try micDeviceOption(nil))
        XCTAssertEqual(try micDeviceOption("ExampleVendor:Microphone:1"), "ExampleVendor:Microphone:1")
        XCTAssertThrowsError(try micDeviceOption(""))
        XCTAssertThrowsError(try micDeviceOption("a\nb"))

        let root = try XCTUnwrap(ProcessInfo.processInfo.environment["TMPDIR"])
        let directory = URL(fileURLWithPath: root, isDirectory: true)
            .appendingPathComponent("mika-recorder-tests-\(UUID().uuidString)", isDirectory: true)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: false)
        defer { try? FileManager.default.removeItem(at: directory) }
        let pinned = try RecordOptions(["--source", "mic", "--out-dir", directory.path, "--mic-device", "uid-1"])
        XCTAssertEqual(pinned.micDevice, "uid-1")
        XCTAssertNil(try RecordOptions(["--source", "mic", "--out-dir", directory.path]).micDevice)
    }

    func testUnavailableMicrophoneIsRetriedWhileReopening() throws {
        let tick: (Double) -> UInt64 = AVAudioTime.hostTime(forSeconds:)
        var reopen = CaptureReopen(now: tick(100))
        func none() throws -> UInt64 { throw CaptureFormatUnavailable(track: .mic, detail: MicrophoneSelection.unavailableMessage) }
        XCTAssertEqual(try reopen.poll(at: tick(100), open: none), .stalled)
        XCTAssertThrowsError(try reopen.poll(at: tick(105), open: none)) {
            XCTAssertEqual($0.localizedDescription, MicrophoneSelection.unavailableMessage)
        }
    }

    func testDeviceVanishingWhileOpeningIsRetried() {
        // Statuses Core Audio returns when the listed device left or changed before it opened.
        for status in [
            kAudioHardwareBadDeviceError, kAudioHardwareBadObjectError, kAudioHardwareBadStreamError,
            kAudioHardwareNotRunningError, kAudioDeviceUnsupportedFormatError,
        ].map({ OSStatus($0) }) {
            XCTAssertTrue(CoreAudioStatus.meansDeviceChanged(status), "\(status)")
        }
        for status in [noErr, OSStatus(kAudioHardwareUnspecifiedError), OSStatus(kAudioDevicePermissionsError)] {
            XCTAssertFalse(CoreAudioStatus.meansDeviceChanged(status), "\(status)")
        }
    }

    func testReopenedCaptureStoppingBeforeAudioKeepsTheFirstDeadline() throws {
        let tick: (Double) -> UInt64 = AVAudioTime.hostTime(forSeconds:)
        var time = 100.0
        func opens() throws -> UInt64 { tick(time) }
        // The device opens each time, but its IO stops abnormally before the first batch,
        // again and again: the reopen gives up at the deadline of the first change.
        var reopen = CaptureReopen(now: tick(100))
        XCTAssertEqual(reopen.deadline, tick(105))
        while time < 105 {
            XCTAssertEqual(try reopen.poll(at: tick(time), open: opens), .reopened, "\(time)")
            XCTAssertFalse(reopen.expiredBeforeAudio(at: tick(time)))
            time += 0.7
            reopen.stoppedBeforeAudio(at: tick(time))
        }
        XCTAssertEqual(reopen.deadline, tick(105))
        XCTAssertThrowsError(try reopen.poll(at: tick(time), open: opens)) {
            XCTAssertTrue($0.localizedDescription.contains("before delivering any audio"))
        }
    }

    func testReopenedCaptureWithoutAudioExpires() throws {
        let tick: (Double) -> UInt64 = AVAudioTime.hostTime(forSeconds:)
        var time = 100.0
        func opens() throws -> UInt64 { tick(time) }
        func none() throws -> UInt64 { throw CaptureFormatUnavailable(track: .mic) }
        // Opened at once, then silent: no batch by the deadline ends the reopen.
        var reopen = CaptureReopen(now: tick(100))
        XCTAssertEqual(try reopen.poll(at: tick(100), open: opens), .reopened)
        XCTAssertFalse(reopen.expiredBeforeAudio(at: tick(104.9)))
        XCTAssertTrue(reopen.expiredBeforeAudio(at: tick(105)))

        // Opened only near the deadline: at least the grace for its first batch.
        reopen = CaptureReopen(now: tick(100))
        XCTAssertEqual(try reopen.poll(at: tick(100), open: none), .stalled)
        XCTAssertFalse(reopen.expiredBeforeAudio(at: tick(104.8)))  // not open yet
        time = 104.8
        XCTAssertEqual(try reopen.poll(at: tick(104.8), open: opens), .reopened)
        XCTAssertFalse(reopen.expiredBeforeAudio(at: tick(105.5)))
        XCTAssertTrue(reopen.expiredBeforeAudio(at: tick(105.8)))

        // A failure that may clear, then an open that fails at the deadline: the last reason.
        reopen = CaptureReopen(now: tick(100))
        time = 100
        XCTAssertEqual(try reopen.poll(at: tick(100), open: opens), .reopened)
        reopen.stoppedBeforeAudio(at: tick(101))
        XCTAssertEqual(try reopen.poll(at: tick(101), open: none), .waiting)
        XCTAssertThrowsError(try reopen.poll(at: tick(105), open: opens)) {
            XCTAssertEqual($0.localizedDescription, CaptureFormatUnavailable(track: .mic).localizedDescription)
        }
    }
}

final class HALInputTests: XCTestCase {
    private func float(_ channels: Int, rate: Double = 48_000, flags: UInt32? = nil, bits: UInt32 = 32) -> StreamFormat {
        var format = StreamFormat(sampleRate: rate, channels: channels)
        if let flags { format.flags = flags }
        format.bitsPerChannel = bits
        return format
    }

    /// Streams numbered from `firstID`, as `kAudioDevicePropertyStreams` lists them.
    private func streams(_ formats: [StreamFormat], firstID: AudioObjectID = 100) -> [HALInputLayout.Stream] {
        formats.enumerated().map { HALInputLayout.Stream(id: firstID + AudioObjectID($0.offset), format: $0.element) }
    }

    private func layout(_ rate: Double, _ formats: [StreamFormat]) -> HALInputLayout {
        HALInputLayout(sampleRate: rate, streams: streams(formats))
    }

    private func check(rate: Double?, streamChannels: [Int]?, formats: [StreamFormat]?) -> HALInputLayout.Check {
        HALInputLayout.check(rate: rate, streamChannels: streamChannels, streams: formats.map { streams($0) })
    }

    func testLayoutFollowsStreamConfiguration() {
        XCTAssertEqual(
            check(rate: 48_000, streamChannels: [3], formats: [float(3)]),
            .usable(layout(48_000, [float(3)]))
        )
        let formats = [float(2, rate: 96_000), float(1, rate: 96_000), float(4, rate: 96_000)]
        let layout = layout(96_000, formats)
        XCTAssertEqual(check(rate: 96_000, streamChannels: [2, 1, 4], formats: formats), .usable(layout))
        XCTAssertEqual(layout.streamChannels, [2, 1, 4])
        XCTAssertEqual(layout.channels, 7)
    }

    func testFormatFromStreamDescription() {
        var description = AudioStreamBasicDescription(
            mSampleRate: 48_000, mFormatID: kAudioFormatLinearPCM,
            mFormatFlags: kAudioFormatFlagIsFloat | kAudioFormatFlagIsPacked, mBytesPerPacket: 8,
            mFramesPerPacket: 1, mBytesPerFrame: 8, mChannelsPerFrame: 2, mBitsPerChannel: 32, mReserved: 0
        )
        XCTAssertEqual(StreamFormat(description), float(2))
        XCTAssertTrue(StreamFormat(description).isSupported)
        // A mono non-interleaved stream is the same bytes; a wider one is one buffer per channel.
        description.mFormatFlags |= kAudioFormatFlagIsNonInterleaved
        description.mChannelsPerFrame = 1
        description.mBytesPerFrame = 4
        description.mBytesPerPacket = 4
        XCTAssertTrue(StreamFormat(description).isSupported)
        description.mChannelsPerFrame = 2
        XCTAssertFalse(StreamFormat(description).isSupported)
        description.mBytesPerFrame = 8
        description.mBytesPerPacket = 8
        XCTAssertFalse(StreamFormat(description).isSupported)
    }

    func testLayoutRejectsFormatsTheRingCannotTake() {
        func check(_ change: (inout StreamFormat) -> Void, channels: Int = 2) -> HALInputLayout.Check {
            var format = float(channels)
            change(&format)
            return self.check(rate: 48_000, streamChannels: [channels], formats: [format])
        }
        XCTAssertEqual(check { _ in }, .usable(layout(48_000, [float(2)])))
        XCTAssertEqual(check { $0.formatID = kAudioFormatAppleLossless }, .unsupported)
        XCTAssertEqual(check { $0.flags = kAudioFormatFlagIsSignedInteger | kAudioFormatFlagIsPacked }, .unsupported)
        XCTAssertEqual(check { $0.flags = kAudioFormatFlagIsFloat }, .unsupported)  // not packed
        XCTAssertEqual(check { $0.flags |= kAudioFormatFlagIsBigEndian }, .unsupported)
        XCTAssertEqual(check { $0.flags |= kAudioFormatFlagIsNonInterleaved }, .unsupported)
        XCTAssertEqual(check { $0.bitsPerChannel = 64 }, .unsupported)
        XCTAssertEqual(check { $0.bitsPerChannel = 24 }, .unsupported)
        XCTAssertEqual(check { $0.framesPerPacket = 0 }, .unsupported)
        XCTAssertEqual(check { $0.framesPerPacket = 2 }, .unsupported)
        XCTAssertEqual(check { $0.bytesPerFrame = 4 }, .unsupported)
        XCTAssertEqual(check { $0.bytesPerFrame = 12 }, .unsupported)
        XCTAssertEqual(check { $0.bytesPerPacket = 16 }, .unsupported)
        // Any field of any stream counts when an open layout is compared with a new one.
        var louder = float(2)
        louder.flags |= kAudioFormatFlagIsAlignedHigh
        XCTAssertNotEqual(layout(48_000, [louder]), layout(48_000, [float(2)]))
    }

    func testStreamReplacedWithSameFormatReopens() {
        // The open generation listens to the formats of streams 100 and 101. When the device
        // replaces them with new streams in the same formats, later format changes would go
        // unseen, so the replacement itself is a change.
        let formats = [float(2), float(1)]
        let open = HALInputLayout(sampleRate: 48_000, streams: streams(formats))
        XCTAssertTrue(open.isCurrent(HALInputLayout.check(rate: 48_000, streamChannels: [2, 1], streams: streams(formats))))
        XCTAssertFalse(open.isCurrent(HALInputLayout.check(rate: 48_000, streamChannels: [2, 1], streams: streams(formats, firstID: 200))))
        let swapped = [streams(formats)[0], HALInputLayout.Stream(id: 300, format: float(1))]
        XCTAssertFalse(open.isCurrent(HALInputLayout.check(rate: 48_000, streamChannels: [2, 1], streams: swapped)))
        // And as before, a format change on the same streams, or a settling device.
        XCTAssertFalse(open.isCurrent(HALInputLayout.check(rate: 48_000, streamChannels: [2, 1], streams: streams([float(2), float(1, flags: kAudioFormatFlagIsFloat | kAudioFormatFlagIsPacked | kAudioFormatFlagIsAlignedHigh)]))))
        XCTAssertFalse(open.isCurrent(.unavailable))
    }

    func testLayoutWaitsForSettlingDevices() {
        XCTAssertEqual(check(rate: 0, streamChannels: [1], formats: [float(1)]), .unavailable)
        XCTAssertEqual(check(rate: .nan, streamChannels: [1], formats: [float(1)]), .unavailable)
        XCTAssertEqual(check(rate: nil, streamChannels: [1], formats: [float(1)]), .unavailable)
        XCTAssertEqual(check(rate: 48_000, streamChannels: [], formats: []), .unavailable)
        XCTAssertEqual(check(rate: 48_000, streamChannels: [0], formats: [float(1)]), .unavailable)
        // The stream's channels must match its buffer in the stream configuration.
        XCTAssertEqual(check(rate: 48_000, streamChannels: [2], formats: [float(1)]), .unavailable)
        XCTAssertEqual(check(rate: 48_000, streamChannels: [1, 2], formats: [float(2), float(1)]), .unavailable)
        XCTAssertEqual(check(rate: 48_000, streamChannels: [1], formats: [float(1, rate: 44_100)]), .unavailable)
        XCTAssertEqual(check(rate: 48_000, streamChannels: [1, 1], formats: [float(1)]), .unavailable)
        XCTAssertEqual(check(rate: 48_000, streamChannels: [1], formats: nil), .unavailable)
    }

    /// An IOProc AudioBufferList as the HAL delivers it: one buffer per stream, channels interleaved.
    private func push(
        _ streams: [[[Float]]], into inbox: AudioInbox, hostTime: UInt64?
    ) {
        let frames = streams[0][0].count
        let list = AudioBufferList.allocate(maximumBuffers: streams.count)
        defer {
            for buffer in list { buffer.mData?.deallocate() }
            free(list.unsafeMutablePointer)
        }
        for (index, stream) in streams.enumerated() {
            let width = stream.count
            let data = UnsafeMutablePointer<Float>.allocate(capacity: frames * width)
            for frame in 0..<frames {
                for channel in 0..<width {
                    data[frame * width + channel] = stream[channel][frame]
                }
            }
            list[index] = AudioBuffer(
                mNumberChannels: UInt32(width), mDataByteSize: UInt32(frames * width * MemoryLayout<Float>.size),
                mData: data
            )
        }
        var time = AudioTimeStamp()
        time.mFlags = hostTime == nil ? [.sampleTimeValid] : [.hostTimeValid, .sampleTimeValid]
        time.mHostTime = hostTime ?? 12_345
        inbox.copy(list.unsafePointer, time: &time)
    }

    func testMultiStreamDeviceKeepsChannelsRateAndTimestamps() throws {
        let layout = layout(96_000, [2, 1].map { StreamFormat(sampleRate: 96_000, channels: $0) })
        let inbox = try AudioInbox(track: .mic, rate: layout.sampleRate, channels: layout.channels)
        let clock = CaptureClock()
        let first = mach_absolute_time()
        let frames = 960
        let quiet = [Float](repeating: 0.01, count: frames)
        let loud = [Float](repeating: 0.5, count: frames)
        // The strongest channel is the third, in the second stream.
        push([[quiet, quiet], [loud]], into: inbox, hostTime: first)
        push([[loud, quiet], [quiet]], into: inbox, hostTime: first + AVAudioTime.hostTime(forSeconds: 0.01))
        XCTAssertFalse(inbox.formatChanged)
        XCTAssertEqual(inbox.rate, 96_000)

        let one = try XCTUnwrap(inbox.pop(clock: clock))
        XCTAssertEqual(one.samples, loud)
        let two = try XCTUnwrap(inbox.pop(clock: clock))
        XCTAssertEqual(two.samples, loud)
        XCTAssertEqual(two.startedAt - one.startedAt, 0.01, accuracy: 0.000_1)
        XCTAssertFalse(two.droppedBefore)
    }

    func testDeviceLayoutChangeMarksTheInbox() throws {
        let inbox = try AudioInbox(track: .mic, rate: 48_000, channels: 3)
        let block = [Float](repeating: 0.1, count: 480)
        push([[block, block, block]], into: inbox, hostTime: mach_absolute_time())
        XCTAssertFalse(inbox.formatChanged)
        push([[block, block]], into: inbox, hostTime: mach_absolute_time())
        XCTAssertTrue(inbox.formatChanged)
        XCTAssertNotNil(inbox.pop(clock: CaptureClock()))
        XCTAssertNil(inbox.pop(clock: CaptureClock()))
    }

    func testWideMultiStreamDeviceKeepsEveryChannelThroughWrapAround() throws {
        // Three streams of 4, 2 and 3 channels; the IO buffer is larger than the default batch.
        let layout = layout(48_000, [4, 2, 3].map { StreamFormat(sampleRate: 48_000, channels: $0) })
        let inbox = try AudioInbox(
            track: .mic, rate: layout.sampleRate, channels: layout.channels, deviceBufferFrames: 12_000
        )
        let clock = CaptureClock()
        let frames = 12_000
        let start = mach_absolute_time()
        // More batches than fit at once (4 s at 48 kHz), drained two behind, so unread batches
        // stay in the shared sample buffer and it wraps; each batch's strongest channel moves
        // through every position of every stream.
        func level(_ round: Int) -> Float { 0.5 + Float(round) / 100 }
        var expected: [Int] = []
        func popOne() throws {
            let round = expected.removeFirst()
            let batch = try XCTUnwrap(inbox.pop(clock: clock), "round \(round)")
            XCTAssertEqual(batch.samples.count, frames)
            XCTAssertEqual(batch.samples.first, level(round), "round \(round)")
            XCTAssertEqual(batch.samples.last, level(round), "round \(round)")
        }
        for round in 0..<40 {
            let loudest = round % layout.channels
            var channel = 0
            let streams = layout.streamChannels.map { width in
                (0..<width).map { _ in
                    defer { channel += 1 }
                    return [Float](repeating: channel == loudest ? level(round) : 0.01, count: frames)
                }
            }
            push(streams, into: inbox, hostTime: start + AVAudioTime.hostTime(forSeconds: Double(round) * 0.25))
            XCTAssertFalse(inbox.formatChanged, "round \(round)")
            expected.append(round)
            if expected.count > 2 { try popOne() }
        }
        while !expected.isEmpty { try popOne() }
        XCTAssertNil(inbox.pop(clock: clock))
        XCTAssertEqual(inbox.droppedFrames, 0)

        // Without draining, the buffered seconds fill up and the overflow is counted, not misplaced.
        for round in 0..<20 {
            push([[[Float]](repeating: [Float](repeating: 0.1, count: frames), count: 4),
                  [[Float]](repeating: [Float](repeating: 0.1, count: frames), count: 2),
                  [[Float]](repeating: [Float](repeating: 0.1, count: frames), count: 3)],
                 into: inbox, hostTime: start + AVAudioTime.hostTime(forSeconds: 10 + Double(round) * 0.25))
        }
        XCTAssertGreaterThan(inbox.droppedFrames, 0)
        XCTAssertEqual(inbox.droppedFrames % UInt64(frames), 0)
        XCTAssertFalse(inbox.formatChanged)
    }

    func testVariableIOBufferLargerThanHalfASecondFits() throws {
        // A device with variable IO buffers that may hand over 0.75 s at once
        // (`kAudioDevicePropertyUsesVariableBufferFrameSizes`), beyond the half-second default.
        let frames = 36_000
        let block = [Float](repeating: 0.25, count: frames)
        let start = mach_absolute_time()

        let small = try AudioInbox(track: .mic, rate: 48_000, channels: 1)
        push([[block]], into: small, hostTime: start)
        XCTAssertNil(small.pop(clock: CaptureClock()))
        XCTAssertEqual(small.droppedFrames, UInt64(frames))

        let sized = try AudioInbox(track: .mic, rate: 48_000, channels: 1, deviceBufferFrames: UInt32(frames))
        let clock = CaptureClock()
        for round in 0..<6 {
            push([[block]], into: sized, hostTime: start + AVAudioTime.hostTime(forSeconds: Double(round) * 0.75))
            let batch = try XCTUnwrap(sized.pop(clock: clock), "round \(round)")
            XCTAssertEqual(batch.samples.count, frames)
            XCTAssertEqual(batch.samples.last, 0.25)
        }
        XCTAssertEqual(sized.droppedFrames, 0)
        XCTAssertFalse(sized.formatChanged)
    }

    func testZeroingOutputBuffersLeavesInputAlone() throws {
        let list = AudioBufferList.allocate(maximumBuffers: 2)
        defer {
            for buffer in list { buffer.mData?.deallocate() }
            free(list.unsafeMutablePointer)
        }
        for index in 0..<2 {
            let data = UnsafeMutablePointer<Float>.allocate(capacity: 8)
            data.initialize(repeating: 0.5, count: 8)
            list[index] = AudioBuffer(mNumberChannels: 2, mDataByteSize: UInt32(8 * MemoryLayout<Float>.size), mData: data)
        }
        mika_zero_buffers(list.unsafeMutablePointer)
        for buffer in list {
            let samples = UnsafeBufferPointer(start: buffer.mData?.assumingMemoryBound(to: Float.self), count: 8)
            XCTAssertEqual(Array(samples), [Float](repeating: 0, count: 8))
        }
        mika_zero_buffers(nil)
    }

    func testCIOProcZeroesOutputAndPushesInput() throws {
        // The IOProc the microphone installs, called as the HAL would.
        let inbox = try AudioInbox(track: .mic, rate: 48_000, channels: 2)
        let frames = 4
        let input = AudioBufferList.allocate(maximumBuffers: 1)
        let output = AudioBufferList.allocate(maximumBuffers: 1)
        let inData = UnsafeMutablePointer<Float>.allocate(capacity: frames * 2)
        let outData = UnsafeMutablePointer<Float>.allocate(capacity: frames * 2)
        defer {
            inData.deallocate()
            outData.deallocate()
            free(input.unsafeMutablePointer)
            free(output.unsafeMutablePointer)
        }
        for index in 0..<(frames * 2) { inData[index] = index.isMultiple(of: 2) ? 0.1 : 0.6 }
        outData.initialize(repeating: 0.9, count: frames * 2)
        let bytes = UInt32(frames * 2 * MemoryLayout<Float>.size)
        input[0] = AudioBuffer(mNumberChannels: 2, mDataByteSize: bytes, mData: inData)
        output[0] = AudioBuffer(mNumberChannels: 2, mDataByteSize: bytes, mData: outData)
        var time = AudioTimeStamp()
        time.mFlags = [.hostTimeValid, .sampleTimeValid]
        time.mHostTime = mach_absolute_time()
        let status = mika_ring_ioproc(
            0, &time, input.unsafePointer, &time, output.unsafeMutablePointer, &time,
            UnsafeMutableRawPointer(inbox.ring)
        )
        XCTAssertEqual(status, noErr)
        XCTAssertEqual(Array(UnsafeBufferPointer(start: outData, count: frames * 2)), [Float](repeating: 0, count: frames * 2))
        let batch = try XCTUnwrap(inbox.pop(clock: CaptureClock()))
        XCTAssertEqual(batch.samples, [Float](repeating: 0.6, count: frames))  // the stronger channel
        XCTAssertFalse(inbox.formatChanged)
        // Without a ring it only zeroes.
        XCTAssertEqual(mika_ring_ioproc(0, &time, input.unsafePointer, &time, output.unsafeMutablePointer, &time, nil), noErr)
    }

    func testCallbacksWithoutHostTimeAreTimedOnTheirOwn() throws {
        // A callback whose timestamp lacks a valid host time is timed from its own arrival,
        // never merged with the callbacks around it.
        let inbox = try AudioInbox(track: .mic, rate: 48_000, channels: 1)
        let clock = CaptureClock()
        let block = [Float](repeating: 0.1, count: 480)
        let start = mach_absolute_time()
        push([[block]], into: inbox, hostTime: start)
        push([[block]], into: inbox, hostTime: nil)
        push([[block]], into: inbox, hostTime: start + AVAudioTime.hostTime(forSeconds: 0.02))
        let batches = (0..<3).compactMap { _ in inbox.pop(clock: clock) }
        XCTAssertEqual(batches.count, 3)
        XCTAssertEqual(batches.map(\.samples.count), [480, 480, 480])
        XCTAssertEqual(batches[2].startedAt - batches[0].startedAt, 0.02, accuracy: 0.000_1)
        // The estimate (arrival minus the batch's duration) stays within the callback's own
        // latency, far below the 0.5 s that would split the file.
        XCTAssertLessThan(abs(batches[1].startedAt - batches[0].startedAt), 0.5)
    }
}
