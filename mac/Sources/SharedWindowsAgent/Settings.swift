import AppKit
import ServiceManagement
import SwiftUI
import UniformTypeIdentifiers

/// User settings, read live from UserDefaults so changes apply to the next stream without a restart.
enum Prefs {
    static func register() {
        UserDefaults.standard.register(defaults: ["codec": "hevc", "minMbps": 8, "maxMbps": 40, "maxFPS": 60, "useDefi": true])
    }
    static var codec: String { UserDefaults.standard.string(forKey: "codec") ?? "hevc" } // "hevc" or "h264"
    static var minMbps: Int { UserDefaults.standard.integer(forKey: "minMbps") }
    static var maxMbps: Int { UserDefaults.standard.integer(forKey: "maxMbps") }
    static var maxFPS: Int { UserDefaults.standard.integer(forKey: "maxFPS") }
    static var useDefi: Bool { UserDefaults.standard.bool(forKey: "useDefi") }
    /// Bundle identifiers of apps that must never be listed, shown, controlled, opened or quit from Linux.
    static var blocked: [String] {
        get { UserDefaults.standard.stringArray(forKey: "blocked") ?? [] }
        set { UserDefaults.standard.set(newValue, forKey: "blocked") }
    }
}

func isBlocked(pid: pid_t) -> Bool {
    guard let id = NSRunningApplication(processIdentifier: pid)?.bundleIdentifier else { return false }
    return Prefs.blocked.contains(id)
}

func isBlocked(window id: CGWindowID) -> Bool { windowPID(id).map { isBlocked(pid: $0) } ?? false }

func isBlocked(appNamed name: String) -> Bool {
    guard let id = appURL(named: name).flatMap({ Bundle(url: $0)?.bundleIdentifier }) else { return false }
    return Prefs.blocked.contains(id)
}

/// Menu-bar icon: Settings…, About, Quit.
final class StatusMenu: NSObject {
    private let item = NSStatusBar.system.statusItem(withLength: NSStatusItem.squareLength)
    private var settingsWindow: NSWindow?

    override init() {
        super.init()
        item.button?.image = NSImage(systemSymbolName: "macwindow.on.rectangle", accessibilityDescription: "SharedWindows")
        let menu = NSMenu()
        menu.addItem(withTitle: "Settings…", action: #selector(openSettings), keyEquivalent: ",").target = self
        menu.addItem(withTitle: "About SharedWindows", action: #selector(about), keyEquivalent: "").target = self
        menu.addItem(.separator())
        menu.addItem(withTitle: "Quit SharedWindows", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q")
        item.menu = menu
    }

    @objc private func openSettings() { showSettings() }

    /// Tabs: 0 Connection, 1 General, 2 Blocked Apps.
    func showSettings(tab: Int? = nil) {
        if settingsWindow == nil {
            // toolbar tabs, like the system's own Settings windows (a SwiftUI TabView draws a segmented bar)
            let tabs = NSTabViewController()
            tabs.tabStyle = .toolbar
            for (title, icon, view) in [("Connection", "network", AnyView(ConnectionSettings())),
                                        ("General", "gearshape", AnyView(GeneralSettings())),
                                        ("Blocked Apps", "hand.raised", AnyView(BlockedAppsSettings()))] {
                let host = NSHostingController(rootView: view)
                host.sizingOptions = .preferredContentSize // the window takes each tab's size instead of keeping its own
                let item = NSTabViewItem(viewController: host)
                item.label = title
                item.image = NSImage(systemSymbolName: icon, accessibilityDescription: title)
                tabs.addTabViewItem(item)
            }
            let w = NSWindow(contentViewController: tabs)
            w.toolbarStyle = .preference
            w.isReleasedWhenClosed = false
            w.center()
            settingsWindow = w
        }
        if let tab, let tabs = settingsWindow?.contentViewController as? NSTabViewController {
            tabs.selectedTabViewItemIndex = tab
        }
        NSApp.activate() // an accessory app's windows otherwise open behind the active app
        settingsWindow?.makeKeyAndOrderFront(nil)
    }

    @objc private func about() {
        NSApp.activate()
        NSApp.orderFrontStandardAboutPanel(options: [
            .credits: NSAttributedString(string: "Shows this Mac's windows on Linux, each as its own native window."),
        ])
    }
}

struct GeneralSettings: View {
    @AppStorage("codec") private var codec = "hevc"
    @AppStorage("minMbps") private var minMbps = 8
    @AppStorage("maxMbps") private var maxMbps = 40
    @AppStorage("maxFPS") private var maxFPS = 60
    @AppStorage("useDefi") private var useDefi = true
    @State private var launchAtLogin = SMAppService.mainApp.status == .enabled

    var body: some View {
        Form {
            Section {
                Picker("Codec", selection: $codec) {
                    Text("HEVC (H.265)").tag("hevc"); Text("H.264").tag("h264")
                }
                Picker("Maximum frame rate", selection: $maxFPS) {
                    Text("30 fps").tag(30); Text("60 fps").tag(60); Text("120 fps").tag(120)
                }
                Stepper("Minimum bitrate: \(minMbps) Mbps", value: $minMbps, in: 1...maxMbps)
                Stepper("Maximum bitrate: \(maxMbps) Mbps", value: $maxMbps, in: max(minMbps, 5)...200, step: 5)
            } header: {
                Text("Video")
            } footer: {
                Text("HEVC is sharper per bit and keeps big Retina windows at full resolution; pick H.264 for Linux machines that can't decode HEVC (H.264 scales windows larger than 4096 px down). Bitrate scales with window size within the range: higher keeps animated content sharper but needs a faster network. Changes apply to windows opened afterwards.")
                    .foregroundStyle(.secondary)
            }
            Section("General") {
                Toggle("Launch at login", isOn: $launchAtLogin)
                    .onChange(of: launchAtLogin) { _, on in
                        do { try on ? SMAppService.mainApp.register() : SMAppService.mainApp.unregister() }
                        catch { log("launch at login: \(error)"); launchAtLogin = !on }
                    }
                Toggle("Float shared windows in Defi (when it's running)", isOn: $useDefi)
            }
        }
        .formStyle(.grouped)
        .frame(width: 560, height: 540)
    }
}

struct BlockedAppsSettings: View {
    @State private var blocked = Prefs.blocked
    @State private var runningSel: String?
    @State private var blockedSel: String?

    var body: some View {
        blockedTab
            .padding(20)
            .frame(width: 560, height: 420)
    }

    private var runningApps: [String] {
        NSWorkspace.shared.runningApplications
            .filter { $0.activationPolicy == .regular && $0.bundleIdentifier != Bundle.main.bundleIdentifier }
            .compactMap(\.bundleIdentifier)
            .filter { !blocked.contains($0) }
            .sorted { appName($0).lowercased() < appName($1).lowercased() }
    }

    private var blockedTab: some View {
        VStack(alignment: .leading, spacing: 10) {
            Text("Blocked apps never show up on Linux: their windows can't be listed, streamed or controlled, and they can't be launched or quit from there.")
                .foregroundStyle(.secondary)
                .fixedSize(horizontal: false, vertical: true)
            HStack(spacing: 10) {
                VStack(alignment: .leading) {
                    Text("Running apps").font(.headline)
                    List(runningApps, id: \.self, selection: $runningSel) { AppRow(id: $0) }
                }
                VStack(spacing: 8) {
                    Button { if let id = runningSel { setBlocked(blocked + [id]); runningSel = nil } }
                        label: { Image(systemName: "chevron.right") }
                        .disabled(runningSel == nil)
                        .help("Block the selected app")
                    Button { if let id = blockedSel { setBlocked(blocked.filter { $0 != id }); blockedSel = nil } }
                        label: { Image(systemName: "chevron.left") }
                        .disabled(blockedSel == nil)
                        .help("Unblock the selected app")
                }
                VStack(alignment: .leading) {
                    Text("Blocked").font(.headline)
                    List(blocked, id: \.self, selection: $blockedSel) { AppRow(id: $0) }
                    Button("Browse…", action: browse)
                }
            }
        }
    }

    private func setBlocked(_ ids: [String]) {
        blocked = Array(NSOrderedSet(array: ids)) as? [String] ?? ids // keep order, drop duplicates
        Prefs.blocked = blocked
    }

    private func browse() {
        let panel = NSOpenPanel()
        panel.allowedContentTypes = [.applicationBundle]
        panel.allowsMultipleSelection = true
        panel.directoryURL = URL(fileURLWithPath: "/Applications")
        panel.prompt = "Block"
        guard panel.runModal() == .OK else { return }
        setBlocked(blocked + panel.urls.compactMap { Bundle(url: $0)?.bundleIdentifier })
    }
}

private func appName(_ bundleID: String) -> String {
    guard let url = NSWorkspace.shared.urlForApplication(withBundleIdentifier: bundleID) else { return bundleID }
    return FileManager.default.displayName(atPath: url.path).replacingOccurrences(of: ".app", with: "")
}

private struct AppRow: View {
    let id: String
    var body: some View {
        HStack {
            if let url = NSWorkspace.shared.urlForApplication(withBundleIdentifier: id) {
                Image(nsImage: NSWorkspace.shared.icon(forFile: url.path)).resizable().frame(width: 18, height: 18)
            }
            Text(appName(id))
        }
    }
}
