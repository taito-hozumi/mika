import CoreAudio
import Foundation

struct ProcessExclusions: Sendable {
    private let ids: Set<String>
    private let prefixes: [String]

    init(ids: [String] = [], prefixes: [String] = []) {
        self.ids = Set(ids.map { $0.lowercased() })
        self.prefixes = prefixes.map { $0.lowercased() }
    }

    var isEmpty: Bool { ids.isEmpty && prefixes.isEmpty }

    /// A missing ID is inconclusive. Forget exclusions only when the process is
    /// gone or we can positively identify it as a different app.
    func resolve(
        own: AudioObjectID, processes: [AudioObjectID], previous: Set<AudioObjectID>,
        bundle: (AudioObjectID) -> String?
    ) -> Set<AudioObjectID> {
        var result: Set<AudioObjectID> = [own]
        for process in processes where process != own {
            guard let id = bundle(process)?.lowercased(), !id.isEmpty else {
                if previous.contains(process) { result.insert(process) }
                continue
            }
            if ids.contains(id) || prefixes.contains(where: { id.hasPrefix($0) }) {
                result.insert(process)
            }
        }
        return result
    }
}

/// All mutation after installation is confined to the property queue except
/// the warning flag, which the recorder thread drains to its stdout stream.
final class ProcessMonitor: @unchecked Sendable {
    private let rules: ProcessExclusions
    private let own: AudioObjectID
    private let system = AudioObjectID(kAudioObjectSystemObject)
    private var applied: Set<AudioObjectID>
    private var tap = AudioObjectID(kAudioObjectUnknown)
    private var timer: DispatchSourceTimer?
    private let lock = NSLock()
    private var warning = false
    private var failed = false
    let description: CATapDescription

    init(_ rules: ProcessExclusions, own: AudioObjectID) {
        self.rules = rules
        self.own = own
        var initial: Set<AudioObjectID> = [own]
        if !rules.isEmpty {
            if let ids = Self.snapshot(rules, own: own, previous: initial) {
                initial = ids
            } else {
                warning = true
            }
        }
        applied = initial
        description = CATapDescription(stereoGlobalTapButExcludeProcesses: initial.sorted())
        description.name = "Mika system audio"
        description.isPrivate = true
        description.muteBehavior = .unmuted
    }

    private static func snapshot(
        _ rules: ProcessExclusions, own: AudioObjectID, previous: Set<AudioObjectID>
    ) -> Set<AudioObjectID>? {
        guard let processes = InputDevices.objects(
            AudioObjectID(kAudioObjectSystemObject), kAudioHardwarePropertyProcessObjectList
        ) else { return nil }
        return rules.resolve(own: own, processes: processes, previous: previous) {
            InputDevices.string($0, kAudioProcessPropertyBundleID)
        }
    }

    func start(tap: AudioObjectID, queue: DispatchQueue, listeners: ListenerSet) {
        guard !rules.isEmpty else { return }
        self.tap = tap
        let address = InputDevices.address(kAudioHardwarePropertyProcessObjectList)
        if case .added = listeners.add(system, address, { [weak self] in self?.refresh() }) {
            // The property listener normally handles process launches and exits.
        } else {
            lock.withLock { warning = true }
        }
        // Close the installation race and retry transient bundle ID or HAL failures
        // even when Core Audio sends no further process-list change.
        let timer = DispatchSource.makeTimerSource(queue: queue)
        timer.schedule(deadline: .now(), repeating: .seconds(3))
        timer.setEventHandler { [weak self] in self?.refresh() }
        self.timer = timer
        timer.resume()
    }

    private func refresh() {
        guard tap != kAudioObjectUnknown else { return }
        guard let next = Self.snapshot(rules, own: own, previous: applied) else {
            reportFailure()
            return
        }
        if next != applied {
            description.processes = next.sorted()
            var address = InputDevices.address(kAudioTapPropertyDescription)
            let status = withUnsafePointer(to: description) {
                AudioObjectSetPropertyData(
                    tap, &address, 0, nil, UInt32(MemoryLayout<CATapDescription>.size), $0
                )
            }
            guard status == noErr else {
                description.processes = applied.sorted()
                reportFailure()
                return
            }
            applied = next
        }
        failed = false
    }

    private func reportFailure() {
        if !failed { lock.withLock { warning = true } }
        failed = true
    }

    func takeWarning() -> Bool {
        lock.withLock {
            defer { warning = false }
            return warning
        }
    }

    /// Called after listener teardown and before destroying this generation's tap.
    func stop(on queue: DispatchQueue) {
        timer?.cancel()
        queue.sync { tap = AudioObjectID(kAudioObjectUnknown) }
    }
}
