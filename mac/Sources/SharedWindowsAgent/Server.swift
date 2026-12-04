import AppKit
import CoreGraphics

/// The agent's socket. Only this user can open it (its folder is 0700), so other users and other machines can't
/// reach it; Linux reaches it through SSH (`ssh -L <local socket>:<this path>`).
let agentSocket = FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent(".sharedwindows/agent.sock").path

func unixAddress(_ path: String) -> sockaddr_un {
    var a = sockaddr_un()
    a.sun_len = UInt8(MemoryLayout<sockaddr_un>.size)
    a.sun_family = sa_family_t(AF_UNIX)
    withUnsafeMutableBytes(of: &a.sun_path) { $0.copyBytes(from: path.utf8.prefix($0.count - 1)) }
    return a
}

/// Runs `f` with the socket address as the `sockaddr` the C calls take.
func withUnixAddress<T>(_ path: String, _ f: (UnsafePointer<sockaddr>, socklen_t) -> T) -> T {
    var a = unixAddress(path)
    return withUnsafePointer(to: &a) {
        $0.withMemoryRebound(to: sockaddr.self, capacity: 1) { f($0, socklen_t(MemoryLayout<sockaddr_un>.size)) }
    }
}

func startServer(path: String) {
    guard path.utf8.count < MemoryLayout.size(ofValue: sockaddr_un().sun_path) else { log("socket path too long: \(path)"); exit(1) }
    let dir = (path as NSString).deletingLastPathComponent
    try? FileManager.default.createDirectory(atPath: dir, withIntermediateDirectories: true)
    chmod(dir, 0o700)
    // a live socket means another copy of the agent is serving: leave it alone; a dead one is left over, remove it
    let probe = socket(AF_UNIX, SOCK_STREAM, 0)
    let alive = withUnixAddress(path) { connect(probe, $0, $1) } == 0
    close(probe)
    if alive { log("another agent is already listening on \(path)"); exit(1) }
    unlink(path)
    let fd = socket(AF_UNIX, SOCK_STREAM, 0)
    guard fd >= 0, withUnixAddress(path, { bind(fd, $0, $1) }) == 0, chmod(path, 0o600) == 0, listen(fd, 16) == 0
    else { log("bind/listen failed errno=\(errno)"); exit(1) }
    log("listening on \(path)")
    Thread.detachNewThread {
        while true {
            let c = accept(fd, nil, nil)
            if c < 0 { continue }
            var one: Int32 = 1
            setsockopt(c, SOL_SOCKET, SO_NOSIGPIPE, &one, socklen_t(MemoryLayout<Int32>.size))
            Thread.detachNewThread { handle(Conn(fd: c)) }
        }
    }
}

final class Conn {
    let fd: Int32
    private var buf = [UInt8]()
    private var scanned = 0 // bytes of buf already searched for a newline: long lines stay linear
    private var chunk = [UInt8](repeating: 0, count: 1 << 16)
    private let lock = NSLock()
    private var isClosed = false

    init(fd: Int32) { self.fd = fd }

    func readLine() -> String? {
        while true {
            if let i = buf[scanned...].firstIndex(of: 10) {
                let line = String(decoding: buf[..<i], as: UTF8.self)
                buf.removeSubrange(...i)
                scanned = 0
                return line
            }
            scanned = buf.count
            let n = read(fd, &chunk, chunk.count)
            if n <= 0 { return nil }
            buf += chunk[..<n]
        }
    }

    @discardableResult
    func write(_ data: Data) -> Bool {
        lock.lock(); defer { lock.unlock() }
        if isClosed { return false }
        return data.withUnsafeBytes { p -> Bool in
            var off = 0
            while off < p.count {
                let n = Darwin.write(fd, p.baseAddress! + off, p.count - off)
                if n <= 0 { return false }
                off += n
            }
            return true
        }
    }

    /// Wakes any blocked readLine(); safe to call from any thread, any number of times. Never after close():
    /// the fd number may already belong to a newer connection.
    func shutdown() { lock.withLock { if !isClosed { _ = Darwin.shutdown(fd, SHUT_RDWR) } } }

    /// False when a write would block (the network is behind): live video then skips frames instead of lagging.
    var canWrite: Bool {
        var p = pollfd(fd: fd, events: Int16(POLLOUT), revents: 0)
        return poll(&p, 1, 0) == 1
    }

    func close() {
        lock.lock(); defer { lock.unlock() }
        if !isClosed { isClosed = true; Darwin.close(fd) }
    }
}

func handle(_ c: Conn) {
    defer { c.close() }
    guard let first = c.readLine() else { return }
    let parts = first.split(separator: " ")
    let id = parts.count >= 2 ? CGWindowID(parts[1]) : nil
    let parent = parts.count >= 3 ? CGWindowID(parts[2]) : nil
    switch (parts.first, id) {
    case ("stream", let id?) where isBlocked(window: id), ("input", let id?) where isBlocked(window: id):
        c.write(Data("error: blocked\n".utf8))
    case ("icon", _) where isBlocked(appNamed: String(first.dropFirst(5))),
         ("open", _) where isBlocked(appNamed: String(first.dropFirst(5))),
         ("quit", _) where isBlocked(appNamed: String(first.dropFirst(5))):
        c.write(Data("error: blocked\n".utf8))
    case ("list", _):
        c.write(Data((listWindowsJSON() + "\n").utf8))
    case ("icon", _) where first.count > 5:
        let name = String(first.dropFirst(5))
        if let png = appIconPNG(name) { c.write(png) } else { c.write(Data("error: no Mac app named \(name)\n".utf8)) }
    case ("apps", _):
        c.write(Data((appsJSON() + "\n").utf8))
    case ("quit", _) where first.count > 5:
        // a polite quit, like Cmd+Q: the app may ask to save documents first
        let name = String(first.dropFirst(5))
        let apps = NSWorkspace.shared.runningApplications.filter {
            $0.activationPolicy == .regular && $0.localizedName?.lowercased() == name.lowercased()
        }
        apps.forEach { $0.terminate() }
        c.write(Data((apps.isEmpty ? "error: \(name) is not running\n" : "ok\n").utf8))
    case ("open", _) where first.count > 5:
        // launch, or if running reopen its main window (like a Dock click); by URL, since names can differ from files
        let name = String(first.dropFirst(5))
        guard let url = appURL(named: name) else { c.write(Data("error: no Mac app named \(name)\n".utf8)); return }
        let done = DispatchSemaphore(value: 0)
        var failure: Error?
        NSWorkspace.shared.openApplication(at: url, configuration: NSWorkspace.OpenConfiguration()) { _, err in
            failure = err; done.signal()
        }
        _ = done.wait(timeout: .now() + 30)
        c.write(Data((failure.map { "error: \($0.localizedDescription)\n" } ?? "ok\n").utf8))
    case ("stream", let id?):
        let s = WindowStream(windowID: id, parentID: parent, conn: c)
        if parent == nil { Activity.windowOpened() } // popups don't count as windows
        s.start()
        while c.readLine() != nil {} // block until the client hangs up (or the stream shuts us down)
        s.stop()
        if parent == nil { Activity.windowClosed() }
    case ("input", let id?):
        let target = InputTarget(windowID: id)
        target.watchPopups(conn: c)
        while let line = c.readLine() { target.handle(line) }
        target.stop()
    default:
        c.write(Data("error: expected `list`, `apps`, `open <app>`, `quit <app>`, `icon <app>`, `stream <id>` or `input <id>`\n".utf8))
    }
}

let appDirs = ["/Applications", "/Applications/Utilities", "/System/Applications", "/System/Applications/Utilities",
               FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent("Applications").path]

func installedApps() -> [URL] {
    appDirs.flatMap { dir in
        ((try? FileManager.default.contentsOfDirectory(atPath: dir)) ?? [])
            .filter { $0.hasSuffix(".app") }.map { URL(fileURLWithPath: "\(dir)/\($0)") }
    }
}

/// The name an app runs (and titles its windows' owner) under, which can differ from its file name:
/// BambuStudio.app runs as "Bambu Studio".
func runName(_ app: URL) -> String {
    let b = Bundle(url: app)
    return (b?.localizedInfoDictionary?["CFBundleDisplayName"] ?? b?.infoDictionary?["CFBundleDisplayName"]
            ?? b?.infoDictionary?["CFBundleName"]) as? String ?? app.deletingPathExtension().lastPathComponent
}

/// Finds an app by the name it runs under (or its file name): running first, then installed.
func appURL(named name: String) -> URL? {
    let n = name.lowercased()
    if let url = NSWorkspace.shared.runningApplications.first(where: { $0.localizedName?.lowercased() == n })?.bundleURL {
        return url
    }
    return installedApps().first {
        runName($0).lowercased() == n || $0.deletingPathExtension().lastPathComponent.lowercased() == n
    }
}

/// Installed and running apps, by the name they run under, and whether each is running, for the app search.
func appsJSON() -> String {
    let blocked = Set(Prefs.blocked)
    let regular = NSWorkspace.shared.runningApplications.filter { $0.activationPolicy == .regular }
    let running = Set(regular.compactMap(\.localizedName))
    let names = Set(regular.filter { !blocked.contains($0.bundleIdentifier ?? "") }.compactMap(\.localizedName))
        .union(installedApps().filter { !blocked.contains(Bundle(url: $0)?.bundleIdentifier ?? "") }.map(runName))
    let apps = names.sorted { $0.lowercased() < $1.lowercased() }.map { ["name": $0, "running": running.contains($0)] }
    return String(decoding: (try? JSONSerialization.data(withJSONObject: apps)) ?? Data("[]".utf8), as: UTF8.self)
}

/// The app's icon as a 256x256 PNG. Finds the app by its display name, running or installed.
func appIconPNG(_ name: String) -> Data? {
    guard let path = appURL(named: name)?.path else { return nil }
    let icon = NSWorkspace.shared.icon(forFile: path)
    guard let rep = NSBitmapImageRep(bitmapDataPlanes: nil, pixelsWide: 256, pixelsHigh: 256, bitsPerSample: 8,
                                     samplesPerPixel: 4, hasAlpha: true, isPlanar: false, colorSpaceName: .deviceRGB,
                                     bytesPerRow: 0, bitsPerPixel: 0) else { return nil }
    NSGraphicsContext.saveGraphicsState()
    NSGraphicsContext.current = NSGraphicsContext(bitmapImageRep: rep)
    icon.draw(in: NSRect(x: 0, y: 0, width: 256, height: 256))
    NSGraphicsContext.restoreGraphicsState()
    return rep.representation(using: .png, properties: [:])
}

func windowInfo(_ id: CGWindowID) -> [String: Any]? {
    (CGWindowListCopyWindowInfo([.optionIncludingWindow], id) as? [[String: Any]])?.first
}

/// Global top-left-origin coordinates, the same space CGEvent uses.
func windowBounds(_ id: CGWindowID) -> CGRect? {
    guard let b = windowInfo(id)?[kCGWindowBounds as String] else { return nil }
    return CGRect(dictionaryRepresentation: b as! CFDictionary)
}

/// The visible menu inside a popup window, whose bounds carry wide transparent shadow margins; nil if not a menu.
func menuFrame(_ popup: CGWindowID, _ b: CGRect) -> CGRect? {
    // not for our own pop-up (AppMenu): AX into ourselves would wait on the main thread, busy tracking that menu
    guard let pid = windowPID(popup), pid != getpid() else { return nil }
    var hit: AXUIElement?
    guard AXUIElementCopyElementAtPosition(AXUIElementCreateApplication(pid), Float(b.midX), Float(b.midY), &hit) == .success,
          var e = hit else { return nil }
    for _ in 0..<8 { // from the item under the popup's center up to its AXMenu
        var role: CFTypeRef?
        AXUIElementCopyAttributeValue(e, kAXRoleAttribute as CFString, &role)
        if (role as? String) == kAXMenuRole {
            var pos: CFTypeRef?, size: CFTypeRef?
            guard AXUIElementCopyAttributeValue(e, kAXPositionAttribute as CFString, &pos) == .success,
                  AXUIElementCopyAttributeValue(e, kAXSizeAttribute as CFString, &size) == .success else { return nil }
            var p = CGPoint.zero, s = CGSize.zero
            AXValueGetValue(pos as! AXValue, .cgPoint, &p)
            AXValueGetValue(size as! AXValue, .cgSize, &s)
            return CGRect(origin: p, size: s)
        }
        var parent: CFTypeRef?
        guard AXUIElementCopyAttributeValue(e, kAXParentAttribute as CFString, &parent) == .success, let next = parent
        else { return nil }
        e = next as! AXUIElement
    }
    return nil
}

/// The part of a popup (menu) that lies over its parent window, in global coordinates. For menus, only the
/// menu itself: its margins would show the window beneath from a second, out-of-sync stream (e.g. animated backgrounds).
private let menusLock = NSLock()
private var knownMenus = Set<CGWindowID>() // popups once trimmed to a menu frame

func popupRect(_ popup: CGWindowID, over parent: CGWindowID?) -> CGRect? {
    guard var b = windowBounds(popup) else {
        menusLock.withLock { _ = knownMenus.remove(popup) } // gone: window ids aren't reused soon, forget it
        return nil
    }
    if let m = menuFrame(popup, b) {
        b = b.intersection(m)
        menusLock.withLock { _ = knownMenus.insert(popup) }
    } else if menusLock.withLock({ knownMenus.contains(popup) }) {
        // a closing menu leaves Accessibility before its window fades out: treat it as gone, rather than
        // falling back to the whole window, shadow margins and all, which flashed as a zoomed-in frame
        return nil
    }
    guard let parent else { return b }
    guard let p = windowBounds(parent) else { return nil }
    let r = b.intersection(p)
    return r.width > 1 && r.height > 1 ? r : nil
}

func windowLayer(_ id: CGWindowID) -> Int? {
    (windowInfo(id)?[kCGWindowLayer as String] as? NSNumber)?.intValue
}

func windowPID(_ id: CGWindowID) -> pid_t? {
    (windowInfo(id)?[kCGWindowOwnerPID as String] as? NSNumber)?.int32Value
}

/// Pixels per point of the display under the window's center (2 on Retina); 2 if it is off every display.
func backingScale(_ b: CGRect) -> CGFloat {
    var d: CGDirectDisplayID = 0
    var n: UInt32 = 0
    CGGetDisplaysWithPoint(CGPoint(x: b.midX, y: b.midY), 1, &d, &n)
    guard n > 0, let m = CGDisplayCopyDisplayMode(d), m.width > 0 else { return 2 }
    return CGFloat(m.pixelWidth) / CGFloat(m.width)
}

func listWindowsJSON() -> String {
    let data = (try? JSONSerialization.data(withJSONObject: windowEntries())) ?? Data("[]".utf8)
    return String(decoding: data, as: UTF8.self)
}

/// Every normal (layer 0) window of unblocked apps, as `list` reports them; with `pid`, only that app's
/// on-screen ones (skipped before the per-window lookups, which are the expensive part).
func windowEntries(pid: pid_t? = nil) -> [[String: Any]] {
    let options: CGWindowListOption = pid == nil ? [.optionAll, .excludeDesktopElements] : [.optionOnScreenOnly, .excludeDesktopElements]
    let infos = CGWindowListCopyWindowInfo(options, kCGNullWindowID) as? [[String: Any]] ?? []
    let blocked = Set(Prefs.blocked)
    var apps: [pid_t: NSRunningApplication?] = [:] // one lookup per process, not per window
    func app(_ pid: pid_t) -> NSRunningApplication? {
        if let a = apps[pid] { return a }
        let a = NSRunningApplication(processIdentifier: pid)
        apps[pid] = a
        return a
    }
    let wins: [[String: Any]] = infos.compactMap { w in
        let owner = (w[kCGWindowOwnerPID as String] as? NSNumber)?.int32Value ?? 0
        guard pid == nil || owner == pid, (w[kCGWindowLayer as String] as? Int) == 0,
              let bd = w[kCGWindowBounds as String],
              let b = CGRect(dictionaryRepresentation: bd as! CFDictionary),
              b.width > 1, b.height > 1, !blocked.contains(app(owner)?.bundleIdentifier ?? "") else { return nil }
        return [
            "id": w[kCGWindowNumber as String] ?? 0,
            "pid": w[kCGWindowOwnerPID as String] ?? 0,
            "app": w[kCGWindowOwnerName as String] ?? "",
            "title": w[kCGWindowName as String] ?? "",
            "x": b.minX, "y": b.minY, "w": b.width, "h": b.height,
            "onscreen": w[kCGWindowIsOnscreen as String] as? Bool ?? false,
            // false for helper processes (AutoFill, save panels, ...) that have windows but no Dock icon
            "regular": app(owner)?.activationPolicy == .regular,
            "scale": backingScale(b),
        ]
    }
    return wins
}
