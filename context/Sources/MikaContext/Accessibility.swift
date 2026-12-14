import ApplicationServices
import Foundation
import MikaContextCore

struct Accessibility: AXSource {
    var trusted: Bool { AXIsProcessTrusted() }

    func setTimeout(_ seconds: Float) -> Bool {
        AXUIElementSetMessagingTimeout(AXUIElementCreateSystemWide(), seconds) == .success
    }

    private func check(_ error: AXError) throws {
        if error == .cannotComplete { throw AXFailure.timeout }
        if error != .success { throw AXFailure.unavailable }
    }

    func focused(_ pid: Int32) throws -> AXUIElement? {
        var value: CFTypeRef?
        let status = AXUIElementCopyAttributeValue(AXUIElementCreateApplication(pid),
                                                   kAXFocusedWindowAttribute as CFString, &value)
        if status == .noValue || status == .attributeUnsupported { return nil }
        try check(status)
        guard let value, CFGetTypeID(value) == AXUIElementGetTypeID() else { return nil }
        return (value as! AXUIElement)
    }

    func windows(_ pid: Int32, limit: Int) throws -> [AXUIElement] {
        var values: CFArray?
        let status = AXUIElementCopyAttributeValues(AXUIElementCreateApplication(pid),
                                                kAXWindowsAttribute as CFString, 0, limit, &values)
        if status == .noValue || status == .attributeUnsupported { return [] }
        try check(status)
        guard let list = values as? [AnyObject],
              list.allSatisfy({ CFGetTypeID($0) == AXUIElementGetTypeID() })
        else { throw AXFailure.unavailable }
        return list.map { $0 as! AXUIElement }
    }

    func geometry(_ element: AXUIElement) throws -> (pid: Int32, minimized: Bool, bounds: Rect)? {
        var pid: pid_t = 0
        try check(AXUIElementGetPid(element, &pid))
        var values: CFArray?
        let keys = [kAXMinimizedAttribute, kAXPositionAttribute, kAXSizeAttribute]
        try check(AXUIElementCopyMultipleAttributeValues(element, keys as CFArray,
                                                        .stopOnError, &values))
        var point = CGPoint.zero
        var size = CGSize.zero
        guard let list = values as? [AnyObject], list.count == 3,
              CFGetTypeID(list[0]) == CFBooleanGetTypeID(), let minimized = list[0] as? Bool,
              CFGetTypeID(list[1]) == AXValueGetTypeID(), CFGetTypeID(list[2]) == AXValueGetTypeID(),
              AXValueGetValue(list[1] as! AXValue, .cgPoint, &point),
              AXValueGetValue(list[2] as! AXValue, .cgSize, &size) else { return nil }
        return (pid, minimized, Rect(point.x, point.y, size.width, size.height))
    }

    func title(_ element: AXUIElement) throws -> Any? {
        var value: CFTypeRef?
        try check(AXUIElementCopyAttributeValue(element, kAXTitleAttribute as CFString, &value))
        guard let value, CFGetTypeID(value) == CFStringGetTypeID() else { return nil }
        return value as? String
    }
}
