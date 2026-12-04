import AppKit

/// The clipboard as it travels between the Mac and Linux: `items` maps MIME types to base64 data, `files` holds
/// copied files' names and base64 contents.
enum Clipboard {
    /// What each MIME type is on the Mac pasteboard.
    static let types: [(mime: String, type: NSPasteboard.PasteboardType)] = [
        ("text/plain;charset=utf-8", .string), ("text/html", .html), ("text/rtf", .rtf), ("image/png", .png),
    ]
    static let maxFileBytes = 64 << 20 // per copy: files beyond it are left out
    private static var fromLinuxCount = -1 // pasteboard changeCount right after Linux content was put on it
    // everything here runs on this queue, not the main thread: reading a copy (up to 64 MB of files, TIFF to PNG)
    // would stall the menu-bar pop-up and window resizes
    private static let queue = DispatchQueue(label: "clipboard")
    // the input connections of shared windows, and one timer for all of them (macOS has no clipboard
    // notification); one connection gets each copy, the Linux clipboard is shared by all its windows
    private static var subscribers: [ObjectIdentifier: Conn] = [:]
    private static var timer: DispatchSourceTimer?
    private static var seenCount = 0

    static func subscribe(_ c: Conn) {
        queue.async {
            if subscribers.isEmpty { // only copies from now on
                seenCount = NSPasteboard.general.changeCount
                let t = DispatchSource.makeTimerSource(queue: queue)
                t.schedule(deadline: .now() + 0.25, repeating: 0.25)
                t.setEventHandler(handler: check)
                t.resume()
                timer = t
            }
            subscribers[ObjectIdentifier(c)] = c
        }
    }

    static func unsubscribe(_ c: Conn) {
        queue.async {
            subscribers[ObjectIdentifier(c)] = nil
            if subscribers.isEmpty { timer?.cancel(); timer = nil }
        }
    }

    private static func check() {
        guard let c = subscribers.values.first, let event = read(since: &seenCount) else { return }
        DispatchQueue.global().async { // sending up to 64 MB to a slow network must not hold up the next check
            if let d = try? JSONSerialization.data(withJSONObject: event) { c.write(d + Data("\n".utf8)) }
        }
    }

    /// The Mac clipboard as a `clipboard` event if it changed since `count`, or nil if not, if Linux put it
    /// there, or if a password manager marked it concealed or transient (nspasteboard.org convention).
    private static func read(since count: inout Int) -> [String: Any]? {
        do {
            let pb = NSPasteboard.general
            guard pb.changeCount != count else { return nil }
            let present = Set((pb.types ?? []).map(\.rawValue))
            // a copy clears the clipboard, then writes: if we look in between (big images take a while), look again
            guard !present.isEmpty else { return nil }
            count = pb.changeCount
            guard count != fromLinuxCount,
                  present.isDisjoint(with: ["org.nspasteboard.ConcealedType", "org.nspasteboard.TransientType"])
            else { return nil }
            var items: [String: String] = [:]
            for (mime, type) in types { if let d = pb.data(forType: type) { items[mime] = d.base64EncodedString() } }
            if items["image/png"] == nil, let tiff = pb.data(forType: .tiff), // Mac apps often copy images as TIFF only
               let png = NSBitmapImageRep(data: tiff)?.representation(using: .png, properties: [:]) {
                items["image/png"] = png.base64EncodedString()
            }
            var files: [[String: String]] = []
            var total = 0
            let urls = pb.readObjects(forClasses: [NSURL.self], options: [.urlReadingFileURLsOnly: true]) as? [URL] ?? []
            for url in urls { // folders are skipped; sizes are checked before reading, so a huge file is never loaded
                guard let v = try? url.resourceValues(forKeys: [.isRegularFileKey, .fileSizeKey]), v.isRegularFile == true,
                      let size = v.fileSize, total + size <= maxFileBytes, let d = try? Data(contentsOf: url) else { continue }
                total += d.count
                files.append(["name": url.lastPathComponent, "data": d.base64EncodedString()])
            }
            guard !items.isEmpty || !files.isEmpty else { return nil }
            return ["t": "clipboard", "items": items, "files": files]
        }
    }

    /// Puts a `clipboard` message from Linux on the Mac clipboard. Files land in a cache folder that's
    /// replaced on every copy, and go on the clipboard as file URLs, as Finder does.
    static func write(_ m: [String: Any]) {
        let items = m["items"] as? [String: String] ?? [:]
        var urls: [URL] = []
        if let files = m["files"] as? [[String: String]], !files.isEmpty {
            let base = FileManager.default.urls(for: .cachesDirectory, in: .userDomainMask)[0]
                .appendingPathComponent("SharedWindows/clipboard")
            try? FileManager.default.removeItem(at: base)
            let dir = base.appendingPathComponent(UUID().uuidString)
            try? FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
            for f in files {
                let name = ((f["name"] ?? "") as NSString).lastPathComponent // never a path from the other side
                guard !name.isEmpty, name != "..", let d = Data(base64Encoded: f["data"] ?? "") else { continue }
                let url = dir.appendingPathComponent(name)
                if (try? d.write(to: url)) != nil { urls.append(url) }
            }
        }
        queue.sync {
            let pb = NSPasteboard.general
            pb.clearContents()
            if !urls.isEmpty {
                pb.writeObjects(urls as [NSURL])
            } else {
                let item = NSPasteboardItem()
                for (mime, type) in types {
                    if let b = items[mime], let d = Data(base64Encoded: b) { item.setData(d, forType: type) }
                }
                pb.writeObjects([item])
            }
            fromLinuxCount = pb.changeCount // don't send it straight back
        }
    }
}
