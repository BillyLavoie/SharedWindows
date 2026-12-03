import AppKit
import ScreenCaptureKit
import ServiceManagement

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
// installed in /Applications: start at login, once; if the user turns that off in Settings, it stays off
if Bundle.main.bundlePath.hasPrefix("/Applications/"), !UserDefaults.standard.bool(forKey: "loginItemSetUp") {
    do { try SMAppService.mainApp.register() } catch { log("launch at login: \(error)") }
    UserDefaults.standard.set(true, forKey: "loginItemSetUp")
}
let statusMenu = StatusMenu() // kept alive for the app's lifetime
startServer(path: agentSocket)
bonjour.publish()
if !remoteLoginEnabled() { // Linux can't reach us without SSH: show how to turn it on
    log("Remote Login is off")
    DispatchQueue.main.async { statusMenu.showSettings(tab: 0) }
}
app.run()
