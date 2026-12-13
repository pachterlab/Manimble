import AppKit
import AVFoundation
import UniformTypeIdentifiers

/// A pause of a video on a slide: the video holds at `time` until the next click, with `text` on screen.
struct VideoPause: Decodable {
    var time: Double
    var text: String
}

struct VideoInfo: Decodable {
    var path: String?
    var duration: Double?
    var sound: Bool?                 // whether its sound plays; nil: the file has none
    var pauses: [VideoPause]?        // nil: its parts are written in a way only the source can change
}

/// The video's length as a bar with its pauses marked: click or drag to go to a time, click a mark to go to that pause.
final class VideoTimeline: NSView {
    var duration = 1.0 { didSet { needsDisplay = true } }
    var time = 0.0 { didSet { needsDisplay = true } }
    var marks: [Double] = [] { didSet { needsDisplay = true } }
    var onSeek: ((Double) -> Void)?
    private let inset: CGFloat = 8

    override var intrinsicContentSize: NSSize { NSSize(width: NSView.noIntrinsicMetric, height: 26) }
    override func acceptsFirstMouse(for event: NSEvent?) -> Bool { true }

    private func x(_ t: Double) -> CGFloat { inset + (bounds.width - 2 * inset) * CGFloat(min(max(t / max(duration, 0.001), 0), 1)) }

    override func draw(_ dirtyRect: NSRect) {
        let mid = bounds.midY
        func bar(_ from: CGFloat, _ to: CGFloat, _ color: NSColor) {
            color.setFill()
            NSBezierPath(roundedRect: NSRect(x: from, y: mid - 2, width: max(to - from, 0), height: 4), xRadius: 2, yRadius: 2).fill()
        }
        bar(inset, bounds.width - inset, .quaternaryLabelColor)
        bar(inset, x(time), .controlAccentColor)
        NSColor.systemOrange.setFill()
        for m in marks { NSBezierPath(roundedRect: NSRect(x: x(m) - 2, y: mid - 9, width: 4, height: 18), xRadius: 2, yRadius: 2).fill() }
        let knob = NSBezierPath(ovalIn: NSRect(x: x(time) - 6, y: mid - 6, width: 12, height: 12))
        NSColor.white.setFill(); knob.fill()
        NSColor.separatorColor.setStroke(); knob.stroke()
    }

    private func go(_ e: NSEvent, snap: Bool) {
        let p = convert(e.locationInWindow, from: nil).x
        if snap, let m = marks.min(by: { abs(x($0) - p) < abs(x($1) - p) }), abs(x(m) - p) < 5 { onSeek?(m); return }
        onSeek?(min(max(Double((p - inset) / max(bounds.width - 2 * inset, 1)), 0), 1) * duration)
    }
    override func mouseDown(with e: NSEvent) { go(e, snap: true) }
    override func mouseDragged(with e: NSEvent) { go(e, snap: false) }
}

/// Insert ▸ Video… and Edit Pauses…: watch the video, stop it where the slide should pause, and type the text that
/// comes up there. Playing it here stops at every pause with its text, as the show does.
final class VideoSheet: NSObject, NSTextFieldDelegate {
    struct Choice {
        var pauses: [[String: Any]]
        var aspect: Double
        var sound: Bool?             // nil: the file has none
    }

    private final class Row {
        var id: Int?                     // its place among the pauses the slide already has
        var time: Double
        let field = NSTextField()
        init(id: Int?, time: Double, text: String) { self.id = id; self.time = time; field.stringValue = text }
    }

    let window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 760, height: 680), styleMask: [.titled], backing: .buffered, defer: false)
    private let player: AVPlayer
    private let screen = NSView()
    private let layer: AVPlayerLayer
    private let caption = NSTextField(wrappingLabelWithString: "")
    private let timeline = VideoTimeline()
    private let clock = NSTextField(labelWithString: "0:00.00")
    private let list = NSStackView()
    private let empty = NSTextField(wrappingLabelWithString: "No pauses yet. Play the video or drag along the bar, then click Pause Here "
                                    + "where the slide should wait for a click.")
    private lazy var playButton = button("play.fill", "Play or stop (space)", #selector(togglePlay))
    private let soundBox = NSButton(checkboxWithTitle: "Play its sound", target: nil, action: nil)
    private let hasSound: Bool
    private var rows: [Row] = []
    private var observer: Any?
    private var time = 0.0
    private var duration: Double
    private var aspect: Double
    private let apply: (Choice) -> Void

    static let gap = 0.05                // seconds between two pauses, as in the engine (video.MIN_GAP)

    /// nil when the file has no video macOS can play.
    static func make(url: URL, pauses: [VideoPause], sound: Bool = true, editing: Bool, apply: @escaping (Choice) -> Void) async -> VideoSheet? {
        let asset = AVURLAsset(url: url)
        guard let length = try? await asset.load(.duration), length.seconds.isFinite, length.seconds > 0,
              let track = try? await asset.loadTracks(withMediaType: .video).first,
              let (size, turn) = try? await track.load(.naturalSize, .preferredTransform) else { return nil }
        let shown = size.applying(turn)
        let loud = (try? await asset.loadTracks(withMediaType: .audio).isEmpty) == false
        guard shown.width != 0, shown.height != 0 else { return nil }
        return await MainActor.run {
            VideoSheet(asset: asset, name: url.lastPathComponent, duration: length.seconds, aspect: Double(abs(shown.width / shown.height)),
                       pauses: pauses, hasSound: loud, sound: sound, editing: editing, apply: apply)
        }
    }

    private init(asset: AVAsset, name: String, duration: Double, aspect: Double, pauses: [VideoPause], hasSound: Bool, sound: Bool, editing: Bool,
                 apply: @escaping (Choice) -> Void) {
        player = AVPlayer(playerItem: AVPlayerItem(asset: asset))
        layer = AVPlayerLayer(player: player)
        self.duration = duration; self.aspect = aspect; self.apply = apply; self.hasSound = hasSound
        super.init()
        player.actionAtItemEnd = .pause
        soundBox.state = hasSound && sound ? .on : .off; soundBox.isEnabled = hasSound
        soundBox.toolTip = hasSound ? "Off: the slide plays the video silently" : "This video has no sound"
        soundBox.target = self; soundBox.action = #selector(soundToggled)
        soundToggled()
        window.title = editing ? "Edit video pauses" : "Insert video"

        screen.wantsLayer = true
        screen.layer?.backgroundColor = NSColor.black.cgColor; screen.layer?.cornerRadius = 8; screen.layer?.masksToBounds = true
        layer.videoGravity = .resizeAspect
        layer.autoresizingMask = [.layerWidthSizable, .layerHeightSizable]
        layer.frame = screen.bounds
        screen.layer?.addSublayer(layer)
        caption.font = .systemFont(ofSize: 18, weight: .medium); caption.textColor = .white; caption.alignment = .center
        caption.wantsLayer = true; caption.shadow = { let s = NSShadow(); s.shadowColor = .black; s.shadowBlurRadius = 4; return s }()
        caption.translatesAutoresizingMaskIntoConstraints = false
        screen.addSubview(caption)

        timeline.duration = duration
        timeline.onSeek = { [weak self] t in self?.player.pause(); self?.go(to: t) }
        clock.font = .monospacedDigitSystemFont(ofSize: 12, weight: .regular); clock.textColor = .secondaryLabelColor
        playButton.keyEquivalent = " "
        let add = NSButton(title: "Pause Here", target: self, action: #selector(addPause))
        add.image = NSImage(systemSymbolName: "plus", accessibilityDescription: nil); add.imagePosition = .imageLeading
        add.toolTip = "The slide waits for a click at the time shown, and text can come up there"
        let controls = NSStackView(views: [playButton, button("backward.frame.fill", "Back a little", #selector(stepBack)),
                                           button("forward.frame.fill", "Forward a little", #selector(stepForward)), clock, NSView(), soundBox, add])
        controls.spacing = 8

        list.orientation = .vertical; list.alignment = .leading; list.spacing = 6
        list.edgeInsets = NSEdgeInsets(top: 8, left: 8, bottom: 8, right: 8)
        list.translatesAutoresizingMaskIntoConstraints = false
        let doc = FlippedView(); doc.translatesAutoresizingMaskIntoConstraints = false
        doc.addSubview(list)
        let scroll = NSScrollView(); scroll.documentView = doc; scroll.hasVerticalScroller = true; scroll.borderType = .bezelBorder
        scroll.drawsBackground = false
        empty.textColor = .secondaryLabelColor; empty.font = .systemFont(ofSize: 12)

        let cancel = NSButton(title: "Cancel", target: self, action: #selector(cancelPressed)); cancel.keyEquivalent = "\u{1b}"
        let ok = NSButton(title: editing ? "Apply" : "Insert", target: self, action: #selector(applyPressed))
        ok.keyEquivalent = "\r"; ok.keyEquivalentModifierMask = .command; ok.toolTip = "⌘↩"
        ok.bezelColor = .controlAccentColor
        let hint = NSTextField(labelWithString: "\(name)  ·  each pause is a build of the slide")
        hint.font = .systemFont(ofSize: 11); hint.textColor = .secondaryLabelColor; hint.lineBreakMode = .byTruncatingMiddle
        hint.setContentCompressionResistancePriority(.defaultLow, for: .horizontal)
        let foot = NSStackView(views: [hint, NSView(), cancel, ok]); foot.spacing = 8

        let views: [NSView] = [screen, timeline, controls, scroll, foot]
        let stack = NSStackView(views: views)
        stack.orientation = .vertical; stack.alignment = .leading; stack.spacing = 10
        stack.translatesAutoresizingMaskIntoConstraints = false
        let content = NSView(); window.contentView = content
        content.addSubview(stack)
        NSLayoutConstraint.activate([
            content.widthAnchor.constraint(equalToConstant: 760), content.heightAnchor.constraint(equalToConstant: 680),
            stack.leadingAnchor.constraint(equalTo: content.leadingAnchor, constant: 18), stack.trailingAnchor.constraint(equalTo: content.trailingAnchor, constant: -18),
            stack.topAnchor.constraint(equalTo: content.topAnchor, constant: 18), stack.bottomAnchor.constraint(equalTo: content.bottomAnchor, constant: -16),
            screen.heightAnchor.constraint(equalToConstant: 400), scroll.heightAnchor.constraint(greaterThanOrEqualToConstant: 110),
            caption.leadingAnchor.constraint(equalTo: screen.leadingAnchor, constant: 24), caption.trailingAnchor.constraint(equalTo: screen.trailingAnchor, constant: -24),
            caption.bottomAnchor.constraint(equalTo: screen.bottomAnchor, constant: -16),
            list.leadingAnchor.constraint(equalTo: doc.leadingAnchor), list.trailingAnchor.constraint(equalTo: doc.trailingAnchor),
            list.topAnchor.constraint(equalTo: doc.topAnchor), list.bottomAnchor.constraint(equalTo: doc.bottomAnchor),
            doc.leadingAnchor.constraint(equalTo: scroll.contentView.leadingAnchor), doc.topAnchor.constraint(equalTo: scroll.contentView.topAnchor),
            doc.widthAnchor.constraint(equalTo: scroll.contentView.widthAnchor),
        ] + views.map { $0.widthAnchor.constraint(equalTo: stack.widthAnchor) })

        rows = pauses.enumerated().map { Row(id: $0.offset, time: $0.element.time, text: $0.element.text) }
        layoutRows()
        observer = player.addPeriodicTimeObserver(forInterval: CMTime(value: 1, timescale: 60), queue: .main) { [weak self] t in
            self?.tick(t.seconds)
        }
        go(to: 0)
    }

    /// Ends the sheet's hold on the video (the periodic observer keeps the player busy otherwise).
    func close() {
        player.pause()
        if let o = observer { player.removeTimeObserver(o); observer = nil }
    }

    private func button(_ symbol: String, _ tip: String, _ action: Selector) -> NSButton {
        let b = NSButton(image: NSImage(systemSymbolName: symbol, accessibilityDescription: tip) ?? NSImage(), target: self, action: action)
        b.toolTip = tip; b.bezelStyle = .rounded
        return b
    }

    static func label(_ t: Double) -> String {
        let h = Int((t * 100).rounded())
        return String(format: "%d:%02d.%02d", h / 6000, h / 100 % 60, h % 100)
    }

    // MARK: playing

    private var playing: Bool { player.rate != 0 }

    private func tick(_ t: Double) {
        guard t.isFinite else { return }
        if playing {
            // stop at a pause that has just been passed, as the show does
            if let r = rows.first(where: { $0.time > time + 0.001 && $0.time <= t }) { player.pause(); go(to: r.time); return }
            time = t
        }
        refresh()
    }

    private func go(to t: Double) {
        time = min(max(t, 0), duration)
        player.seek(to: CMTime(seconds: time, preferredTimescale: 60_000), toleranceBefore: .zero, toleranceAfter: .zero)
        refresh()
    }

    private func refresh() {
        timeline.time = time
        clock.stringValue = Self.label(time) + " / " + Self.label(duration)
        playButton.image = NSImage(systemSymbolName: playing ? "pause.fill" : "play.fill", accessibilityDescription: "Play or stop")
        caption.stringValue = playing ? "" : rows.first { abs($0.time - time) < 0.02 }?.field.stringValue ?? ""
    }

    @objc func togglePlay() {
        if playing { player.pause(); go(to: player.currentTime().seconds); return }
        if time >= duration - 0.05 { go(to: 0) }
        player.play()
        refresh()
    }
    @objc private func soundToggled() { player.isMuted = soundBox.state != .on }
    @objc private func stepBack() { player.pause(); go(to: time - 0.1) }
    @objc private func stepForward() { player.pause(); go(to: time + 0.1) }

    // MARK: pauses

    private func layoutRows() {
        rows.sort { $0.time < $1.time }
        for v in list.arrangedSubviews { v.removeFromSuperview() }
        if rows.isEmpty { list.addArrangedSubview(empty); empty.widthAnchor.constraint(equalTo: list.widthAnchor, constant: -16).isActive = true }
        for (i, r) in rows.enumerated() {
            let at = NSButton(title: Self.label(r.time), target: self, action: #selector(showPause(_:))); at.toolTip = "Show this pause"
            at.font = .monospacedDigitSystemFont(ofSize: 12, weight: .medium)
            at.widthAnchor.constraint(equalToConstant: 84).isActive = true
            r.field.placeholderString = "Text to show here (optional)"
            r.field.delegate = self
            r.field.cell?.isScrollable = true; r.field.cell?.wraps = false
            r.field.setContentHuggingPriority(.defaultLow, for: .horizontal)
            let move = button("arrow.down.to.line", "Move this pause to the time shown in the player", #selector(movePause(_:)))
            let remove = button("trash", "Remove this pause and its text", #selector(removePause(_:)))
            for b in [at, move, remove] { b.tag = i }
            let row = NSStackView(views: [at, r.field, move, remove]); row.spacing = 8
            list.addArrangedSubview(row)
            row.widthAnchor.constraint(equalTo: list.widthAnchor, constant: -16).isActive = true
        }
        timeline.marks = rows.map(\.time)
        refresh()
    }

    /// Whether a pause can be at `t`: not at the ends of the video, nor on another pause.
    private func free(_ t: Double, except: Row? = nil) -> Bool {
        t >= Self.gap && t <= duration - Self.gap && !rows.contains { $0 !== except && abs($0.time - t) < Self.gap }
    }

    @objc func addPause() {
        player.pause()
        let at = (time * 1000).rounded() / 1000
        if let there = rows.first(where: { abs($0.time - at) < Self.gap }) { window.makeFirstResponder(there.field); return }
        guard free(at) else { NSSound.beep(); return }
        let r = Row(id: nil, time: at, text: "")
        rows.append(r)
        layoutRows()
        go(to: at)
        window.makeFirstResponder(r.field)
        r.field.scrollToVisible(r.field.bounds)
    }
    @objc private func showPause(_ b: NSButton) { player.pause(); go(to: rows[b.tag].time) }
    @objc private func movePause(_ b: NSButton) {
        player.pause()
        let r = rows[b.tag], at = (time * 1000).rounded() / 1000
        guard free(at, except: r) else { NSSound.beep(); return }
        r.time = at
        layoutRows()
        // moved past another pause the slide has: to the engine it is a new one, and the old one goes
        let ids = rows.compactMap(\.id)
        if ids != ids.sorted() { r.id = nil }
    }
    @objc private func removePause(_ b: NSButton) { rows.remove(at: b.tag); layoutRows() }

    func controlTextDidBeginEditing(_ n: Notification) {
        guard let f = n.object as? NSTextField, let r = rows.first(where: { $0.field === f }) else { return }
        player.pause(); go(to: r.time)                   // the caption shows on its frame as it is typed
    }
    func controlTextDidChange(_ n: Notification) { refresh() }

    @objc private func cancelPressed() { window.sheetParent?.endSheet(window, returnCode: .cancel) }
    @objc func applyPressed() {
        window.makeFirstResponder(nil)                   // text still being typed counts
        let choice = Choice(pauses: rows.map { r in
            var p: [String: Any] = ["time": r.time, "text": r.field.stringValue]
            if let i = r.id { p["id"] = i }
            return p
        }, aspect: aspect, sound: hasSound ? soundBox.state == .on : nil)
        window.sheetParent?.endSheet(window, returnCode: .OK)
        apply(choice)
    }

    /// For the headless test: a pause at `t` saying `text`, made as the buttons make it.
    func testPause(at t: Double, _ text: String) {
        go(to: t); addPause()
        rows.first { abs($0.time - t) < 0.01 }?.field.stringValue = text
        refresh()
    }
    /// Plays from the start: whether the picture is up, and where it stops by itself.
    @MainActor func testPlay() async -> String {
        go(to: 0); togglePlay()
        for _ in 0..<60 { try? await Task.sleep(nanoseconds: 100_000_000); if !playing { break } }
        return String(format: "picture %@, stopped at %.2f, caption “%@”", layer.isReadyForDisplay ? "ready" : "not ready",
                      player.currentTime().seconds, caption.stringValue)
    }
    var testState: String { rows.map { "\($0.id.map(String.init) ?? "new")@\($0.time) \($0.field.stringValue)" }.joined(separator: " | ") }
}

extension MainController {
    @objc func insertVideoPressed() {
        guard sceneName != nil, workspace != nil else { return }
        let p = NSOpenPanel()
        p.allowedContentTypes = [.movie]
        p.message = "Choose a video to insert"
        guard p.runModal() == .OK, let u = p.url else { return }
        Task { @MainActor in await self.openVideoSheet(u) }
    }

    /// The sheet for a new video; Insert copies the file into the deck folder and writes it into the slide.
    func openVideoSheet(_ u: URL) async {
        guard let sheet = await VideoSheet.make(url: u, pauses: [], editing: false, apply: { [weak self] c in self?.insertVideo(u, c) }) else {
            alert("This video can’t be opened", "macOS can’t play \(u.lastPathComponent). Convert it to an MP4 (H.264) or MOV file first.")
            return
        }
        present(sheet)
    }

    private func present(_ sheet: VideoSheet) {
        videoSheet = sheet
        window.beginSheet(sheet.window) { [weak self] _ in sheet.close(); self?.videoSheet = nil }
    }

    func insertVideo(_ u: URL, _ choice: VideoSheet.Choice) {
        guard let ws = workspace, let name = sceneName else { return }
        submit { [weak self] in
            guard let self = self, let ctx = self.submitContext, ctx.scene == name else { return }
            self.busyText = "Adding the video…"; self.busy += 1
            defer { self.busy -= 1; self.busyText = "Rendering…" }
            let fm = FileManager.default
            var dest = ws.work.appendingPathComponent(u.lastPathComponent), n = 1
            while fm.fileExists(atPath: dest.path) {
                dest = ws.work.appendingPathComponent(u.deletingPathExtension().lastPathComponent + "_\(n)." + u.pathExtension); n += 1
            }
            let to = dest
            do { try await Task.detached { try FileManager.default.copyItem(at: u, to: to) }.value }
            catch { self.alert("Could not copy the video", "\(error.localizedDescription)"); return }
            let r = try? await self.engine.call("insert_video", ["scene": name, "stop": ctx.stop, "file": to.lastPathComponent,
                                                                 "aspect": choice.aspect, "pauses": choice.pauses, "sound": choice.sound ?? true], as: SlideResult.self)
            guard let res = r, res.ok == true else {
                try? fm.removeItem(at: to)
                self.toast(r?.error ?? "could not insert the video", error: true); return
            }
            await self.showVideoEdit(res, name)
            let oid = self.scene?.objects?.compactMap { k, o in o.kind == "video" && o.value == to.lastPathComponent ? Int(k) : nil }.max()
            if self.sceneName == name, let oid = oid { self.selection = oid }
            self.toast("Inserted the video — ⌘Z to undo")
        }
    }

    private func showVideoEdit(_ res: SlideResult, _ name: String) async {
        lastChanged = res.changed
        if sceneName == name, let s = res.stop { stopIndex = s }
        await loadScene(name, keepStop: true)
        await reloadState()
        refreshBuildRows()
    }

    @objc func editVideoPausesPressed() { if let s = selection { editVideoPauses(s) } }

    func editVideoPauses(_ oid: Int) {
        guard let v = scene?.objects?[String(oid)]?.video, let path = v.path, let name = sceneName, player == nil, videoSheet == nil else { return }
        guard let pauses = v.pauses else {
            toast("This video’s parts are written by hand: change its play_to() calls in the source", error: true); return
        }
        Task { @MainActor in
            let sheet = await VideoSheet.make(url: URL(fileURLWithPath: path), pauses: pauses, sound: v.sound ?? true, editing: true) { [weak self] c in
                guard let self = self, self.sceneName == name else { return }
                self.submit { [weak self] in
                    guard let self = self else { return }
                    self.busy += 1
                    defer { self.busy -= 1 }
                    var req: [String: Any] = ["scene": name, "oid": oid, "stop": 0, "pauses": c.pauses]
                    if let s = c.sound { req["sound"] = s }
                    if let ctx = self.submitContext, ctx.scene == name {
                        req["stop"] = ctx.stop
                        if let seen = ctx.seen { req["seen"] = seen }
                    }
                    let r = try? await self.engine.call("video_pauses", req, as: SlideResult.self)
                    guard let res = r, res.ok == true else { self.toast(r?.error ?? "could not change the pauses", error: true); return }
                    if res.message == "no change" { return }
                    await self.showVideoEdit(res, name)
                    self.toast("Changed the video — ⌘Z to undo")
                }
            }
            guard let sheet = sheet else { toast("macOS can’t play this video, so its pauses can only be changed in the source", error: true); return }
            present(sheet)
        }
    }

    /// The inspector's rows for a video.
    func videoRows(_ o: ObjInfo, _ width: (NSView) -> Void) -> [NSView] {
        let file = NSTextField(labelWithString: o.value + (o.video?.duration.map { "  ·  " + VideoSheet.label($0) } ?? ""))
        file.lineBreakMode = .byTruncatingMiddle; width(file)
        let edit = NSButton(title: "Edit Pauses…", target: self, action: #selector(editVideoPausesPressed))
        edit.isEnabled = o.video?.pauses != nil
        let n = o.video?.pauses?.count
        let note = NSTextField(wrappingLabelWithString: n.map { $0 == 0 ? "Plays through without pausing." : "Pauses \($0) time\($0 == 1 ? "" : "s"); each pause is a build." }
                               ?? "Its parts are written by hand; change its play_to() calls in the source.")
        if let s = o.video?.sound { note.stringValue += s ? " Its sound plays." : " Its sound is off." } else { note.stringValue += " It has no sound." }
        note.textColor = .secondaryLabelColor; note.font = Theme.font(11); width(note)
        return [label("File"), file, edit, note]
    }

    /// MANIMBLE_TEST_VIDEO=<video file>: insert it through the sheet with two pauses, then change the pauses; video.log
    /// and video-*.png in MANIMBLE_TEST_OUT.
    func videoTest() {
        let env = ProcessInfo.processInfo.environment, out = env["MANIMBLE_TEST_OUT"] ?? NSTemporaryDirectory()
        var lines: [String] = []
        func log(_ s: String) { lines.append(s); try? lines.joined(separator: "\n").write(toFile: out + "/video.log", atomically: true, encoding: .utf8) }
        func wait(_ s: Double) async { try? await Task.sleep(nanoseconds: UInt64(s * 1e9)) }
        func shot(_ n: String, _ v: NSView?) {
            guard let v = v, let rep = v.bitmapImageRepForCachingDisplay(in: v.bounds) else { return }
            v.cacheDisplay(in: v.bounds, to: rep)
            try? rep.representation(using: .png, properties: [:])?.write(to: URL(fileURLWithPath: out + "/video-\(n).png"))
        }
        func state() -> String {
            let v = scene?.objects?.first { $0.value.kind == "video" }
            return "builds \(scene?.stops?.count ?? 0), at \(stopIndex), selection \(selection.map(String.init) ?? "nil"), video \(v?.key ?? "none"): "
                + (v?.value.video?.pauses?.map { "\($0.time) \($0.text)" }.joined(separator: " | ") ?? "-") + ", sound \(v?.value.video?.sound.map(String.init) ?? "none")"
        }
        Task { @MainActor in
            await wait(1)
            await openVideoSheet(URL(fileURLWithPath: env["MANIMBLE_TEST_VIDEO"]!))
            guard let s = videoSheet else { log("no sheet"); log("done"); return }
            s.testPause(at: 2, "First point"); s.testPause(at: 4, "")
            await wait(1)
            log("sheet: \(s.testState)"); shot("insert", s.window.contentView)
            log("played: \(await s.testPlay())")
            if env["MANIMBLE_TEST_HOLD"] != nil { await wait(8) }
            s.applyPressed()
            await queueTail?.value
            await wait(1)
            log("inserted: \(state())"); shot("inserted", window.contentView)
            editVideoPausesPressed()
            for _ in 0..<20 where videoSheet == nil { await wait(0.25) }
            guard let e = videoSheet else { log("no edit sheet"); log("done"); return }
            e.testPause(at: 3, "Between")
            log("edit sheet: \(e.testState)"); shot("edit", e.window.contentView)
            e.applyPressed()
            await queueTail?.value
            await wait(1)
            log("changed: \(state())")
            presentFromBeginning()                       // the show, with the clips' sound (muted here)
            for _ in 0..<240 where animatedPlayer?.livePlayer?.currentItem == nil { await wait(0.5) }
            if let p = animatedPlayer, let live = p.livePlayer, let item = live.currentItem {
                log("show: muted \(live.isMuted)"); live.isMuted = true
                let tracks = (try? await item.asset.loadTracks(withMediaType: .audio))?.count ?? -1
                log("sound tracks \(tracks)")
                for i in 0..<4 {
                    p.livePlayer?.isMuted = true
                    for _ in 0..<100 where !p.isSettled { await wait(0.1) }
                    log(p.debugState)
                    if i < 3 { p.next(); await wait(0.5) }
                }
                p.exit()
            } else { log("no show") }
            log("done")
        }
    }
}
