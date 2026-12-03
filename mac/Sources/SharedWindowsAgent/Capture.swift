import ScreenCaptureKit
import VideoToolbox

let startCode = Data([0, 0, 0, 1])

/// VideoToolbox emits AVCC (4-byte big-endian length prefixes); the wire format is Annex B (start codes).
func avccToAnnexB(_ d: Data) -> Data {
    var out = Data(capacity: d.count + 16)
    var i = d.startIndex
    while i + 4 <= d.endIndex {
        let n = d[i..<i + 4].reduce(0) { $0 << 8 | Int($1) }
        i += 4
        guard n > 0, i + n <= d.endIndex else { break }
        out += startCode
        out += d[i..<i + n]
        i += n
    }
    return out
}

func selfTest() {
    let avcc = Data([0, 0, 0, 2, 0x65, 0xAA, 0, 0, 0, 1, 0x41])
    precondition(avccToAnnexB(avcc) == Data([0, 0, 0, 1, 0x65, 0xAA, 0, 0, 0, 1, 0x41]))
    precondition(avccToAnnexB(Data([0, 0, 0, 9, 1])).isEmpty) // truncated NAL is dropped, not over-read
    print("selftest ok")
}

/// Captures one window with ScreenCaptureKit and writes it to `conn` as raw HEVC (H.265) Annex B.
final class WindowStream: NSObject, SCStreamOutput, SCStreamDelegate {
    let windowID: CGWindowID
    let conn: Conn
    private let queue = DispatchQueue(label: "capture")
    private let config = SCStreamConfiguration()
    private var stream: SCStream?
    private var session: VTCompressionSession?
    private var encW = 0, encH = 0
    private var forceKey = true
    var scale: CGFloat = 2
    private var sizeTimer: DispatchSourceTimer?
    private var filter: SCContentFilter?
    private var loggedEncodeError = false
    private var stopped = false
    private var floated = false
    let codec = Prefs.codec // fixed per stream; the client recognises it from the first NAL unit
    private var displayOrigin: CGPoint? // set when capturing a popup as a screen region

    let parentID: CGWindowID? // for popups: only the part over this window is captured

    init(windowID: CGWindowID, parentID: CGWindowID?, conn: Conn) {
        self.windowID = windowID
        self.parentID = parentID
        self.conn = conn
    }

    func start() {
        Task {
            do {
                let content = try await SCShareableContent.excludingDesktopWindows(false, onScreenWindowsOnly: false)
                let filter: SCContentFilter
                let size: CGSize
                var name = "?"
                if (windowLayer(windowID) ?? 0) > 0 {
                    // menus can't be captured as windows (SCK error -3815), but they are always on top,
                    // so capture the patch of screen they cover instead
                    guard let b = popupRect(windowID, over: parentID),
                          let d = content.displays.first(where: { $0.frame.contains(CGPoint(x: b.midX, y: b.midY)) }) else {
                        log("stream \(windowID): popup is on no display"); conn.shutdown(); return
                    }
                    // only the menu's own app: its big shadow margins then show the shared window beneath, which
                    // is exactly what the Linux side draws under the popup, instead of other apps' windows
                    if let app = content.applications.first(where: { $0.processID == windowPID(windowID) }) {
                        // plus the parent's app (our AppMenu belongs to us, not to it); hide both apps' other normal
                        // windows, so the menu's margins show only the parent
                        let apps = [app] + content.applications.filter {
                            $0.processID != app.processID && $0.processID == parentID.flatMap(windowPID)
                        }
                        let pids = Set(apps.map(\.processID))
                        let others = content.windows.filter {
                            pids.contains($0.owningApplication?.processID ?? 0) && $0.windowLayer == 0 && $0.windowID != parentID
                        }
                        filter = SCContentFilter(display: d, including: apps, exceptingWindows: others)
                    } else {
                        filter = SCContentFilter(display: d, excludingWindows: [])
                    }
                    displayOrigin = d.frame.origin
                    config.sourceRect = b.offsetBy(dx: -d.frame.minX, dy: -d.frame.minY)
                    size = b.size
                    name = "popup"
                } else {
                    guard let win = content.windows.first(where: { $0.windowID == windowID }) else {
                        log("stream \(windowID): no such window"); conn.shutdown(); return
                    }
                    floated = defiBeginSharing(windowID)
                    filter = SCContentFilter(desktopIndependentWindow: win)
                    size = win.frame.size
                    name = win.owningApplication?.applicationName ?? "?"
                }
                scale = CGFloat(filter.pointPixelScale)
                (config.width, config.height) = videoSize(size)
                config.minimumFrameInterval = CMTime(value: 1, timescale: CMTimeScale(Prefs.maxFPS))
                config.pixelFormat = kCVPixelFormatType_420YpCbCr8BiPlanarVideoRange
                config.showsCursor = false // the Linux side draws its own cursor
                config.queueDepth = 5
                self.filter = filter
                let s = SCStream(filter: filter, configuration: config, delegate: self)
                try s.addStreamOutput(self, type: .screen, sampleHandlerQueue: queue)
                try await s.startCapture()
                stream = s
                // poll the size on a timer, not per frame: a resized window that then sits still sends no frames,
                // and the stream would keep the old (wrong) dimensions
                let t = DispatchSource.makeTimerSource(queue: queue)
                t.schedule(deadline: .now() + 0.2, repeating: 0.2)
                t.setEventHandler { [weak self] in self?.followWindowSize() }
                t.resume()
                sizeTimer = t
                log("stream \(windowID): started \(config.width)x\(config.height) (\(name))")
                if stopped { stop() }
            } catch {
                log("stream \(windowID): start failed: \(error)"); conn.shutdown()
            }
        }
    }

    func stop() {
        stopped = true
        if floated { floated = false; defiEndSharing(windowID) }
        sizeTimer?.cancel()
        sizeTimer = nil
        stream?.stopCapture { _ in }
        stream = nil
        queue.async { [self] in
            if let s = session { VTCompressionSessionInvalidate(s); session = nil }
        }
        log("stream \(windowID): stopped")
    }

    func stream(_ stream: SCStream, didStopWithError error: Error) {
        log("stream \(windowID): stopped with error \(error)") // e.g. the window closed
        conn.shutdown()
    }

    func stream(_ stream: SCStream, didOutputSampleBuffer sb: CMSampleBuffer, of type: SCStreamOutputType) {
        guard type == .screen, sb.isValid, !stopped,
              let att = (CMSampleBufferGetSampleAttachmentsArray(sb, createIfNecessary: false) as? [[SCStreamFrameInfo: Any]])?.first,
              let raw = att[.status] as? Int, SCFrameStatus(rawValue: raw) == .complete,
              let px = CMSampleBufferGetImageBuffer(sb) else { return }

        let w = CVPixelBufferGetWidth(px), h = CVPixelBufferGetHeight(px)
        if session == nil || w != encW || h != encH {
            guard makeEncoder(w, h) else { conn.shutdown(); return }
        }
        let props = forceKey ? [kVTEncodeFrameOptionKey_ForceKeyFrame: true] as CFDictionary : nil
        forceKey = false
        VTCompressionSessionEncodeFrame(session!, imageBuffer: px,
                                        presentationTimeStamp: CMSampleBufferGetPresentationTimeStamp(sb),
                                        duration: .invalid, frameProperties: props, infoFlagsOut: nil) { [weak self] status, _, out in
            guard status == noErr, let out else {
                if status != noErr, let self, !self.loggedEncodeError {
                    self.loggedEncodeError = true
                    log("stream \(self.windowID): encode failed \(status) at \(w)x\(h)")
                }
                return
            }
            self?.emit(out)
        }
    }

    /// Keep capture at native pixel size when the window is resized (from either side), instead of scaling.
    private func followWindowSize() {
        if isBlocked(window: windowID) { conn.shutdown(); return } // blocked while being shared: stop now
        guard let stream, !stopped,
              let b = displayOrigin == nil ? windowBounds(windowID) : popupRect(windowID, over: parentID) else { return }
        let (w, h) = videoSize(b.size)
        let src = displayOrigin.map { b.offsetBy(dx: -$0.x, dy: -$0.y) } // popups: follow them if they move
        guard w != config.width || h != config.height || (src != nil && src != config.sourceRect) else { return }
        log("stream \(windowID): window now \(w)x\(h) px, restarting capture")
        config.width = w; config.height = h
        if let src { config.sourceRect = src }
        // restart instead of updateConfiguration: a reconfigured stream sends nothing until the content changes,
        // so a still window would keep its old size; a fresh capture always delivers a first frame
        stream.stopCapture { _ in }
        guard let filter else { return }
        let s = SCStream(filter: filter, configuration: config, delegate: self)
        do { try s.addStreamOutput(self, type: .screen, sampleHandlerQueue: queue) } catch { log("stream \(windowID): \(error)"); return }
        s.startCapture { [self] err in if let err { log("stream \(windowID): resize restart failed \(err)"); conn.shutdown() } }
        self.stream = s
    }

    private func makeEncoder(_ w: Int, _ h: Int) -> Bool {
        if let s = session { VTCompressionSessionInvalidate(s); session = nil }
        var s: VTCompressionSession?
        // HEVC by default: H.264 tops out near 4096 px, so big Retina windows are scaled down for it (videoSize)
        var st = noErr
        for spec in [[kVTVideoEncoderSpecification_EnableLowLatencyRateControl: true] as CFDictionary, nil] {
            st = VTCompressionSessionCreate(allocator: nil, width: Int32(w), height: Int32(h),
                                            codecType: codec == "h264" ? kCMVideoCodecType_H264 : kCMVideoCodecType_HEVC,
                                            encoderSpecification: spec,
                                            imageBufferAttributes: nil, compressedDataAllocator: nil,
                                            outputCallback: nil, refcon: nil, compressionSessionOut: &s)
            if st == noErr { break }
        }
        guard st == noErr, let s else { log("stream \(windowID): encoder create failed \(st)"); return false }
        VTSessionSetProperty(s, key: kVTCompressionPropertyKey_RealTime, value: kCFBooleanTrue)
        VTSessionSetProperty(s, key: kVTCompressionPropertyKey_AllowFrameReordering, value: kCFBooleanFalse)
        VTSessionSetProperty(s, key: kVTCompressionPropertyKey_ProfileLevel, value: codec == "h264" ? kVTProfileLevel_H264_ConstrainedHigh_AutoLevel : kVTProfileLevel_HEVC_Main_AutoLevel)
        // ~3 bits per pixel per second: a 5K window gets ~33 Mbps so animated content stays sharp; LAN-friendly cap
        let bitrate = min(Prefs.maxMbps * 1_000_000, max(Prefs.minMbps * 1_000_000, w * h * 3))
        VTSessionSetProperty(s, key: kVTCompressionPropertyKey_AverageBitRate, value: bitrate as CFNumber)
        VTSessionSetProperty(s, key: kVTCompressionPropertyKey_MaxKeyFrameIntervalDuration, value: 10 as CFNumber)
        session = s; encW = w; encH = h; forceKey = true
        log("stream \(windowID): encoder \(w)x\(h)")
        return true
    }

    private func emit(_ sb: CMSampleBuffer) {
        guard let block = CMSampleBufferGetDataBuffer(sb) else { return }
        var out = Data()
        let notSync = ((CMSampleBufferGetSampleAttachmentsArray(sb, createIfNecessary: false) as? [[CFString: Any]])?
            .first?[kCMSampleAttachmentKey_NotSync] as? Bool) ?? false
        if !notSync, let fmt = CMSampleBufferGetFormatDescription(sb) {
            // (VPS,) SPS, PPS: resent on every keyframe so a decoder can join at any keyframe
            let parameterSet = codec == "h264" ? CMVideoFormatDescriptionGetH264ParameterSetAtIndex
                                               : CMVideoFormatDescriptionGetHEVCParameterSetAtIndex
            var count = 0
            _ = parameterSet(fmt, 0, nil, nil, &count, nil)
            for i in 0..<count {
                var ptr: UnsafePointer<UInt8>?
                var size = 0
                if parameterSet(fmt, i, &ptr, &size, nil, nil) == noErr, let ptr {
                    out += startCode
                    out.append(ptr, count: size)
                }
            }
        }
        var avcc = Data(count: CMBlockBufferGetDataLength(block))
        let st = avcc.withUnsafeMutableBytes {
            CMBlockBufferCopyDataBytes(block, atOffset: 0, dataLength: $0.count, destination: $0.baseAddress!)
        }
        guard st == noErr else { return }
        out += avccToAnnexB(avcc)
        if !conn.write(out) { conn.shutdown() }
    }
}

private func even(_ v: CGFloat) -> Int { max(2, Int(v.rounded()) & ~1) }

extension WindowStream {
    /// Video size in pixels for a window size in points: native Retina pixels, except that H.264 encoders stop
    /// at 4096 px a side and 36,864 macroblocks a frame (level 5.2), so larger windows are scaled down for it.
    func videoSize(_ points: CGSize) -> (Int, Int) {
        var w = points.width * scale, h = points.height * scale
        guard codec == "h264" else { return (even(w), even(h)) }
        let f = min(1, 4096 / w, 4096 / h)
        w *= f; h *= f
        while (CGFloat(even(w)) / 16).rounded(.up) * (CGFloat(even(h)) / 16).rounded(.up) > 36864 { w *= 0.99; h *= 0.99 }
        return (even(w), even(h))
    }
}
