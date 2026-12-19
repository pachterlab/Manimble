import AppKit

/// MANIMBLE_TEST_LATER=<slide with several builds>, the deck as argument: a ⇧-drag keeps one axis still and a ⇧-click
/// still selects, the Apply to Later Builds button, retyping a line made by a helper, the navigator's dark-mode
/// pictures, and opening MANIMBLE_TEST_LATER_DECK right after this deck, twice. later.log and shots in MANIMBLE_TEST_OUT.
extension MainController {
    func laterBuildsTest() {
        let env = ProcessInfo.processInfo.environment, dir = (env["MANIMBLE_TEST_OUT"] ?? "/tmp") + "/"
        try? "".write(toFile: dir + "later.log", atomically: true, encoding: .utf8)
        func log(_ s: String) { try? (s + "\n").appendLine(to: dir + "later.log") }
        func save(_ img: CGImage?, _ name: String) {
            if let img = img { try? NSBitmapImageRep(cgImage: img).representation(using: .png, properties: [:])?.write(to: URL(fileURLWithPath: dir + name)) }
        }
        func settle() async {
            try? await Task.sleep(nanoseconds: 300_000_000)
            for _ in 0..<240 where busy > 0 || editsInFlight { try? await Task.sleep(nanoseconds: 250_000_000) }
            try? await Task.sleep(nanoseconds: 700_000_000)
        }
        func mouse(_ type: NSEvent.EventType, _ x: Double, _ y: Double, _ mods: NSEvent.ModifierFlags) -> NSEvent {
            let r = canvas.viewRect(Box(x0: x, y0: y, x1: x, y1: y))
            return NSEvent.mouseEvent(with: type, location: canvas.convert(CGPoint(x: r.midX, y: r.midY), to: nil), modifierFlags: mods,
                                      timestamp: 0, windowNumber: window.windowNumber, context: nil, eventNumber: 0, clickCount: 1, pressure: 1)!
        }
        func drag(_ b: Box, _ dx: Double, _ dy: Double, _ mods: NSEvent.ModifierFlags) {
            canvas.mouseDown(with: mouse(.leftMouseDown, b.cx, b.cy, mods))
            for k in 1...4 where dx != 0 || dy != 0 {
                canvas.mouseDragged(with: mouse(.leftMouseDragged, b.cx + dx * Double(k) / 4, b.cy + dy * Double(k) / 4, mods))
            }
            canvas.mouseUp(with: mouse(.leftMouseUp, b.cx + dx, b.cy + dy, mods))
        }
        func places(_ oid: Int) -> String {
            (scene?.stops ?? []).map { s in s.box(of: oid).map { "\(Int($0.cx.rounded())),\(Int($0.cy.rounded()))" } ?? "-" }.joined(separator: " ")
        }
        Task { @MainActor in
            await selectScene(env["MANIMBLE_TEST_LATER"] ?? "")
            await settle()
            let made = (scene?.objects ?? [:]).filter { $0.value.kind == "text" && $0.value.textMade == true }.keys.compactMap { Int($0) }.sorted()
            guard made.count > 1, let b = canvas.stop?.box(of: made[0]), let b2 = canvas.stop?.box(of: made[1]) else { log("no text made by a helper\ndone"); return }
            let oid = made[0]
            log("places: \(places(oid))")
            drag(b, 0, 0, []); drag(b2, 0, 0, .shift)
            log("shift-click adds: \(canvas.selectedIDs.sorted())")
            drag(b2, 0, 0, .shift)
            log("shift-click removes: \(canvas.selectedIDs.sorted())")
            log("offered before a move: \(canApplyToLaterBuilds) button=\(!canvas.laterButton.isHidden)")
            drag(b, 61, 23, .shift)
            await settle()
            log("shift-drag by 61,23: \(places(oid))")
            log("offered: \(canApplyToLaterBuilds) button=\(!canvas.laterButton.isHidden) at \(canvas.laterButton.frame) menu=\(canvasMenu()?.items.first { $0.title.contains("Later") }?.title ?? "-")")
            canvas.laterButton.performClick(nil)
            await settle()
            log("after Apply to Later Builds: \(places(oid)) button=\(!canvas.laterButton.isHidden) toast=\(toastPill.label.stringValue)")
            let pair = [made[0], made[1]]
            canvas.selectGroup(pair)
            if let now = canvas.stop?.box(of: oid) { drag(now, 0, -40, .option) }
            await settle()
            log("both lines dragged by 0,-40: \(pair.map { places($0).split(separator: " ")[0] }) previews left=\(canvas.overrides.count)")
            canvas.laterButton.performClick(nil)
            await settle()
            log("both applied to later builds: \(places(oid)) toast=\(toastPill.label.stringValue)")
            selection = oid; canvas.selectGroup([oid])
            commitText(oid, "Retyped on the slide", shared: true)
            await settle()
            log("retyped: \(scene?.objects?[String(oid)]?.value ?? "-") toast=\(toastPill.label.stringValue)")
            log("source: \(scene?.source?.text.split(separator: "\n").filter { $0.contains("Retyped") || $0.contains("manimble build") }.joined(separator: "\n        ") ?? "-")")

            let mode = DarkMode.mode
            DarkMode.mode = .dark
            if let t = state?.scenes.first?.thumb { save(DarkMode.cgImage(path: t), "thumb-dark.png") }
            DarkMode.mode = mode

            if let other = env["MANIMBLE_TEST_LATER_DECK"], let first = workspace?.original.path {
                @MainActor func now() -> String { "\(workspace?.projectName ?? "-") slides=\(state?.scenes.count ?? -1) on screen=\(sceneName ?? "-") frame=\(canvas.stop.map { FileManager.default.fileExists(atPath: $0.png) } ?? false)" }
                open(deck: other, confirmed: true); open(deck: first, confirmed: true); open(deck: other, confirmed: true)
                await settle()
                for _ in 0..<40 where openingDeck { try? await Task.sleep(nanoseconds: 250_000_000) }
                await settle()
                log("opened other, first, other: \(now()) rows=\(table.numberOfRows)")
                if let ws = workspace, let f = try? FileManager.default.contentsOfDirectory(atPath: other).first(where: { $0.hasSuffix(".py") && $0 != "common.py" }) {
                    let u = URL(fileURLWithPath: other).appendingPathComponent(f), was = ws.work.path
                    try? ((try? String(contentsOf: u, encoding: .utf8)) ?? "").appending("\n# changed by another program\n").write(to: u, atomically: true, encoding: .utf8)
                    readAgainIfChanged()
                    await settle()
                    log("read again after a change on disk: \(workspace?.work.path != was) \(now())")
                    readAgainIfChanged()
                    log("unchanged is left alone: \(!openingDeck)")
                }
            }
            log("done")
        }
    }
}
