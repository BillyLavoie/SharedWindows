import AppKit
import Combine
import SwiftUI
import SystemConfiguration

/// Whether Remote Login (the Mac's SSH server, which Linux connects through) is on: something answers on port 22.
func remoteLoginEnabled() -> Bool {
    let fd = socket(AF_INET, SOCK_STREAM, 0)
    defer { close(fd) }
    var a = sockaddr_in()
    a.sin_len = UInt8(MemoryLayout<sockaddr_in>.size)
    a.sin_family = sa_family_t(AF_INET)
    a.sin_port = UInt16(22).bigEndian
    a.sin_addr.s_addr = inet_addr("127.0.0.1")
    return withUnsafePointer(to: &a) {
        $0.withMemoryRebound(to: sockaddr.self, capacity: 1) { connect(fd, $0, socklen_t(MemoryLayout<sockaddr_in>.size)) }
    } == 0
}

/// What Linux connects to: this user at this Mac's local network name.
var sshAddress: String {
    let host = (SCDynamicStoreCopyLocalHostName(nil) as String?).map { "\($0).local" } ?? ProcessInfo.processInfo.hostName
    return "\(NSUserName())@\(host)"
}

/// Announces the agent on the local network, so the Linux app can list this Mac without typing anything.
/// It points at SSH (port 22): Linux connects through SSH and reaches the agent from there.
let bonjour: NetService = {
    let s = NetService(domain: "local.", type: "_sharedwindows._tcp.", name: "", port: 22)
    s.setTXTRecord(NetService.data(fromTXTRecord: ["user": Data(NSUserName().utf8)]))
    s.delegate = bonjourLog
    return s
}()

private final class BonjourLog: NSObject, NetServiceDelegate {
    func netServiceDidPublish(_ sender: NetService) { log("announced on the local network as \"\(sender.name)\"") }
    func netService(_ sender: NetService, didNotPublish errorDict: [String: NSNumber]) {
        log("couldn't announce on the local network: \(errorDict) (Local Network permission?)")
    }
}
private let bonjourLog = BonjourLog()

/// Who is using the agent, for the Connection settings.
enum Activity {
    private static let lock = NSLock()
    private static var shared = 0
    private static var lastSeen: Date?

    static func windowOpened() { lock.withLock { shared += 1; lastSeen = Date() } }
    static func windowClosed() { lock.withLock { shared -= 1; lastSeen = Date() } }
    static var snapshot: (shared: Int, lastSeen: Date?) { lock.withLock { (shared, lastSeen) } }
}

private let settingsURL = "x-apple.systempreferences:"

struct ConnectionSettings: View {
    @State private var ssh = remoteLoginEnabled()
    @State private var screen = CGPreflightScreenCaptureAccess()
    @State private var accessibility = AXIsProcessTrusted()
    @State private var activity = Activity.snapshot
    private let tick = Timer.publish(every: 2, on: .main, in: .common).autoconnect()

    var body: some View {
        Form {
            Section("Status") {
                status("Remote Login (SSH)", ssh, fix: "com.apple.Sharing-Settings.extension")
                status("Screen Recording", screen, fix: "com.apple.preference.security?Privacy_ScreenCapture")
                status("Accessibility", accessibility, fix: "com.apple.preference.security?Privacy_Accessibility")
                LabeledContent("Linux") {
                    Text(activity.shared > 0 ? "Showing \(activity.shared) window\(activity.shared == 1 ? "" : "s")"
                         : activity.lastSeen.map { "Last connected \($0.formatted(.relative(presentation: .named)))" }
                         ?? "Not connected yet")
                }
            }
            if !ssh {
                Section {
                    Text("1. Click Open Sharing Settings below.")
                    Text("2. Turn on **Remote Login**.")
                    Text("3. Under its ⓘ button, make sure your user is allowed to connect.")
                    Button("Open Sharing Settings") { open("com.apple.Sharing-Settings.extension") }
                } header: {
                    Text("Turn on Remote Login")
                } footer: {
                    Text("The Linux app connects to this Mac through SSH, which keeps the connection encrypted and only lets your user in.")
                        .foregroundStyle(.secondary)
                }
            }
            Section {
                LabeledContent("Address") { Text(sshAddress).textSelection(.enabled) }
            } header: {
                Text("Connect from Linux")
            } footer: {
                Text("Run SharedWindows on Linux: it finds this Mac on your network. If it doesn't, enter the address above. It asks for your Mac password once, to set up a key.")
                    .foregroundStyle(.secondary)
            }
        }
        .formStyle(.grouped)
        .frame(width: 560, height: 540)
        .onAppear { ssh = remoteLoginEnabled() }
        .onReceive(tick) { _ in
            // each check is a real SSH connection (sshd starts a process and logs it): only poll while it's off
            if !ssh { ssh = remoteLoginEnabled() }
            screen = CGPreflightScreenCaptureAccess()
            accessibility = AXIsProcessTrusted()
            activity = Activity.snapshot
        }
    }

    private func status(_ label: String, _ ok: Bool, fix pane: String) -> some View {
        LabeledContent(label) {
            HStack {
                Label(ok ? "On" : "Off", systemImage: ok ? "checkmark.circle.fill" : "xmark.circle.fill")
                    .foregroundStyle(ok ? .green : .red)
                if !ok { Button("Fix…") { open(pane) } }
            }
        }
    }

    private func open(_ pane: String) { NSWorkspace.shared.open(URL(string: settingsURL + pane)!) }
}
