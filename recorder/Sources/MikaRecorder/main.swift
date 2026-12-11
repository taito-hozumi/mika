import Darwin
import Foundation
import RecorderSupport

let signalStatus = mika_block_stop_signals()
signal(SIGPIPE, SIG_IGN)

let arguments = Array(CommandLine.arguments.dropFirst())
let output = EventOutput()
var exitStatus: Int32 = 0
do {
    guard signalStatus == 0 else {
        throw RecorderError("Could not block recorder stop signals: \(String(cString: strerror(signalStatus))).")
    }
    switch arguments.first {
    case "--version" where arguments.count == 1:
        print("mika-recorder \(version)")
    case "check":
        try check(Array(arguments.dropFirst()), output: output)
    case "devices":
        try devices(Array(arguments.dropFirst()), output: output)
    case "record":
        let options = try RecordOptions(Array(arguments.dropFirst()))
        try Recorder(options: options, output: output).run()
    default:
        throw RecorderError("Expected --version, check, devices, or record.")
    }
} catch {
    diagnostic(error.localizedDescription)
    try? output.emit(["event": "error", "message": error.localizedDescription])
    exitStatus = 1
}
if output.stdoutClosed {
    diagnostic("The recorder's stdout pipe closed. The parent process is no longer reading events.")
    exitStatus = 1
}
if exitStatus != 0 { exit(exitStatus) }
