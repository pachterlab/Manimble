import AppKit
import Metal
import MetalKit
import ImageIO

private let shaderSource = """
#include <metal_stdlib>
using namespace metal;

struct U {
    float4 rect;     // x, y, w, h in frame pixels
    float4 color;    // rgba (solid) / opacity in .a (textured)
    float2 frame;    // frame size in pixels
    float2 pad;
    float4 hole;     // x0, y0, x1, y1 in frame pixels left out of a textured draw (none when empty)
};
struct VOut { float4 pos [[position]]; float2 uv; };

vertex VOut vs(uint vid [[vertex_id]], constant U &u [[buffer(0)]]) {
    const float2 c[6] = { float2(0,0), float2(1,0), float2(0,1), float2(1,0), float2(1,1), float2(0,1) };
    float2 p = c[vid];
    float2 px = u.rect.xy + p * u.rect.zw;
    VOut o;
    o.pos = float4(px.x / u.frame.x * 2.0 - 1.0, 1.0 - px.y / u.frame.y * 2.0, 0.0, 1.0);
    o.uv = p;
    return o;
}

// Geometry from `geo` (x, y, w, h) while rect/color carry shader parameters.
struct U2 {
    float4 rect;
    float4 color;
    float2 frame;
    float2 pad;
    float4 geo;
};
vertex VOut vs_geo(uint vid [[vertex_id]], constant U2 &u [[buffer(0)]]) {
    const float2 c[6] = { float2(0,0), float2(1,0), float2(0,1), float2(1,0), float2(1,1), float2(0,1) };
    float2 p = c[vid];
    float2 px = u.geo.xy + p * u.geo.zw;
    VOut o;
    o.pos = float4(px.x / u.frame.x * 2.0 - 1.0, 1.0 - px.y / u.frame.y * 2.0, 0.0, 1.0);
    o.uv = p;
    return o;
}
fragment float4 fs_gradient2(VOut in [[stage_in]], constant U2 &u [[buffer(0)]]) {
    float3 top = u.color.rgb, bottom = u.rect.xyz;
    float t = clamp(in.uv.y, 0.0, 1.0);
    float2 c = in.uv - 0.5;
    float vignette = 1.0 - u.pad.x * smoothstep(0.15, 0.85, length(c * float2(1.0, 1.15)));
    return float4(mix(top, bottom, t) * vignette, 1.0);
}
fragment float4 fs_disc2(VOut in [[stage_in]], constant U2 &u [[buffer(0)]]) {
    float2 p = (in.uv - 0.5) * 2.0;
    float r = length(p);
    float aa = 0.12;
    float inside = 1.0 - smoothstep(1.0 - aa, 1.0, r);
    float ring = smoothstep(1.0 - u.pad.x - aa, 1.0 - u.pad.x, r);
    float3 rgb = mix(u.color.rgb, u.rect.xyz, ring);
    return float4(rgb * inside, inside);
}
fragment float4 fs_shadow2(VOut in [[stage_in]], constant U2 &u [[buffer(0)]]) {
    float2 p = abs(in.uv - 0.5) * 2.0;
    float2 q = (p - (1.0 - u.pad)) / max(u.pad, float2(1e-3));
    float d = length(max(q, 0.0));
    float a = (1.0 - smoothstep(0.0, 1.0, d));
    return float4(0, 0, 0, a * a * u.color.a);
}

// A thick segment from rect.xy to rect.zw (frame px), thickness in pad.x.
vertex VOut vs_line(uint vid [[vertex_id]], constant U &u [[buffer(0)]]) {
    const float2 c[6] = { float2(0,0), float2(1,0), float2(0,1), float2(1,0), float2(1,1), float2(0,1) };
    float2 p = c[vid];
    float2 a = u.rect.xy, b = u.rect.zw;
    float2 d = normalize(b - a + float2(1e-4, 0));
    float2 n = float2(-d.y, d.x) * (u.pad.x * 0.5);
    float2 px = mix(a, b, p.x) + n * (p.y * 2.0 - 1.0);
    VOut o;
    o.pos = float4(px.x / u.frame.x * 2.0 - 1.0, 1.0 - px.y / u.frame.y * 2.0, 0.0, 1.0);
    o.uv = p;
    return o;
}

// A sprite mapped by an affine transform (an arrow following a moved object before the render lands):
// geo = x, y, w, h of the sprite; rect = (a, b, c, d) and pad = (tx, ty) of x' = a x + c y + tx, y' = b x + d y + ty;
// color = (dark-mode chroma thresholds, 0, opacity).
vertex VOut vs_xform(uint vid [[vertex_id]], constant U2 &u [[buffer(0)]]) {
    const float2 c[6] = { float2(0,0), float2(1,0), float2(0,1), float2(1,0), float2(1,1), float2(0,1) };
    float2 p = c[vid];
    float2 q = u.geo.xy + p * u.geo.zw;
    float2 px = float2(u.rect.x * q.x + u.rect.z * q.y + u.pad.x, u.rect.y * q.x + u.rect.w * q.y + u.pad.y);
    VOut o;
    o.pos = float4(px.x / u.frame.x * 2.0 - 1.0, 1.0 - px.y / u.frame.y * 2.0, 0.0, 1.0);
    o.uv = p;
    return o;
}
fragment float4 fs_tex_x(VOut in [[stage_in]], texture2d<float> t [[texture(0)]], constant U2 &u [[buffer(0)]]) {
    constexpr sampler s(filter::linear, address::clamp_to_edge);
    return t.sample(s, in.uv) * u.color.a;
}
float3 darkmap(float3 c, float2 th);
fragment float4 fs_tex_x_dark(VOut in [[stage_in]], texture2d<float> t [[texture(0)]], constant U2 &u [[buffer(0)]]) {
    constexpr sampler s(filter::linear, address::clamp_to_edge);
    float4 p = t.sample(s, in.uv);
    if (p.a <= 0.0) return float4(0.0);
    return float4(darkmap(p.rgb / p.a, u.color.xy) * p.a, p.a) * u.color.a;
}
fragment float4 fs_tex_x_invert(VOut in [[stage_in]], texture2d<float> t [[texture(0)]], constant U2 &u [[buffer(0)]]) {
    constexpr sampler s(filter::linear, address::clamp_to_edge);
    float4 p = t.sample(s, in.uv);
    return float4(p.a - p.rgb, p.a) * u.color.a;
}

bool in_hole(VOut in, constant U &u) {
    float2 px = u.rect.xy + in.uv * u.rect.zw;
    return u.hole.z > u.hole.x && all(px >= u.hole.xy) && all(px <= u.hole.zw);
}

// Textures hold premultiplied RGBA.
fragment float4 fs_tex(VOut in [[stage_in]], texture2d<float> t [[texture(0)]], constant U &u [[buffer(0)]]) {
    constexpr sampler s(filter::linear, address::clamp_to_edge);
    if (in_hole(in, u)) return float4(0.0);
    return t.sample(s, in.uv) * u.color.a;
}

// Dark mode: lightness of near-neutral colours mirrored, hue kept (see DarkMode.swift; chroma thresholds in u.pad).
float3 darkmap(float3 c, float2 th) {
    float mx = max(c.r, max(c.g, c.b)), mn = min(c.r, min(c.g, c.b));
    float w = 1.0 - smoothstep(th.x, th.y, mx - mn);
    return clamp(c + w * (1.0 - mx - mn), 0.0, 1.0);
}
fragment float4 fs_tex_dark(VOut in [[stage_in]], texture2d<float> t [[texture(0)]], constant U &u [[buffer(0)]]) {
    constexpr sampler s(filter::linear, address::clamp_to_edge);
    float4 p = t.sample(s, in.uv);
    if (p.a <= 0.0 || in_hole(in, u)) return float4(0.0);
    return float4(darkmap(p.rgb / p.a, u.pad) * p.a, p.a) * u.color.a;
}

fragment float4 fs_tex_invert(VOut in [[stage_in]], texture2d<float> t [[texture(0)]], constant U &u [[buffer(0)]]) {
    constexpr sampler s(filter::linear, address::clamp_to_edge);
    float4 p = t.sample(s, in.uv);
    if (in_hole(in, u)) return float4(0.0);
    return float4(p.a - p.rgb, p.a) * u.color.a;          // premultiplied 1 - c
}

fragment float4 fs_solid(VOut in [[stage_in]], constant U &u [[buffer(0)]]) {
    return float4(u.color.rgb * u.color.a, u.color.a);
}

"""

private struct Uniforms {
    var rect: SIMD4<Float>
    var color: SIMD4<Float>
    var frame: SIMD2<Float>
    var pad: SIMD2<Float> = .zero
    var hole: SIMD4<Float> = .zero
}

private struct Uniforms2 {
    var rect: SIMD4<Float>
    var color: SIMD4<Float>
    var frame: SIMD2<Float>
    var pad: SIMD2<Float> = .zero
    var geo: SIMD4<Float>
}

private let accentRGB = SIMD4<Float>(1.0, 0.424, 0.047, 1)

/// A temporary, instant edit shown while the real re-render is still running.
struct Override {
    var dx: Double = 0, dy: Double = 0        // px translation
    var scale: Double = 1                     // about the object's centre
    var sx: Double = 1, sy: Double = 1        // a stretch on top of `scale` (a picture's side handles)
    var replacement: (tex: MTLTexture, w: Double, h: Double)?   // new text/formula raster
    /// Retyped text (no frame): the replacement keeps the ink's left edge, centre or right edge by this alignment,
    /// and its top when `keepTop` (lines added or removed), as the engine places it; nil centres it on the ink.
    var keepEdge: String?
    var keepTop = false
    /// A text box's side being dragged (or just let go): the re-wrapped text's box, and the side that moved. Free
    /// text keeps its top and the opposite edge; text in a frame sits in it (this box) by its alignment.
    var wrapAt: (box: Box, side: String)?
    var kx: Double { scale * sx }             // the horizontal and vertical factors shown
    var ky: Double { scale * sy }
}

enum Handle: Int {
    case nw, ne, sw, se
    case w, e                 // text box sides: set the wrap width, the font size stays; a picture's: stretch it
    case n, s                 // a picture's top and bottom: stretch it
    var isSide: Bool { self == .w || self == .e || self == .n || self == .s }
}

/// Metal-drawn slide canvas: exact frame when idle; backdrop + object sprites while editing.
final class CanvasView: MTKView {
    private var queue: MTLCommandQueue!
    private var texPipe: MTLRenderPipelineState!
    private var darkPipe: MTLRenderPipelineState!
    private var invertPipe: MTLRenderPipelineState!
    private var solidPipe: MTLRenderPipelineState!
    private var linePipe: MTLRenderPipelineState!
    private var xformPipe: MTLRenderPipelineState!, xformDarkPipe: MTLRenderPipelineState!, xformInvertPipe: MTLRenderPipelineState!
    private var gradPipe: MTLRenderPipelineState!
    private var shadowPipe: MTLRenderPipelineState!
    private var discPipe: MTLRenderPipelineState!
    private var cache: [String: MTLTexture] = [:]
    /// Sharp tiles of the zoomed-in view and the request for them (ZoomTiles.swift).
    var hires: HiresSet? { didSet { setNeedsDisplay(bounds) } }
    var onWantHires: ((HiresWant) -> Void)?
    var hiresTimer: Timer?
    var hiresAsked: HiresWant?
    var hiresInFlight = false
    var hiresQueued = false
    private var cacheOrder: [String] = []
    private let loader: MTKTextureLoader

    // content
    var frameSize = CGSize(width: 1280, height: 720) { didSet { onGeometryChange?() } }
    /// A move/resize shown before its verifying render: the exact frame is stale, so the backdrop and sprites are composited.
    var optimistic = false { didSet { if optimistic != oldValue { needsDisplay2() } } }
    var stop: StopInfo? { didSet { if let e = inline, e.placeholder == nil, stop?.box(of: e.oid) == nil { finishTextEdit(commit: true) }; needsDisplay2(); onGeometryChange?() } }
    var sceneObjects: [String: ObjInfo] = [:]
    var selection: Int? { didSet {
        if let e = inline, selection != (e.placeholder == nil ? e.oid : nil) { finishTextEdit(commit: true) }
        if !keepOthers && selection != oldValue { others = [] }      // a plain new selection stands alone
        needsDisplay2(); onGeometryChange?()
    } }
    /// Objects selected along with `selection` (a marquee drag or shift-click); they move, nudge and delete together.
    var others: Set<Int> = [] { didSet { if others != oldValue { needsDisplay2() } } }
    private var keepOthers = false
    /// Every selected object, the primary one (inspector, handles) first.
    var selectedIDs: [Int] { (selection.map { [$0] } ?? []) + others.filter { $0 != selection }.sorted() }
    /// The slide was rendered again and objects came or went above others, so their ids changed: everything held
    /// by id follows its object. `to` gives the new id, nil for an object that is gone.
    func renumber(selection sel: Int?, _ to: (Int) -> Int?) {
        if var e = inline, e.placeholder == nil, let n = to(e.oid) { e.oid = n; inline = e }
        others = Set(others.compactMap(to))
        overrides = Dictionary(overrides.compactMap { k, v in to(k).map { ($0, v) } }, uniquingKeysWith: { a, _ in a })
        lineOverrides = Dictionary(lineOverrides.compactMap { k, v in to(k).map { ($0, v) } }, uniquingKeysWith: { a, _ in a })
        keepOthers = true; selection = sel; keepOthers = false
    }
    /// Select several objects at once: the first is the primary, the rest become `others`.
    func selectGroup(_ ids: [Int]) {
        guard let first = ids.first else { others = []; if selection != nil { selection = nil; onSelect?(nil) }; return }
        others = Set(ids.dropFirst()).subtracting([first])
        keepOthers = true; selection = first; keepOthers = false
        onSelect?(first)
    }
    /// The objects of this build a box fully encloses (all of them without one), as in PowerPoint; a parent's own
    /// parts (a table's labels, which have no sprite of their own) come along with the parent rather than being
    /// selected twice.
    func objects(within m: Box? = nil) -> [Int] {
        guard let stop = stop else { return [] }
        var z: [Int: Int] = [:]
        for sp in stop.sprites { z[sp.oid] = sp.z }
        var inside: [(oid: Int, box: Box)] = []
        for v in stop.visible {
            let oid = Int(v[0])
            guard let b = rawBox(oid) else { continue }
            if let m = m, !(b.x0 >= m.x0 && b.x1 <= m.x1 && b.y0 >= m.y0 && b.y1 <= m.y1) { continue }
            inside.append((oid, b))
        }
        return inside.filter { i in
            z[i.oid] != nil || !inside.contains { $0.oid != i.oid && $0.box.x0 <= i.box.x0 && $0.box.x1 >= i.box.x1 && $0.box.y0 <= i.box.y0 && $0.box.y1 >= i.box.y1 }
        }.map { $0.oid }
    }
    /// Select All: every object in the build on screen.
    func selectAllObjects() { selectGroup(objects()) }
    /// The object and the others of its group shown in this build (just the object when it is not grouped).
    func groupMates(_ oid: Int) -> [Int] {
        guard let g = sceneObjects[String(oid)]?.group, let stop = stop else { return [oid] }
        return [oid] + stop.visible.map { Int($0[0]) }.filter { $0 != oid && sceneObjects[String($0)]?.group == g }
    }
    /// Select an object together with its group.
    func selectWithGroup(_ oid: Int) {
        let mates = groupMates(oid)
        if mates.count > 1 { selectGroup(mates) } else { selection = oid; onSelect?(oid) }
    }
    /// The slide's empty layout boxes, drawn dashed with their "Click to add …" prompt (never part of the render).
    var placeholders: [Placeholder] = [] { didSet { needsDisplay2() } }
    var onPlaceholder: ((Placeholder) -> Void)?
    /// Backspace in an empty layout box: remove the box (its line).
    var onPlaceholderDelete: ((Int) -> Void)?
    var hover: Int?
    /// Search matches on the slide shown (Find.swift), drawn as highlighter marks; evaluated at draw time.
    var findMarks: (() -> [FindMark])?
    func findMarksChanged() { needsDisplay2() }
    var overrides: [Int: Override] = [:] { didSet { needsDisplay2(); onGeometryChange?() } }
    var showObjects = false { didSet { needsDisplay2() } }
    /// Dark mode / inverted colours (nothing is written): the slide is composited from backdrop + sprites, each colour-mapped.
    var colorView = ColorView.normal { didSet { needsDisplay2() } }
    var darkImages = false { didSet { needsDisplay2() } }
    /// Live endpoint edits of lines/arrows: oid -> (sx, sy, ex, ey) in frame px.
    var lineOverrides: [Int: [Double]] = [:] { didSet { needsDisplay2() } }
    /// A just-inserted element shown at once, before the real render arrives.
    var ghost: (tex: MTLTexture, cx: Double, cy: Double, w: Double, h: Double)? { didSet { needsDisplay2() } }
    var onEndpoints: ((Int, [Double], [String: Any]) -> Void)?
    private var dragEnd: Int?           // 0 = start, 1 = end
    /// A line end dropped on an object's corner, edge midpoint or centre (as PowerPoint's connection points): the
    /// source reads that point (`rect.get_right()`), so the end stays on the object when it moves.
    struct LineAnchor { var oid: Int; var at: String; var x: Double; var y: Double }
    private var anchorHost: Int? { didSet { if anchorHost != oldValue { needsDisplay2() } } }
    private var snapAnchor: LineAnchor? { didSet { needsDisplay2() } }
    private var drawAnchors: [LineAnchor?] = [nil, nil]
    private var dragAnchor: LineAnchor?
    /// Frame pixels per manim unit (grid spacing); set from the scene.
    var unitPx: Double = 90 { didSet { needsDisplay2(); onGeometryChange?() } }
    var showGrid = false { didSet { needsDisplay2() } }
    /// Snap a dragged object's edges and centre to other objects, the slide and the grid.
    var snapEnabled = true
    private var guides: [(vertical: Bool, pos: Double)] = [] { didSet { needsDisplay2() } }
    /// Guides the user added (frame px); draggable, removed by dragging off the slide, and snap targets.
    var userGuides: [(vertical: Bool, pos: Double)] = [] { didSet { needsDisplay2(); onGeometryChange?() } }
    var onGuidesChange: (() -> Void)?
    private var dragGuide: Int?
    /// Drawing mode: "line", "arrow", "darrow", "rectangle" or "ellipse"; drag on the slide to create one.
    var drawTool: String? { didSet { if drawTool == nil { anchorHost = nil; snapAnchor = nil }; needsDisplay2(); onDrawToolChange?() } }
    var onDraw: ((String, Double, Double, Double, Double, [String: Any]) -> Void)?
    var onDrawToolChange: (() -> Void)?
    static let lineTools: Set<String> = ["line", "arrow", "darrow"]
    private var drawStart: CGPoint?
    private var drawBand: (Double, Double, Double, Double)? { didSet { needsDisplay2() } }
    /// Pen tool (`drawTool == "pen"`): freehand strokes, each becoming a smooth VMobject in the source.
    var penColor = NSColor(hex: "#FF3B30") { didSet { needsDisplay2() } }
    var penWidth: Double = 6                        // manim stroke_width
    var onPen: (([CGPoint]) -> Void)?
    /// A BioCartoon icon dropped on the slide (pasteboard data, frame px); returns whether it was taken.
    var onIconDrop: ((Data, CGPoint) -> Bool)?
    /// Whether a drag carries pictures the slide can take (image files, a browser's image); and the drop itself.
    var canDropPictures: ((NSPasteboard) -> Bool)?
    var onPictureDrop: ((NSPasteboard, CGPoint) -> Bool)?
    private var penPoints: [CGPoint] = [] { didSet { needsDisplay2() } }
    /// Strokes handed to the engine whose render has not arrived yet (drawn so they never flicker away).
    var pendingStrokes: [[CGPoint]] = [] { didSet { needsDisplay2() } }

    // callbacks
    var onSelect: ((Int?) -> Void)?
    var onMove: ((Int, Double, Double) -> Void)?
    /// Tab / ⇧Tab: select the next (+1) / previous (-1) object; Home / End: the first (true) / last slide.
    var onTab: ((Int) -> Void)?
    var onHomeEnd: ((Bool) -> Void)?
    /// A handle dragged: (object, horizontal and vertical factors, how far its centre moves in frame px). The
    /// factors are equal for a corner; a side handle stretches one dimension.
    var onResize: ((Int, Double, Double, Double, Double) -> Void)?
    /// A text box's side was dragged: its new width (frame px) and the side ("left" / "right") that moved.
    var onWrap: ((Int, Double, String) -> Void)?
    /// A text box's side is being dragged: its box right now (frame px) and the side that moves, to preview the
    /// text re-wrapped to it; nil when the drag ended without a change (the preview goes).
    var onWrapPreview: ((Int, Box?, String) -> Void)?
    /// Edit an object; for a double-click, the click's window location (where text editing puts the caret).
    var onEdit: ((Int, CGPoint?) -> Void)?
    var onNudge: ((Int, Double, Double) -> Void)?
    var onDelete: ((Int) -> Void)?
    /// Wraps the per-object edits of a multi-object move or delete so they undo as one step (label, edits).
    var onManyEdits: ((String, () -> Void) -> Void)?
    /// Delete every selected object (Delete key, Edit ▸ Cut) as one undo step.
    func deleteSelection() {
        let all = selectedIDs
        guard !all.isEmpty else { return }
        // highest id first: ids follow creation order, so the rest keep theirs
        together(all.count, "delete \(all.count) objects") { for id in all.sorted(by: >) { onDelete?(id) } }
        others = []
    }

    /// One of `ids` for each call of the slide's code that made them (the lines of one text are made by one): moving
    /// that one moves the others, so a move of them all is sent once.
    func oneEachSite(_ ids: [Int]) -> [Int] {
        var seen = Set<String>()
        return ids.filter { id in sceneObjects[String(id)]?.site.map { seen.insert($0).inserted } ?? true }
    }

    private func together(_ count: Int, _ label: String, _ body: () -> Void) {
        if count > 1, let f = onManyEdits { f(label, body) } else { body() }
    }
    var onZoomChange: (() -> Void)?
    var onContextMenu: (() -> NSMenu?)?
    /// Anything the rulers show changed: slide placement, zoom, pan, selection or guides.
    var onGeometryChange: (() -> Void)?
    /// Pointer position over the canvas in frame px (nil when it leaves), for the rulers' cursor marks.
    var onCursorMove: ((CGPoint?) -> Void)?

    /// Points per frame pixel; nil = fit the slide to the window.
    var zoom: CGFloat? { didSet { if zoom == nil { pan = .zero }; needsDisplay2(); onZoomChange?(); onGeometryChange?() } }
    var pan = CGPoint.zero { didSet { needsDisplay2(); onGeometryChange?() } }

    override func setFrameSize(_ newSize: NSSize) {
        super.setFrameSize(newSize)
        layoutTextEditor()
        feedbackLayer?.relayout()
        scriptLayer?.needsDisplay = true
        onGeometryChange?()
    }

    /// Feedback notes laid over the slide (never part of the render); the host adds it and sets its store.
    private(set) var feedbackLayer: FeedbackLayer?
    /// The Script panel's pointer tracks and preview pointer (ScriptPane.swift adds it).
    weak var scriptLayer: ScriptLayer?
    func attachFeedbackLayer() -> FeedbackLayer {
        if let l = feedbackLayer { return l }
        let l = FeedbackLayer(frame: bounds)
        l.autoresizingMask = [.width, .height]
        l.slideRect = { [weak self] in self?.slideRect ?? .zero }
        l.fallbackResponder = self
        addSubview(l)
        feedbackLayer = l
        return l
    }

    // drag state
    private var dragStart: CGPoint?
    private var dragOID: Int?
    private var dragMoved = false               // the pointer left the place it was pressed at
    private var shiftToggle: Int?               // a selected object shift-clicked: deselected on release unless dragged
    private var dragHandle: Handle?
    private var dragBox: Box?
    /// The text box's outline while a side handle is dragged.
    private var wrapBand: Box? { didSet { needsDisplay2() } }
    private var dragBase = (dx: 0.0, dy: 0.0)   // the object's previewed offset when this drag began (moves still rendering)
    /// The other selected objects moving with the dragged one, with their previewed offsets when the drag began.
    private var dragGroup: [Int: (dx: Double, dy: Double)] = [:]
    /// Rubber-band selection (a drag on empty slide): where it began, its box, and whether shift keeps the old selection.
    private var marqueeStart: CGPoint?
    private var marqueeAdds = false
    private var marquee: Box? { didSet { needsDisplay2() } }
    /// The object being dragged right now, if any.
    var dragging: Int? { dragOID }
    /// Whether the object moves with the current drag (dragged itself or selected along with it).
    func isDragging(_ oid: Int) -> Bool { dragOID == oid || dragGroup[oid] != nil }

    /// A line attached to objects being dragged or resized (`follows`): the map taking its sprite to ends that go
    /// along with them, as the engine maps it once the move lands (an end within reach of an object follows it),
    /// after any map the slide already applies. Nil when none of those objects is previewed.
    func followXform(_ oid: Int, _ stop: StopInfo) -> [Double]? {
        guard let hosts = sceneObjects[String(oid)]?.follows, let ln = stop.lines?[String(oid)], ln.count >= 4 else { return nil }
        let live = hosts.compactMap { h -> (Box, Override)? in
            guard let o = overrides[h], o.replacement == nil, let b = stop.box(of: h) else { return nil }
            return (b, o)
        }
        guard !live.isEmpty else { return nil }
        let reach = 0.6 * unitPx
        let ends = [(ln[0], ln[1]), (ln[2], ln[3])]
        let moved = ends.map { x, y -> (Double, Double) in
            func gap(_ b: Box) -> Double { hypot(max(0, b.x0 - x, x - b.x1), max(0, b.y0 - y, y - b.y1)) }
            guard let (b, o) = live.min(by: { gap($0.0) < gap($1.0) }), gap(b) <= reach else { return (x, y) }
            return (b.cx + (x - b.cx) * o.kx + o.dx, b.cy + (y - b.cy) * o.ky + o.dy)
        }
        // the similarity taking the old segment to the new (rotation, uniform scale, translation)
        let (ax, ay) = ends[0], (bx, by) = ends[1], (cx, cy) = moved[0], (dx, dy) = moved[1]
        let vx = bx - ax, vy = by - ay, wx = dx - cx, wy = dy - cy, n2 = vx * vx + vy * vy
        let a = n2 < 1e-9 ? 1 : (wx * vx + wy * vy) / n2, b = n2 < 1e-9 ? 0 : (wy * vx - wx * vy) / n2
        let s = [a, b, -b, a, cx - (a * ax - b * ay), cy - (b * ax + a * ay)]
        guard let x = stop.xforms?[String(oid)], x.count >= 6 else { return s }
        return [s[0] * x[0] + s[2] * x[1], s[1] * x[0] + s[3] * x[1], s[0] * x[2] + s[2] * x[3], s[1] * x[2] + s[3] * x[3],
                s[0] * x[4] + s[2] * x[5] + s[4], s[1] * x[4] + s[3] * x[5] + s[5]]
    }

    /// A fresh render now shows part of this object's previewed offset: keep previewing only the rest.
    func settle(_ oid: Int, shownDx: Double, shownDy: Double, sized: Bool = false) {
        guard var o = overrides[oid] else { return }
        o.dx -= shownDx; o.dy -= shownDy
        if sized { o.scale = 1; o.sx = 1; o.sy = 1 }      // the render shows the new size; a move may still be due
        overrides[oid] = o
        if dragOID == oid { dragBase = (dragBase.dx - shownDx, dragBase.dy - shownDy) }
        if let base = dragGroup[oid] { dragGroup[oid] = (base.dx - shownDx, base.dy - shownDy) }
    }
    private var tracking: NSTrackingArea?

    /// Text being typed straight onto the slide (its sprite is hidden meanwhile).
    fileprivate struct InlineEdit {
        var oid: Int
        var view: InlineTextView
        var center: CGPoint                  // frame px; the re-render stays centred here
        var fontPx: CGFloat                  // font size in frame px
        var family: String?, bold: Bool, italic: Bool
        var original: String
        var touched: Set<String> = []        // formatting kinds set or cleared on part of the text while typing
        var done: ((String?, @escaping () -> Void) -> Void)?
        var cell: (row: Int, col: Int, area: Box)?   // typing into one cell of a table; the rest of it stays drawn
        var placeholder: Int?                // typing into the layout box on this line (oid is -1)
        var anchor: TextAnchor?              // a layout box or text frame: where the text is pinned
        var align = "left"                   // the lines' alignment (left | center | right)
        var lineSpacing: Double?             // manim line_spacing (0.3 when nil)
        var pinOnLayout = false              // free text: pinned where it first shows, by `align`, so it grows rightwards
    }
    /// Where text is pinned in its box (frame px): `x` is its left edge, centre or right edge by `align`; `y` its
    /// top (`top`) or vertical centre.
    struct TextAnchor { var x: Double; var y: Double; var top: Bool; var align: String }
    fileprivate var inline: InlineEdit?
    /// The formatting the last text edit changed, by kind (CanvasView.charKinds): the characters that have it, or
    /// nil when it changed none; read in `beginTextEdit`'s `done`.
    private(set) var committedStyles: [String: [CharRun]]?
    /// The colour the text being typed is drawn in, where none of its own is set.
    private var editorTextColor = NSColor.white
    /// While typing on the slide: the formatting of the selection changed (to update the format bar's toggles).
    var onInlineSelectionStyle: ((Set<String>) -> Void)?
    private var colorCache: [String: NSColor] = [:]
    private var promptCache: [String: MTLTexture] = [:]
    /// The object whose text is being edited on the slide, if any.
    var editingText: Int? { inline?.placeholder == nil ? inline?.oid : nil }
    /// While typing on the slide: characters typed become superscript (true) / subscript (false) ones.
    var textScriptMode: Bool? {
        get { inline?.view.scriptMode }
        set { inline?.view.scriptMode = newValue }
    }
    /// Convert the characters selected in the slide's text editor; false when nothing is selected.
    func scriptSelection(superscript: Bool) -> Bool {
        guard let tv = inline?.view, tv.isEditable else { return false }
        let r = tv.selectedRange()
        guard r.length > 0, let out = TextTransform.script((tv.string as NSString).substring(with: r), superscript: superscript) else { return false }
        tv.scriptMode = nil
        tv.insertText(out, replacementRange: r)
        tv.setSelectedRange(NSRange(location: r.location, length: (out as NSString).length))
        return true
    }
    /// The table cell being typed into, if any.
    var editingCell: (oid: Int, row: Int, col: Int)? { inline.flatMap { e in e.cell.map { (e.oid, $0.row, $0.col) } } }
    fileprivate var textEditorChanged: ((String) -> Void)?

    override var acceptsFirstResponder: Bool { true }

    init() {
        let dev = MTLCreateSystemDefaultDevice()!
        loader = MTKTextureLoader(device: dev)
        super.init(frame: .zero, device: dev)
        colorPixelFormat = .bgra8Unorm
        clearColor = MTLClearColor(red: 0.105, green: 0.108, blue: 0.12, alpha: 1)
        enableSetNeedsDisplay = true
        isPaused = true
        framebufferOnly = true
        (layer as? CAMetalLayer)?.colorspace = CGColorSpace(name: CGColorSpace.sRGB)
        queue = dev.makeCommandQueue()
        buildPipelines(dev)
    }
    required init(coder: NSCoder) { fatalError() }

    private func needsDisplay2() { layoutTextEditor(); feedbackLayer?.relayout(); scriptLayer?.needsDisplay = true; layoutCornerButton(); layoutLaterButton(); setNeedsDisplay(bounds) }

    /// A button under an object that was moved in this build alone while later builds still have it at its old
    /// place (`offersLater`): carries the move on into them.
    var offersLater: ((Int) -> Bool)?
    var onApplyLater: (() -> Void)?
    private(set) lazy var laterButton: NSButton = {
        let b = NSButton(title: "", target: self, action: #selector(laterPressed))
        b.attributedTitle = NSAttributedString(string: "Apply to Later Builds", attributes: [
            .font: NSFont.systemFont(ofSize: 11, weight: .semibold), .foregroundColor: NSColor.white])
        b.isBordered = false
        b.wantsLayer = true; b.layer?.cornerRadius = 11
        b.layer?.backgroundColor = NSColor(srgbRed: 1.0, green: 0.424, blue: 0.047, alpha: 0.92).cgColor
        b.toolTip = "Later builds still have this object at its old place: move it there too (⌃⌘A)"
        b.isHidden = true
        addSubview(b)
        return b
    }()
    @objc private func laterPressed() { onApplyLater?() }
    private func layoutLaterButton() {
        guard inline == nil, drawTool == nil, dragOID == nil, marqueeStart == nil,
              let s = selectedIDs.first(where: { offersLater?($0) == true }), overrides[s] == nil, let b = currentBox(s) else {
            if !laterButton.isHidden { laterButton.isHidden = true }
            return
        }
        let r = viewRect(b), w = laterButton.intrinsicContentSize.width + 20, h: CGFloat = 22
        let below = r.minY - h - 12
        let x = min(max(r.midX - w / 2, 6), max(6, bounds.width - w - 6))
        laterButton.frame = CGRect(x: x, y: below >= 6 ? below : min(r.maxY + 12, bounds.height - h - 6), width: w, height: h)
        laterButton.isHidden = false
    }

    /// A round button in the top-right corner of the hovered object, for objects the host gives a corner action
    /// (a Python plot's ▶ runs its code again).
    var hasCornerAction: ((Int) -> Bool)?
    var onCornerAction: ((Int) -> Void)?
    /// The Python badge left of the ▶: opens the plot's code (same as a double-click).
    var onCornerEdit: ((Int) -> Void)?
    private var cornerOID: Int?
    private lazy var cornerButton: NSButton = {
        let b = NSButton(image: NSImage(systemSymbolName: "play.fill", accessibilityDescription: "Run again") ?? NSImage(),
                         target: self, action: #selector(cornerPressed))
        b.isBordered = false; b.imagePosition = .imageOnly; b.contentTintColor = .white
        b.symbolConfiguration = NSImage.SymbolConfiguration(pointSize: 11, weight: .bold)
        b.wantsLayer = true; b.layer?.cornerRadius = 13
        b.layer?.backgroundColor = NSColor(srgbRed: 1.0, green: 0.424, blue: 0.047, alpha: 0.92).cgColor
        b.toolTip = "Run the plot's code again and show what it draws now"
        b.isHidden = true
        addSubview(b)
        return b
    }()
    @objc private func cornerPressed() { if let o = cornerOID { onCornerAction?(o) } }
    private lazy var pythonButton: NSButton = {
        let b = NSButton(title: "", target: self, action: #selector(pythonPressed))
        b.image = CanvasView.pythonGlyph()
        b.isBordered = false; b.imagePosition = .imageOnly
        b.wantsLayer = true; b.layer?.cornerRadius = 13
        b.layer?.backgroundColor = NSColor(srgbRed: 1.0, green: 0.424, blue: 0.047, alpha: 0.92).cgColor
        b.toolTip = "Open the plot's Python code"
        b.isHidden = true
        addSubview(b)
        return b
    }()
    @objc private func pythonPressed() { if let o = cornerOID { onCornerEdit?(o) } }
    /// A small white "py" mark (SF Symbols has no Python logo).
    private static func pythonGlyph() -> NSImage {
        let img = NSImage(size: NSSize(width: 16, height: 16), flipped: false) { r in
            let a: [NSAttributedString.Key: Any] = [.font: NSFont.systemFont(ofSize: 11, weight: .heavy), .foregroundColor: NSColor.white]
            let t = NSAttributedString(string: "py", attributes: a), z = t.size()
            t.draw(at: NSPoint(x: (r.width - z.width) / 2, y: (r.height - z.height) / 2))
            return true
        }
        return img
    }
    private func layoutCornerButton() {
        guard let h = hover, inline == nil, drawTool == nil, hasCornerAction?(h) == true, let b = currentBox(h) else {
            if cornerOID != nil { cornerOID = nil; cornerButton.isHidden = true; pythonButton.isHidden = true }
            return
        }
        let r = viewRect(b), side: CGFloat = 26
        cornerOID = h
        cornerButton.frame = CGRect(x: r.maxX - side - 6, y: r.maxY - side - 6, width: side, height: side)
        cornerButton.isHidden = r.width < side + 12 || r.height < side + 12
        pythonButton.frame = cornerButton.frame.offsetBy(dx: -side - 6, dy: 0)
        pythonButton.isHidden = r.width < 2 * side + 18 || r.height < side + 12
    }

    /// A frame-pixel box (y down) in view coordinates.
    func viewRect(_ b: Box) -> CGRect {
        let r = slideRect, kx = r.width / frameSize.width, ky = r.height / frameSize.height
        return CGRect(x: r.minX + CGFloat(b.x0) * kx, y: r.maxY - CGFloat(b.y1) * ky, width: CGFloat(b.w) * kx, height: CGFloat(b.h) * ky)
    }
    override func viewDidChangeEffectiveAppearance() { super.viewDidChangeEffectiveAppearance(); needsDisplay2() }

    private func buildPipelines(_ dev: MTLDevice) {
        let lib = try! dev.makeLibrary(source: shaderSource, options: nil)
        func make(_ frag: String, vertex: String = "vs") -> MTLRenderPipelineState {
            let d = MTLRenderPipelineDescriptor()
            d.vertexFunction = lib.makeFunction(name: vertex)
            d.fragmentFunction = lib.makeFunction(name: frag)
            let a = d.colorAttachments[0]!
            a.pixelFormat = colorPixelFormat
            a.isBlendingEnabled = true
            a.rgbBlendOperation = .add; a.alphaBlendOperation = .add
            a.sourceRGBBlendFactor = .one; a.sourceAlphaBlendFactor = .one
            a.destinationRGBBlendFactor = .oneMinusSourceAlpha; a.destinationAlphaBlendFactor = .oneMinusSourceAlpha
            return try! dev.makeRenderPipelineState(descriptor: d)
        }
        texPipe = make("fs_tex")
        darkPipe = make("fs_tex_dark")
        invertPipe = make("fs_tex_invert")
        solidPipe = make("fs_solid")
        linePipe = make("fs_solid", vertex: "vs_line")
        xformPipe = make("fs_tex_x", vertex: "vs_xform")
        xformDarkPipe = make("fs_tex_x_dark", vertex: "vs_xform")
        xformInvertPipe = make("fs_tex_x_invert", vertex: "vs_xform")
        gradPipe = make("fs_gradient2", vertex: "vs_geo")
        shadowPipe = make("fs_shadow2", vertex: "vs_geo")
        discPipe = make("fs_disc2", vertex: "vs_geo")
    }

    // MARK: textures

    /// Decode a PNG/JPEG into a premultiplied RGBA8 Metal texture (cached).
    /// Sprites are named by their pixel content (`sp_<hash>.png`), so one that a new render wrote again under a new
    /// folder is the same texture; frames (`stopN.png`, `bgN.png`) are known by their path.
    static func textureKey(_ path: String) -> String {
        let name = (path as NSString).lastPathComponent
        return name.hasPrefix("sp_") ? name : path
    }

    func texture(path: String) -> MTLTexture? {
        let key = CanvasView.textureKey(path)
        if let t = cache[key] { return t }
        guard let t = makeTexture(path: path) else { return nil }
        cache[key] = t
        cacheOrder.append(key)
        if cacheOrder.count > 160 {            // bound memory: drop oldest
            for old in cacheOrder.prefix(40) { cache.removeValue(forKey: old) }
            cacheOrder.removeFirst(40)
        }
        return t
    }

    /// Decode a PNG/JPEG into a premultiplied RGBA8 Metal texture (not cached).
    func makeTexture(path: String) -> MTLTexture? {
        guard let src = CGImageSourceCreateWithURL(URL(fileURLWithPath: path) as CFURL, nil),
              let img = CGImageSourceCreateImageAtIndex(src, 0, nil) else { return textureFailed(path, "the image could not be read") }
        let w = img.width, h = img.height
        let d = MTLTextureDescriptor.texture2DDescriptor(pixelFormat: .rgba8Unorm, width: w, height: h, mipmapped: false)
        d.usage = .shaderRead
        // written by the CPU: shared memory on Apple silicon, managed (a copy on each side) on a separate graphics card
        d.storageMode = device!.hasUnifiedMemory ? .shared : .managed
        guard let t = device!.makeTexture(descriptor: d) else { return textureFailed(path, "no texture of \(w)×\(h)") }
        // the context draws into the buffer only while it is pinned (a pointer from `&bytes` lasts for one call)
        var bytes = [UInt8](repeating: 0, count: w * h * 4)
        let drawn = bytes.withUnsafeMutableBytes { buf -> Bool in
            guard let ctx = CGContext(data: buf.baseAddress, width: w, height: h, bitsPerComponent: 8, bytesPerRow: w * 4,
                                      space: CGColorSpace(name: CGColorSpace.sRGB)!,
                                      bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue) else { return false }
            ctx.draw(img, in: CGRect(x: 0, y: 0, width: w, height: h))
            t.replace(region: MTLRegionMake2D(0, 0, w, h), mipmapLevel: 0, withBytes: buf.baseAddress!, bytesPerRow: w * 4)
            return true
        }
        guard drawn else { return textureFailed(path, "the image could not be decoded") }
        return t
    }

    /// Pictures that could not become textures, each logged once: the canvas shows nothing for them.
    private var failedTextures = Set<String>()
    private func textureFailed(_ path: String, _ why: String) -> MTLTexture? {
        if failedTextures.insert(path).inserted { Engine.note("canvas: no texture for \(path): \(why) (GPU \(device?.name ?? "none"))") }
        return nil
    }

    /// The pixels of an offscreen render once `cb` has drawn it: a managed texture (a separate graphics card) is
    /// copied back to the CPU first, or its bytes would be stale.
    private func readBack(_ tex: MTLTexture, _ cb: MTLCommandBuffer) -> CGImage? {
        if tex.storageMode == .managed, let blit = cb.makeBlitCommandEncoder() {
            blit.synchronize(resource: tex)
            blit.endEncoding()
        }
        cb.commit(); cb.waitUntilCompleted()
        let w = tex.width, h = tex.height
        var bytes = [UInt8](repeating: 0, count: w * h * 4)
        return bytes.withUnsafeMutableBytes { buf -> CGImage? in
            tex.getBytes(buf.baseAddress!, bytesPerRow: w * 4, from: MTLRegionMake2D(0, 0, w, h), mipmapLevel: 0)
            let info = CGBitmapInfo.byteOrder32Little.rawValue | CGImageAlphaInfo.premultipliedFirst.rawValue
            return CGContext(data: buf.baseAddress, width: w, height: h, bitsPerComponent: 8, bytesPerRow: w * 4,
                             space: CGColorSpace(name: CGColorSpace.sRGB)!, bitmapInfo: info)?.makeImage()
        }
    }

    /// A new render of the slide: its frames change; content-hashed sprites that come back are reused.
    func dropTextures() {
        for k in cacheOrder where !k.hasPrefix("sp_") { cache.removeValue(forKey: k) }
        cacheOrder.removeAll { !$0.hasPrefix("sp_") }
        hires = nil; hiresAsked = nil
    }

    // MARK: geometry

    private var fitRect: CGRect {
        let m: CGFloat = 24
        let avail = bounds.insetBy(dx: m, dy: m)
        let ar = frameSize.width / frameSize.height
        var w = avail.width, h = w / ar
        if h > avail.height { h = avail.height; w = h * ar }
        return CGRect(x: avail.midX - w / 2, y: avail.midY - h / 2, width: w, height: h)
    }

    /// Scale that makes the slide fit the window (points per frame pixel).
    var fitScale: CGFloat { fitRect.width / frameSize.width }
    var effectiveScale: CGFloat { zoom ?? fitScale }

    /// Slide rectangle inside the view, in points.
    var slideRect: CGRect {
        guard let z = zoom else { return fitRect }
        let w = frameSize.width * z, h = frameSize.height * z
        return CGRect(x: bounds.midX - w / 2 + pan.x, y: bounds.midY - h / 2 + pan.y, width: w, height: h)
    }

    func zoomBy(_ factor: CGFloat) {
        zoom = min(8, max(0.1, effectiveScale * factor))
    }

    override func scrollWheel(with event: NSEvent) {
        guard zoom != nil else { return }
        pan = CGPoint(x: pan.x + event.scrollingDeltaX, y: pan.y - event.scrollingDeltaY)
    }

    override func magnify(with event: NSEvent) { zoomBy(1 + event.magnification) }
    private var pxPerPoint: Double { Double(frameSize.width / slideRect.width) }

    private func framePoint(_ ev: NSEvent) -> CGPoint { framePoint(window: ev.locationInWindow) }

    /// Frame-pixel coordinates (y down) of a point given in window coordinates.
    func framePoint(window wp: CGPoint) -> CGPoint {
        let p = convert(wp, from: nil)
        let r = slideRect
        return CGPoint(x: (p.x - r.minX) * frameSize.width / r.width,
                       y: (r.maxY - p.y) * frameSize.height / r.height)     // flipped: y down
    }

    /// The selected object's box as shown right now (live drag included), in frame px.
    var selectedBox: Box? {
        guard let s = selection else { return nil }
        if let e = lineEnds(s) { return Box(x0: min(e[0], e[2]), y0: min(e[1], e[3]), x1: max(e[0], e[2]), y1: max(e[1], e[3])) }
        return currentBox(s)
    }

    // MARK: guides dragged in from the rulers

    /// Start dragging a brand-new guide (it begins off the slide, under the pointer on the ruler).
    func beginGuideDrag(vertical: Bool, pos: Double) {
        userGuides.append((vertical: vertical, pos: pos))
        dragGuide = userGuides.count - 1
    }
    /// Start dragging an existing guide by its ruler marker.
    func continueGuideDrag(index: Int) {
        guard userGuides.indices.contains(index) else { return }
        dragGuide = index; needsDisplay2()
    }
    func updateGuideDrag(pos: Double) {
        guard let i = dragGuide, userGuides.indices.contains(i) else { return }
        userGuides[i].pos = pos
    }
    /// Drop the dragged guide: gone if it ended off the slide, otherwise kept and saved.
    func endGuideDrag() {
        guard let i = dragGuide else { return }
        dragGuide = nil
        if userGuides.indices.contains(i) {
            let g = userGuides[i], limit = g.vertical ? Double(frameSize.width) : Double(frameSize.height)
            if g.pos < 0 || g.pos > limit { userGuides.remove(at: i) }          // dragged off the slide: gone
        }
        needsDisplay2()
        onGuidesChange?()
    }

    /// Current endpoints of a line object (live edit if any).
    func lineEnds(_ oid: Int) -> [Double]? {
        if let o = lineOverrides[oid] { return o }
        if let l = stop?.lines?[String(oid)], l.count >= 4 { return Array(l[0..<4]) }
        return nil
    }

    /// The points a line end can attach to on an object: corners, edge midpoints and centre of its box (named as
    /// the engine writes them); a circle's or ellipse's corners sit on the curve at 45°.
    func anchorPoints(_ oid: Int) -> [(at: String, x: Double, y: Double)] {
        guard let b = rawBox(oid) else { return [] }
        var c: (Double, Double) = (b.x0, b.x1)
        var r: (Double, Double) = (b.y0, b.y1)
        if ["Circle", "Ellipse", "Dot"].contains(sceneObjects[String(oid)]?.value ?? "") {
            let k = (1 - 0.5.squareRoot()) / 2
            c = (b.x0 + k * b.w, b.x1 - k * b.w); r = (b.y0 + k * b.h, b.y1 - k * b.h)
        }
        return [("UL", c.0, r.0), ("UP", b.cx, b.y0), ("UR", c.1, r.0), ("LEFT", b.x0, b.cy), ("ORIGIN", b.cx, b.cy),
                ("RIGHT", b.x1, b.cy), ("DL", c.0, r.1), ("DOWN", b.cx, b.y1), ("DR", c.1, r.1)]
    }

    /// The object whose attach points show near `p` (the smallest one the point is on or close to) and the
    /// point the end snaps to, if one is within reach. Lines are not attached to; `excluding` is the line being drawn.
    private func lineAnchor(near p: CGPoint, excluding: Int? = nil) -> (host: Int?, anchor: LineAnchor?) {
        guard let stop = stop else { return (nil, nil) }
        let px = Double(p.x), py = Double(p.y), reach = 10 * pxPerPoint
        var host: (oid: Int, area: Double)?
        var best: (a: LineAnchor, d: Double)?
        for v in stop.visible {
            let oid = Int(v[0])
            guard oid != excluding, let o = sceneObjects[String(oid)], o.kind != "line", let b = rawBox(oid),
                  px >= b.x0 - 3 * reach, px <= b.x1 + 3 * reach, py >= b.y0 - 3 * reach, py <= b.y1 + 3 * reach else { continue }
            if host == nil || b.w * b.h < host!.area { host = (oid, b.w * b.h) }
            for a in anchorPoints(oid) {
                let d = hypot(a.x - px, a.y - py)
                if d <= reach && (best == nil || d < best!.d) { best = (LineAnchor(oid: oid, at: a.at, x: a.x, y: a.y), d) }
            }
        }
        return (best?.a.oid ?? host?.oid, best?.a)
    }

    /// Request fields for attached ends ({"startAnchor": {"oid", "at"}, ...}).
    private static func anchorFields(_ ends: [LineAnchor?]) -> [String: Any] {
        var f: [String: Any] = [:]
        for (i, a) in ends.enumerated() { if let a = a { f[i == 0 ? "startAnchor" : "endAnchor"] = ["oid": a.oid, "at": a.at] } }
        return f
    }

    static let framePad = 0.1                  // the text's inset from its frame's edges (manim units)

    /// The text frame of a text object that has one, as shown right now (a drag or scale preview included).
    private func frameBox(_ oid: Int) -> Box? {
        guard let f = sceneObjects[String(oid)]?.frameBox else { return nil }
        guard let o = overrides[oid] else { return f }
        if let wa = o.wrapAt { return Box(x0: wa.box.x0, y0: f.y0, x1: wa.box.x1, y1: f.y1) }   // re-wrapped: its new width
        let w = f.w * o.kx, h = f.h * o.ky
        return Box(x0: f.cx + o.dx - w / 2, y0: f.cy + o.dy - h / 2, x1: f.cx + o.dx + w / 2, y1: f.cy + o.dy + h / 2)
    }

    /// Where a replacement raster of a text goes: pinned in its frame by its alignment, else centred on the ink.
    private func replacementBox(_ oid: Int, _ o: Override, ink b: Box, _ rep: (tex: MTLTexture, w: Double, h: Double)) -> Box {
        let w = rep.w * o.scale, h = rep.h * o.scale
        if let wa = o.wrapAt, frameBox(oid) == nil {     // re-wrapped free text: the top and the far edge stay
            let x0 = wa.side == "left" ? wa.box.x1 - w : wa.box.x0
            return Box(x0: x0, y0: b.y0 + o.dy, x1: x0 + w, y1: b.y0 + o.dy + h)
        }
        if let f = frameBox(oid) {
            let fmt = sceneObjects[String(oid)]?.format, pad = CanvasView.framePad * unitPx
            let x0 = fmt?.align == "center" ? f.cx - w / 2 : fmt?.align == "right" ? f.x1 - pad - w : f.x0 + pad
            let y0 = fmt?.valign == "mid" ? f.cy - h / 2 : f.y0 + pad
            return Box(x0: x0, y0: y0, x1: x0 + w, y1: y0 + h)
        }
        let cx = b.cx + o.dx, cy = b.cy + o.dy
        if let edge = o.keepEdge {
            let x0 = edge == "center" ? cx - w / 2 : edge == "right" ? b.x1 + o.dx - w : b.x0 + o.dx
            let y0 = o.keepTop ? b.y0 + o.dy : cy - h / 2
            return Box(x0: x0, y0: y0, x1: x0 + w, y1: y0 + h)
        }
        return Box(x0: cx - w / 2, y0: cy - h / 2, x1: cx + w / 2, y1: cy + h / 2)
    }

    /// The box an object is selected, hit and handled by: its text frame when it has one, else its ink,
    /// inflated so thin objects (lines) stay easy to hit and see.
    private func currentBox(_ oid: Int) -> Box? {
        guard var b = frameBox(oid) ?? rawBox(oid) else { return nil }
        let minSide = 10 * pxPerPoint
        if b.w < minSide { b.x0 = b.cx - minSide / 2; b.x1 = b.x0 + minSide }
        if b.h < minSide { b.y0 = b.cy - minSide / 2; b.y1 = b.y0 + minSide }
        return b
    }

    private func rawBox(_ oid: Int) -> Box? {
        if let e = inline, e.oid == oid, e.cell == nil { return textEditorBox }
        guard var b = stop?.box(of: oid) else { return nil }
        if let o = overrides[oid] {
            if let rep = o.replacement { return replacementBox(oid, o, ink: b, rep) }
            let w = b.w * o.kx, h = b.h * o.ky
            b = Box(x0: b.cx + o.dx - w / 2, y0: b.cy + o.dy - h / 2, x1: b.cx + o.dx + w / 2, y1: b.cy + o.dy + h / 2)
        }
        return b
    }

    // MARK: drawing

    override func draw(_ dirtyRect: NSRect) {
        guard let drawable = currentDrawable, let pass = currentRenderPassDescriptor,
              let cb = queue.makeCommandBuffer() else { return }
        let enc = cb.makeRenderCommandEncoder(descriptor: pass)!
        encodeFrame(enc, scale: window?.backingScaleFactor ?? 2)
        enc.endEncoding()
        cb.present(drawable)
        cb.commit()
        hiresCheck()
    }

    /// The whole view (backdrop, shadow, slide, selection) rendered offscreen; used by --selftest.
    func snapshotView() -> CGImage? {
        let scale: CGFloat = 2
        let w = Int(bounds.width * scale), h = Int(bounds.height * scale)
        guard w > 0, h > 0 else { return nil }
        let d = MTLTextureDescriptor.texture2DDescriptor(pixelFormat: .bgra8Unorm, width: w, height: h, mipmapped: false)
        d.usage = [.renderTarget, .shaderRead]
        guard let tex = device!.makeTexture(descriptor: d), let cb = queue.makeCommandBuffer() else { return nil }
        let pass = MTLRenderPassDescriptor()
        pass.colorAttachments[0].texture = tex; pass.colorAttachments[0].loadAction = .clear
        pass.colorAttachments[0].clearColor = MTLClearColor(red: 0, green: 0, blue: 0, alpha: 1)
        pass.colorAttachments[0].storeAction = .store
        let enc = cb.makeRenderCommandEncoder(descriptor: pass)!
        encodeFrame(enc, scale: scale)
        enc.endEncoding()
        return readBack(tex, cb)
    }

    private func encodeFrame(_ enc: MTLRenderCommandEncoder, scale: CGFloat) {
        let r = slideRect
        // 1. backdrop: soft gradient + the slide's drop shadow, in view-point coordinates
        enc.setViewport(MTLViewport(originX: 0, originY: 0, width: Double(bounds.width * scale), height: Double(bounds.height * scale), znear: 0, zfar: 1))
        let view = SIMD2<Float>(Float(bounds.width), Float(bounds.height))
        func geo(_ pipe: MTLRenderPipelineState, _ u: Uniforms2) {
            var u = u
            enc.setRenderPipelineState(pipe)
            enc.setVertexBytes(&u, length: MemoryLayout<Uniforms2>.size, index: 0)
            enc.setFragmentBytes(&u, length: MemoryLayout<Uniforms2>.size, index: 0)
            enc.drawPrimitives(type: .triangle, vertexStart: 0, vertexCount: 6)
        }
        // the stage follows the app's light/dark appearance (the slide's own dark mode is separate)
        let lightStage = effectiveAppearance.bestMatch(from: [.aqua, .darkAqua]) != .darkAqua
        geo(gradPipe, lightStage
            ? Uniforms2(rect: SIMD4(0.900, 0.900, 0.912, 0), color: SIMD4(0.955, 0.955, 0.963, 1), frame: view,
                        pad: SIMD2(0.05, 0), geo: SIMD4(0, 0, Float(bounds.width), Float(bounds.height)))
            : Uniforms2(rect: SIMD4(0.085, 0.088, 0.112, 0), color: SIMD4(0.205, 0.210, 0.255, 1), frame: view,
                        pad: SIMD2(0.38, 0), geo: SIMD4(0, 0, Float(bounds.width), Float(bounds.height))))
        let m: CGFloat = 46
        let sw = r.width + 2 * m, sh = r.height + 2 * m
        geo(shadowPipe, Uniforms2(rect: .zero, color: SIMD4(0, 0, 0, lightStage ? 0.16 : 0.62), frame: view,
                                  pad: SIMD2(Float(m / (sw / 2)), Float(m / (sh / 2))),
                                  geo: SIMD4(Float(r.minX - m), Float(bounds.height - r.maxY - m + 14), Float(sw), Float(sh))))
        // hairline around the slide so black slides still read as a card
        do {
            let t: CGFloat = 1.0
            let top = Float(bounds.height - r.maxY)
            for rect in [SIMD4<Float>(Float(r.minX - t), top - Float(t), Float(r.width + 2 * t), Float(t)),
                         SIMD4<Float>(Float(r.minX - t), top + Float(r.height), Float(r.width + 2 * t), Float(t)),
                         SIMD4<Float>(Float(r.minX - t), top, Float(t), Float(r.height)),
                         SIMD4<Float>(Float(r.maxX), top, Float(t), Float(r.height))] {
                var u = Uniforms(rect: rect, color: lightStage ? SIMD4(0, 0, 0, 0.10) : SIMD4(1, 1, 1, 0.16), frame: view)
                enc.setRenderPipelineState(solidPipe)
                enc.setVertexBytes(&u, length: MemoryLayout<Uniforms>.size, index: 0)
                enc.setFragmentBytes(&u, length: MemoryLayout<Uniforms>.size, index: 0)
                enc.drawPrimitives(type: .triangle, vertexStart: 0, vertexCount: 6)
            }
        }
        // 2. the slide itself, clipped to its edges
        enc.setViewport(MTLViewport(originX: Double(r.minX * scale), originY: Double((bounds.height - r.maxY) * scale),
                                    width: Double(r.width * scale), height: Double(r.height * scale), znear: 0, zfar: 1))
        encodeContent(enc, layers: .slide)
        // 3. objects reaching past the slide show on the pasteboard around it (as in PowerPoint; never presented),
        // then the editing overlays, unclipped, over the whole view
        enc.setViewport(MTLViewport(originX: 0, originY: 0, width: Double(bounds.width * scale), height: Double(bounds.height * scale), znear: 0, zfar: 1))
        let k = Double(frameSize.width / r.width)                 // frame px per point
        let whole = SIMD2<Float>(Float(Double(bounds.width) * k), Float(Double(bounds.height) * k))
        let origin = (Double(r.minX) * k, Double(bounds.height - r.maxY) * k)
        if reachesOffSlide {
            let W = Int(bounds.width * scale), H = Int(bounds.height * scale)
            let x0 = max(0, min(W, Int((r.minX * scale).rounded()))), x1 = max(0, min(W, Int((r.maxX * scale).rounded())))
            let y0 = max(0, min(H, Int(((bounds.height - r.maxY) * scale).rounded()))), y1 = max(0, min(H, Int(((bounds.height - r.minY) * scale).rounded())))
            for (x, y, w, h) in [(0, 0, W, y0), (0, y1, W, H - y1), (0, y0, x0, y1 - y0), (x1, y0, W - x1, y1 - y0)] where w > 0 && h > 0 {
                enc.setScissorRect(MTLScissorRect(x: x, y: y, width: w, height: h))
                encodeContent(enc, frame: whole, origin: origin, layers: .objects)
            }
            enc.setScissorRect(MTLScissorRect(x: 0, y: 0, width: W, height: H))
        }
        encodeContent(enc, frame: whole, origin: origin, layers: .overlays)
    }

    /// Whether anything on this stop (as currently dragged) extends past the slide's edges.
    private var reachesOffSlide: Bool {
        guard let stop = stop else { return false }
        let fw = Double(frameSize.width), fh = Double(frameSize.height)
        if let g = ghost, g.cx - g.w / 2 < 0 || g.cy - g.h / 2 < 0 || g.cx + g.w / 2 > fw || g.cy + g.h / 2 > fh { return true }
        for v in stop.visible {
            guard let b = rawBox(Int(v[0])) else { continue }
            if b.x0 < 0 || b.y0 < 0 || b.x1 > fw || b.y1 > fh { return true }
        }
        for p in lineOverrides.values where min(p[0], p[2]) < 0 || min(p[1], p[3]) < 0 || max(p[0], p[2]) > fw || max(p[1], p[3]) > fh { return true }
        for sp in stop.sprites where sp.x < 0 || sp.y < 0 || sp.x + sp.w > fw || sp.y + sp.h > fh { return true }
        return false
    }

    /// Render the current content offscreen at the frame's native size (used by --selftest).
    func snapshot() -> CGImage? {
        let w = Int(frameSize.width), h = Int(frameSize.height)
        let d = MTLTextureDescriptor.texture2DDescriptor(pixelFormat: .bgra8Unorm, width: w, height: h, mipmapped: false)
        d.usage = [.renderTarget, .shaderRead]
        guard let tex = device!.makeTexture(descriptor: d), let cb = queue.makeCommandBuffer() else { return nil }
        let pass = MTLRenderPassDescriptor()
        pass.colorAttachments[0].texture = tex
        pass.colorAttachments[0].loadAction = .clear
        pass.colorAttachments[0].clearColor = MTLClearColor(red: 0, green: 0, blue: 0, alpha: 1)
        pass.colorAttachments[0].storeAction = .store
        let enc = cb.makeRenderCommandEncoder(descriptor: pass)!
        enc.setViewport(MTLViewport(originX: 0, originY: 0, width: Double(w), height: Double(h), znear: 0, zfar: 1))
        encodeContent(enc)
        enc.endEncoding()
        return readBack(tex, cb)
    }

    /// What one encodeContent call draws: the slide itself (backdrop + objects), only the objects (for the
    /// pasteboard around the slide, where off-slide parts show), and/or the editing overlays.
    struct ContentLayers: OptionSet {
        let rawValue: Int
        static let slide = ContentLayers(rawValue: 1), objects = ContentLayers(rawValue: 2), overlays = ContentLayers(rawValue: 4)
    }

    /// Draws the slide's content in frame px. `frame` is the viewport's size and `origin` the slide's top-left
    /// within it (both frame px); the defaults make the viewport exactly the slide.
    private func encodeContent(_ enc: MTLRenderCommandEncoder, frame vf: SIMD2<Float>? = nil, origin: (Double, Double) = (0, 0),
                               layers: ContentLayers = [.slide, .overlays]) {
        let frame = vf ?? SIMD2<Float>(Float(frameSize.width), Float(frameSize.height))
        let ox = origin.0, oy = origin.1
        func shifted(_ p: [Double]) -> SIMD4<Float> { SIMD4(Float(p[0] + ox), Float(p[1] + oy), Float(p[2] + ox), Float(p[3] + oy)) }

        let view = colorView, dark = view != .normal
        func drawTex(_ t: MTLTexture, _ x: Double, _ y: Double, _ w: Double, _ h: Double, alpha: Float = 1, map: Bool = true,
                     hole: Box? = nil) {
            var u = Uniforms(rect: SIMD4(Float(x + ox), Float(y + oy), Float(w), Float(h)), color: SIMD4(1, 1, 1, alpha), frame: frame,
                             pad: SIMD2(DarkMode.lo, DarkMode.hi),
                             hole: hole.map { SIMD4(Float($0.x0 + ox), Float($0.y0 + oy), Float($0.x1 + ox), Float($0.y1 + oy)) } ?? .zero)
            enc.setRenderPipelineState(!dark || !map ? texPipe : view == .invert ? invertPipe : darkPipe)
            enc.setVertexBytes(&u, length: MemoryLayout<Uniforms>.size, index: 0)
            enc.setFragmentBytes(&u, length: MemoryLayout<Uniforms>.size, index: 0)
            enc.setFragmentTexture(t, index: 0)
            enc.drawPrimitives(type: .triangle, vertexStart: 0, vertexCount: 6)
        }
        func drawSolid(_ x: Double, _ y: Double, _ w: Double, _ h: Double, _ c: SIMD4<Float>) {
            var u = Uniforms(rect: SIMD4(Float(x + ox), Float(y + oy), Float(w), Float(h)), color: c, frame: frame)
            enc.setRenderPipelineState(solidPipe)
            enc.setVertexBytes(&u, length: MemoryLayout<Uniforms>.size, index: 0)
            enc.setFragmentBytes(&u, length: MemoryLayout<Uniforms>.size, index: 0)
            enc.drawPrimitives(type: .triangle, vertexStart: 0, vertexCount: 6)
        }

        if let stop = stop, !layers.isDisjoint(with: [.slide, .objects]) {
            // the exact frame has object edges blended into the background, so dark mode maps each layer on its own
            // (inverting is linear, but the same path keeps "leave images alone" working)
            let slide = layers.contains(.slide)
            let sharp = liveHires                 // the zoomed-in view drawn again at the screen's density
            if slide && overrides.isEmpty && lineOverrides.isEmpty && !dark && inline == nil && !optimistic {
                if let t = texture(path: stop.png) { drawTex(t, 0, 0, Double(frameSize.width), Double(frameSize.height)) }
                if let f = sharp?.full { drawTex(f.tex, f.box.x0, f.box.y0, f.box.w, f.box.h) }
            } else {
                if slide, let t = texture(path: stop.bg) { drawTex(t, 0, 0, Double(frameSize.width), Double(frameSize.height)) }
                if slide, let b = sharp?.bg { drawTex(b.tex, b.box.x0, b.box.y0, b.box.w, b.box.h) }
                for sp in stop.sprites {
                    if lineOverrides[sp.oid] != nil || sp.oid == inline?.oid && inline?.cell == nil { continue }
                    let hole = sp.oid == inline?.oid ? inline?.cell?.area : nil
                    let o = overrides[sp.oid]
                    let map = darkImages || !["image", "video"].contains(sceneObjects[String(sp.oid)]?.kind ?? "")
                    if let o = o, let rep = o.replacement, let b = stop.box(of: sp.oid) {
                        let r = replacementBox(sp.oid, o, ink: b, rep)
                        drawTex(rep.tex, r.x0, r.y0, r.w, r.h)
                        continue
                    }
                    guard let t = texture(path: sp.file) else { continue }
                    if o == nil, let xf = followXform(sp.oid, stop) ?? stop.xforms?[String(sp.oid)], xf.count >= 6 {
                        // an arrow attached to an object just moved: its sprite is mapped to the new end points
                        var u = Uniforms2(rect: SIMD4(Float(xf[0]), Float(xf[1]), Float(xf[2]), Float(xf[3])),
                                          color: SIMD4(DarkMode.lo, DarkMode.hi, 0, 1), frame: frame,
                                          pad: SIMD2(Float(xf[4] + ox), Float(xf[5] + oy)),
                                          geo: SIMD4(Float(sp.x), Float(sp.y), Float(sp.w), Float(sp.h)))
                        enc.setRenderPipelineState(!dark || !map ? xformPipe : view == .invert ? xformInvertPipe : xformDarkPipe)
                        enc.setVertexBytes(&u, length: MemoryLayout<Uniforms2>.size, index: 0)
                        enc.setFragmentBytes(&u, length: MemoryLayout<Uniforms2>.size, index: 0)
                        enc.setFragmentTexture(t, index: 0)
                        enc.drawPrimitives(type: .triangle, vertexStart: 0, vertexCount: 6)
                        continue
                    }
                    if let o = o {
                        let b = stop.box(of: sp.oid) ?? Box(x0: sp.x, y0: sp.y, x1: sp.x + sp.w, y1: sp.y + sp.h)
                        let cx = b.cx, cy = b.cy
                        let nx = cx + o.dx + (sp.x - cx) * o.kx, ny = cy + o.dy + (sp.y - cy) * o.ky
                        drawTex(t, nx, ny, sp.w * o.kx, sp.h * o.ky, map: map)
                    } else if hole == nil, let tile = sharp?.sprites[sp.oid] {
                        // the low-res sprite only where the sharp tile (cut to the view) doesn't reach
                        drawTex(t, sp.x, sp.y, sp.w, sp.h, map: map, hole: tile.box)
                        drawTex(tile.tex, tile.box.x0, tile.box.y0, tile.box.w, tile.box.h, map: map)
                    } else {
                        drawTex(t, sp.x, sp.y, sp.w, sp.h, map: map, hole: hole)
                    }
                }
            }
            if let g = ghost { drawTex(g.tex, g.cx - g.w / 2, g.cy - g.h / 2, g.w, g.h) }
            for (oid, p) in lineOverrides {
                let stroke = max(2.0, stop.lines?[String(oid)]?[4] ?? 3)
                var c = NSColor(hex: sceneObjects[String(oid)]?.color ?? "#FFFFFF")
                if dark { c = DarkMode.map(c) }
                var u = Uniforms(rect: shifted(p),
                                 color: SIMD4(Float(c.redComponent), Float(c.greenComponent), Float(c.blueComponent), 1),
                                 frame: frame, pad: SIMD2(Float(stroke), 0))
                enc.setRenderPipelineState(linePipe)
                enc.setVertexBytes(&u, length: MemoryLayout<Uniforms>.size, index: 0)
                enc.setFragmentBytes(&u, length: MemoryLayout<Uniforms>.size, index: 0)
                enc.drawPrimitives(type: .triangle, vertexStart: 0, vertexCount: 6)
            }
        }
        if let stop = stop, layers.contains(.overlays) {
            let th = max(1.0, 1.4 * pxPerPoint)
            func outline(_ b: Box, _ c: SIMD4<Float>, _ t: Double) {
                drawSolid(b.x0, b.y0, b.w, t, c); drawSolid(b.x0, b.y1 - t, b.w, t, c)
                drawSolid(b.x0, b.y0, t, b.h, c); drawSolid(b.x1 - t, b.y0, t, b.h, c)
            }
            func segment(_ p: [Double], _ c: SIMD4<Float>, _ stroke: Double) {
                var u = Uniforms(rect: shifted(p), color: c, frame: frame, pad: SIMD2(Float(stroke), 0))
                enc.setRenderPipelineState(linePipe)
                enc.setVertexBytes(&u, length: MemoryLayout<Uniforms>.size, index: 0)
                enc.setFragmentBytes(&u, length: MemoryLayout<Uniforms>.size, index: 0)
                enc.drawPrimitives(type: .triangle, vertexStart: 0, vertexCount: 6)
            }
            let fw = Double(frameSize.width), fh = Double(frameSize.height)
            if showGrid, unitPx > 4 {
                let t = max(1.0, 0.8 * pxPerPoint)
                let axis = SIMD4<Float>(1.0, 0.424, 0.047, 0.55), minor = SIMD4<Float>(1, 1, 1, 0.13)
                var k = 0.0
                while fw / 2 + k * unitPx <= fw + 0.5 {
                    drawSolid(fw / 2 + k * unitPx - t / 2, 0, t, fh, k == 0 ? axis : minor)
                    if k > 0 { drawSolid(fw / 2 - k * unitPx - t / 2, 0, t, fh, minor) }
                    k += 1
                }
                k = 0
                while fh / 2 + k * unitPx <= fh + 0.5 {
                    drawSolid(0, fh / 2 + k * unitPx - t / 2, fw, t, k == 0 ? axis : minor)
                    if k > 0 { drawSolid(0, fh / 2 - k * unitPx - t / 2, fw, t, minor) }
                    k += 1
                }
            }
            for (i, g) in userGuides.enumerated() {
                let c = SIMD4<Float>(0.25, 0.85, 1.0, i == dragGuide ? 1.0 : 0.8)
                let t = i == dragGuide ? th * 1.5 : th
                if g.vertical { drawSolid(g.pos - t / 2, 0, t, fh, c) } else { drawSolid(0, g.pos - t / 2, fw, t, c) }
            }
            for g in guides {
                let c = SIMD4<Float>(1.0, 0.424, 0.047, 0.95)
                if g.vertical { drawSolid(g.pos - th / 2, 0, th, fh, c) } else { drawSolid(0, g.pos - th / 2, fw, th, c) }
            }
            if drawTool == "pen" || !pendingStrokes.isEmpty {
                var pc = penColor.usingColorSpace(.sRGB) ?? penColor
                if dark { pc = DarkMode.map(pc) }
                let c = SIMD4<Float>(Float(pc.redComponent), Float(pc.greenComponent), Float(pc.blueComponent), 1)
                let stroke = max(1.5, penWidth * 0.01 * unitPx)
                for pts in pendingStrokes + (penPoints.isEmpty ? [] : [penPoints]) {
                    for i in 1..<max(1, pts.count) {
                        segment([Double(pts[i - 1].x), Double(pts[i - 1].y), Double(pts[i].x), Double(pts[i].y)], c, stroke)
                    }
                    for p in pts {           // round the joints
                        var u = Uniforms2(rect: c, color: c, frame: frame, pad: SIMD2(0, 0),
                                          geo: SIMD4(Float(Double(p.x) - stroke / 2 + ox), Float(Double(p.y) - stroke / 2 + oy), Float(stroke), Float(stroke)))
                        enc.setRenderPipelineState(discPipe)
                        enc.setVertexBytes(&u, length: MemoryLayout<Uniforms2>.size, index: 0)
                        enc.setFragmentBytes(&u, length: MemoryLayout<Uniforms2>.size, index: 0)
                        enc.drawPrimitives(type: .triangle, vertexStart: 0, vertexCount: 6)
                    }
                }
            }
            if let d = drawBand, let tool = drawTool, tool != "pen" {
                let c = SIMD4<Float>(1.0, 0.424, 0.047, 1)
                if ["line", "arrow", "darrow"].contains(tool) {
                    segment([d.0, d.1, d.2, d.3], c, max(2.0, 3 * pxPerPoint))
                } else {
                    outline(Box(x0: min(d.0, d.2), y0: min(d.1, d.3), x1: max(d.0, d.2), y1: max(d.1, d.3)), c, th * 1.4)
                }
            }
            if let h = anchorHost {                  // where a line end can attach; the one it snaps to is filled
                for a in anchorPoints(h) {
                    let on = snapAnchor.map { $0.oid == h && $0.at == a.at } ?? false
                    let r = (on ? 5.5 : 3.5) * pxPerPoint
                    var u = Uniforms2(rect: on ? SIMD4(1, 1, 1, 1) : accentRGB, color: on ? accentRGB : SIMD4(1, 1, 1, 1), frame: frame,
                                      pad: SIMD2(0.35, 0), geo: SIMD4(Float(a.x - r + ox), Float(a.y - r + oy), Float(2 * r), Float(2 * r)))
                    enc.setRenderPipelineState(discPipe)
                    enc.setVertexBytes(&u, length: MemoryLayout<Uniforms2>.size, index: 0)
                    enc.setFragmentBytes(&u, length: MemoryLayout<Uniforms2>.size, index: 0)
                    enc.drawPrimitives(type: .triangle, vertexStart: 0, vertexCount: 6)
                }
            }
            for ph in placeholders where ph.line != inline?.placeholder {
                let b = ph.rect
                let light = shownLight(b)
                let grey: Float = light ? 0.55 : 0.6
                let c = SIMD4<Float>(grey, grey, grey, 0.9)
                let dash = 5 * pxPerPoint, gap = 3.5 * pxPerPoint, t = max(1.0, 1.2 * pxPerPoint)
                var x = b.x0
                while x < b.x1 { let l = min(dash, b.x1 - x); drawSolid(x, b.y0, l, t, c); drawSolid(x, b.y1 - t, l, t, c); x += dash + gap }
                var y = b.y0
                while y < b.y1 { let l = min(dash, b.y1 - y); drawSolid(b.x0, y, t, l, c); drawSolid(b.x1 - t, y, t, l, c); y += dash + gap }
                let px = Double(ph.size) / 72 * unitPx
                if let tex = promptTexture(ph.prompt, px: px, light: light) {
                    let w = Double(tex.width) / 2, h = Double(tex.height) / 2
                    let a = placeholderAnchor(ph)
                    drawTex(tex, a.x, a.top ? a.y : a.y - h / 2, w, h, map: false)
                }
            }
            if let w = wrapBand { outline(w, SIMD4(1.0, 0.424, 0.047, 1), th * 1.4) }
            if let g = ghost {
                outline(Box(x0: g.cx - g.w / 2, y0: g.cy - g.h / 2, x1: g.cx + g.w / 2, y1: g.cy + g.h / 2), SIMD4(1.0, 0.424, 0.047, 1), th * 1.6)
            }
            for mark in findMarks?() ?? [] where mark.oid != inline?.oid {
                // the characters of the match when the render has their boxes (and the object is where it rendered),
                // else the whole object
                let exact = overrides[mark.oid] == nil ? mark.glyphs.flatMap { stop.glyphBoxes(mark.oid, $0.0, $0.1) } : nil
                guard let boxes = exact ?? currentBox(mark.oid).map({ [$0] }) else { continue }
                for b in boxes {
                    let pad = exact == nil ? 0 : max(1.0, b.h * 0.12)
                    let p = Box(x0: b.x0 - pad, y0: b.y0 - pad, x1: b.x1 + pad, y1: b.y1 + pad)
                    drawSolid(p.x0, p.y0, p.w, p.h, mark.current ? SIMD4(1, 0.62, 0.04, 0.42) : SIMD4(1, 0.84, 0.1, 0.3))
                    if mark.current { outline(p, SIMD4(0.96, 0.5, 0, 0.95), th) }
                }
            }
            if showObjects {
                for v in stop.visible {
                    let oid = Int(v[0])
                    if oid == selection || others.contains(oid) { continue }
                    if let b = currentBox(oid) { outline(b, SIMD4(1.0, 0.424, 0.047, oid == hover ? 0.95 : 0.35), oid == hover ? th * 1.4 : th * 0.7) }
                }
            } else if let h = hover, let b = currentBox(h) {
                outline(b, SIMD4(1.0, 0.424, 0.047, 0.95), th * 1.4)
            }
            if let s = selection, let b = currentBox(s) {
                outline(b, SIMD4(1.0, 0.424, 0.047, 1), th * 1.6)
                let hs = 6.5 * pxPerPoint
                var corners: [(Double, Double)]
                if let p = lineEnds(s) { corners = [(p[0], p[1]), (p[2], p[3])] }
                else { corners = [(b.x0, b.y0), (b.x1, b.y0), (b.x0, b.y1), (b.x1, b.y1)] }
                if wrappable(s) {
                    let sb = wrapBand ?? b
                    corners += [(sb.x0, b.cy), (sb.x1, b.cy)]
                } else if stretchable(s) {
                    corners += [(b.x0, b.cy), (b.x1, b.cy), (b.cx, b.y0), (b.cx, b.y1)]
                }
                for (x, y) in corners {
                    var u = Uniforms2(rect: accentRGB, color: SIMD4(1, 1, 1, 1), frame: frame, pad: SIMD2(0.28, 0),
                                      geo: SIMD4(Float(x - hs + ox), Float(y - hs + oy), Float(2 * hs), Float(2 * hs)))
                    enc.setRenderPipelineState(discPipe)
                    enc.setVertexBytes(&u, length: MemoryLayout<Uniforms2>.size, index: 0)
                    enc.setFragmentBytes(&u, length: MemoryLayout<Uniforms2>.size, index: 0)
                    enc.drawPrimitives(type: .triangle, vertexStart: 0, vertexCount: 6)
                }
            }
            for oid in others where oid != selection {
                if let b = currentBox(oid) { outline(b, SIMD4(1.0, 0.424, 0.047, 1), th * 1.6) }
            }
            if let m = marquee {                                   // the rubber band: a faint fill with a thin edge
                drawSolid(m.x0, m.y0, m.w, m.h, SIMD4(1.0, 0.424, 0.047, 0.12))
                outline(m, SIMD4(1.0, 0.424, 0.047, 0.9), max(1.0, pxPerPoint))
            }
        }
    }

    // MARK: input

    override func updateTrackingAreas() {
        super.updateTrackingAreas()
        if let t = tracking { removeTrackingArea(t) }
        tracking = NSTrackingArea(rect: bounds, options: [.mouseMoved, .mouseEnteredAndExited, .activeInKeyWindow, .inVisibleRect], owner: self)
        addTrackingArea(tracking!)
    }

    override func mouseExited(with event: NSEvent) {
        onCursorMove?(nil)
        if hover != nil { hover = nil; needsDisplay2() }
    }

    private func dropOperation(_ s: NSDraggingInfo) -> NSDragOperation {
        let pb = s.draggingPasteboard
        return pb.data(forType: BioCartoonPane.dragType) != nil || canDropPictures?(pb) == true ? .copy : []
    }
    override func draggingEntered(_ s: NSDraggingInfo) -> NSDragOperation { dropOperation(s) }
    override func draggingUpdated(_ s: NSDraggingInfo) -> NSDragOperation {
        onCursorMove?(framePoint(window: s.draggingLocation))
        return dropOperation(s)
    }
    override func draggingExited(_ s: NSDraggingInfo?) { onCursorMove?(nil) }
    override func performDragOperation(_ s: NSDraggingInfo) -> Bool {
        let p = framePoint(window: s.draggingLocation)
        if let d = s.draggingPasteboard.data(forType: BioCartoonPane.dragType) { return onIconDrop?(d, p) ?? false }
        return onPictureDrop?(s.draggingPasteboard, p) ?? false
    }

    /// The frontmost object under a point, as drawn: an icon on top wins over whatever it covers.
    /// Objects drawn as part of a parent (a table's labels; no sprite of their own) sit just in front of it.
    private func hit(_ p: CGPoint) -> Int? {
        guard let stop = stop else { return nil }
        var z: [Int: Int] = [:]
        for sp in stop.sprites { z[sp.oid] = max(z[sp.oid] ?? .min, sp.z) }
        var hits: [(oid: Int, z: Int?, area: Double)] = []
        for v in stop.visible {
            let oid = Int(v[0])
            guard let b = currentBox(oid), b.contains(Double(p.x), Double(p.y)) else { continue }
            hits.append((oid, z[oid], b.area))
        }
        let ranked = hits.map { h -> (oid: Int, z: Int, area: Double) in
            (h.oid, h.z ?? hits.filter { $0.z != nil && $0.area > h.area }.map { $0.z! }.max() ?? .min, h.area)
        }
        return ranked.max { a, b in a.z != b.z ? a.z < b.z : a.area > b.area }?.oid
    }

    /// Plain text whose string is in the source: its box can be made wider or narrower (re-wrapping it).
    private func wrappable(_ oid: Int) -> Bool {
        guard let o = sceneObjects[String(oid)] else { return false }
        return o.kind == "text" && o.textOk != false && o.textMade != true && inline?.oid != oid
    }

    /// A picture or shape: its side handles stretch it (as in PowerPoint), its corners keep its proportions.
    private func stretchable(_ oid: Int) -> Bool {
        guard let o = sceneObjects[String(oid)] else { return false }
        return o.kind == "image" || o.kind == "video" || o.kind == "shape"
    }

    /// The handles an object's box shows beyond its corners.
    private func handleAt(_ p: CGPoint, _ b: Box, of oid: Int) -> Handle? {
        handleAt(p, b, sides: wrappable(oid), ends: stretchable(oid))
    }

    private func handleAt(_ p: CGPoint, _ b: Box, sides: Bool = false, ends: Bool = false) -> Handle? {
        let tol = 9 * pxPerPoint
        var corners: [(Handle, Double, Double)] = [(.nw, b.x0, b.y0), (.ne, b.x1, b.y0), (.sw, b.x0, b.y1), (.se, b.x1, b.y1)]
        if sides || ends { corners += [(.w, b.x0, b.cy), (.e, b.x1, b.cy)] }
        if ends { corners += [(.n, b.cx, b.y0), (.s, b.cx, b.y1)] }
        // the nearest one: on a one-line text box the side handles sit within reach of the corners
        var best: (Handle, Double)?
        for (h, x, y) in corners where abs(Double(p.x) - x) <= tol && abs(Double(p.y) - y) <= tol {
            let d = hypot(Double(p.x) - x, Double(p.y) - y)
            if best == nil || d < best!.1 { best = (h, d) }
        }
        return best?.0
    }

    /// Index of the user guide under a point, if any.
    private func guideAt(_ p: CGPoint) -> Int? {
        let tol = 5 * pxPerPoint
        for (i, g) in userGuides.enumerated() where abs((g.vertical ? Double(p.x) : Double(p.y)) - g.pos) <= tol { return i }
        return nil
    }

    override func mouseMoved(with event: NSEvent) {
        onCursorMove?(framePoint(event))
        if let t = drawTool {
            NSCursor.crosshair.set()
            if CanvasView.lineTools.contains(t) {
                let (h, a) = event.modifierFlags.contains(.command) ? (nil, nil) : lineAnchor(near: framePoint(event))
                anchorHost = h; snapAnchor = a
            }
            return
        }
        if let i = guideAt(framePoint(event)) { (userGuides[i].vertical ? NSCursor.resizeLeftRight : NSCursor.resizeUpDown).set(); return }
        let h = hit(framePoint(event))
        if h != hover { hover = h; needsDisplay2() }
        let p = framePoint(event), px = Double(p.x), py = Double(p.y), reach: Double = 10 * pxPerPoint
        if let s = selection, let e = lineEnds(s), (0..<2).contains(where: { i -> Bool in hypot(px - e[i * 2], py - e[i * 2 + 1]) <= reach }) { NSCursor.crosshair.set() }
        else if let s = selection, lineEnds(s) == nil, let b = currentBox(s), let hd = handleAt(framePoint(event), b, of: s) {
            (hd == .n || hd == .s ? NSCursor.resizeUpDown : hd.isSide ? NSCursor.resizeLeftRight : NSCursor.crosshair).set()
        }
        else if h != nil { NSCursor.openHand.set() } else { NSCursor.arrow.set() }
    }

    /// Right-click: the object under the pointer is selected first, so the menu is about it.
    override func menu(for event: NSEvent) -> NSMenu? {
        if drawTool == nil {           // on the empty slide nothing stays selected: the menu is the slide's
            let oid = hit(framePoint(event))
            if oid != selection, !(oid.map { others.contains($0) } ?? false) {
                if let o = oid { selectWithGroup(o) } else { selection = nil; onSelect?(nil) }
            }
        }
        return onContextMenu?()
    }

    override func mouseDown(with event: NSEvent) {
        window?.makeFirstResponder(self)
        let p = framePoint(event)
        if drawTool == "pen" {
            penPoints = [p]
            return
        }
        if let t = drawTool {
            var p = p
            drawAnchors = [nil, nil]
            if CanvasView.lineTools.contains(t), !event.modifierFlags.contains(.command), let a = lineAnchor(near: p).anchor {
                p = CGPoint(x: a.x, y: a.y); drawAnchors[0] = a
            }
            drawStart = p
            drawBand = (Double(p.x), Double(p.y), Double(p.x), Double(p.y))
            return
        }
        if event.clickCount == 2, let oid = hit(p) { others = []; onSelect?(oid); onEdit?(oid, event.locationInWindow); return }
        if let i = guideAt(p) { dragGuide = i; needsDisplay2(); return }
        if let s = selection, let e = lineEnds(s) {
            let tol = 10 * pxPerPoint
            for i in 0..<2 where hypot(Double(p.x) - e[i * 2], Double(p.y) - e[i * 2 + 1]) <= tol {
                dragEnd = i; dragStart = p; dragOID = s; lineOverrides[s] = e; dragAnchor = nil
                return
            }
        }
        if let s = selection, lineEnds(s) == nil, let b = currentBox(s), let h = handleAt(p, b, of: s) {
            dragStart = p; dragOID = s; dragHandle = h; dragBox = b
            dragBase = overrides[s].map { ($0.dx, $0.dy) } ?? (0, 0)
            if h.isSide && wrappable(s) { wrapBand = b }
            return
        }
        let oid = hit(p)
        let shift = event.modifierFlags.contains(.shift)
        if oid == nil, let ph = placeholders.first(where: { $0.rect.contains(Double(p.x), Double(p.y)) }) {
            onPlaceholder?(ph)                       // like PowerPoint: one click puts the caret in the empty box
            return
        }
        guard let oid = oid else {
            // like PowerPoint: a click on nothing clears the selection; dragging there draws a box that selects
            // everything it encloses (shift keeps what was selected and adds to it)
            if !shift, selection != nil { selection = nil; onSelect?(nil) }
            marqueeStart = p; marqueeAdds = shift && selection != nil
            return
        }
        dragMoved = false; shiftToggle = nil
        if shift {
            // shift-click: add to or take out of the selection (a group as a whole). A drag from here moves the
            // selection along one axis, so an object already in it is taken out on release, if nothing was dragged.
            if oid == selection || others.contains(oid) { shiftToggle = oid } else { selectGroup(groupMates(oid) + selectedIDs) }
        } else if oid != selection, !others.contains(oid) { selectWithGroup(oid) }
        dragStart = p; dragOID = oid; dragHandle = nil; dragBox = currentBox(oid)
        dragBase = overrides[oid].map { ($0.dx, $0.dy) } ?? (0, 0)
        dragGroup = [:]
        for m in selectedIDs where m != oid { dragGroup[m] = overrides[m].map { ($0.dx, $0.dy) } ?? (0, 0) }
    }

    override func mouseDragged(with event: NSEvent) {
        onCursorMove?(framePoint(event))
        if drawTool == "pen", let last = penPoints.last {
            let p = framePoint(event)
            if hypot(Double(p.x - last.x), Double(p.y - last.y)) >= 1.5 { penPoints.append(p) }
            return
        }
        if let s = drawStart, let tool = drawTool {
            let p = framePoint(event)
            var x = Double(p.x), y = Double(p.y)
            if event.modifierFlags.contains(.shift) {
                if ["line", "arrow", "darrow"].contains(tool) {        // snap the angle to 15° steps
                    let ang = atan2(y - Double(s.y), x - Double(s.x)), len = hypot(x - Double(s.x), y - Double(s.y))
                    let snapped = (ang / (.pi / 12)).rounded() * (.pi / 12)
                    x = Double(s.x) + len * cos(snapped); y = Double(s.y) + len * sin(snapped)
                } else {                                               // square / circle
                    let side = max(abs(x - Double(s.x)), abs(y - Double(s.y)))
                    x = Double(s.x) + (x >= Double(s.x) ? side : -side); y = Double(s.y) + (y >= Double(s.y) ? side : -side)
                }
            }
            if CanvasView.lineTools.contains(tool) {     // ⌘ places the end freely
                let (h, a) = event.modifierFlags.contains(.command) ? (nil, nil) : lineAnchor(near: p)
                anchorHost = h; snapAnchor = a; drawAnchors[1] = a
                if let a = a { x = a.x; y = a.y }
            }
            drawBand = (Double(s.x), Double(s.y), x, y)
            return
        }
        if let s = marqueeStart {
            let p = framePoint(event)
            marquee = Box(x0: min(Double(s.x), Double(p.x)), y0: min(Double(s.y), Double(p.y)),
                          x1: max(Double(s.x), Double(p.x)), y1: max(Double(s.y), Double(p.y)))
            return
        }
        if let i = dragGuide, userGuides.indices.contains(i) {
            let p = framePoint(event)
            userGuides[i].pos = userGuides[i].vertical ? Double(p.x) : Double(p.y)
            return
        }
        if let end = dragEnd, let oid = dragOID, var e = lineOverrides[oid] {
            let p = framePoint(event)
            var x = Double(p.x), y = Double(p.y)
            if event.modifierFlags.contains(.shift) {        // snap the angle to 15° steps
                let ox = e[end == 0 ? 2 : 0], oy = e[end == 0 ? 3 : 1]
                let ang = atan2(y - oy, x - ox), len = hypot(x - ox, y - oy)
                let snapped = (ang / (.pi / 12)).rounded() * (.pi / 12)
                x = ox + len * cos(snapped); y = oy + len * sin(snapped)
            }
            let (h, a) = event.modifierFlags.contains(.command) ? (nil, nil) : lineAnchor(near: p, excluding: oid)
            anchorHost = h; snapAnchor = a; dragAnchor = a
            if let a = a { x = a.x; y = a.y }
            e[end * 2] = x; e[end * 2 + 1] = y
            lineOverrides[oid] = e
            return
        }
        guard let s = dragStart, let oid = dragOID, let b = dragBox else { return }
        let p = framePoint(event)
        if let h = dragHandle, h.isSide, wrapBand != nil {   // the far side stays put; at least a few characters wide
            var w = b
            let minW = 24 * pxPerPoint
            if h == .e { w.x1 = max(b.x0 + minW, Double(p.x)) } else { w.x0 = min(b.x1 - minW, Double(p.x)) }
            wrapBand = w
            onWrapPreview?(oid, w, h == .e ? "right" : "left")
            return
        }
        var o = overrides[oid] ?? Override()
        if let h = dragHandle, h.isSide {           // a picture's side: stretched, the opposite side stays put
            let minS = 8 * pxPerPoint, px = Double(p.x), py = Double(p.y)
            var sdx = 0.0, sdy = 0.0
            switch h {
            case .e: let w = max(minS, px - b.x0); o.sx = w / b.w; sdx = b.x0 + w / 2 - b.cx
            case .w: let w = max(minS, b.x1 - px); o.sx = w / b.w; sdx = b.x1 - w / 2 - b.cx
            case .s: let ht = max(minS, py - b.y0); o.sy = ht / b.h; sdy = b.y0 + ht / 2 - b.cy
            default: let ht = max(minS, b.y1 - py); o.sy = ht / b.h; sdy = b.y1 - ht / 2 - b.cy
            }
            o.scale = 1
            o.dx = dragBase.dx + sdx; o.dy = dragBase.dy + sdy
        } else if let h = dragHandle {              // a corner: in proportion, the opposite corner stays put
            let ax = h == .nw || h == .sw ? b.x1 : b.x0, ay = h == .nw || h == .ne ? b.y1 : b.y0
            let cx = h == .nw || h == .sw ? b.x0 : b.x1, cy = h == .nw || h == .ne ? b.y0 : b.y1
            let vx = cx - ax, vy = cy - ay, n2 = max(vx * vx + vy * vy, 1)
            let k = max(0.05, ((Double(p.x) - ax) * vx + (Double(p.y) - ay) * vy) / n2)
            o.scale = k; o.sx = 1; o.sy = 1
            o.dx = dragBase.dx + (b.cx - ax) * (k - 1); o.dy = dragBase.dy + (b.cy - ay) * (k - 1)
        } else {
            var dx = Double(p.x - s.x), dy = Double(p.y - s.y)
            let lock = event.modifierFlags.contains(.shift) ? (abs(dx) > abs(dy) ? "y" : "x") : ""    // the axis kept still
            if lock == "y" { dy = 0 } else if lock == "x" { dx = 0 }
            if abs(dx) + abs(dy) >= 2 { dragMoved = true } else if overrides[oid] == nil { return }
            if snapEnabled && !event.modifierFlags.contains(.option) {
                (dx, dy, guides) = snapDelta(oid, b, dx, dy)
                if lock == "y" { dy = 0; guides.removeAll { !$0.vertical } } else if lock == "x" { dx = 0; guides.removeAll { $0.vertical } }
            } else if !guides.isEmpty { guides = [] }
            o.dx = dragBase.dx + dx; o.dy = dragBase.dy + dy
            for (m, base) in dragGroup {             // the rest of the selection follows by the same amount
                var g = overrides[m] ?? Override(); g.dx = base.dx + dx; g.dy = base.dy + dy; overrides[m] = g
            }
        }
        overrides[oid] = o
    }

    /// Pull a dragged box onto nearby alignment targets: edges and centres of the other objects, the slide's
    /// edges and centre, and the grid when shown. Returns the adjusted translation and the guides to draw.
    private func snapDelta(_ oid: Int, _ b: Box, _ dx: Double, _ dy: Double) -> (Double, Double, [(vertical: Bool, pos: Double)]) {
        guard let stop = stop else { return (dx, dy, []) }
        let fw = Double(frameSize.width), fh = Double(frameSize.height)
        var xs: [Double] = [0, fw / 2, fw], ys: [Double] = [0, fh / 2, fh]
        for v in stop.visible where Int(v[0]) != oid && dragGroup[Int(v[0])] == nil {
            guard let ob = rawBox(Int(v[0])) else { continue }
            xs += [ob.x0, ob.cx, ob.x1]; ys += [ob.y0, ob.cy, ob.y1]
        }
        for g in userGuides { if g.vertical { xs.append(g.pos) } else { ys.append(g.pos) } }
        if showGrid, unitPx > 4 {
            var k = 1.0
            while fw / 2 + k * unitPx <= fw + 0.5 { xs += [fw / 2 + k * unitPx, fw / 2 - k * unitPx]; k += 1 }
            k = 1
            while fh / 2 + k * unitPx <= fh + 0.5 { ys += [fh / 2 + k * unitPx, fh / 2 - k * unitPx]; k += 1 }
        }
        let tol = 6 * pxPerPoint
        let moved = Box(x0: b.x0 + dx, y0: b.y0 + dy, x1: b.x1 + dx, y1: b.y1 + dy)
        func best(_ cands: [Double], _ targets: [Double]) -> (Double, Double)? {
            var r: (Double, Double)?
            for c in cands { for t in targets { let d = t - c; if abs(d) <= tol && (r == nil || abs(d) < abs(r!.0)) { r = (d, t) } } }
            return r
        }
        var ndx = dx, ndy = dy
        var g: [(vertical: Bool, pos: Double)] = []
        if let bx = best([moved.x0, moved.cx, moved.x1], xs) { ndx += bx.0; g.append((true, bx.1)) }
        if let by = best([moved.y0, moved.cy, moved.y1], ys) { ndy += by.0; g.append((false, by.1)) }
        return (ndx, ndy, g)
    }

    override func mouseUp(with event: NSEvent) {
        defer { dragStart = nil; dragOID = nil; dragHandle = nil; dragBox = nil; dragEnd = nil; guides = []; wrapBand = nil; dragGroup = [:]
                anchorHost = nil; snapAnchor = nil; dragAnchor = nil; shiftToggle = nil; layoutLaterButton() }
        if dragGuide != nil { endGuideDrag(); return }
        if marqueeStart != nil {
            marqueeStart = nil
            let band = marquee; marquee = nil
            guard let m = band, max(m.w, m.h) >= 3 * pxPerPoint else { return }
            let ids = objects(within: m)
            if ids.isEmpty && !marqueeAdds { return }
            let kept = marqueeAdds ? selectedIDs : []
            var all = kept
            for i in ids.flatMap({ groupMates($0) }) where !all.contains(i) { all.append(i) }
            selectGroup(all)
            return
        }
        if drawTool == "pen" {
            let pts = CanvasView.simplify(penPoints, tolerance: 1.2)
            penPoints = []
            var length = 0.0
            for i in 1..<max(1, pts.count) { length += hypot(Double(pts[i].x - pts[i - 1].x), Double(pts[i].y - pts[i - 1].y)) }
            if pts.count >= 2, length >= 4 * pxPerPoint {
                pendingStrokes.append(pts)
                onPen?(pts)
            }
            return                               // the pen stays active for the next stroke (esc ends it)
        }
        if drawStart != nil, let tool = drawTool, let d = drawBand {
            drawStart = nil; drawBand = nil
            if hypot(d.2 - d.0, d.3 - d.1) >= 6 * pxPerPoint {
                onDraw?(tool, d.0, d.1, d.2, d.3, CanvasView.lineTools.contains(tool) ? CanvasView.anchorFields(drawAnchors) : [:])
            }
            drawTool = nil
            return
        }
        if dragEnd != nil, let oid = dragOID, let e = lineOverrides[oid] {
            let o = stop?.lines?[String(oid)] ?? e
            if hypot(e[0] - o[0], e[1] - o[1]) + hypot(e[2] - o[2], e[3] - o[3]) > 1 || dragAnchor != nil {
                onEndpoints?(oid, e, CanvasView.anchorFields(dragEnd == 0 ? [dragAnchor, nil] : [nil, dragAnchor]))
            } else { lineOverrides[oid] = nil }
            return
        }
        if let h = dragHandle, h.isSide, let oid = dragOID, let b = dragBox, let w = wrapBand {   // a text box's side
            let side = h == .e ? "right" : "left"
            if abs(w.w - b.w) >= 2 { onWrapPreview?(oid, w, side); onWrap?(oid, w.w, side) }
            else { onWrapPreview?(oid, nil, side) }
            return
        }
        if let t = shiftToggle, !dragMoved {
            let mates = groupMates(t)
            selectGroup(selectedIDs.filter { !mates.contains($0) })
        }
        guard let oid = dragOID, var o = overrides[oid] else { return }
        if dragHandle != nil {
            let sdx = o.dx - dragBase.dx, sdy = o.dy - dragBase.dy     // how far the centre went with the pinned side
            if abs(o.kx - 1) > 0.002 || abs(o.ky - 1) > 0.002 { onResize?(oid, o.kx, o.ky, sdx, sdy) }
            else {
                o.scale = 1; o.sx = 1; o.sy = 1; o.dx = dragBase.dx; o.dy = dragBase.dy
                overrides[oid] = o.dx == 0 && o.dy == 0 && o.replacement == nil ? nil : o
            }
        } else {
            let dx = o.dx - dragBase.dx, dy = o.dy - dragBase.dy      // this drag alone; earlier moves are already on their way
            let moved = abs(dx) + abs(dy) >= 1
            if !moved {
                if dragBase.dx == 0 && dragBase.dy == 0 && o.kx == 1 && o.ky == 1 && o.replacement == nil { overrides[oid] = nil }
                else { o.dx = dragBase.dx; o.dy = dragBase.dy; overrides[oid] = o }
            }
            let group = dragGroup.sorted(by: { $0.key < $1.key })        // the rest of the selection went along
            let movers = moved ? oneEachSite([oid] + group.map(\.key)) : []
            together(movers.count, "move \(group.count + 1) objects") {
                for m in movers { onMove?(m, dx, dy) }
                for (m, base) in group where !moved {
                    if let g = overrides[m], base.dx == 0 && base.dy == 0 && g.kx == 1 && g.ky == 1 && g.replacement == nil { overrides[m] = nil }
                    else if var g = overrides[m] { g.dx = base.dx; g.dy = base.dy; overrides[m] = g }
                }
            }
        }
    }

    /// Ramer-Douglas-Peucker: the fewest points that keep the stroke within `tolerance` frame pixels.
    static func simplify(_ pts: [CGPoint], tolerance: Double) -> [CGPoint] {
        guard pts.count > 2 else { return pts }
        let a = pts[0], b = pts[pts.count - 1]
        var worst = 0.0, at = 0
        let dx = Double(b.x - a.x), dy = Double(b.y - a.y), len = hypot(dx, dy)
        for i in 1..<(pts.count - 1) {
            let p = pts[i]
            let d = len < 1e-9 ? hypot(Double(p.x - a.x), Double(p.y - a.y))
                : abs(dy * Double(p.x - a.x) - dx * Double(p.y - a.y)) / len
            if d > worst { worst = d; at = i }
        }
        if worst <= tolerance { return [a, b] }
        let left = simplify(Array(pts[0...at]), tolerance: tolerance), right = simplify(Array(pts[at...]), tolerance: tolerance)
        return left.dropLast() + right
    }

    override func keyDown(with event: NSEvent) {
        let n: Double = event.modifierFlags.contains(.shift) ? 10 : 1
        if event.keyCode == 53, drawTool != nil { drawTool = nil; drawStart = nil; drawBand = nil; penPoints = []; anchorHost = nil; snapAnchor = nil; return }
        let plain = event.modifierFlags.intersection([.command, .option, .control]).isEmpty
        if event.keyCode == 48, plain { onTab?(event.modifierFlags.contains(.shift) ? -1 : 1); return }   // ⇥ / ⇧⇥
        if event.keyCode == 115, plain { onHomeEnd?(true); return }                                       // Home
        if event.keyCode == 119, plain { onHomeEnd?(false); return }                                      // End
        guard let s = selection else { super.keyDown(with: event); return }
        let all = selectedIDs
        switch event.keyCode {
        case 123: for id in all { onNudge?(id, -n, 0) }
        case 124: for id in all { onNudge?(id, n, 0) }
        case 126: for id in all { onNudge?(id, 0, -n) }
        case 125: for id in all { onNudge?(id, 0, n) }
        case 36: onEdit?(s, nil)
        case 51, 117: deleteSelection()
        case 53: selection = nil; onSelect?(nil)
        default: super.keyDown(with: event)
        }
    }
}

// MARK: inline text editing

/// Borderless editor laid over a Text object: ↵ new line, ⌘↵ or clicking away applies, esc reverts.
fileprivate final class InlineTextView: NSTextView {
    var onCommit: (() -> Void)?
    var onCancel: (() -> Void)?
    var onBlur: (() -> Void)?
    var onTab: (() -> Void)?
    /// Start every new line with a bullet (content boxes, and text whose lines all have one).
    var bullets = false
    /// Backspace / Delete with nothing typed (an empty layout box): remove the box instead.
    var onDeleteEmpty: (() -> Void)?
    /// Typed characters become superscript (true) or subscript (false) ones.
    var scriptMode: Bool?
    override func insertText(_ string: Any, replacementRange: NSRange) {
        if let mode = scriptMode, let str = (string as? String) ?? (string as? NSAttributedString)?.string {
            super.insertText(TextTransform.raise(str, superscript: mode), replacementRange: replacementRange); return
        }
        super.insertText(string, replacementRange: replacementRange)
    }
    override func insertNewline(_ sender: Any?) {
        super.insertNewline(sender)
        if bullets { insertText(CanvasView.bullet, replacementRange: selectedRange()) }
    }
    override func deleteBackward(_ sender: Any?) {
        if let d = onDeleteEmpty, string.isEmpty || string == CanvasView.bullet { d() } else { super.deleteBackward(sender) }
    }
    override func deleteForward(_ sender: Any?) {
        if let d = onDeleteEmpty, string.isEmpty || string == CanvasView.bullet { d() } else { super.deleteForward(sender) }
    }
    override func insertTab(_ sender: Any?) { if let t = onTab { t() } else { super.insertTab(sender) } }
    override func insertBacktab(_ sender: Any?) { if let t = onTab { t() } else { super.insertBacktab(sender) } }
    override func performKeyEquivalent(with event: NSEvent) -> Bool {
        if event.modifierFlags.intersection(.deviceIndependentFlagsMask) == .command,
           event.charactersIgnoringModifiers == "\r" { onCommit?(); return true }
        return super.performKeyEquivalent(with: event)
    }
    override func cancelOperation(_ sender: Any?) { onCancel?() }
    // rich text only for italics set here: what is pasted comes in as plain text
    override func paste(_ sender: Any?) { pasteAsPlainText(sender) }
    override func resignFirstResponder() -> Bool {
        let accepted = super.resignFirstResponder()
        if accepted { onBlur?() }
        return accepted
    }
}

extension CanvasView: NSTextViewDelegate {
    private static func editorFont(_ family: String?, bold: Bool, italic: Bool, size: CGFloat) -> NSFont {
        let traits: NSFontTraitMask = [bold ? .boldFontMask : [], italic ? .italicFontMask : []]
        for f in [family, "Helvetica"].compactMap({ $0 }) {
            if let font = NSFontManager.shared.font(withFamily: f, traits: traits, weight: bold ? 9 : 5, size: size) { return font }
        }
        return NSFont.systemFont(ofSize: size, weight: bold ? .bold : .regular)
    }

    /// Start typing into a Text object on the slide, the caret where `at` (window coordinates) falls, or all
    /// selected. `done` gets the new text (nil: cancelled or unchanged) and a closure that removes the editor;
    /// call it once the new text's preview is up so the old text never flashes back.
    /// With `cell`, types into that cell of a table instead (`sizing`: the text its ink shows, when not `text`).
    /// `align`, `valign` and `lineSpacing` lay the lines out as Manim will; with `frame`, the text is pinned
    /// in that frame by them.
    func beginTextEdit(_ oid: Int, text: String, family: String?, bold: Bool, italic: Bool,
                       styles: [String: [CharRun]]? = nil, color: String?,
                       at: CGPoint?, cell: (row: Int, col: Int, cell: Box, ink: Box)? = nil, sizing: String? = nil,
                       placeholder: Placeholder? = nil, align: String = "left", valign: String = "top",
                       lineSpacing: Double? = nil, frame: Box? = nil,
                       changed: @escaping (String) -> Void,
                       done: @escaping (String?, @escaping () -> Void) -> Void) -> Bool {
        if let e = inline { e.view.removeFromSuperview(); inline = nil }
        guard let b = placeholder?.rect ?? cell?.ink ?? rawBox(oid), b.w > 0, b.h > 0 else { return false }
        // size the font so the widest line spans the object's ink width (height when the text is blank)
        let lines = (sizing ?? text).components(separatedBy: "\n")
        let ref = CanvasView.editorFont(family, bold: bold, italic: italic, size: 100)
        let widest = lines.map { ($0 as NSString).size(withAttributes: [.font: ref]).width }.max() ?? 0
        let lineH = NSLayoutManager().defaultLineHeight(for: ref)
        let byHeight = 100 * CGFloat(b.h) / (CGFloat(lines.count) * lineH * 0.8)
        let fitted: CGFloat
        if widest > 1 {
            let byWidth: CGFloat = 100 * CGFloat(b.w) / widest
            fitted = min(max(byWidth, byHeight * 0.5), byHeight * 2)
        } else {
            fitted = byHeight
        }
        let fontPx: CGFloat = placeholder.map { CGFloat(Double($0.size) / 72 * unitPx) } ?? fitted

        var c = NSColor(hex: color ?? "#FFFFFF").usingColorSpace(.sRGB) ?? .white
        if colorView != .normal {
            let (r, g, bl) = DarkMode.map(Float(c.redComponent), Float(c.greenComponent), Float(c.blueComponent), colorView)
            c = NSColor(srgbRed: CGFloat(r), green: CGFloat(g), blue: CGFloat(bl), alpha: 1)
        }
        let tv = InlineTextView(frame: .zero)
        tv.isRichText = true; tv.usesFontPanel = false; tv.importsGraphics = false     // rich for italics on part of it
        tv.allowsUndo = true; tv.drawsBackground = false; tv.focusRingType = .none
        tv.isAutomaticQuoteSubstitutionEnabled = false; tv.isAutomaticDashSubstitutionEnabled = false
        tv.isAutomaticTextReplacementEnabled = false; tv.isAutomaticSpellingCorrectionEnabled = false
        tv.isContinuousSpellCheckingEnabled = false
        tv.textContainerInset = .zero
        tv.textContainer?.lineFragmentPadding = 0
        tv.textContainer?.widthTracksTextView = false; tv.textContainer?.heightTracksTextView = false
        tv.textContainer?.containerSize = NSSize(width: 1e6, height: 1e6)
        tv.isHorizontallyResizable = false; tv.isVerticallyResizable = false; tv.clipsToBounds = true
        tv.textColor = c; tv.insertionPointColor = c
        tv.string = text
        tv.typingAttributes[.foregroundColor] = c
        let ns = text as NSString, all = [CharRun(0, text.unicodeScalars.count)]
        var given = styles ?? [:]
        given["italic"] = given["italic"] ?? (italic ? all : [])
        given["bold"] = given["bold"] ?? (bold ? all : [])
        for (kind, runs) in given {
            for r in runs {
                let a = CanvasView.utf16(ns, r.start), b = CanvasView.utf16(ns, r.end)
                if b > a, let ts = tv.textStorage { CanvasView.mark(ts, kind, r.color, NSRange(location: a, length: b - a)) }
            }
        }
        editorTextColor = c
        tv.bullets = placeholder?.role == "body"
            || (!text.isEmpty && text.components(separatedBy: "\n").allSatisfy { $0.hasPrefix(CanvasView.bullet) })
        if let line = placeholder?.line {
            tv.onDeleteEmpty = { [weak self] in self?.finishTextEdit(commit: false); self?.onPlaceholderDelete?(line) }
        }
        tv.delegate = self
        tv.onCommit = { [weak self] in self?.finishTextEdit(commit: true) }
        tv.onBlur = { [weak self] in self?.finishTextEdit(commit: true) }
        tv.onCancel = { [weak self] in self?.finishTextEdit(commit: false) }
        textEditorChanged = changed
        // the cell's old text is left out of the table's sprite, its grid lines kept
        let area = cell.map { c -> Box in
            let d = max(3, 0.08 * min(c.cell.w, c.cell.h))
            return Box(x0: c.cell.x0 + d, y0: c.cell.y0 + d, x1: c.cell.x1 - d, y1: c.cell.y1 - d)
        }
        if cell != nil { tv.onTab = { [weak self] in self?.finishTextEdit(commit: true) } }
        var anchor = placeholder.map { placeholderAnchor($0) }
        if let f = frame, cell == nil, placeholder == nil {
            let pad = CanvasView.framePad * unitPx
            anchor = TextAnchor(x: align == "center" ? f.cx : align == "right" ? f.x1 - pad : f.x0 + pad,
                                y: valign == "mid" ? f.cy : f.y0 + pad, top: valign != "mid", align: align)
        }
        inline = InlineEdit(oid: oid, view: tv, center: CGPoint(x: area?.cx ?? b.cx, y: area?.cy ?? b.cy), fontPx: fontPx,
                            family: family, bold: bold, italic: italic, original: text, done: done,
                            cell: cell.map { ($0.row, $0.col, area!) }, placeholder: placeholder?.line,
                            anchor: anchor, align: cell == nil ? align : "left", lineSpacing: cell == nil ? lineSpacing : nil,
                            pinOnLayout: anchor == nil && cell == nil)
        addSubview(tv)
        layoutTextEditor()
        setNeedsDisplay(bounds)
        window?.makeFirstResponder(tv)
        if placeholder != nil {
            tv.setSelectedRange(NSRange(location: (tv.string as NSString).length, length: 0))
        } else if let at = at {
            let i = tv.characterIndexForInsertion(at: tv.convert(at, from: nil))
            tv.setSelectedRange(NSRange(location: min(max(0, i), (tv.string as NSString).length), length: 0))
        } else {
            tv.selectAll(nil)
        }
        return true
    }

    /// Stop typing: hand the text over (or revert); the editor stays, read-only, until `done`'s closure removes it.
    func finishTextEdit(commit: Bool) {
        guard let e = inline, let done = e.done else { return }
        inline?.done = nil
        e.view.isEditable = false; e.view.isSelectable = false
        e.view.setSelectedRange(NSRange(location: 0, length: 0))
        if window?.firstResponder === e.view { window?.makeFirstResponder(self) }
        let v = e.view.string
        committedStyles = e.touched.isEmpty ? nil : Dictionary(uniqueKeysWithValues: e.touched.map { ($0, charRuns(e.view, $0)) })
        let release: () -> Void = { [weak self, weak view = e.view] in
            guard let self = self, let e = self.inline, e.view === view else { return }
            e.view.removeFromSuperview()
            self.inline = nil
            self.setNeedsDisplay(self.bounds)
        }
        done(commit && (v != e.original || committedStyles != nil) ? v : nil, release)
    }

    /// What the editor marks a character's formatting with (the faces themselves are chosen in `layoutTextEditor`).
    static let italicMark = NSAttributedString.Key("manimble.italic")
    static let boldMark = NSAttributedString.Key("manimble.bold")
    static let colorMark = NSAttributedString.Key("manimble.color")          // "#RRGGBB"
    static let highlightMark = NSAttributedString.Key("manimble.highlight")  // "#RRGGBB"
    /// The kinds of formatting that can be set on part of a text (srcedit.CHAR_STYLES).
    static let charKinds = ["italic", "bold", "color", "underline", "strike", "highlight"]

    /// Mark characters with a kind of formatting (`hex` for colour and highlight), or clear it (`on` false).
    static func mark(_ ts: NSTextStorage, _ kind: String, _ hex: String?, _ r: NSRange, on: Bool = true) {
        let keys: [NSAttributedString.Key]
        var values: [Any] = []
        switch kind {
        case "italic": keys = [italicMark]; values = [true]
        case "bold": keys = [boldMark]; values = [true]
        case "underline": keys = [.underlineStyle]; values = [NSUnderlineStyle.single.rawValue]
        case "strike": keys = [.strikethroughStyle]; values = [NSUnderlineStyle.single.rawValue]
        case "color": keys = [colorMark, .foregroundColor]; values = [hex ?? "#FFFFFF", NSColor(hex: hex ?? "#FFFFFF")]
        case "highlight": keys = [highlightMark, .backgroundColor]; values = [hex ?? "#FFD400", NSColor(hex: hex ?? "#FFD400").withAlphaComponent(0.6)]
        default: return
        }
        for (i, k) in keys.enumerated() {
            if on { ts.addAttribute(k, value: values[i], range: r) } else { ts.removeAttribute(k, range: r) }
        }
    }

    /// The key that tells whether a character has a kind of formatting.
    private static func markKey(_ kind: String) -> NSAttributedString.Key {
        ["italic": italicMark, "bold": boldMark, "underline": .underlineStyle, "strike": .strikethroughStyle,
         "color": colorMark, "highlight": highlightMark][kind] ?? italicMark
    }

    /// The UTF-16 offset of the `scalars`-th character (Python indexes strings by code point).
    static func utf16(_ s: NSString, _ scalars: Int) -> Int {
        var n = 0, i = 0
        while i < s.length && n < scalars {
            let c = s.character(at: i)
            i += (0xD800...0xDBFF).contains(c) && i + 1 < s.length ? 2 : 1
            n += 1
        }
        return i
    }

    /// The editor's characters with a kind of formatting, as [start, end) code point ranges (colour: per colour).
    private func charRuns(_ tv: NSTextView, _ kind: String) -> [CharRun] {
        guard let ts = tv.textStorage else { return [] }
        let key = CanvasView.markKey(kind)
        let scalars = { (n: Int) in String(decoding: Array(ts.string.utf16.prefix(n)), as: UTF16.self).unicodeScalars.count }
        var runs: [CharRun] = []
        ts.enumerateAttribute(key, in: NSRange(location: 0, length: ts.length)) { v, r, _ in
            guard let v = v, (v as? Int).map({ $0 != 0 }) ?? true else { return }
            let hex = v as? String
            let a = scalars(r.location), b = scalars(r.location + r.length)
            if let last = runs.last, last.end == a, last.color == hex { runs[runs.count - 1].end = b }
            else { runs.append(CharRun(a, b, hex)) }
        }
        return runs
    }

    /// The kinds of formatting all the selected characters have (with nothing selected, what will be typed).
    private func selectionKinds(_ tv: NSTextView) -> Set<String> {
        let sel = tv.selectedRange()
        var out = Set<String>()
        for kind in CanvasView.charKinds {
            let key = CanvasView.markKey(kind)
            if sel.length == 0 {
                if tv.typingAttributes[key] != nil { out.insert(kind) }
                continue
            }
            var all = true
            tv.textStorage?.enumerateAttribute(key, in: sel) { v, _, _ in if v == nil { all = false } }
            if all { out.insert(kind) }
        }
        return out
    }

    /// Format ▸ Bold / Italic / Underline / Strikethrough (and the format bar's buttons) while typing on the slide:
    /// the selected characters get it, or lose it when they all have it; with nothing selected, what is typed next.
    /// The new state, or nil when no text is being typed.
    func toggleInlineStyle(_ kind: String) -> Bool? {
        guard let e = inline, e.done != nil, e.placeholder == nil, e.cell == nil else { return nil }
        let on = !selectionKinds(e.view).contains(kind)
        return setInlineStyle(kind, on: on, hex: nil) ? on : nil
    }

    /// Colour or highlight (`hex`, nil to clear) on the selected characters while typing on the slide. False when no
    /// text is being typed.
    func setInlineStyle(_ kind: String, on: Bool, hex: String?) -> Bool {
        guard var e = inline, e.done != nil, e.placeholder == nil, e.cell == nil, let ts = e.view.textStorage else { return false }
        let tv = e.view
        let sel = tv.selectedRange()
        if sel.length == 0 {
            let scratch = NSTextStorage(string: " ", attributes: tv.typingAttributes)
            CanvasView.mark(scratch, kind, hex, NSRange(location: 0, length: 1), on: on)
            if kind == "color" && !on { scratch.addAttribute(.foregroundColor, value: editorTextColor, range: NSRange(location: 0, length: 1)) }
            tv.typingAttributes = scratch.attributes(at: 0, effectiveRange: nil)
        } else {
            guard tv.shouldChangeText(in: sel, replacementString: nil) else { return false }   // undoable with ⌘Z
            CanvasView.mark(ts, kind, hex, sel, on: on)
            if kind == "color" && !on { ts.addAttribute(.foregroundColor, value: editorTextColor, range: sel) }
            tv.didChangeText()
        }
        e.touched.insert(kind)
        inline = e
        layoutTextEditor()
        setNeedsDisplay(bounds)
        onInlineSelectionStyle?(selectionKinds(tv))
        return true
    }

    func textViewDidChangeSelection(_ notification: Notification) {
        guard let e = inline, e.done != nil else { return }
        onInlineSelectionStyle?(selectionKinds(e.view))
    }

    func textDidChange(_ notification: Notification) {
        guard let e = inline else { return }
        layoutTextEditor()
        setNeedsDisplay(bounds)
        textEditorChanged?(e.view.string)
    }

    /// Keep the editor over its object at the current zoom, centred where the re-render will be.
    fileprivate func layoutTextEditor() {
        guard let e = inline, let lm = e.view.layoutManager, let tc = e.view.textContainer else { return }
        let s = effectiveScale
        let font = CanvasView.editorFont(e.family, bold: e.bold, italic: e.italic, size: max(1, e.fontPx * s))
        // Manim's line pitch is the em times (1 + line_spacing), 1.3 em by default; the editor's lines keep it
        let ps = NSMutableParagraphStyle()
        ps.alignment = e.align == "center" ? .center : e.align == "right" ? .right : .left
        ps.lineSpacing = max(0, font.pointSize * (1 + (e.lineSpacing ?? 0.3)) - lm.defaultLineHeight(for: font))
        if e.view.defaultParagraphStyle != ps {
            e.view.defaultParagraphStyle = ps
            if let ts = e.view.textStorage { ts.addAttribute(.paragraphStyle, value: ps, range: NSRange(location: 0, length: ts.length)) }
        }
        // each run in its own face, upright or italic, regular or bold, as marked (typed text takes the marks of the
        // text before it)
        let face = { (attrs: [NSAttributedString.Key: Any]) -> NSFont in
            CanvasView.editorFont(e.family, bold: attrs[CanvasView.boldMark] != nil, italic: attrs[CanvasView.italicMark] != nil,
                                  size: font.pointSize)
        }
        if let ts = e.view.textStorage {
            ts.beginEditing()
            ts.enumerateAttributes(in: NSRange(location: 0, length: ts.length)) { attrs, r, _ in
                ts.addAttribute(.font, value: face(attrs), range: r)
            }
            ts.endEditing()
        }
        e.view.typingAttributes[.font] = face(e.view.typingAttributes)
        e.view.typingAttributes[.paragraphStyle] = ps
        // the lines align within the widest one: measure them unconstrained, then lay out at that width
        tc.containerSize = NSSize(width: 1e6, height: 1e6)
        lm.ensureLayout(for: tc)
        var widest: CGFloat = 0
        lm.enumerateLineFragments(forGlyphRange: NSRange(location: 0, length: lm.numberOfGlyphs)) { _, used, _, _, _ in widest = max(widest, used.width) }
        let w = max(widest, 2) + 2
        // (left-aligned too: a selection runs to the container's edge, and the editor doesn't clip it)
        tc.containerSize = NSSize(width: w, height: 1e6); lm.ensureLayout(for: tc)
        let used = lm.usedRect(for: tc)
        let h = max(used.height, lm.defaultLineHeight(for: font))
        let r = slideRect
        let cx = r.minX + e.center.x * s, cy = r.maxY - e.center.y * s
        var f = CGRect(x: cx - w / 2, y: cy - h / 2, width: w, height: h)
        if e.pinOnLayout {                        // free text: first shown centred on its ink, then pinned there
            let edge = e.align == "center" ? f.midX : e.align == "right" ? f.maxX : f.minX
            inline?.anchor = TextAnchor(x: Double((edge - r.minX) / s), y: Double((r.maxY - f.maxY) / s), top: true, align: e.align)
            inline?.pinOnLayout = false
        } else if let a = e.anchor {              // pinned: grows from its left edge, centre or right edge (and down)
            let ax = r.minX + CGFloat(a.x) * s, ay = r.maxY - CGFloat(a.y) * s
            let x = a.align == "center" ? ax - w / 2 : a.align == "right" ? ax - w : ax
            f = CGRect(x: x, y: a.top ? ay - h : ay - h / 2, width: w, height: h)
        }
        if e.view.frame != f { e.view.frame = f }
    }

    /// Where text typed into a layout box starts (frame px), matching the engine's placement: 0.1 units in from
    /// the left edge, vertically centred for a title and 0.1 units below the top otherwise.
    func placeholderAnchor(_ ph: Placeholder) -> TextAnchor {
        let b = ph.rect, pad = CanvasView.framePad * unitPx
        return ph.role == "title" ? TextAnchor(x: b.x0 + pad, y: b.cy, top: false, align: "left")
                                  : TextAnchor(x: b.x0 + pad, y: b.y0 + pad, top: true, align: "left")
    }

    static let bullet = "\u{2022} "

    /// Whether the slide's backdrop is light at the centre of `b` (from the current build's background image).
    func backdropIsLight(_ b: Box) -> Bool { backdropColor(b).map { luma($0) > 0.5 } ?? false }

    /// Whether the backdrop at the centre of `b` looks light as shown (dark mode / inverted view applied).
    func shownLight(_ b: Box) -> Bool { backdropColor(b).map { luma(colorView == .normal ? $0 : DarkMode.map($0)) > 0.5 } ?? false }

    /// The slide's background colour as shown (sampled at its centre), for the layout icons.
    var shownBackground: NSColor? {
        let fw = Double(frameSize.width), fh = Double(frameSize.height)
        return backdropColor(Box(x0: 0, y0: 0, x1: fw, y1: fh)).map { colorView == .normal ? $0 : DarkMode.map($0) }
    }

    private func luma(_ c: NSColor) -> Double {
        0.2126 * Double(c.redComponent) + 0.7152 * Double(c.greenComponent) + 0.0722 * Double(c.blueComponent)
    }

    /// The backdrop's colour at the centre of `b` (from the current build's background image).
    func backdropColor(_ b: Box) -> NSColor? {
        guard let path = stop?.bg else { return nil }
        let key = "\(path)@\(Int(b.cx)),\(Int(b.cy))"
        if let v = colorCache[key] { return v }
        var px = [UInt8](repeating: 0, count: 4)
        guard let src = CGImageSourceCreateWithURL(URL(fileURLWithPath: path) as CFURL, nil),
              let img = CGImageSourceCreateImageAtIndex(src, 0, nil),
              let ctx = CGContext(data: &px, width: 1, height: 1, bitsPerComponent: 8, bytesPerRow: 4,
                                  space: CGColorSpace(name: CGColorSpace.sRGB)!, bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue)
        else { return nil }
        let sx = Double(img.width) / Double(frameSize.width), sy = Double(img.height) / Double(frameSize.height)
        // draw the image shifted so the sampled pixel lands on the 1x1 context
        ctx.draw(img, in: CGRect(x: -b.cx * sx, y: -(Double(img.height) - b.cy * sy), width: Double(img.width), height: Double(img.height)))
        let c = NSColor(srgbRed: CGFloat(px[0]) / 255, green: CGFloat(px[1]) / 255, blue: CGFloat(px[2]) / 255, alpha: 1)
        if colorCache.count > 64 { colorCache.removeAll() }
        colorCache[key] = c
        return c
    }

    /// A placeholder's grey prompt rasterised at twice `px` (its font size in frame px), cached.
    fileprivate func promptTexture(_ text: String, px: Double, light: Bool) -> MTLTexture? {
        let key = "prompt:\(text)@\(Int(px * 10))\(light ? "L" : "D")"
        if let t = promptCache[key] { return t }
        let font = NSFont.systemFont(ofSize: CGFloat(px * 2))
        let grey: CGFloat = light ? 0.45 : 0.62
        let attr = NSAttributedString(string: text, attributes: [.font: font, .foregroundColor: NSColor(white: grey, alpha: 1)])
        let size = attr.size()
        let w = max(1, Int(ceil(size.width))), h = max(1, Int(ceil(size.height)))
        var bytes = [UInt8](repeating: 0, count: w * h * 4)
        guard let ctx = CGContext(data: &bytes, width: w, height: h, bitsPerComponent: 8, bytesPerRow: w * 4,
                                  space: CGColorSpace(name: CGColorSpace.sRGB)!, bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue)
        else { return nil }
        NSGraphicsContext.saveGraphicsState()
        NSGraphicsContext.current = NSGraphicsContext(cgContext: ctx, flipped: false)
        attr.draw(at: .zero)
        NSGraphicsContext.restoreGraphicsState()
        let d = MTLTextureDescriptor.texture2DDescriptor(pixelFormat: .rgba8Unorm, width: w, height: h, mipmapped: false)
        d.usage = .shaderRead
        guard let t = device?.makeTexture(descriptor: d) else { return nil }
        t.replace(region: MTLRegionMake2D(0, 0, w, h), mipmapLevel: 0, withBytes: bytes, bytesPerRow: w * 4)
        promptCache[key] = t
        return t
    }

    /// The editor's area in frame px (it stands in for the object's box while typing).
    fileprivate var textEditorBox: Box? {
        guard let e = inline else { return nil }
        let r = slideRect, s = Double(effectiveScale), f = e.view.frame
        return Box(x0: (Double(f.minX) - Double(r.minX)) / s, y0: (Double(r.maxY) - Double(f.maxY)) / s,
                   x1: (Double(f.maxX) - Double(r.minX)) / s, y1: (Double(r.maxY) - Double(f.minY)) / s)
    }
}
