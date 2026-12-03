import AppKit
import ScreenCaptureKit

let logURL = FileManager.default.homeDirectoryForCurrentUser
    .appendingPathComponent("Library/Logs/SharedWindowsAgent.log")

func log(_ s: String) {
    let line = Data("\(Date()) \(s)\n".utf8)
    FileHandle.standardError.write(line)
    if let h = try? FileHandle(forWritingTo: logURL) {
        h.seekToEndOfFile(); h.write(line); try? h.close()
    } else {
        try? line.write(to: logURL)
    }
}

if CommandLine.arguments.contains("--selftest") { selfTest(); exit(0) }

log("starting pid=\(getpid()) screenCapture=\(CGPreflightScreenCaptureAccess()) accessibility=\(AXIsProcessTrusted())")
if !CGPreflightScreenCaptureAccess() { CGRequestScreenCaptureAccess() }
if !AXIsProcessTrusted() {
    AXIsProcessTrustedWithOptions([kAXTrustedCheckOptionPrompt.takeUnretainedValue() as String: true] as CFDictionary)
}

Prefs.register()
let app = NSApplication.shared
app.setActivationPolicy(.accessory)
let statusMenu = StatusMenu() // kept alive for the app's lifetime
startServer(port: 7878)
app.run()
