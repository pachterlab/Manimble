"""Videos that pause: the slide code for a video that stops at chosen times, with text on each pause.

A video is a `Video("clip.mp4")` (manimble_video.py, a plain Manim class copied into the deck) that plays in parts. Each
pause is a build of the slide:

    video1 = Video("clip.mp4").set(width=14.222).move_to((0, 0, 0))  # manimble
    self.add(video1)
    self.play(video1.play_to(3.2))
    note1 = Text("First point", ...).move_to((0, -3.2, 0))  # manimble
    self.play(FadeIn(note1), run_time=0.4)
    self.next_slide()
    self.play(FadeOut(note1), run_time=0.3)
    self.play(video1.play_to_end())

A pause with no text has `self.wait(0.1)` in place of the text, so anything inserted there later (which goes before the
build's last animation, see Planner.plan_insert) comes up once the video has stopped, not while it plays.
"""

from __future__ import annotations

import ast
import textwrap
from pathlib import Path

from .srcedit import Edit, EditError, Src, _after_stmt, _assigned_name, _chain_root, _stmt_lines, fmt, insert_kwarg, is_self, play_call, py_str

MODULE = "manimble_video"
FILE = MODULE + ".py"
MIN_GAP = 0.05             # seconds between two pauses


def ensure_module(project, src: Src) -> list[Edit]:
    """Edits that give the deck manimble_video.py and make `src` import Video from it."""
    edits = []
    if FILE not in project.py_files():
        edits.append(Edit(FILE, 0, 0, (Path(__file__).with_name(FILE)).read_text(encoding="utf-8")))
    body = src.tree.body
    if any(isinstance(n, ast.ImportFrom) and n.module == MODULE and any(a.name in ("Video", "*") for a in n.names)
           for n in body):
        return edits
    tops = [n for n in body if isinstance(n, (ast.Import, ast.ImportFrom))]
    doc = body[0] if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant) else None
    last = tops[-1] if tops else doc
    if last is not None:
        edits.append(_after_stmt(src, last, f"from {MODULE} import Video"))
    else:
        edits.append(Edit(src.rel, 0, 0, f"from {MODULE} import Video\n"))
    return edits


# ---------------------------------------------------------------- reading the code
def _uses(node, names: set) -> bool:
    return any(isinstance(n, ast.Name) and n.id in names for n in ast.walk(node))


class Timeline:
    """A video's parts as the slide's construct() has them."""

    def __init__(self, m, scene: dict, obj: dict):
        self.src, self.fn = m._construct(scene)
        src, _, top, stmt = m.planner._creation(obj)
        self.var = _assigned_name(stmt, top)
        self.pauses = []                       # {"time", "node", "stmt", "between", "stop", "name", "text", "textNode"}
        self.end = None                        # the play_to_end() statement
        self.ok = self.var is not None and src is self.src and stmt in self.fn.body
        if not self.ok:
            return
        body = self.fn.body
        plays = [(i, c) for i, s in enumerate(body) if (c := play_call(s, self.var))]
        others = sum(isinstance(n, ast.Attribute) and n.attr in ("play_to", "play_to_end", "go_to")
                     and isinstance(n.value, ast.Name) and n.value.id == self.var for n in ast.walk(self.fn))
        self.ok = others == len(plays)         # one in a loop, or played along with something else: not a plain list
        for j, (i, c) in enumerate(plays):
            if c.func.attr == "play_to_end":
                self.end = body[i]
                self.ok &= j == len(plays) - 1
                continue
            t = c.args[0] if c.args else None
            if not (isinstance(t, ast.Constant) and isinstance(t.value, (int, float))):
                self.ok = False
                return
            limit = plays[j + 1][0] if j + 1 < len(plays) else len(body)
            k = next((k for k in range(i + 1, limit) if isinstance(body[k], ast.Expr)
                      and is_self(body[k].value, "next_slide")), None)
            p = {"time": float(t.value), "node": t, "stmt": body[i], "between": body[i + 1:k] if k else [],
                 "stop": body[k] if k else None, "name": None, "text": "", "textNode": None}
            for s in p["between"]:
                root = s.value if isinstance(s, ast.Assign) and isinstance(s.targets[0], ast.Name) else None
                while isinstance(root, ast.Call) and isinstance(root.func, ast.Attribute):
                    root = root.func.value
                if isinstance(root, ast.Call) and ast.unparse(root.func) == "Text" and root.args \
                        and isinstance(root.args[0], ast.Constant) and isinstance(root.args[0].value, str):
                    p.update(name=s.targets[0].id, text=root.args[0].value, textNode=root.args[0])
                    break
            self.pauses.append(p)


def info(m, scene: dict, obj: dict) -> dict:
    """What the editor shows for a video: its file, length, and pauses (None when the code is not laid out as above)."""
    out = {"path": obj.get("path"), "duration": obj.get("duration"), "sound": obj.get("sound"), "pauses": None}
    try:
        t = Timeline(m, scene, obj)
        if t.ok and t.end is not None:
            out["pauses"] = [{"time": p["time"], "text": p["text"].replace("\n", " ")} for p in t.pauses]
    except (EditError, SyntaxError, KeyError, OSError):
        pass
    return out


def file_info(path: str) -> dict:
    """What a video file holds: {ok, duration, aspect, rotation, sound}. `aspect` is width / height as it is shown, once
    turned `rotation` degrees clockwise (a phone held upright films on its side)."""
    import av
    try:
        with av.open(path) as f:
            if not f.streams.video:
                return {"ok": False, "error": f"{Path(path).name} has no video in it"}
            s = f.streams.video[0]
            length = float(s.duration * s.time_base) if s.duration else (f.duration or 0) / av.time_base
            frame = next(f.decode(s), None)
            if frame is None or length <= 0:
                return {"ok": False, "error": f"{Path(path).name} has no pictures in it"}
            turn = -round((getattr(frame, "rotation", 0) or 0) / 90) * 90 % 360
            wide, high = (frame.height, frame.width) if turn % 180 else (frame.width, frame.height)
            return {"ok": True, "duration": length, "aspect": wide / high, "rotation": turn, "sound": bool(f.streams.audio)}
    except (av.error.FFmpegError, OSError) as exc:
        return {"ok": False, "error": f"{Path(path).name} cannot be read: {exc}"}


# ---------------------------------------------------------------- writing it
class _Writer:
    def __init__(self, m, fn, indent: str):
        self.m, self.indent = m, indent
        self.used = {n.id for n in ast.walk(fn) if isinstance(n, ast.Name)}

    def name(self, base: str) -> str:
        i = 1
        while f"{base}{i}" in self.used:
            i += 1
        self.used.add(f"{base}{i}")
        return f"{base}{i}"

    def note(self, text: str) -> tuple[str, list[str]]:
        """(name, lines) of a pause's text: near the bottom of the slide, in the deck's font and colour."""
        text = wrapped(text)
        name = self.name("note")
        code = self.m._insert_code("text", {"value": text})
        y = -3.2 + 0.28 * text.count("\n")
        code = code[:code.rindex(".move_to(")] + f".move_to((0, {fmt(y)}, 0))"
        return name, [f"{name} = {code}  # manimble", f"self.play(FadeIn({name}), run_time=0.4)"]

    def pause(self, var: str, time: float, text: str) -> list[str]:
        lines = [f"self.play({var}.play_to({fmt(time)}))"]
        if not text.strip():
            return lines + ["self.wait(0.1)", "self.next_slide()"]
        name, note = self.note(text)
        return lines + note + ["self.next_slide()", f"self.play(FadeOut({name}), run_time=0.3)"]

    def block(self, lines: list[str]) -> str:
        return "".join(f"{self.indent}{ln}\n" for ln in lines)


def wrapped(text: str) -> str:
    """A pause's text in lines that fit the slide's width at the size it is written in."""
    return "\n".join(textwrap.fill(ln, 50) for ln in text.strip().splitlines())


def _clean(pauses) -> list[dict]:
    out = []
    for p in pauses or []:
        out.append({"time": round(float(p["time"]), 3), "text": str(p.get("text") or "").strip(), "id": p.get("id")})
    out.sort(key=lambda p: p["time"])
    for a, b in zip(out, out[1:]):
        if b["time"] - a["time"] < MIN_GAP:
            raise EditError(f"two pauses are at {fmt(b['time'])} s: move or remove one")
    if out and out[0]["time"] < MIN_GAP:
        raise EditError("the first pause is at the very start of the video: move it later")
    return out


def _finish(m, name: str, edits: list[Edit], label: str, stop: int) -> dict:
    """Write the edits, render the slide, and take them back if it does not render."""
    try:
        written = m.project.apply(edits)
        m._sig_at = 0
    except Exception as exc:                              # noqa: BLE001
        return {"ok": False, "error": f"could not patch source: {exc}"}
    new = m.render_now(name, interactive=True)
    if "error" in new:
        m._rollback(written)
        m.results.pop(name, None)
        m.render_now(name, interactive=True)
        return {"ok": False, "error": new["error"]}
    m._commit(label, written)
    return {"ok": True, "message": label, "stop": min(stop, len(new["data"]["stops"]) - 1), "changed": m.last_changed}


def insert(m, req: dict) -> dict:
    """Put a video (`file`, in the deck folder) on build `stop` of a slide, pausing at `pauses` ([{time, text}]): the
    build gets the video up to its first pause, and a new build follows for each part after that."""
    with m.edit_lock:
        m._settle()
        name = req["scene"]
        rec = m.fresh_record(name)
        if "error" in rec:
            return {"ok": False, "error": rec["error"]}
        stops = rec["data"]["stops"]
        k = max(0, min(int(req.get("stop", 0)), len(stops) - 1))
        try:
            from .core import _insert_where
            pauses = _clean(req.get("pauses"))
            src, fn = m._construct(m.scene(name))
            if k < len(stops) - 1:                        # the parts go before the next_slide() that ends the build
                call, _ = m._build_notes_call(src, fn, stops, k + 1)
                ender = src.parent[call]
                indent = " " * ender.col_offset
            else:
                ender, indent = None, " " * fn.body[-1].col_offset
            w = _Writer(m, fn, indent)
            var = w.name("video")
            # fills an empty slide; beside other things it starts out smaller. `aspect` is width / height
            frame = rec["data"]["frame"]
            aspect = float(req.get("aspect") or file_info(str(Path(m.deck) / req["file"])).get("aspect") or 16 / 9)
            width = min(frame[0], frame[1] * aspect)
            if stops[k]["visible"]:
                width *= 0.6
            lines = [ln for p in pauses for ln in w.pause(var, p["time"], p["text"])] + [f"self.play({var}.play_to_end())"]
            if ender is not None:
                at = src.line_starts[ender.lineno - 1]
                parts = Edit(src.rel, at, at, w.block(lines))
            else:
                parts = _after_stmt(src, fn.body[-1], w.block(lines).strip())
            # the video itself goes where any insert does, so it is there from the build's first frame
            silent = "" if req.get("sound", True) else ", sound=False"
            code = f"Video({py_str(req['file'])}{silent}).set(width={fmt(width)}).move_to((0, 0, 0))"
            site = stops[k].get("site") if k < len(stops) - 1 else None
            add, _ = m.planner.plan_insert(m.scene(name), k, len(stops), code, site, **_insert_where(stops, k))
            line = f"self.add({code})  # manimble"
            add.text = add.text.replace(line, f"{var} = {code}  # manimble\n{indent}self.add({var})  # manimble")
            # edits at one offset land in reverse order: the video's line ends up above its parts
            edits = [parts, add] + ensure_module(m.project, src)
        except (EditError, KeyError, ValueError) as exc:
            return {"ok": False, "error": f"The video cannot be added here: {exc}"}
        n = len(pauses)
        return _finish(m, name, edits, "insert video" + (f" with {n} pause{'s' if n != 1 else ''}" if n else ""), k)


def set_pauses(m, req: dict) -> dict:
    """Change the pauses of the video `oid`: `pauses` is the whole new list, [{time, text, id?}], where `id` is the
    place of a pause it already has (its build, and what was added to it, stays); the others are new, and a pause
    that is not listed goes, with its text. `sound` (true or false) turns the video's sound on or off."""
    with m.edit_lock:
        m._settle()
        name = req["scene"]
        rec = m.fresh_record(name)
        if "error" in rec:
            return {"ok": False, "error": rec["error"]}
        req, gone = m._resolve_ids(name, rec, req)
        if gone:
            return {"ok": False, "error": gone}
        obj = rec["data"]["objects"].get(str(req["oid"]))
        if obj is None or obj["kind"] != "video":
            return {"ok": False, "error": "the video is no longer on the slide"}
        try:
            t = Timeline(m, m.scene(name), obj)
            if not t.ok or t.end is None:
                raise EditError("its play_to() calls are not a plain list in construct(); change them in the source")
            edits = _pause_edits(m, t, _clean(req.get("pauses")))
            if req.get("sound") is not None and obj.get("sound") is not None and bool(req["sound"]) != obj["sound"]:
                edits += _sound_edits(m, obj, bool(req["sound"]))
        except (EditError, KeyError, ValueError) as exc:
            return {"ok": False, "error": f"The pauses cannot be changed: {exc}"}
        if not edits:
            return {"ok": True, "message": "no change"}
        return _finish(m, name, edits, "change the video", int(req.get("stop", 0)))


def _sound_edits(m, obj: dict, on: bool) -> list[Edit]:
    src, call, _, _ = m.planner._creation(obj)
    kw = next((k for k in call.keywords if k.arg == "sound"), None)
    if kw is not None:
        a, b = src.span(kw.value)
        return [Edit(src.rel, a, b, str(on))]
    return [insert_kwarg(src, call, "sound", str(on))]


def _pause_edits(m, t: Timeline, want: list[dict]) -> list[Edit]:
    src, body = t.src, t.fn.body
    ids = [p["id"] for p in want if p["id"] is not None]
    if ids != sorted(set(ids)) or any(not 0 <= i < len(t.pauses) for i in ids):
        raise EditError("a pause was moved past another one; remove it and add it at the new time instead")
    w = _Writer(m, t.fn, " " * t.end.col_offset)
    edits: list[Edit] = []
    cut: set[int] = set()

    def cut_stmt(s, text: str = ""):
        if id(s) not in cut:
            cut.add(id(s))
            a, b = _stmt_lines(src, s)
            edits.append(Edit(src.rel, a, b, text))

    def cut_note(p):
        """The pause's text and the statements that show, hide or place it."""
        if p["name"]:
            for s in body:
                root = _chain_root(s.value) if isinstance(s, ast.Expr) else None
                own = isinstance(s, ast.Assign) and isinstance(s.targets[0], ast.Name) and s.targets[0].id == p["name"]
                if not _uses(s, {p["name"]}):
                    continue
                shows = is_self(getattr(s, "value", None), "play") and len(s.value.args) == 1 \
                    or is_self(getattr(s, "value", None), "add") and len(s.value.args) == 1
                if not (own or shows or isinstance(root, ast.Name) and root.id == p["name"]):
                    raise EditError(f"the text {p['name']} is used elsewhere in the slide's code")
                cut_stmt(s)

    new = [p for p in want if p["id"] is None]
    for i, p in enumerate(t.pauses):
        keep = next((q for q in want if q["id"] == i), None)
        if keep is None:
            if p["stop"] is None or ast.unparse(p["stop"].value) != "self.next_slide()":
                kw = p["stop"].value.keywords if p["stop"] is not None else []
                if p["stop"] is None or any(k.arg != "notes" for k in kw):
                    raise EditError(f"the pause at {fmt(p['time'])} s has no plain next_slide() after it")
            cut_note(p)
            for s in p["between"]:
                if ast.unparse(s) == "self.wait(0.1)":
                    cut_stmt(s)
            cut_stmt(p["stmt"])
            cut_stmt(p["stop"])
            continue
        if abs(keep["time"] - p["time"]) > 1e-6:
            a, b = src.span(p["node"])
            edits.append(Edit(src.rel, a, b, fmt(keep["time"])))
        if keep["text"] == " ".join(p["text"].split("\n")).strip():
            continue
        if p["name"] and keep["text"]:
            a, b = src.span(p["textNode"])
            edits.append(Edit(src.rel, a, b, py_str(wrapped(keep["text"]))))
        elif p["name"]:
            cut_note(p)
            at = _stmt_lines(src, p["stmt"])[1]
            edits.append(Edit(src.rel, at, at, w.block(["self.wait(0.1)"])))
        else:
            if p["stop"] is None:
                raise EditError(f"the pause at {fmt(p['time'])} s has no next_slide() after it")
            name, lines = w.note(keep["text"])
            a, b = _stmt_lines(src, p["stop"])
            edits.append(Edit(src.rel, a, a, w.block(lines)))
            edits.append(Edit(src.rel, b, b, w.block([f"self.play(FadeOut({name}), run_time=0.3)"])))
    # a new pause goes before the part that plays through its time
    later = [(next(q["time"] for q in want if q["id"] == i), t.pauses[i]["stmt"]) for i in ids] + [(float("inf"), t.end)]
    groups: dict = {}
    for p in new:
        host = next(s for at, s in later if at > p["time"])
        groups.setdefault(id(host), (host, []))[1].extend(w.pause(t.var, p["time"], p["text"]))
    # first in the list: of two insertions at one place, the later one ends up above (a text's FadeOut, here)
    return [Edit(src.rel, at, at, w.block(lines)) for host, lines in groups.values()
            for at in [_stmt_lines(src, host)[0]]] + edits
