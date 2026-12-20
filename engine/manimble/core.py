"""manimble server: HTTP API + render scheduling + source patching."""

from __future__ import annotations

import ast
import concurrent.futures
import copy
import difflib
import hashlib
import itertools
import json
import math
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import traceback
from pathlib import Path

from . import video
from .srcedit import (BLANK_CELLS, BOX_PAD, EditError, Planner, Project, Src, _stmt_lines, box_tag, ensure_helpers, fmt, py_str, py_tex,
                      CHAR_STYLES, insert_kwarg, map_ranges, t2_literals, remove_kwargs, unwrap_soft, vec_expr, wrap_soft)

HERE = Path(__file__).resolve().parent


# ------------------------------------------------------------------ worker

class Cancelled(Exception):
    """The job was cancelled from the app (the busy pill's X)."""


CANCELLED = "cancelled"


class WorkerProc:
    """A long-lived manim process speaking JSON lines."""

    def __init__(self, python: str, deck: str, worker_name: str, media_root: Path | None = None):
        self.python, self.deck = python, deck
        # Manim caches generated Text/TeX SVGs by content under media_dir.
        # Independent workers rendering different slides concurrently can
        # otherwise delete each other's temporary SVGs while parsing them.
        # The cache lives with the deck's render cache so it outlives the working copy: a fresh
        # directory means every formula goes through LaTeX again before the first edit of each slide.
        root = media_root if media_root is not None else Path(deck).parent / "media" / "manimble"
        self.media_dir = str(root / worker_name)
        self.lock = threading.Lock()
        self.proc = None
        self.renders = 0            # renders by the current process: its first one pays the imports and caches
        self.active = False         # a request is waiting for the process's reply
        self.killed = False         # `kill` ended the request in flight: it reports "cancelled", not a retry
        self.closed = False         # the deck was closed: no process is started again

    def _start(self):
        self.renders = 0
        env = os.environ.copy()
        env["MANIMBLE_MEDIA_DIR"] = self.media_dir
        env["MANIMBLE_SHARED_MEDIA"] = str(Path(self.media_dir).parent / "shared")   # SVGs every worker may reuse
        self.proc = subprocess.Popen(
            [self.python, str(HERE / "worker.py"), self.deck],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=None,
            text=True, bufsize=1, encoding="utf-8", env=env,
        )

    def request(self, req: dict, on_progress=None) -> dict:
        """`on_progress` gets the worker's interim {"step": n} lines (renders only) before the reply."""
        with self.lock:
            self.killed = False
            try:
                for attempt in (0, 1):
                    if self.closed:
                        return {"error": CANCELLED}
                    if self.proc is None or self.proc.poll() is not None:
                        self._start()
                    try:
                        self.proc.stdin.write(json.dumps(req) + "\n")
                        self.proc.stdin.flush()
                        self.active = True
                        while True:
                            line = self.proc.stdout.readline()
                            if not line:
                                break
                            obj = json.loads(line)
                            if "progress" in obj and len(obj) == 1:
                                if on_progress:
                                    on_progress(obj["progress"])
                                continue
                            return obj
                    except (BrokenPipeError, OSError):
                        pass
                    self.proc = None
                    if self.killed:
                        return {"error": CANCELLED}
                return {"error": "render worker died"}
            finally:
                self.active = False

    def kill(self) -> bool:
        """End the request in flight (if any) at once: it returns {"error": "cancelled"} and the next request
        starts a fresh process. Takes no lock, so it works while `request` holds it."""
        proc = self.proc
        if not self.active or proc is None or proc.poll() is not None:
            return False
        self.killed = True
        try:
            proc.kill()
        except OSError:
            return False
        return True

    def close(self):
        self.closed = True
        proc = self.proc
        if proc and proc.poll() is None:
            proc.terminate()

    def restart(self):
        """Stop the process after its current request; the next request starts a fresh one (re-reading manim.cfg)."""
        with self.lock:
            if self.proc and self.proc.poll() is None:
                self.proc.terminate()
                try:
                    self.proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
            self.proc = None


# ------------------------------------------------------------------- state

def _merged(ranges) -> list:
    """[start, end] ranges sorted, with overlapping and touching ones joined."""
    out = []
    for a, b in sorted((int(a), int(b)) for a, b in ranges if int(b) > int(a)):
        if out and a <= out[-1][1]:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    return out


def _color_runs(runs) -> list:
    """[start, end, colour] ranges sorted, upper-case, with touching ones of one colour joined."""
    out = []
    for a, b, c in sorted((int(a), int(b), str(c).upper()) for a, b, c in runs if int(b) > int(a)):
        if out and a <= out[-1][1] and c == out[-1][2]:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b, c])
    return out


class UndoConflict(Exception):
    """Undo or redo would overwrite lines changed since (by an agent, another editor): the files it names."""


def _merge3(base: bytes, ours: bytes, theirs: bytes) -> bytes | None:
    """`ours` (the file as it is now) with the changes that take `base` to `theirs` (what undo or redo wants)
    applied line by line; None when a change meets lines that changed since `base`."""
    b, o, t = (x.decode("utf-8").splitlines(keepends=True) for x in (base, ours, theirs))
    mine = [op for op in difflib.SequenceMatcher(None, b, o, autojunk=False).get_opcodes() if op[0] != "equal"]
    equal = [op for op in difflib.SequenceMatcher(None, b, o, autojunk=False).get_opcodes() if op[0] == "equal"]

    def where(i: int) -> int | None:
        """Where line `i` of `base` (or the end, i == len) is in `ours`, when it is unchanged there."""
        for _, i1, i2, j1, _ in equal:
            if i1 <= i < i2:
                return j1 + i - i1
        return len(o) if i == len(b) and not any(i1 == len(b) for _, i1, _, _, _ in mine) else None

    out, at = [], 0
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, b, t, autojunk=False).get_opcodes():
        if tag == "equal":
            continue
        # lines this change replaces, and the line it goes in front of, must be as they were
        if any(m1 < max(i2, i1 + 1) and i1 < max(m2, m1 + 1) for _, m1, m2, _, _ in mine):
            return None
        start = where(i1)
        if start is None or start < at:
            return None
        if any(where(i) != start + i - i1 for i in range(i1, i2)):
            return None
        out += o[at:start] + t[j1:j2]
        at = start + (i2 - i1)
    out += o[at:]
    return "".join(out).encode("utf-8")


def _insert_where(stops: list, i: int) -> dict:
    """What plan_insert needs to put an element in build `i`'s clip: where the build's last play()/wait() is, and the
    next_slide() that ended the build before it."""
    return {"anim": stops[i].get("anim"), "prev": stops[i - 1].get("site") if i > 0 else None}


TEXT_OPS = ("text", "wrap", "font", "color", "style", "table", "delete", "decorate", "highlight", "align", "columns",
            "spacing", "clear_format")


class Manimble:
    def __init__(self, deck: str, python: str, cache: str | None = None):
        self.project = Project(deck)
        self.deck = self.project.dir
        self.python = python
        self.planner = Planner(self.project)
        self.cache_dir = Path(cache) if cache else Path(self.deck) / ".manimble"
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        (self.cache_dir / ".gitignore").write_text("*\n")
        media_root = self.cache_dir / "media"
        self.render_worker = WorkerProc(python, self.deck, "background", media_root)
        self.aux_worker = WorkerProc(python, self.deck, "auxiliary", media_root)
        self.on_event = None
        self.closed = False
        self.lock = threading.RLock()           # guards the tables below
        self.edit_lock = threading.RLock()      # serialises edits
        self.settle_cv = threading.Condition()  # an optimistic edit's verifying render is still running
        self._settling = False
        self.scene_locks: dict = {}             # one render per scene at a time
        self.edit_worker = WorkerProc(python, self.deck, "interactive", media_root)   # edits never wait behind background renders
        self.zoom_worker = WorkerProc(python, self.deck, "zoom", media_root)  # sharp tiles of a zoomed slide; starts at first use
        self._cancel = threading.Event()        # set by `cancel`: jobs stop at their next check (see `check_cancel`)
        self._job_procs: set = set()            # subprocesses of cancellable jobs (manim builds, ffmpeg), to kill
        self.scenes: list[dict] = []            # ordered scene descriptors (the slides of the talk)
        self.all_scenes: list[dict] = []        # every scene class found, including ones not in order.txt
        self.results: dict[str, dict] = {}      # name -> {"key","dir","data"} or {"error"}
        self.queue: list[str] = []
        self.rendering: set = set()
        self.history: list[dict] = []
        self.redo: list[dict] = []
        self._undo_seq = 0          # numbers each undo step, so `undo_merge` can tell which came after a mark
        self.last_changed: dict = {}
        self._render_seq = itertools.count(int(time.time()) % 100000 * 1000)
        self._idents: dict[str, dict] = {}      # scene -> {record dir: each object's identity} (see `_remember`)
        self.cv = threading.Condition()
        self.refresh_scenes()
        # keys of the untouched deck: slides already built from it count as up to date
        self.baseline_keys = {s["name"]: self.scene_key(s) for s in self.scenes}
        for s in self.scenes:
            self._load_disk(s["name"])
        threading.Thread(target=self._loop, daemon=True).start()
        for w in (self.edit_worker, self.aux_worker):      # import manim now, not at the first click
            threading.Thread(target=w.request, args=({"cmd": "ping"},), daemon=True).start()
        self.enqueue_all()

    def close(self):
        """The deck is closed: nothing more is rendered or reported. The render cache is kept by the deck's path, so
        a render finishing after this would throw away the pictures of the same deck opened again."""
        self.closed = True
        self.on_event = lambda ev: None
        with self.cv:
            self.queue.clear()
            self.cv.notify_all()
        self.render_worker.close()
        self.aux_worker.close()
        self.edit_worker.close()
        self.zoom_worker.close()

    # -------------------------------------------------------- cancelling
    def cancel(self) -> dict:
        """Stop whatever the app is waiting on: the busy pill's X. Sets the cancel flag (long jobs check it between
        slides and give up with "cancelled"), kills the build or encode subprocess running, and kills the interactive
        worker's render in flight (its request returns "cancelled"; the slide keeps its last result). Background
        pre-rendering of other slides carries on."""
        self._cancel.set()
        for proc in list(self._job_procs):
            try:
                proc.kill()
            except OSError:
                pass
        killed = self.edit_worker.kill()
        return {"ok": True, "killed": killed}

    def job_start(self):
        """A cancellable job begins: an earlier, unused cancel request no longer counts."""
        self._cancel.clear()

    def check_cancel(self):
        if self._cancel.is_set():
            raise Cancelled(CANCELLED)

    def _run_cancellable(self, args: list, **kw) -> int:
        """Run a subprocess that `cancel` may kill; returns its exit code (raises Cancelled if it was killed)."""
        self.check_cancel()
        proc = subprocess.Popen(args, **kw)
        self._job_procs.add(proc)
        try:
            proc.wait()
        finally:
            self._job_procs.discard(proc)
        self.check_cancel()
        return proc.returncode

    # ----------------------------------------------------------- scenes
    def refresh_scenes(self):
        found = self.project.scenes()
        rows = []
        for n, rel, l, e in found:
            try:
                src = self.project.src(rel)
                a = src.line_starts[l - 1]
                b = src.line_starts[l] if l < len(src.line_starts) else len(src.data)
                hidden = self.HIDDEN_MARK in src.data[a:b].decode("utf-8", "replace")
            except Exception:                       # noqa: BLE001
                hidden = False
            rows.append({"name": n, "file": rel, "line": l, "end": e, "module": rel[:-3], "hidden": hidden})
        order_file = os.path.join(self.deck, "order.txt")
        listed = rows
        if os.path.exists(order_file):
            with open(order_file, encoding="utf-8") as fh:
                names = fh.read().split()
            by_name = {r["name"]: r for r in rows}
            listed = [by_name[n] for n in dict.fromkeys(names) if n in by_name]
        with self.lock:
            self.all_scenes = rows
            self.scenes = listed

    def scene(self, name: str) -> dict:
        for s in self.all_scenes:
            if s["name"] == name:
                return s
        raise KeyError(name)

    HIDDEN_MARK = "# manimble hidden"

    def visible_scenes(self) -> list:
        """The slides of the show that are not hidden (what a slideshow, the presenter and exports use)."""
        return [s for s in self.scenes if not s.get("hidden")]

    def _signature(self):
        """Cheap fingerprint (mtimes/sizes) of every file a scene could depend on."""
        now = time.time()
        if now - getattr(self, "_sig_at", 0) < 0.4:
            return self._sig
        parts = []
        for rel in self.project.py_files():
            st = os.stat(os.path.join(self.deck, rel))
            parts.append((rel, st.st_mtime_ns, st.st_size))
        assets = Path(self.deck).parent / "assets"
        if assets.is_dir():
            for p in assets.rglob("*"):
                if p.is_file():
                    st = p.stat()
                    parts.append((str(p), st.st_mtime_ns, st.st_size))
        cfg = os.path.join(self.deck, "manim.cfg")
        parts.append(("manim.cfg", os.path.getmtime(cfg) if os.path.exists(cfg) else 0, 0))
        parts.append(("order", os.path.getmtime(os.path.join(self.deck, "order.txt")) if os.path.exists(os.path.join(self.deck, "order.txt")) else 0, 0))
        self._sig, self._sig_at = tuple(parts), now
        return self._sig

    def scene_key(self, s: dict) -> str:
        sig = self._signature()
        cache = self.__dict__.setdefault("_keys", {})
        hit = cache.get(s["name"])
        if hit and hit[0] == sig:
            return hit[1]
        key = self._scene_key(s)
        cache[s["name"]] = (sig, key)
        return key

    def _scene_key(self, s: dict) -> str:
        """Hash of everything that can change how this scene renders."""
        h = hashlib.sha1(b"manimble-engine-6")
        scene_names = {x["name"] for x in self.all_scenes}
        scene_files = {x["file"] for x in self.all_scenes}
        for rel in self.project.py_files():
            try:
                src = self.project.src(rel)
            except SyntaxError:
                # mid-edit or a typo: its own slides re-render (and show the error), other slides only when it
                # is a module they share
                if rel == s["file"] or rel not in scene_files:
                    h.update(self.project.read(rel))
                continue
            data = src.data
            if rel == s["file"]:
                # the scene's own class in full; all other scene classes blanked out
                spans = []
                for node in src.tree.body:
                    if isinstance(node, ast.ClassDef) and node.name in scene_names:
                        a = src.off(node.lineno, node.col_offset)
                        b = src.off(node.end_lineno, node.end_col_offset)
                        if node.name == s["name"]:
                            alt = self._alt_text_stmt(node)     # alt text never changes the picture
                            if alt is None:
                                h.update(data[a:b])
                            else:
                                c, d = _stmt_lines(src, alt)
                                h.update(data[a:c])
                                h.update(data[d:b])
                        spans.append((a, b))
                keep = bytearray(data)
                for a, b in sorted(spans, reverse=True):
                    del keep[a:b]
                h.update(bytes(keep))
            else:
                if any(isinstance(n, ast.ClassDef) and n.name in scene_names for n in src.tree.body):
                    # another scene module: only its non-scene code could matter, and scenes don't import it
                    continue
                h.update(data)
        cfg = Path(self.deck) / "manim.cfg"
        if cfg.is_file():
            h.update(cfg.read_bytes())          # background colour, resolution, ...
        assets = Path(self.deck).parent / "assets"
        if assets.is_dir():
            for p in sorted(assets.rglob("*")):
                if p.is_file():
                    st = p.stat()
                    h.update(f"{p.relative_to(assets)}:{st.st_size}:{int(st.st_mtime)}".encode())
        return h.hexdigest()

    # ------------------------------------------------ files a render read
    # The key covers the deck's own modules, manim.cfg and assets/. A slide can also read other files: a module in
    # a folder of the deck, a data file beside it. Each render keeps the size and time of every file it read, and
    # it is up to date only while those are unchanged.
    def _read_files(self, deps) -> list:
        own = {os.path.join(self.deck, rel) for rel in self.project.py_files()}
        return sorted(p for p in set(deps) if p not in own)

    @staticmethod
    def _stats(paths) -> list:
        out = []
        for p in paths:
            try:
                st = os.stat(p)
                out.append([p, st.st_size, st.st_mtime_ns])
            except OSError:
                out.append([p, -1, 0])
        return out

    def _reads_fresh(self, rec: dict) -> bool:
        """Whether every file the render read is as it was then (records from before this was kept: yes)."""
        seen = rec.get("read_stats")
        return seen is None or self._stats([p for p, _, _ in seen]) == seen

    def _reads_digest(self, name: str) -> str:
        """The files the slide's last render read, as they are now: part of an animation build's stamp."""
        with self.lock:
            seen = (self.results.get(name) or {}).get("read_stats") or []
        if not seen:
            return ""
        return "+" + hashlib.sha1(json.dumps(self._stats([p for p, _, _ in seen])).encode()).hexdigest()[:12]

    # ------------------------------------------------------- disk cache
    def _load_disk(self, name: str):
        f = self.cache_dir / name / "data.json"
        if f.exists():
            try:
                res = json.loads(f.read_text())
                # Render failures can be transient (for example, concurrent
                # Manim workers racing over a generated SVG). Retry them on
                # the next deck open instead of preserving a dead-end error.
                if "error" not in res:
                    self._number(res["data"])
                    self.results[name] = res
                    self._remember(name, res)
            except Exception:
                pass

    def status(self, name: str) -> str:
        with self.lock:
            r = self.results.get(name)
        if name in self.rendering:
            return "rendering"
        if r is None:
            return "queued" if name in self.queue else "pending"
        try:
            key = self.scene_key(self.scene(name))
        except KeyError:                    # renamed or deleted since the caller listed it
            return "missing"
        fresh = self._reads_fresh(r) and self._on_disk(name, r)      # (pictures gone from the cache: drawn again)
        if "error" in r and r.get("key") == key and fresh:
            return "error"
        if r.get("key") != key or not fresh:
            return "queued" if name in self.queue else "stale"
        return "ready"

    # -------------------------------------------------------- rendering
    def enqueue(self, name: str, front: bool = False):
        with self.cv:
            if name in self.queue:
                if front:
                    self.queue.remove(name)
                    self.queue.insert(0, name)
                return
            self.queue.insert(0, name) if front else self.queue.append(name)
            self.cv.notify()

    def enqueue_all(self):
        for s in self.scenes:
            if self.status(s["name"]) in ("pending", "stale"):
                self.enqueue(s["name"])

    def _on_disk(self, name: str, rec: dict) -> bool:
        """Whether a render's pictures are still in the cache."""
        stops = (rec.get("data") or {}).get("stops")
        return not stops or (self.cache_dir / name / rec["dir"] / stops[-1]["png"]).exists()

    @staticmethod
    def _number(data: dict):
        """`nth`: (place, count) of each object among those one call of the slide's code made with the same text."""
        same: dict = {}
        for oid in sorted(data["objects"], key=int):
            o = data["objects"][oid]
            if o.get("frames") and o["kind"] in ("text", "tex"):
                fr = o["frames"][-1]
                same.setdefault((fr["file"], tuple(fr["pos"]), o["kind"], o["value"]), []).append(o)
        for alike in same.values():
            for i, o in enumerate(alike):
                o["nth"] = [i, len(alike)]

    def _loop(self):
        while True:
            with self.cv:
                while not self.queue and not self.closed:
                    self.cv.wait()
                if self.closed:
                    return
                name = self.queue.pop(0)
            try:
                self.render_now(name)
                send = self.on_event
                if send:
                    send({"event": "rendered", "name": name})
            except KeyError:
                pass                        # the slide was renamed or deleted while it waited
            except Exception:
                traceback.print_exc()

    def render_now(self, name: str, interactive: bool = False, force: bool = False) -> dict:
        """Render a scene (blocking). Returns the stored result record.

        interactive=True uses a dedicated worker so user edits are not queued behind the
        background pre-rendering of other slides."""
        with self.lock:
            lock = self.scene_locks.setdefault(name, threading.RLock())
        with lock:
            s = self.scene(name)
            key = self.scene_key(s)
            cur = self.results.get(name)
            if cur and cur.get("key") == key and "error" not in cur and not cur.get("stale_meta") and not force \
                    and self._reads_fresh(cur) and self._on_disk(name, cur):
                return cur
            self.rendering.add(name)
            try:
                # each render its own folder: one forced again on the same code (stale positions, an agent's write
                # inside the fingerprint's 0.4 s) can make other objects, and the app tells renders apart by folder
                sub = f"{key[:12]}-{next(self._render_seq):x}"
                out = self.cache_dir / name / sub
                out.mkdir(parents=True, exist_ok=True)
                anchors = self._anchors()
                worker = self.edit_worker if interactive else self.render_worker
                cold = worker.renders == 0
                t_req = time.time()
                res = worker.request(
                    {"cmd": "render", "scene": name, "module": s["module"], "out": str(out)},
                    on_progress=self._progress_reporter(name, cur, cold),
                )
                if "error" not in res:
                    self._number(res)
                    res["anchors"] = anchors
                    res["cold"] = cold
                    worker.renders += 1
                    # the estimate is wall time as seen from here: worker start-up and the request on top of the
                    # worker's own measure; the timeline (fractions of that measure) is rescaled to match
                    wall = time.time() - t_req
                    inner = float(res.get("duration") or 0)
                    if wall > 0:
                        lead = max(wall - inner, 0.0)
                        res["timeline"] = [round((lead + f * inner) / wall, 4) for f in res.get("timeline", [])]
                        res["duration"] = round(wall, 3)
                dependencies = sorted(set(res.get("dependencies", [])))
                if res.get("error") == CANCELLED or self.closed:
                    return {"key": key, "error": CANCELLED, "dir": sub, "cancelled": True}
                read_stats = self._stats(self._read_files(dependencies))
                if "error" in res:
                    rec = {"key": key, "error": res["error"], "dir": sub, "read_stats": read_stats,
                           "dependencies": dependencies, "dependencies_scanned": True}
                else:
                    rec = {"key": key, "dir": sub, "data": res, "read_stats": read_stats}
                    rec["dependencies"] = dependencies
                    rec["dependencies_scanned"] = True
                    for old in (self.cache_dir / name).iterdir():
                        if old.is_dir() and old.name != sub:
                            shutil.rmtree(old, ignore_errors=True)
                with self.lock:
                    self.results[name] = rec
                if "data" in rec:
                    self._remember(name, rec)
                (self.cache_dir / name).mkdir(exist_ok=True)
                (self.cache_dir / name / "data.json").write_text(json.dumps(rec))
                if "data" in rec and b" sub=1" in self.project.read(s["file"]):
                    threading.Thread(target=self._sync_sub_count, args=(name,), daemon=True).start()
                return rec
            finally:
                self.rendering.discard(name)

    def _estimate_duration(self, prev: dict | None, cold: bool) -> float:
        """Seconds this render will probably take: the slide's last render, unless that one was a worker's cold
        first render and this one is not, then the deck's other warm renders (median), then a guess."""
        d = (prev or {}).get("data") or {}
        if d.get("duration") and (d.get("cold", False) == cold or cold):
            return float(d["duration"])
        warm = sorted(r["data"]["duration"] for r in list(self.results.values())
                      if r.get("data", {}).get("duration") and not r["data"].get("cold"))
        if warm:
            return float(warm[len(warm) // 2])
        if d.get("duration"):
            return float(d["duration"]) * 0.3
        return 6.0 if cold else 2.0

    def _progress_reporter(self, name: str, prev: dict | None, cold: bool):
        """`render_progress` events for one render: {"name", "step", "fraction", "elapsed", "estimate"}. `fraction`
        is where the previous render of the slide was (by time) when it reached the same step (None without one);
        `estimate` the expected duration in seconds. The first event (step 0) goes out before the worker starts,
        so the app's bar restarts on every render."""
        timeline = ((prev or {}).get("data") or {}).get("timeline") or []
        estimate = self._estimate_duration(prev, cold)
        t0 = time.time()
        last = [0.0, 0.0]                       # fraction and time of the last event sent

        def emit(step: int):
            if not self.on_event:
                return
            fraction = None
            if timeline:
                fraction = timeline[min(step, len(timeline)) - 1] if step > 0 else 0.0
                if step > len(timeline):        # longer than last time: stay near the end rather than lie
                    fraction = max(fraction, 0.98)
                fraction = min(max(fraction, 0.0), 0.995)
            if step > 0 and fraction is None:
                return                          # nothing to compare with: the bar runs on the estimate alone
            now = time.time()
            if step > 0 and fraction - last[0] < 0.02 and now - last[1] < 0.15:
                return
            last[0], last[1] = fraction or 0.0, now
            self.on_event({"event": "render_progress", "name": name, "step": step, "fraction": fraction,
                           "elapsed": round(now - t0, 3), "estimate": round(estimate, 3)})

        emit(0)
        return lambda p: emit(int(p.get("step", 0)))

    def dependency_report(self) -> dict:
        """Render any unscanned scenes and report files opened by deck code."""
        self._settle()
        failures = []
        current_workspace = Path(self.deck).absolute().parent.parent
        work_root = current_workspace.parent
        for s in self.scenes:
            with self.lock:
                rec = self.results.get(s["name"])
            stale_workspace_paths = False
            if rec and rec.get("dependencies_scanned"):
                for raw in rec.get("dependencies", []):
                    dependency = Path(raw).absolute()
                    # Render-cache records survive closing and reopening a deck,
                    # but their absolute paths refer to the previous UUID-named
                    # working copy. Rerender those scenes to collect paths from
                    # this session's workspace before packaging.
                    if dependency.is_relative_to(work_root) and not dependency.is_relative_to(current_workspace):
                        stale_workspace_paths = True
                        break
            if not rec or not rec.get("dependencies_scanned") or stale_workspace_paths:
                rec = self.render_now(s["name"], force=True)
            if "error" in rec:
                failures.append({"scene": s["name"], "error": rec["error"]})
        with self.lock:
            results = [self.results[s["name"]] for s in self.scenes if s["name"] in self.results]
        # Manimble's own output, which older render records may still list: rendered media, the workers' media
        # dirs and their shared Text/Tex SVG pool (kept with the render cache), and compiled deck modules.
        roots = [Path(self.deck).parent / "media" / "manimble", Path(self.render_worker.media_dir).parent]
        media_roots = {r for root in roots for r in (root.absolute(), root.resolve())}

        def generated_media(path: str) -> bool:
            file = Path(path)
            return file.suffix == ".pyc" or any(file.absolute().is_relative_to(root) or file.resolve().is_relative_to(root)
                                                for root in media_roots)

        paths = sorted({
            path
            for rec in results
            for path in rec.get("dependencies", [])
            if not generated_media(path)
        })
        with self.lock:
            scanned = sum(bool(self.results.get(s["name"], {}).get("dependencies_scanned")) for s in self.scenes)
        return {"dependencies": paths, "scannedScenes": scanned,
                "totalScenes": len(self.scenes), "failures": failures}

    def _anchors(self) -> dict:
        """{file: {name: [first line, last line]}} of every top-level def and class, and of the methods of those
        classes ("Class.method"), to rebase a render's source positions after lines move above or between them
        (a line added inside a class, such as its `alt_text`, moves the methods below it)."""
        defs = (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
        out = {}
        for rel in self.project.py_files():
            try:
                tree = self.project.src(rel).tree
            except SyntaxError:
                continue
            spans = {}
            for n in tree.body:
                if isinstance(n, defs):
                    spans[n.name] = [n.lineno, n.end_lineno]
                    if isinstance(n, ast.ClassDef):
                        for m in n.body:
                            if isinstance(m, defs):
                                spans[f"{n.name}.{m.name}"] = [m.lineno, m.end_lineno]
            out[rel] = spans
        return out

    def _rebased(self, data: dict) -> dict:
        """data with its objects' source positions moved to where those lines are now. Editing another
        slide in the same file leaves this one's render valid (same key) but shifts its lines, and the
        stale positions would no longer find the calls that made its objects."""
        old = data.get("anchors")
        if not old:
            return data
        moved = [f for f, h in data.get("files", {}).items()
                 if f in old and os.path.exists(os.path.join(self.deck, f)) and self.project.file_hash(f) != h]
        if not moved:
            return data
        new = self._anchors()
        shift = {}
        for f in moved:
            spans = sorted(old[f].items(), key=lambda kv: kv[1][0])
            cur = new.get(f, {})

            def delta(line, spans=spans, cur=cur):
                # inside a def or class: it moves with the innermost one holding it (a method, else its class)
                inner = [(name, a) for name, (a, b) in spans if a <= line <= b]
                if inner:
                    for name, a in sorted(inner, key=lambda t: -t[1]):
                        if name in cur:            # a renamed method: its class's move
                            return cur[name][0] - a
                    return None
                d = 0
                for name, (a, b) in spans:
                    if "." in name:
                        continue
                    if a > line:
                        break
                    if name not in cur:
                        return None
                    d = cur[name][1] - b          # module-level code after this def moves with its end
                return d
            shift[f] = delta
        data = dict(data)
        objects = copy.deepcopy(data["objects"])
        stops = [dict(st, site=copy.deepcopy(st["site"])) if st.get("site") else st for st in data["stops"]]

        def fix(frames):
            for fr in frames:
                f = shift.get(fr["file"])
                d = f(fr["pos"][0]) if f else 0
                if d:
                    fr["pos"] = [fr["pos"][0] + d, fr["pos"][1], fr["pos"][2] + d, fr["pos"][3]]
        for o in objects.values():
            fix(o["frames"])
            for ev in o.get("events", []):
                fix(ev.get("frames", []))
            if o.get("group"):
                fix(o["group"]["frames"])
        for st in stops:
            if st.get("site"):
                fix([st["site"]])
        data["objects"], data["stops"] = objects, stops
        return data

    def fresh_record(self, name: str) -> dict:
        """A record whose positional metadata matches the files on disk."""
        rec = self.render_now(name, interactive=True)
        data = rec.get("data")
        if data:
            stale = any(self.project.file_hash(f) != h for f, h in data["files"].items()
                        if os.path.exists(os.path.join(self.deck, f)))
            if stale:
                rec["stale_meta"] = True
                rec = self.render_now(name, interactive=True)
                rec.pop("stale_meta", None)
        if "data" in rec:
            self._touch(name, rec)
        return rec

    # ------------------------------------------------- object identity
    # An object's id is its place in the order the slide's code makes objects, so an object added or removed above
    # it (an agent's edit, a delete, a paste) gives it another id. The app sends `seen`, the record dir its ids come
    # from; ids from an older record are mapped to the objects they named before the edit goes ahead.
    IDENT_KEEP = 8

    def _remember(self, name: str, rec: dict):
        """Keep what identifies each object of a record: its kind, its text and the line of code that makes it."""
        data, d = rec.get("data"), rec.get("dir")
        if not data or not d:
            return
        lines: dict = {}

        def line_of(o):
            fr = (o.get("frames") or [None])[-1]
            if not fr:
                return None
            f = fr["file"]
            if f not in lines:
                try:
                    raw = self.project.read(f)
                    ok = hashlib.sha1(raw).hexdigest() == (data.get("files") or {}).get(f)
                    lines[f] = raw.decode("utf-8", "replace").split("\n") if ok else None
                except OSError:
                    lines[f] = None
            ls, n = lines[f], fr["pos"][0]
            return ls[n - 1].strip() if ls and 0 < n <= len(ls) else None

        ident = {k: (o.get("kind"), o.get("value"), line_of(o)) for k, o in data["objects"].items()}
        with self.lock:
            table = self._idents.setdefault(name, {})
            table.pop(d, None)
            table[d] = ident
            while len(table) > self.IDENT_KEEP:
                table.pop(next(iter(table)))

    def _touch(self, name: str, rec: dict):
        """A record shown or edited again (one rendered earlier, its code back as it was) stays among those kept."""
        d = rec.get("dir")
        with self.lock:
            table = self._idents.get(name, {})
            if d in table:
                table[d] = table.pop(d)
                return
        self._remember(name, rec)

    def _map_oid(self, name: str, seen: str, oid, cur: str):
        """The id in record `cur` of the object that was `oid` in record `seen`; None when it is gone or can't be
        told apart. Unknown records leave the id as it is."""
        oid = str(oid)
        if not seen or seen == cur:
            return oid
        with self.lock:
            table = self._idents.get(name, {})
            old, new = table.get(seen), table.get(cur)
        if old is None or new is None:
            return oid
        order = lambda t: sorted(t, key=int)                                            # noqa: E731
        if [old[k][0] for k in order(old)] == [new[k][0] for k in order(new)]:
            # the same kinds of object in the same order, and at most one of them both retyped and rewritten (an
            # edit of its text): the ids still name the same objects
            redone = [k for k in old if old[k][1] != new[k][1] and old[k][2] != new[k][2]]
            if len(redone) <= 1:
                return oid
        mine = old.get(oid)
        if mine is None:
            return None
        for key in (lambda t: t, lambda t: (t[0], t[1]), lambda t: (t[0], t[2])):
            if key(mine)[-1] is None:
                continue
            was = [k for k in order(old) if key(old[k]) == key(mine)]
            now = [k for k in order(new) if key(new[k]) == key(mine)]
            if now and len(was) == len(now):
                return now[was.index(oid)]
        return None

    def _resolve_ids(self, name: str, rec: dict, req: dict):
        """`req` with its object ids (`oid`, `oids`, line anchors, `replace_image`) mapped from the record the app
        saw (`seen`) to `rec`; (None, error) when one of them no longer names an object."""
        seen, cur = req.get("seen"), rec.get("dir")
        if not seen or seen == cur:
            return req, None
        gone = "The slide changed (edited outside this view) and the object is no longer there. Select it again."
        req = copy.deepcopy(req)

        def m(v):
            n = self._map_oid(name, seen, v, cur)
            if n is None:
                raise LookupError
            return int(n) if isinstance(v, int) else n
        try:
            if req.get("oid") is not None and int(req["oid"]) >= 0:
                req["oid"] = m(req["oid"])
            if req.get("oids"):
                req["oids"] = [m(v) for v in req["oids"]]
            for k in ("startAnchor", "endAnchor", "replace_image"):
                if isinstance(req.get(k), dict) and req[k].get("oid") is not None:
                    req[k]["oid"] = m(req[k]["oid"])
        except LookupError:
            return None, gone
        return req, None

    def resolve_oids(self, req: dict) -> dict:
        """{dir, map}: the record `to` of `scene` (its current one by default) and where each of `oids` (ids in record
        `from`) is in it, null for one that is gone. The app keeps its selection on the same objects when a slide is re-rendered."""
        name = req["scene"]
        with self.lock:
            rec = self.results.get(name) or {}
        cur = req.get("to") or (rec.get("dir") if "data" in rec else None)
        if not cur:
            return {"dir": req.get("from"), "map": {str(o): str(o) for o in req.get("oids", [])}}
        return {"dir": cur, "map": {str(o): self._map_oid(name, req.get("from"), o, cur) for o in req.get("oids", [])}}

    # ------------------------------------------------------ API: reads
    def api_state(self, current: str | None = None) -> dict:
        self.refresh_scenes()
        # the slide on screen was changed behind our back (e.g. edited by Claude): re-render it right away
        if current and current in {x["name"] for x in self.all_scenes} and self.status(current) in ("pending", "stale") \
                and current not in self.rendering and current not in getattr(self, "_kicked", set()):
            self._kicked = getattr(self, "_kicked", set()) | {current}

            def kick(name=current):
                try:
                    self.render_now(name, interactive=True)
                    if self.on_event:
                        self.on_event({"event": "rendered", "name": name})
                finally:
                    self._kicked.discard(name)
            threading.Thread(target=kick, daemon=True).start()
        def summaries(scenes):
            out = []
            for s in scenes:
                st = self.status(s["name"])
                r = self.results.get(s["name"])
                item = {"name": s["name"], "file": s["file"], "line": s["line"], "status": st, "hidden": bool(s.get("hidden"))}
                if r and "data" in r:
                    item["thumb"] = str(self.cache_dir / s["name"] / r["dir"] / "thumb.jpg")
                    self._write_pics(s["name"], r)
                    item["stops"] = len(r["data"]["stops"])
                if r and "error" in r and st == "error":
                    item["error"] = r["error"]
                out.append(item)
            return out
        ordered = {s["name"] for s in self.scenes}
        unused = [s for s in self.all_scenes if s["name"] not in ordered]
        out = summaries(self.scenes)
        unused_out = summaries(unused)
        for s in self.scenes:
            if self.status(s["name"]) in ("pending", "stale"):
                self.enqueue(s["name"])
        return {
            "deck": os.path.basename(os.path.dirname(self.deck)) + "/" + os.path.basename(self.deck),
            "path": self.deck,
            "scenes": out,
            "unusedScenes": unused_out,
            "canUndo": bool(self.history), "canRedo": bool(self.redo),
            "undoLabel": self.history[-1]["label"] if self.history else "",
            "hasPresent": os.path.exists(os.path.join(self.deck, "present.sh")),
        }

    def api_scene(self, name: str, wait: bool = True) -> dict:
        self.scene(name)
        if self.status(name) in ("pending", "stale", "queued"):
            # the slide on screen jumps the queue: render it on the interactive worker right now
            with self.cv:
                if name in self.queue:
                    self.queue.remove(name)
            if self.render_now(name, interactive=True).get("cancelled"):
                return {"name": name, "status": "cancelled", "error": CANCELLED}
        deadline = time.time() + 120
        while wait and self.status(name) in ("pending", "stale", "queued", "rendering") and time.time() < deadline:
            if (self.results.get(name) or {}).get("optimistic"):
                break                        # an optimistic edit's verifying render: show the slide as edited meanwhile
            time.sleep(0.05)
        rec = self.results.get(name)
        if not rec:
            return {"name": name, "status": self.status(name)}
        if "error" in rec:
            return {"name": name, "status": "error", "error": rec["error"], "source": self.api_source(name)}
        if "anchors" not in rec["data"] and not rec.get("optimistic"):
            rec = self.fresh_record(name)        # cached before renders kept anchors: re-render if lines moved
            if "error" in rec:
                return {"name": name, "status": "error", "error": rec["error"], "source": self.api_source(name)}
        self._touch(name, rec)                   # the ids the app is about to show
        data = self._rebased(rec["data"])
        fw, fh = data["frame"]
        pw, ph = data["size"]
        counts: dict = {}
        for o in data["objects"].values():
            k = (o["frames"][-1]["file"], tuple(o["frames"][-1]["pos"]))
            counts[k] = counts.get(k, 0) + 1
        named: dict = {}                     # variable -> the objects its statement makes, for lines that follow them
        if any(o["kind"] == "line" for o in data["objects"].values()):
            for oid, o in data["objects"].items():
                if o["kind"] != "line":
                    for n in self.planner.names_of(o):
                        named.setdefault(n, []).append(int(oid))
        objects = {}
        later = {} if rec.get("optimistic") else self._offer_later(name, data)
        for oid, o in data["objects"].items():
            k = (o["frames"][-1]["file"], tuple(o["frames"][-1]["pos"]))
            info = {
                "kind": o["kind"], "value": o["value"], "fontSize": o["font_size"], "color": o["color"],
                "siblings": counts[k], "font": o.get("font"), "weight": o.get("weight"), "slant": o.get("slant"),
                "italic": o.get("italic"), "bold": o.get("bold"), "colors": o.get("colors"),
                "loc": f"{o['frames'][-1]['file']}:{o['frames'][-1]['pos'][0]}",
                "site": ":".join(map(str, [o["frames"][-1]["file"], *o["frames"][-1]["pos"]])),
                "rotation": o.get("rotation"), "dims": o.get("dims"),
                "group": o["group"]["id"] if o.get("group") else None,
                "laterBuilds": later.get(oid),
            }
            if o["kind"] in ("text", "tex"):
                info["format"] = self.planner.format_info(o)
                if o["kind"] == "text":
                    info["decorations"] = self.planner.char_decorations(o)
                frame = self.planner.frame_box(o) if o["kind"] == "text" else None
                if frame:
                    info["frame"] = [(frame["x"] + fw / 2) * pw / fw, (fh / 2 - frame["y"]) * ph / fh,
                                     (frame["x"] + frame["w"] + fw / 2) * pw / fw, (fh / 2 - frame["y"] + frame["h"]) * ph / fh]
                t = self.planner.text_target(o)
                info["textOk"] = t.kind == "node"
                if t.part is not None or t.computed:
                    info["textMade"] = True          # retyped in the code that makes it, but not wrapped or styled in part
                if t.kind == "node":
                    info["textLoc"] = f"{t.src.rel}:{t.node.lineno}"
                    if t.via:
                        info["shared"] = {"name": t.via["name"], "uses": t.via["uses"], "rel": t.via["rel"]}
                else:
                    info["textNote"] = t.note
            elif o["kind"] == "image":
                info["image"] = os.path.basename(o["value"])
                info["border"] = self.planner.border_of(o)
                if o.get("path"):
                    info["imagePath"] = o["path"]
            elif o["kind"] == "video":
                info["video"] = video.info(self, self.scene(name), o)
            else:
                info["shape"] = o["value"]
                if o["kind"] == "line" and named:
                    # redrawn every frame: the canvas moves its ends along while one of these is dragged
                    hosts = sorted({h for n in self.planner.redrawn(o) for h in named.get(n, [])})
                    if hosts:
                        info["follows"] = hosts
            objects[oid] = info
        base = str(self.cache_dir / name / rec["dir"]) + "/"
        s = self.scene(name)
        return {
            "name": name, "status": "ready", "size": [pw, ph], "frame": [fw, fh],
            "stops": [{
                "png": base + st["png"], "bg": base + st["bg"], "visible": st["visible"],
                "sprites": [dict(sp, file=base + sp["file"]) for sp in st["sprites"]],
                "lines": st.get("lines", {}),
                "cells": st.get("cells", {}),
                "glyphs": st.get("glyphs", {}),
                "xforms": st.get("xforms", {}),
            } for st in data["stops"]],
            "objects": objects,
            "source": self.api_source(name),
            "notes": self._notes_of(name),
            "buildNotes": self._build_notes_of(name, data["stops"]),
            "altText": self._alt_text_of(name),
            "optimistic": bool(rec.get("optimistic")),
            "placeholders": [{"line": p["line"], "role": p["role"], "size": p["size"],
                              "prompt": self.PLACEHOLDER_PROMPTS.get(p["role"], "Click to add text"),
                              "box": [(p["box"][0] + fw / 2) * pw / fw, (fh / 2 - p["box"][1]) * ph / fh,
                                      (p["box"][2] + fw / 2) * pw / fw, (fh / 2 - p["box"][3]) * ph / fh]}
                             for p in self._placeholders(name)],
            "font": self._font_value(),
            "textColor": self._text_color_value(),
            "theme": self._theme_value(),
        }

    def api_source(self, name: str) -> dict:
        s = self.scene(name)
        self.refresh_scenes()
        s = self.scene(name)
        try:
            src = self.project.src(s["file"])
            cls = next(n for n in src.tree.body if isinstance(n, ast.ClassDef) and n.name == name)
            text = src.data[slice(*src.span(cls))].decode("utf-8")
        except SyntaxError:
            # the file does not parse: the lines the class had when it last did
            lines = self.project.read(s["file"]).decode("utf-8", "replace").splitlines(keepends=True)
            text = "".join(lines[s["line"] - 1:s["end"]])
        return {
            "file": s["file"], "start": s["line"], "end": s["end"],
            "text": text,
            "changed": self.last_changed if self.last_changed.get("file") == s["file"] else None,
        }

    def edit_source(self, req: dict) -> dict:
        """Replace one scene class, leaving the surrounding module untouched."""
        from .srcedit import Edit
        with self.edit_lock:
            self._settle()
            self.refresh_scenes()
            name = req["scene"]
            source = self.api_source(name)
            if req.get("file") != source["file"] or req.get("expected") != source["text"]:
                return {"ok": False, "error": "Source changed since editing began. Copy your draft, then reload the slide."}
            replacement = req["text"]
            if replacement == source["text"]:
                return {"ok": True, "message": "no change"}
            src = self.project.src(source["file"])
            cls = next(n for n in src.tree.body if isinstance(n, ast.ClassDef) and n.name == name)
            a, b = src.span(cls)
            data = src.data[:a] + replacement.encode("utf-8") + src.data[b:]
            try:
                tree = ast.parse(data, filename=source["file"])
            except SyntaxError as exc:
                return {"ok": False, "error": f"{source['file']}:{exc.lineno}: {exc.msg}"}
            if not any(isinstance(n, ast.ClassDef) and n.name == name and
                       any(isinstance(m, ast.FunctionDef) and m.name == "construct" for m in n.body)
                       for n in tree.body):
                return {"ok": False, "error": f"Keep class {name} and its construct() method in this code box."}
            written = self.project.apply([Edit(source["file"], a, b, replacement)])
            self._sig_at = 0
            self._commit("edit Python source", written)
            self.refresh_scenes()
            rec = self.render_now(name, interactive=True, force=True)
            self.enqueue_all()
            return {"ok": True, "changed": self.last_changed, "error": rec.get("error")}

    # -------------------------------------------------------- API: edit
    def _commit(self, label: str, written: dict):
        self._undo_seq += 1
        entry = {"label": label, "files": {rel: (b, a) for rel, (b, a) in written.items()}, "seq": self._undo_seq}
        self.history.append(entry)
        self.redo.clear()
        self.last_changed = self._diff_lines(written)
        self._requeue_stale()
        return entry

    def _requeue_stale(self):
        """After a change to the deck's files: when a shared module (or manim.cfg) changed, every other slide is
        stale now, so render them in the background rather than when a slideshow or an export first asks for them.
        Off the calling thread: recomputing every scene's key takes ~50 ms on a long deck."""
        threading.Thread(target=self.enqueue_all, daemon=True).start()

    def _diff_lines(self, written: dict) -> dict:
        for rel, (before, after) in written.items():
            if not rel.endswith(".py") or before is None:
                continue
            a = before.decode("utf-8").split("\n")
            b = after.decode("utf-8").split("\n")
            changed = []
            for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
                if tag != "equal":
                    changed.append([j1 + 1, max(j2, j1 + 1)])
            return {"file": rel, "ranges": changed}
        return {}

    def _restore(self, written: dict, which: int) -> dict:
        """Put each file of an edit back to its state before (`which` 0) or after (1). A file changed since (by an
        agent or another editor) gets only the edit's own lines changed back; when those lines changed too, nothing
        is written and UndoConflict names the files. Returns {rel: (as written now, as it was)}."""
        plan, clash = {}, []
        for rel, pair in written.items():
            target, expected = pair[which], pair[1 - which]
            try:
                current = self.project.read(rel)
            except FileNotFoundError:
                current = None
            if current == expected or current == target:
                plan[rel] = (target, current)
                continue
            merged = None
            if None not in (target, expected, current):
                try:
                    merged = _merge3(expected, current, target)
                    if merged is not None and rel.endswith(".py"):
                        ast.parse(merged)
                except (UnicodeDecodeError, SyntaxError, ValueError):
                    merged = None
            if merged is None:
                clash.append(rel)
            else:
                plan[rel] = (merged, current)
        if clash:
            raise UndoConflict(clash)
        for rel, (data, _) in plan.items():
            self.project.write(rel, data)
        self._sig_at = 0          # file changed: drop the cached fingerprint
        if "manim.cfg" in written:
            self._restart_workers()
        return plan

    def _rollback(self, written: dict):
        """Take back an edit that did not hold. Lines an agent changed again in the meantime keep its version."""
        try:
            self._restore(written, 0)
        except UndoConflict:
            pass

    @staticmethod
    def _conflict_error(exc: UndoConflict, what: str, again: str) -> dict:
        files = ", ".join(exc.args[0])
        return {"ok": False, "error": f"Can't {what}: {files} changed since on the same lines (an agent or another "
                                      f"editor), so it was left as it is and this step dropped. {again}"}

    def _restart_workers(self):
        """manim reads manim.cfg once, when a worker imports it."""
        for w in (self.edit_worker, self.render_worker, self.aux_worker, self.zoom_worker):
            w.restart()

    def hires(self, a: dict) -> dict:
        """Sharp tiles of the slide the editor shows zoomed in: build `stop` of the render in folder `dir`, drawn
        again over `rect` (frame px) at `scale` device px per frame px. {"stale": true} when that render is no longer
        the slide's current one (an edit landed since), so the canvas keeps its own pixels."""
        name = a["scene"]
        with self.lock:
            rec = self.results.get(name)
        if not rec or "data" not in rec or rec.get("dir") != a.get("dir") or rec.get("optimistic"):
            return {"stale": True}
        out = self.cache_dir / name / rec["dir"] / "zoom"
        res = self.zoom_worker.request({
            "cmd": "hires", "scene": name, "module": self.scene(name)["module"], "stop": int(a["stop"]),
            "scale": float(a["scale"]), "rect": [float(v) for v in a["rect"]], "out": str(out),
            "files": rec["data"].get("files"),
        })
        if "error" in res or res.get("stale"):
            return res
        base = str(out) + "/"
        for k in ("full", "bg"):
            if k in res:
                res[k]["file"] = base + res[k]["file"]
        for sp in res["sprites"]:
            sp["file"] = base + sp["file"]
        res["dir"] = rec["dir"]
        return res

    def edit(self, req: dict) -> dict:
        with self.edit_lock:
            self._settle()
            name, op = req["scene"], req["op"]
            rec = self.fresh_record(name)
            if "error" in rec:
                return {"ok": False, "error": rec["error"]}
            req, gone = self._resolve_ids(name, rec, req)
            if gone:
                return {"ok": False, "error": gone}
            data = rec["data"]
            oid = str(req["oid"])
            obj = data["objects"][oid]
            stop = int(req.get("stop", 0))
            vis = {str(v[0]): v for v in data["stops"][min(stop, len(data["stops"]) - 1)]["visible"]}
            before_box = vis.get(oid)
            if obj["kind"] == "drawing" and op not in ("move", "resize"):
                return {"ok": False, "error": "this drawing is made by one line of code: drag it to move it, or a "
                                              "corner to resize it; change anything else in the source"}
            fw, fh = data["frame"]
            pw, ph = data["size"]
            ux, uy = fw / pw, fh / ph

            attempts: list[tuple[str, list]] = []
            label = op
            try:
                if op == "text":
                    label = "edit text" if obj["kind"] == "text" else "edit formula"
                    # formatting of part of the text (srcedit.CHAR_STYLES): [start, end(, colour)] ranges of the new text
                    styles = {k: v for k, v in (req.get("styles") or {}).items() if k in CHAR_STYLES} \
                        if obj["kind"] == "text" else {}
                    box = self.planner.box_width(obj) if obj["kind"] == "text" else None
                    if box and before_box:          # a text box: the new text flows to its width
                        value = self._wrapped(obj, req["value"], box, (before_box[3] - before_box[1]) * ux)
                        stored = (self.planner.box_info(obj) or {}).get("w") or box
                        styles = {k: [m + list(r[2:]) for r in runs for m in map_ranges(req["value"], value, [r[:2]])]
                                  for k, runs in styles.items()}          # the same characters once wrapped
                        attempts = [(label, self.planner.plan_wrap(obj, value, stored, styles=styles))]
                    else:
                        attempts = [(label, self.planner.plan_text(obj, req["value"], req.get("shared", True), styles=styles))]
                    if styles:
                        req = dict(req, want_styles=styles)
                    t = self.planner.text_target(obj)
                    if t.part is not None or t.computed:
                        req = dict(req, want_value=req["value"])     # the helper or the expression must give it back
                        if t.computed and not self.planner.keeps_code(t, obj["value"], req["value"]):
                            attempts = [("typed the text in place of the code that computed it", attempts[0][1])]
                elif op == "wrap":
                    label = "text box width"
                    if obj["kind"] != "text" or not before_box:
                        return {"ok": False, "error": "only text can be given a box width"}
                    box, frame, value = self._wrap_width(obj, float(req["width"]), before_box, ux)
                    fields = {}
                    if frame and req.get("side") == "left":      # the right edge stays: the frame grows leftwards
                        fields["x"] = frame["x"] + frame["w"] - box
                    attempts = [("re-wrapped the text", self.planner.plan_wrap(obj, value, box, **fields))]
                elif op == "font":
                    label = "font size"
                    v = float(req["value"])
                    now, base = obj.get("font_size") or v, obj.get("font0") or v
                    attempts = [(label, self.planner.plan_font(obj, base * v / now))]
                elif op == "style":
                    label = "text style"
                    edits = []
                    if req.get("font") is not None:
                        edits += self.planner.plan_font_family(obj, req["font"], req.get("shared", True))
                    if req.get("weight") is not None:
                        edits += self.planner.plan_arg(obj, "weight", py_str(req["weight"]), outermost=True)
                    if req.get("slant") is not None:
                        edits += self.planner.plan_arg(obj, "slant", py_str(req["slant"]), outermost=True)
                    attempts = [(label, edits)]
                elif op == "color":
                    label = "text color"
                    attempts = [(label, self.planner.plan_arg(obj, "color", py_str(req["value"])))]
                elif op == "move":
                    label = "move"
                    dx, dy = float(req["dx"]) * ux, -float(req["dy"]) * uy
                    if abs(dx) < 1e-4 and abs(dy) < 1e-4:
                        return {"ok": True, "message": "no change"}
                    attempts = None
                    if req.get("build") and len(data["stops"]) > 1:
                        try:
                            attempts = self.planner.plan_build_move(self.scene(name), obj, data["stops"], stop, dx, dy)
                            label = f"move in build {stop + 1}"
                            req = dict(req, one_build=True)
                        except EditError:
                            attempts = None      # not laid out for a one-build move: it moves in every build
                    if attempts is None and obj["kind"] == "drawing":
                        attempts = self.planner.plan_drawing(obj, f".shift({vec_expr(dx, dy)})")
                    if attempts is None:
                        attempts = self.planner.plan_move(obj, dx, dy)
                    frame = self.planner.frame_box(obj) if obj["kind"] == "text" else None
                    if frame:                        # the text frame moves with its text
                        follow = self.planner.plan_box(obj, x=frame["x"] + dx, y=frame["y"] + dy)
                        attempts = [(how, (e + follow) if e else e) for how, e in attempts]
                elif op == "spread":
                    label = "move in every build"
                    attempts = self.planner.plan_spread_build_move(self.scene(name), obj, data["stops"], stop)
                elif op == "spread_match":
                    # the builds where the object stood where it stood in this one before its one-build move
                    stops = data["stops"]
                    x, y = self.planner.one_build_shift(self.scene(name), obj, stops, stop)
                    px, py = x / ux, -y / uy
                    if not before_box:
                        return {"ok": False, "error": "this element is not on the slide in this build"}
                    was = (before_box[1] - px, before_box[2] - py, before_box[3] - px, before_box[4] - py)
                    builds = {stop}
                    for k, st in enumerate(stops):
                        v = next((v for v in st["visible"] if str(v[0]) == oid), None)
                        if k != stop and v and max(abs(v[i + 1] - was[i]) for i in range(4)) < 1.5:
                            builds.add(k)
                    if len(builds) == 1:
                        return {"ok": False, "error": "no other build had this element in the same place"}
                    label = "move in matching builds"
                    attempts = self.planner.plan_match_build_move(self.scene(name), obj, stops, stop, builds)
                elif op == "spread_later":
                    builds = self._later_builds(name, data, oid, stop)
                    if not builds:
                        return {"ok": False, "error": "no later build has this element where it was before its move"}
                    label = "move in later builds"
                    attempts = self.planner.plan_later_build_move(self.scene(name), obj, data["stops"], stop, builds)
                elif op == "table":
                    label = "edit table"
                    attempts = [(label, self.planner.plan_table(obj, req["rows"]))]
                elif op == "delete":
                    label = "delete element"
                    attempts = [("removed it from the slide's code", self.planner.plan_delete(obj, self._nth(data, oid)))]
                elif op == "endpoints":
                    label = "line ends"
                    cx = lambda px: (px - pw / 2) * ux          # noqa: E731
                    cy = lambda py: (ph / 2 - py) * uy          # noqa: E731
                    a = (cx(float(req["sx"])), cy(float(req["sy"])))
                    b = (cx(float(req["ex"])), cy(float(req["ey"])))
                    attempts = self.planner.plan_endpoints(obj, a, b)
                    # ends written as arguments of the line's own call: one dropped on an object's corner, edge or
                    # centre reads that point (`Arrow(rect.get_right(), ...)`) and follows the object from then on;
                    # an end left where it was keeps what the source says
                    site = self.planner.line_end_site(obj)
                    if site:
                        src, call, stmt = site
                        fdef = src.enclosing(stmt, (ast.FunctionDef, ast.AsyncFunctionDef))
                        cur = data["stops"][min(stop, len(data["stops"]) - 1)].get("lines", {}).get(oid) or []
                        ends, extra, named, attached = [None, None], [], {}, 0
                        for i, (p, k) in enumerate(((a, "s"), (b, "e"))):
                            an = req.get("startAnchor" if i == 0 else "endAnchor")
                            other = data["objects"].get(str((an or {}).get("oid")))
                            got = (self.planner.anchor_point(other, str(an.get("at")), src.rel, fdef.lineno, stmt.lineno, named)
                                   if other is not None and fdef is not None and str(an["oid"]) != oid else None)
                            if got:
                                ends[i] = got[0]
                                extra += got[1]
                                attached += 1
                            elif len(cur) < 4 or abs(cur[2 * i] - float(req[k + "x"])) + abs(cur[2 * i + 1] - float(req[k + "y"])) > 1:
                                ends[i] = f"({fmt(p[0])}, {fmt(p[1])}, 0)"
                        if any(ends):
                            how = (f"attached the {'ends' if attached > 1 else 'end'} to the object" if attached
                                   else "moved the line's ends in its own call")
                            # an attached line is redrawn every frame, so its ends follow the object when it moves later
                            redraw = self.planner.plan_redraw(src, call) if attached else []
                            attempts.insert(0, (how, self.planner.plan_line_ends(src, call, ends) + redraw + extra))
                elif op == "resize":
                    label = "resize"
                    ratio = float(req["ratio"])
                    if abs(ratio - 1) < 1e-3:
                        return {"ok": True, "message": "no change"}
                    attempts = (self.planner.plan_drawing(obj, f".scale({fmt(ratio, 4)})", each=False)
                                if obj["kind"] == "drawing" else self.planner.plan_resize(obj, ratio))
                    frame = self.planner.frame_box(obj) if obj["kind"] == "text" else None
                    if frame:                        # the text frame scales with its text, about its centre
                        w, h = frame["w"] * ratio, frame["h"] * ratio
                        follow = self.planner.plan_box(obj, w=w, h=h, x=frame["x"] + (frame["w"] - w) / 2,
                                                       y=frame["y"] - (frame["h"] - h) / 2)
                        attempts = [(how, (e + follow) if e else e) for how, e in attempts]
                elif op == "decorate":
                    kind = req.get("kind", "underline")
                    label = ("underline" if kind == "underline" else "strikethrough") + (" on" if req.get("on", True) else " off")
                    attempts = [(label, self.planner.plan_decoration(obj, kind, bool(req.get("on", True))))]
                elif op == "link":
                    url = (req.get("url") or "").strip()
                    label = "link" if url else "remove link"
                    attempts = [(label, self.planner.plan_link(obj, url or None))]
                elif op == "highlight":
                    label = "highlight" if req.get("color") else "remove highlight"
                    attempts = [(label, self.planner.plan_highlight(obj, req.get("color"), float(req.get("opacity", 0.6))))]
                elif op == "border":
                    label = "picture border" if req.get("color") else "remove border"
                    attempts = [(label, self.planner.plan_border(obj, req.get("color"), float(req.get("width", 4))))]
                elif op == "align":
                    label = "alignment"
                    attempts = [(label, self.planner.plan_align(obj, str(req["value"])))]
                elif op == "columns":
                    label = "columns"
                    attempts = [(label, self.planner.plan_columns(obj, int(req["value"])))]
                elif op == "spacing":
                    label = "line spacing"
                    if obj["kind"] != "text":
                        return {"ok": False, "error": "line spacing applies to text"}
                    attempts = [(label, self.planner.plan_arg(obj, "line_spacing", fmt(float(req["value"]), 2), outermost=True))]
                elif op == "clear_format":
                    label = "clear formatting"
                    attempts = [(label, self.planner.plan_clear_format(obj))]
                elif op == "size":
                    label = "size"
                    w = float(req["width"]) * ux if req.get("width") is not None else None
                    h = float(req["height"]) * uy if req.get("height") is not None else None
                    if w is None and h is None:
                        return {"ok": True, "message": "no change"}
                    attempts = self.planner.plan_size(obj, w, h)
                elif op == "order":
                    how = str(req["value"])
                    label = {"front": "bring to front", "back": "send to back", "forward": "bring forward",
                             "backward": "send backward"}.get(how)
                    if label is None:
                        return {"ok": False, "error": f"unknown order {how}"}
                    if any("seq" not in sp for st in data["stops"] for sp in st["sprites"]):
                        rec = self.render_now(name, interactive=True, force=True)      # a render from before z orders
                        if "error" in rec:
                            return {"ok": False, "error": rec["error"]}
                        data = rec["data"]
                    oids = [str(o) for o in req.get("oids") or [oid]]
                    want, zs = self._plan_order(data, stop, oids, how)
                    if want is None:
                        return {"ok": True, "message": "no change"}
                    edits = []
                    for o, z in zs.items():
                        edits += self.planner.plan_z(data["objects"][o], z)
                    req = dict(req, want=want)
                    attempts = [(label, edits)]
                elif op in ("group", "ungroup"):
                    oids = [str(o) for o in dict.fromkeys(req.get("oids") or [oid])]
                    objs = [data["objects"][o] for o in oids if o in data["objects"]]
                    old = list({(g["frames"][0]["file"], g["frames"][0]["pos"][0]): g
                                for g in (o.get("group") for o in objs) if g}.values())
                    if op == "group":
                        label = "group"
                        gids = {o["group"]["id"] for o in objs if o.get("group")}
                        objs += [o for k, o in data["objects"].items()       # the rest of the groups they are in
                                 if k not in oids and o.get("group") and o["group"]["id"] in gids]
                        if len(objs) < 2:
                            return {"ok": False, "error": "select two or more objects to group"}
                        attempts = [(f"grouped {len(objs)} objects", self.planner.plan_group(objs, old))]
                    else:
                        label = "ungroup"
                        if not old:
                            return {"ok": True, "message": "no change"}
                        attempts = [(label, self.planner.plan_ungroup(old))]
                    req = dict(req, oids=oids)
                elif op == "rotate":
                    label = "rotate"
                    want = float(req["degrees"]) % 360.0
                    delta = math.radians(((want - float(obj.get("rotation") or 0.0)) + 180.0) % 360.0 - 180.0)
                    if abs(delta) < 1e-4:
                        return {"ok": True, "message": "no change"}
                    attempts = self.planner.plan_rotate(obj, delta)
                else:
                    return {"ok": False, "error": f"unknown operation {op}"}
            except EditError as exc:
                return {"ok": False, "error": str(exc)}

            if not attempts:
                return {"ok": False, "error": "nothing to edit"}
            if all(not edits for _, edits in attempts):
                return {"ok": True, "message": "no change"}
            if op in ("move", "resize") and req.get("optimistic", True) and before_box:
                fast = self._optimistic(name, op, req, oid, obj, rec, stop, before_box, data, attempts, ux, uy, label)
                if fast is not None:
                    return fast
            return self._run_attempts(name, op, req, oid, obj, stop, before_box, data, attempts, ux, uy, label)

    def _later_builds(self, name: str, data: dict, oid: str, stop: int) -> set:
        """The builds after `stop` where the object stands where it would have in `stop` without its move there."""
        stops, obj = data["stops"], data["objects"][oid]
        try:
            x, y = self.planner.later_shift(self.scene(name), obj, stops, stop)
        except (EditError, KeyError, SyntaxError):
            return set()
        (fw, fh), (pw, ph) = data["frame"], data["size"]
        here = next((v for v in stops[stop]["visible"] if str(v[0]) == oid), None)
        if here is None:
            return set()
        px, py = x * pw / fw, -y * ph / fh
        was = (here[1] - px, here[2] - py, here[3] - px, here[4] - py)
        return {k for k in range(stop + 1, len(stops))
                for v in stops[k]["visible"] if str(v[0]) == oid and max(abs(v[i + 1] - was[i]) for i in range(4)) < 1.5}

    def _offer_later(self, name: str, data: dict) -> dict:
        """{oid: builds} where an object was moved in one build alone and later builds still have it at its old
        place: the app offers to carry the move on into them."""
        stops = data["stops"]
        if len(stops) < 2:
            return {}
        try:
            s = self.scene(name)
            lines = self.project.read(s["file"]).decode("utf-8", "replace").split("\n")[s["line"] - 1:s["end"]]
        except (OSError, KeyError):
            return {}
        moved = {ln.split(".shift(")[0].strip() for ln in lines if ln.rstrip().endswith(self.planner.BUILD_END_MARK)}
        out = {}
        for oid, o in data["objects"].items() if moved else ():
            if moved & set(self.planner.names_of(o)):
                ks = [k for k in range(len(stops) - 1) if self._later_builds(name, data, oid, k)]
                if ks:
                    out[oid] = ks
        return out

    def _settle(self):
        """Wait for the render that verifies an optimistic edit (see `_optimistic`)."""
        with self.settle_cv:
            while self._settling:
                self.settle_cv.wait()

    def _run_attempts(self, name, op, req, oid, obj, stop, before_box, data, attempts, ux, uy, label, applied=None):
        """Try each plan in turn: patch the source, re-render, verify; the first that holds is committed.

        `applied` = (written, entry) when the first plan is already on disk and in the undo history (an
        optimistic edit): it is verified in place and rolled back only if it fails."""
        last_error = "edit had no visible effect"
        # decided before the source changes: the frame comment is found from the object's current text
        framed = obj["kind"] == "text" and op in TEXT_OPS + ("wrap", "resize") and self.planner.frame_box(obj) is not None
        for how, edits in attempts:
            entry = None
            if applied is not None:
                written, entry = applied
                applied = None
            else:
                try:
                    written = self.project.apply(edits)
                    self._sig_at = 0
                except Exception as exc:
                    last_error = f"could not patch source: {exc}"
                    continue

            def undo_this(written=written, entry=entry):
                if entry is not None and self.history and self.history[-1] is entry:
                    self.history.pop()
                self._rollback(written)
                self.results.pop(name, None)
                self.render_now(name, interactive=True)

            new = self.render_now(name, interactive=True, force=entry is not None)
            if "error" in new:
                undo_this()
                last_error = new["error"]
                if op in TEXT_OPS:
                    hint = ""
                    if "NoneType" in last_error or "get_part" in last_error:
                        hint = " The slide's code picks out parts of this text/formula by name, so the new content must keep those parts."
                    elif re.search(r"unexpected keyword argument 't2[swc]'", last_error):
                        hint = (" This text is made by a helper function that does not pass t2s / t2w / t2c on to"
                                " Text, so part of it cannot be formatted here: give the helper **kwargs, or write"
                                " Text(...) itself.")
                    return {"ok": False, "error": "The slide no longer renders with this change, so it was undone: "
                            + last_error[-300:] + hint}
                continue
            ok, why = self._verify(op, req, oid, stop, before_box, new["data"], ux, uy, before=data)
            if ok and op == "wrap" and not framed:
                written, new = self._keep_edge(name, oid, req, stop, before_box, new, ux, uy, written)
            # (a line of a longer string is placed by the helper that makes it)
            if ok and op == "text" and obj["kind"] == "text" and not framed and req.get("want_value") is None:
                # retyped text grows from where it starts, as in a text box: its left edge (centre or right edge, by
                # its alignment) stays put, and its top when lines were added or removed (a line's ink top moves
                # with its letters)
                align = self.planner.format_info(obj).get("align") or "left"
                written, new = self._keep_edge(name, oid, {"side": {"right": "left", "center": "center"}.get(align, "right")},
                                               stop, before_box, new, ux, uy, written,
                                               top=obj["value"].count("\n") != req["value"].count("\n"))
            if ok and framed:
                written, new = self._fit_frame(name, oid, stop, new, ux, uy, written)
            if ok:
                held, along = [], []
                if op in ("move", "resize", "endpoints", "size", "rotate", "wrap") and not req.get("one_build"):
                    written, held, along = self._hold_others(name, oid, obj, data, new["data"], stop, ux, uy, written)
                if entry is not None:            # already in the history: just pick up the compensating edits
                    entry["files"] = {rel: (b, a) for rel, (b, a) in written.items()}
                    self.last_changed = self._diff_lines(written)
                else:
                    self._commit(label if op in TEXT_OPS else f"{label} ({how})", written)
                msg = how
                if held:
                    msg += f"; {len(held)} other object{'s' if len(held) > 1 else ''} kept in place"
                if along:
                    msg += f"; {len(along)} other object{'s' if len(along) > 1 else ''} moved with it"
                return {"ok": True, "message": msg, "siblings": self._sibling_count(data, obj, op),
                        "changed": self.last_changed, "pageNumber": self._touched_page_line(self.last_changed),
                        "oneBuild": bool(req.get("one_build"))}
            last_error = why
            undo_this()
        ctl = [e for e in obj["events"] if e["method"] in
               ("move_to", "next_to", "to_edge", "to_corner", "align_to", "arrange", "arrange_in_grid")]
        if ctl and op in ("move", "resize", "endpoints", "size"):
            e = ctl[-1]
            fr = e["frames"][-1]
            last_error += f" (position is set by .{e['method']}() at {fr['file']}:{fr['pos'][0]})"
        return {"ok": False, "error": "Could not apply this change: " + last_error}

    @staticmethod
    def _nth(data, oid):
        """(place, count) of the object among those made at the same call, in the order they were made."""
        site = lambda o: (o["frames"][-1]["file"], o["frames"][-1]["pos"]) if o.get("frames") else None  # noqa: E731
        me = site(data["objects"][oid])
        same = sorted((int(k) for k, o in data["objects"].items() if site(o) == me), key=int)
        return (same.index(int(oid)), len(same)) if me else None

    @staticmethod
    def _sibling_count(data, obj, op):
        if op not in ("move", "resize", "endpoints", "size", "rotate"):
            return None
        cnt = sum(1 for o in data["objects"].values()
                  if o["frames"][-1]["pos"] == obj["frames"][-1]["pos"]
                  and o["frames"][-1]["file"] == obj["frames"][-1]["file"])
        return cnt if cnt > 1 else None

    def _optimistic(self, name, op, req, oid, obj, rec, stop, before_box, data, attempts, ux, uy, label):
        """Commit the first plan at once and show the slide with the object moved or scaled by hand; the render
        that verifies it (and rolls it back or tries the next plan) runs afterwards, on a thread, while every
        other edit waits in `_settle()`. The verdict arrives as a `rendered` or `edit_failed` event. Returns
        None when the plan cannot be applied, so the caller takes the synchronous path."""
        how, edits = next(((h, e) for h, e in attempts if e), (None, None))
        if not edits:
            return None
        # found before the patch lands: object positions in the record are those of the source as rendered. A
        # one-build move shifts the object around its build only, after everything laid out from it was made, so
        # only lines redrawn every frame (`always_redraw`) follow it there.
        attached = self._attached_lines(rec["data"], obj)
        if req.get("one_build"):
            attached = {k for k in attached if self.planner.redrawn(rec["data"]["objects"][k])}
        try:
            written = self.project.apply(edits)
            self._sig_at = 0
        except Exception:
            return None
        if op == "move":
            dx, dy, ratio = float(req["dx"]), float(req["dy"]), 1.0
        else:
            dx, dy, ratio = 0.0, 0.0, float(req["ratio"])
        with self.lock:
            self.results[name] = self._transformed_record(rec, name, obj, dx, dy, ratio,
                                                          only_stop=stop if req.get("one_build") else None,
                                                          attached=attached)
        entry = self._commit(f"{label} ({how})", written)
        result = {"ok": True, "message": how, "siblings": self._sibling_count(data, obj, op),
                  "changed": self.last_changed, "pageNumber": self._touched_page_line(self.last_changed),
                  "optimistic": True, "oneBuild": bool(req.get("one_build"))}
        with self.settle_cv:
            self._settling = True
        threading.Thread(target=self._settle_later, daemon=True,
                         args=(name, op, req, oid, obj, stop, before_box, data, attempts, ux, uy, label, written, entry)).start()
        return result

    def _settle_later(self, name, op, req, oid, obj, stop, before_box, data, attempts, ux, uy, label, written, entry):
        try:
            res = self._run_attempts(name, op, req, oid, obj, stop, before_box, data, attempts, ux, uy, label,
                                     applied=(written, entry))
        except Exception as exc:                      # noqa: BLE001
            traceback.print_exc()
            res = {"ok": False, "error": str(exc)}
        finally:
            with self.settle_cv:
                self._settling = False
                self.settle_cv.notify_all()
        if self.on_event:
            if res.get("ok"):
                self.on_event({"event": "rendered", "name": name})
            else:
                self.on_event({"event": "edit_failed", "name": name, "oid": int(oid),
                               "error": res.get("error") or "edit failed"})

    def _attached_lines(self, data, obj) -> set:
        """Lines and arrows whose source reads the object's variable (`Arrow(img.get_right(), ...)`): they
        follow it in the real render. Uses source positions, so call it before the source is patched."""
        site = (obj["frames"][-1]["file"], obj["frames"][-1]["pos"])
        names = self.planner.names_of(obj)
        if not names:
            return set()
        return {k for k, o in data["objects"].items()
                if o.get("kind") == "line" and (o["frames"][-1]["file"], o["frames"][-1]["pos"]) != site
                and self.planner.reads(o, names)}

    def _transformed_record(self, rec, name, obj, dx, dy, ratio, only_stop=None, attached=None):
        """`rec` with the object (and the objects its source line also creates) shifted by dx, dy frame pixels
        and scaled by `ratio` about its centre in every build (only in build `only_stop` when given). The exact frames are stale, so the record is marked
        `optimistic` and the client composites the backdrop and sprites instead."""
        data = copy.deepcopy(rec["data"])
        site = (obj["frames"][-1]["file"], obj["frames"][-1]["pos"])
        ids = {k for k, o in data["objects"].items() if (o["frames"][-1]["file"], o["frames"][-1]["pos"]) == site}
        # arrows and lines attached to the object (see `_attached_lines`) follow it: the end next to the object
        # moves with it, and the client maps the sprite by the similarity taking the old ends to the new (`xforms`)
        if attached is None:
            attached = self._attached_lines(data, obj)
        reach = 0.6 * data["size"][0] / data["frame"][0]          # how far from the object an end may sit (px)
        for si, st in enumerate(data["stops"]):
            if only_stop is not None and si != only_stop:
                continue
            boxes = {str(v[0]): v for v in st["visible"]}
            # a frame drawn around the object (SurroundingRectangle and the like) follows it in the real render
            frames = set()
            for k in ids:
                b = boxes.get(k)
                if not b:
                    continue
                for j, f in boxes.items():
                    if j not in ids and data["objects"].get(j, {}).get("kind") in ("shape", "line") \
                            and f[1] <= b[1] + 1 and f[2] <= b[2] + 1 and f[3] >= b[3] - 1 and f[4] >= b[4] - 1 \
                            and max(b[1] - f[1], b[2] - f[2], f[3] - b[3], f[4] - b[4]) <= 16:
                        frames.add(j)
            moving = ids | frames
            centres = {str(v[0]): ((v[1] + v[3]) / 2, (v[2] + v[4]) / 2) for v in st["visible"] if str(v[0]) in moving}

            for j in frames:                      # scaled about the framed object's centre, like the frame itself
                inner = next((k for k in ids if k in centres), None)
                if inner:
                    centres[j] = centres[inner]

            def tx(k, x):
                return centres[k][0] + (x - centres[k][0]) * ratio + dx

            def ty(k, y):
                return centres[k][1] + (y - centres[k][1]) * ratio + dy

            hosts = {k: list(boxes[k]) for k in ids if k in centres and k in boxes}   # the object's boxes, as they were
            for v in st["visible"]:
                k = str(v[0])
                if k in centres:
                    v[1], v[3] = tx(k, v[1]), tx(k, v[3])
                    v[2], v[4] = ty(k, v[2]), ty(k, v[4])
            for sp in st["sprites"]:
                k = str(sp["oid"])
                if k in centres:
                    x1, y1 = tx(k, sp["x"] + sp["w"]), ty(k, sp["y"] + sp["h"])
                    sp["x"], sp["y"] = tx(k, sp["x"]), ty(k, sp["y"])
                    sp["w"], sp["h"] = x1 - sp["x"], y1 - sp["y"]
            for k, ln in st.get("lines", {}).items():
                if k in centres:
                    ln[0], ln[2] = tx(k, ln[0]), tx(k, ln[2])
                    ln[1], ln[3] = ty(k, ln[1]), ty(k, ln[3])
                    ln[4] *= ratio
            for k, cells in st.get("cells", {}).items():
                if k in centres:
                    for c in cells:
                        for i in (2, 4, 6, 8):
                            c[i] = tx(k, c[i])
                        for i in (3, 5, 7, 9):
                            c[i] = ty(k, c[i])
            for k, glyphs in st.get("glyphs", {}).items():
                if k in centres:
                    for g in glyphs:
                        g[0], g[2] = tx(k, g[0]), tx(k, g[2])
                        g[1], g[3] = ty(k, g[1]), ty(k, g[3])
            for k in attached:
                ln = st.get("lines", {}).get(k)
                if not ln or k in centres or not hosts:
                    continue
                ends = [(ln[0], ln[1]), (ln[2], ln[3])]
                new = []
                for x, y in ends:
                    d, host = min(((self._box_distance(x, y, b), h) for h, b in hosts.items()), key=lambda t: t[0])
                    new.append((tx(host, x), ty(host, y)) if d <= reach else (x, y))
                if new == ends:
                    continue
                xf = self._similarity(ends, new)
                st.setdefault("xforms", {})[k] = xf
                ln[0], ln[1], ln[2], ln[3] = new[0][0], new[0][1], new[1][0], new[1][1]
                b = boxes.get(k)
                if b:
                    xs, ys = [], []
                    for x, y in ((b[1], b[2]), (b[3], b[2]), (b[1], b[4]), (b[3], b[4])):
                        xs.append(xf[0] * x + xf[2] * y + xf[4])
                        ys.append(xf[1] * x + xf[3] * y + xf[5])
                    b[1], b[2], b[3], b[4] = min(xs), min(ys), max(xs), max(ys)
        if ratio != 1.0:
            for k in ids:
                dims = data["objects"][k].get("dims")
                if dims:
                    data["objects"][k]["dims"] = [dims[0] * ratio, dims[1] * ratio]
        return dict(rec, data=data, optimistic=True, key=self.scene_key(self.scene(name)))

    @staticmethod
    def _box_distance(x, y, b):
        """Distance from a point to a visible box [oid, x0, y0, x1, y1] (0 inside)."""
        return math.hypot(max(0.0, b[1] - x, x - b[3]), max(0.0, b[2] - y, y - b[4]))

    @staticmethod
    def _similarity(p, q):
        """The rotation + uniform scale + translation taking the segment p to q, as [a, b, c, d, tx, ty] with
        x' = a x + c y + tx and y' = b x + d y + ty (a translation when p has no length)."""
        (ax, ay), (bx, by) = p
        (cx, cy), (dx, dy) = q
        vx, vy, wx, wy = bx - ax, by - ay, dx - cx, dy - cy
        n2 = vx * vx + vy * vy
        if n2 < 1e-9:
            a, b = 1.0, 0.0
        else:
            a, b = (wx * vx + wy * vy) / n2, (wy * vx - wx * vy) / n2
        return [a, b, -b, a, cx - (a * ax - b * ay), cy - (b * ax + a * ay)]

    def _wrap_width(self, obj: dict, width_px: float, before_box, ux: float):
        """The `wrap` op's layout for a box `width_px` frame px wide: (box width, frame or None, wrapped value)."""
        box = max(0.05, width_px * ux)
        frame = self.planner.frame_box(obj)
        inner = max(0.05, box - 2 * BOX_PAD) if frame else box
        return box, frame, self._wrapped(obj, obj["value"], inner, (before_box[3] - before_box[1]) * ux)

    def wrap_preview(self, req: dict) -> dict:
        """A text box's side being dragged: the text as the `wrap` op would re-wrap it to `width` (frame px), drawn
        by the auxiliary worker at the size it shows on the slide. Reads the current render only (no edit lock), so
        it answers while an edit is rendering."""
        name, oid = req["scene"], str(req["oid"])
        with self.lock:
            rec = self.results.get(name)
        if not rec or "data" not in rec:
            return {"error": "the slide is not rendered"}
        data = rec["data"]
        obj = data["objects"].get(oid)
        stops = data["stops"]
        vis = {str(v[0]): v for v in stops[min(int(req.get("stop", 0)), len(stops) - 1)]["visible"]}
        before_box = vis.get(oid)
        if not obj or obj["kind"] != "text" or not before_box:
            return {"error": "not a text box"}
        fw, _ = data["frame"]
        pw, _ = data["size"]
        ux = fw / pw
        _, _, value = self._wrap_width(obj, float(req["width"]), before_box, ux)

        def draw(v: str, styled: bool) -> dict:
            args = {"kind": "text", "value": v, "font_size": obj.get("font_size") or 30}
            for k in ("color", "font", "weight", "slant"):
                if obj.get(k):
                    args[k] = obj[k]
            if styled:          # formatting of part of the text, on the same characters once re-wrapped
                styles = {}
                for k, src in (("italic", "italic"), ("bold", "bold"), ("color", "colors")):
                    runs = [r for r in (obj.get(src) or []) if len(r) >= 2]
                    if runs:
                        styles[k] = [m + list(r[2:]) for r in runs for m in map_ranges(obj["value"], v, [r[:2]])]
                if styles:
                    args["styles"] = styles
            return self.sprite(args)

        # the slide may show the text scaled (font_size alone does not say how big): measure the text as it stands
        key = (name, rec.get("dir"), oid, obj["value"])
        k = self._wrap_scale.get(key) if hasattr(self, "_wrap_scale") else None
        if k is None:
            ref = draw(obj["value"], False)
            if "error" in ref or not ref.get("w"):
                return {"error": ref.get("error", "empty")}
            k = (before_box[3] - before_box[1]) / ref["w"]
            self._wrap_scale = {key: k}
        sp = draw(value, True)
        if "error" in sp:
            return sp
        return {"ok": True, "value": value, "path": sp["path"], "w": sp["w"] * k, "h": sp["h"] * k}

    def _wrapped(self, obj: dict, value: str, box: float, shown_w: float) -> str:
        """`value` word-wrapped to `box` manim units in the object's font. Widths come from the font file,
        scaled so the text's current widest line measures what it shows on the slide (shown_w)."""
        from .importer import _font
        bold = str(obj.get("weight") or "NORMAL").upper() in ("BOLD", "SEMIBOLD", "ULTRABOLD", "HEAVY", "ULTRAHEAVY")
        italic = str(obj.get("slant") or "NORMAL").upper() in ("ITALIC", "OBLIQUE")
        ft = _font(obj.get("font") or "Helvetica", bold, italic)

        def ems(line: str) -> float:
            line = line.rstrip()
            return ft.getlength(line) / 1000 if ft is not None else len(line) * 0.5

        widest = max((ems(ln) for ln in obj["value"].split("\n")), default=0.0)
        if widest <= 0 or shown_w <= 0:
            return value
        return wrap_soft(value, box * widest / shown_w, ems)

    def _fit_frame(self, name, oid, stop, new, ux, uy, written):
        """Text in a frame sits at its alignment inside it (BOX_PAD in from the edges): after an edit that
        changed its ink, move it back there."""
        st = new["data"]["stops"][min(stop, len(new["data"]["stops"]) - 1)]
        after = next((v for v in st["visible"] if str(v[0]) == oid), None)
        o = new["data"]["objects"].get(oid)
        frame = self.planner.frame_box(o) if o else None
        if after is None or not frame:
            return written, new
        fw, fh = new["data"]["frame"]
        x0, x1 = after[1] * ux - fw / 2, after[3] * ux - fw / 2
        y0, y1 = fh / 2 - after[2] * uy, fh / 2 - after[4] * uy          # y0 the top
        align = (self.planner.format_info(o).get("align") or "left")
        if align == "center":
            dx = frame["x"] + frame["w"] / 2 - (x0 + x1) / 2
        elif align == "right":
            dx = frame["x"] + frame["w"] - BOX_PAD - x1
        else:
            dx = frame["x"] + BOX_PAD - x0
        dy = (frame["y"] - frame["h"] / 2 - (y0 + y1) / 2) if frame["v"] == "mid" else (frame["y"] - BOX_PAD - y0)
        if abs(dx) < 0.4 * ux and abs(dy) < 0.4 * uy:
            return written, new
        try:
            plan = next((e for _, e in self.planner.plan_move(o, dx, dy) if e), None)
        except EditError:
            plan = None
        if not plan:
            return written, new
        try:
            extra = self.project.apply(plan)
            self._sig_at = 0
        except Exception:                                  # noqa: BLE001
            return written, new
        moved = self.render_now(name, interactive=True)
        if "error" in moved:
            self._rollback(extra)
            self.results.pop(name, None)
            return written, self.render_now(name, interactive=True)
        merged = dict(written)
        for rel, (b, a) in extra.items():
            merged[rel] = (written[rel][0], a) if rel in written else (b, a)
        return merged, moved

    def _keep_edge(self, name, oid, req, stop, before_box, new, ux, uy, written, top=True):
        """A re-wrapped text box keeps its top edge and the edge opposite the dragged handle where they were
        (side "center": its horizontal centre)."""
        st = new["data"]["stops"][min(stop, len(new["data"]["stops"]) - 1)]
        after = next((v for v in st["visible"] if str(v[0]) == oid), None)
        o = new["data"]["objects"].get(oid)
        if after is None or o is None:
            return written, new
        side = req.get("side", "right")
        dx = (before_box[3] - after[3]) if side == "left" else \
            (before_box[1] + before_box[3] - after[1] - after[3]) / 2 if side == "center" else (before_box[1] - after[1])
        dy = before_box[2] - after[2] if top else 0
        if abs(dx) < 0.5 and abs(dy) < 0.5:
            return written, new
        try:
            plan = next((e for _, e in self.planner.plan_move(o, dx * ux, -dy * uy) if e), None)
        except EditError:
            plan = None
        if not plan:
            return written, new
        try:
            extra = self.project.apply(plan)
            self._sig_at = 0
        except Exception:                                  # noqa: BLE001
            return written, new
        moved = self.render_now(name, interactive=True)
        if "error" in moved:
            self._rollback(extra)
            self.results.pop(name, None)
            return written, self.render_now(name, interactive=True)
        merged = dict(written)
        for rel, (b, a) in extra.items():
            merged[rel] = (written[rel][0], a) if rel in written else (b, a)
        return merged, moved

    def _hold_others(self, name, oid, obj, data, new_data, stop, ux, uy, written):
        """Keep every other object where it was.

        Layout code such as ``label.next_to(formula)`` or ``group.arrange()`` makes other objects follow
        the one just edited, so they appear to jump when the render lands. Each object that moved without
        changing size gets a compensating move of its own (planned from the fresh render, so source
        positions are current), applied in one render; the compensation is kept only when every one of
        them is back in place and nothing else shifted. Returns (written, held oids, oids still moved)."""
        def boxes(d):
            st = d["stops"][min(stop, len(d["stops"]) - 1)]
            return {str(v[0]): v for v in st["visible"]}

        def centre(v):
            return ((v[1] + v[3]) / 2, (v[2] + v[4]) / 2)

        before, after = boxes(data), boxes(new_data)
        site = (obj["frames"][-1]["file"], obj["frames"][-1]["pos"])
        mine = before.get(oid)
        moved = {}
        me = new_data["objects"].get(oid)
        names = self.planner.names_of(me) if me else set()
        for k, a in before.items():
            b = after.get(k)
            if k == oid or b is None:
                continue
            o = new_data["objects"].get(k)
            if o is None or (o["frames"][-1]["file"], o["frames"][-1]["pos"]) == site:
                continue                      # siblings share the edited line: they move together by design
            if names and o.get("kind") == "line" and self.planner.reads(o, names):
                continue                      # attached to the edited object (`Arrow(rect.get_right(), ...)`)
            (ax, ay), (bx, by) = centre(a), centre(b)
            if abs(bx - ax) <= 1.5 and abs(by - ay) <= 1.5:
                continue
            if abs((b[3] - b[1]) - (a[3] - a[1])) > 1.5 or abs((b[4] - b[2]) - (a[4] - a[2])) > 1.5:
                continue                      # resized too: part of the edited object's family
            if mine and (a[1] <= mine[1] and a[2] <= mine[2] and a[3] >= mine[3] and a[4] >= mine[4]
                         or mine[1] <= a[1] and mine[2] <= a[2] and mine[3] >= a[3] and mine[4] >= a[4]):
                continue                      # encloses or lies inside the edited object: a frame or a part of it
            moved[k] = (bx - ax, by - ay)
        if not moved:
            return written, [], []
        # one plan per source line: objects created on the same line can only move together
        edits, planned = [], {}
        for k, (ddx, ddy) in moved.items():
            o = new_data["objects"][k]
            key = (o["frames"][-1]["file"], tuple(o["frames"][-1]["pos"]))
            if key in planned:
                continue
            try:
                attempts = self.planner.plan_move(o, -ddx * ux, ddy * uy)
            except EditError:
                attempts = []
            first = next((e for _, e in attempts if e), None)
            planned[key] = first is not None
            if first:
                edits += first
        if not edits:
            return written, [], sorted(moved, key=int)
        try:
            extra = self.project.apply(edits)
            self._sig_at = 0
        except Exception:
            return written, [], sorted(moved, key=int)

        def undo():
            self._rollback(extra)
            self.results.pop(name, None)
            self.render_now(name, interactive=True)
            return written, [], sorted(moved, key=int)

        held = self.render_now(name, interactive=True)
        if "error" in held:
            return undo()
        final = boxes(held["data"])
        for k, a in before.items():
            f = final.get(k)
            if f is None:
                if k in after:
                    return undo()
                continue
            ref = a if k in moved else after.get(k)      # held objects go back to before; the rest stay as rendered
            if ref is None:
                continue
            (rx, ry), (fx, fy) = centre(ref), centre(f)
            if abs(fx - rx) > 2.5 or abs(fy - ry) > 2.5:
                return undo()
        merged = dict(written)
        for rel, (b, a) in extra.items():
            merged[rel] = (written[rel][0], a) if rel in written else (b, a)
        return merged, sorted(moved, key=int), []

    @staticmethod
    def _plan_order(data, stop, oids, how):
        """Stacking order on build `stop`: the new bottom-to-top order of the drawn objects and the z_index
        values that give it, {oid: z} for the objects whose value has to change (as few as possible), or
        (None, None) when it already is that way. Manim draws by z_index, ties in the order things were added."""
        st = data["stops"][min(stop, len(data["stops"]) - 1)]
        sprites = sorted(st["sprites"], key=lambda sp: sp["z"])
        stack = [str(sp["oid"]) for sp in sprites]
        key = {str(sp["oid"]): (float(sp.get("zi", 0.0)), sp.get("seq", sp["z"])) for sp in sprites}
        chosen = set(oids)
        sel = [o for o in stack if o in chosen]
        if not sel:
            raise EditError("the selection is not drawn in this build")
        others = [o for o in stack if o not in chosen]
        if how == "front":
            want = others + sel
        elif how == "back":
            want = sel + others
        else:
            # one step: past the next object above (below) that overlaps it, else simply the next one
            boxes = {str(v[0]): v[1:] for v in st["visible"]}

            def overlaps(a, b):
                p, q = boxes.get(a), boxes.get(b)
                return bool(p and q and p[0] < q[2] and q[0] < p[2] and p[1] < q[3] and q[1] < p[3])
            step = 1 if how == "forward" else -1
            want = stack[:]
            for o in (reversed(sel) if step == 1 else sel):
                i = want.index(o)
                ahead = [k for k in range(i + step, len(want) if step == 1 else -1, step) if want[k] not in chosen]
                k = next((k for k in ahead if overlaps(o, want[k])), ahead[0] if ahead else None)
                if k is not None:
                    want.pop(i)
                    want.insert(k, o)
        if want == stack:
            return None, None

        def raise_pass():              # bottom up: anything not above the one below it goes up
            out, prev = {}, None
            for o in want:
                z, q = key[o]
                if prev is not None and (z, q) <= prev:
                    z = prev[0] if q > prev[1] else math.floor(prev[0]) + 1
                    out[o] = z
                prev = (z, q)
            return out

        def lower_pass():              # top down: anything not below the one above it goes down
            out, nxt = {}, None
            for o in reversed(want):
                z, q = key[o]
                if nxt is not None and (z, q) >= nxt:
                    z = nxt[0] if q < nxt[1] else math.ceil(nxt[0]) - 1
                    out[o] = z
                nxt = (z, q)
            return out
        up, down = raise_pass(), lower_pass()
        score = lambda zs: (len(zs), not set(zs) <= chosen, min(zs.values(), default=0) < 0)   # noqa: E731
        return want, min((up, down), key=score)

    def _verify(self, op, req, oid, stop, before_box, data, ux, uy, before=None):
        if op == "order":
            st = data["stops"][min(stop, len(data["stops"]) - 1)]
            want = req["want"]
            got = [str(sp["oid"]) for sp in sorted(st["sprites"], key=lambda sp: sp["z"]) if str(sp["oid"]) in set(want)]
            if got != [o for o in want if o in set(got)]:
                return False, "later code in the slide sets the stacking order"
            return True, ""
        if op in ("group", "ungroup"):
            gids = [((data["objects"].get(o) or {}).get("group") or {}).get("id") for o in req["oids"]]
            if op == "group" and (None in gids or len(set(gids)) != 1):
                return False, "the objects did not end up in one group"
            if op == "ungroup" and any(g is not None for g in gids):
                return False, "the objects are still grouped"
            return True, ""
        if op == "delete":
            # objects are renumbered on every render and the cut shifts the lines below it, so the deleted one is
            # known by its kind and content: fewer such objects must be visible than before
            target = before["objects"][oid]

            def visible_alike(d):
                st = d["stops"][min(stop, len(d["stops"]) - 1)]
                return sum(1 for v in st["visible"] if (o := d["objects"].get(str(v[0])))
                           and o["kind"] == target["kind"] and o.get("value") == target.get("value"))
            n0 = visible_alike(before)
            if n0 and visible_alike(data) >= n0:
                return False, "the slide's code still shows this element"
            return True, ""
        if op == "endpoints":
            ln = data["stops"][min(stop, len(data["stops"]) - 1)].get("lines", {}).get(oid)
            if not ln:
                return False, "line is not visible after the change"
            want = [float(req[k]) for k in ("sx", "sy", "ex", "ey")]
            if max(abs(ln[i] - want[i]) for i in range(4)) > 4:
                return False, "later code in the slide overrides this line"
            return True, ""
        if op == "rotate":
            got = float(data["objects"].get(oid, {}).get("rotation") or 0.0)
            want = float(req["degrees"]) % 360.0
            if abs(((got - want) + 180.0) % 360.0 - 180.0) > 0.5:
                return False, "later code in the slide overrides this rotation"
            return True, ""
        if op == "text" and req.get("want_value") is not None:
            got = {o.get("value") for o in data["objects"].values()}
            if req["want_value"] not in got and not all(
                    line.strip() in got for line in req["want_value"].split("\n") if line.strip()):
                return False, "the code that makes this text does not give back what was typed; edit it in the source"
        if op == "text" and req.get("want_styles"):
            o = data["objects"].get(oid) or {}
            for kind, field in (("italic", "italic"), ("bold", "bold"), ("color", "colors")):
                if kind not in req["want_styles"]:
                    continue
                want, got = req["want_styles"][kind], o.get(field) or []
                if kind == "color":
                    same = _color_runs(want) == _color_runs(got)
                else:
                    same = _merged(want) == _merged(got)
                if not same:
                    return False, f"the text's {kind} is set elsewhere in the code (a helper that makes it, say)"
            return True, ""
        if op not in ("move", "resize", "size"):
            return True, ""
        vis = {str(v[0]): v for v in data["stops"][min(stop, len(data["stops"]) - 1)]["visible"]}
        after = vis.get(oid)
        if not after or not before_box:
            return False, "object is not visible after the change"
        if op == "size":
            dims = data["objects"].get(oid, {}).get("dims") or [after[3] - after[1], after[4] - after[2]]
            for k, i in (("width", 0), ("height", 1)):
                if req.get(k) is None:
                    continue
                got, want = float(dims[i]), float(req[k])
                if abs(got - want) > max(4.0, 0.03 * want):
                    return False, f"later code in the slide overrides this {k}"
            return True, ""
        cx0 = (before_box[1] + before_box[3]) / 2
        cy0 = (before_box[2] + before_box[4]) / 2
        cx1 = (after[1] + after[3]) / 2
        cy1 = (after[2] + after[4]) / 2
        if op == "move":
            ex, ey = cx0 + float(req["dx"]), cy0 + float(req["dy"])
            if abs(cx1 - ex) > 4 or abs(cy1 - ey) > 4:
                return False, "later code in the slide overrides this position"
        else:
            w0 = before_box[3] - before_box[1]
            w1 = after[3] - after[1]
            if abs(w1 / w0 - float(req["ratio"])) > 0.04 * max(1.0, float(req["ratio"])):
                return False, "later code in the slide overrides this size"
        return True, ""

    # ------------------------------------------------------- slide operations
    def _order_names(self) -> list[str]:
        return [x["name"] for x in self.scenes]

    def _order_edit(self, names: list[str]):
        from .srcedit import Edit
        try:
            old = self.project.read("order.txt")
        except FileNotFoundError:
            old = b""
        return Edit("order.txt", 0, len(old), " ".join(names) + "\n")

    def slide_op(self, req: dict) -> dict:
        """Edit a scene class or its membership in the show's order.txt."""
        from .srcedit import Edit
        with self.edit_lock:
            self._settle()
            self.refresh_scenes()
            op = req["op"]
            name = req.get("scene")
            names = self._order_names()
            cur = self.scene(name) if name else None
            src = self.project.src(cur["file"]) if cur else None
            cls = next((n for n in src.tree.body if isinstance(n, ast.ClassDef) and n.name == name), None) if src else None
            used = {x["name"] for x in self.all_scenes}

            def fresh(base):
                i = 1
                while f"{base}{i}" in used:
                    i += 1
                return f"{base}{i}"

            edits, label, select = [], op, name
            numbering = self._page_settings()        # slide numbers written in the deck follow every reordering
            final, nn = None, None                   # the show's order afterwards; a class this operation creates
            try:
                if op == "new":
                    if cls is None:
                        return {"ok": False, "error": "select a slide first"}
                    base = ast.unparse(cls.bases[0]) if cls.bases else "Scene"
                    nn = fresh("NewSlide")
                    i = names.index(name) if name in names else len(names) - 1
                    final = names[:i + 1] + [nn] + names[i + 1:]
                    body = "".join(f"        {ln}\n" for ln in self._layout_body(str(req.get("layout") or "title_content"), name))
                    text = f"\n\nclass {nn}({base}):\n    def construct(self):\n{body}"
                    if numbering:
                        text = self._page_patch_text(text, numbering["start"] + final.index(nn), numbering["start"] + len(final) - 1, numbering)
                    at = src.line_starts[cls.end_lineno] if cls.end_lineno < len(src.line_starts) else len(src.data)
                    if at == len(src.data) and not src.data.endswith(b"\n"):
                        text = "\n" + text
                    edits.append(Edit(src.rel, at, at, text))
                    edits.append(self._order_edit(final))
                    label, select = "new slide", nn
                elif op == "duplicate":
                    if cls is None:
                        return {"ok": False, "error": "select a slide first"}
                    nn = fresh(name + "Copy")
                    a = src.line_starts[cls.lineno - 1]
                    b = src.line_starts[cls.end_lineno] if cls.end_lineno < len(src.line_starts) else len(src.data)
                    chunk = src.data[a:b].decode("utf-8")
                    chunk = chunk.replace(f"class {name}(", f"class {nn}(", 1)
                    if not chunk.endswith("\n"):
                        chunk += "\n"
                    after = req.get("after") or name      # a pasted slide goes after the one selected
                    i = names.index(after) if after in names else (names.index(name) if name in names else len(names) - 1)
                    final = names[:i + 1] + [nn] + names[i + 1:]
                    if numbering:
                        chunk = self._page_patch_text(chunk, numbering["start"] + final.index(nn), numbering["start"] + len(final) - 1, numbering)
                    edits.append(Edit(src.rel, b, b, "\n\n" + chunk if b < len(src.data) else "\n\n" + chunk))
                    edits.append(self._order_edit(final))
                    label, select = "duplicate slide", nn
                elif op == "delete":
                    if cls is None:
                        return {"ok": False, "error": "select a slide first"}
                    a = src.line_starts[cls.lineno - 1]
                    b = src.line_starts[cls.end_lineno] if cls.end_lineno < len(src.line_starts) else len(src.data)
                    # swallow the blank lines that separated it from the previous class
                    while a >= 2 and src.data[a - 1:a] == b"\n" and src.data[a - 2:a - 1] == b"\n":
                        a -= 1
                    edits.append(Edit(src.rel, a, b, ""))
                    i = names.index(name) if name in names else -1
                    rest = [n for n in names if n != name]
                    if name in names:
                        edits.append(self._order_edit(rest))
                        final = rest
                    label = "delete slide"
                    select = names[i + 1] if i >= 0 and i + 1 < len(names) else (names[i - 1] if i > 0 else (names[0] if names else None))
                elif op == "restore":
                    if name in names:
                        return {"ok": False, "error": "slide is already in the show"}
                    final = names + [name]
                    edits.append(self._order_edit(final))
                    label = "restore slide"
                elif op == "reorder":
                    if name not in names:
                        return {"ok": False, "error": "only slides in the show can be reordered"}
                    destination = req.get("index")
                    if not isinstance(destination, int) or isinstance(destination, bool) or not 0 <= destination <= len(names):
                        return {"ok": False, "error": "invalid slide destination"}
                    source = names.index(name)
                    if destination in (source, source + 1):
                        return {"ok": True, "message": "slide is already there", "select": name}
                    names.pop(source)
                    names.insert(destination - (1 if source < destination else 0), name)
                    edits.append(self._order_edit(names))
                    final = names
                    label = "move slide"
                elif op in ("hide", "unhide"):
                    if cls is None:
                        return {"ok": False, "error": "select a slide first"}
                    a = src.line_starts[cls.lineno - 1]
                    b = src.line_starts[cls.lineno] if cls.lineno < len(src.line_starts) else len(src.data)
                    line = src.data[a:b].decode("utf-8")
                    body = line.rstrip("\n")
                    nl = line[len(body):]
                    if op == "hide":
                        if self.HIDDEN_MARK in body:
                            return {"ok": True, "message": "slide is already hidden", "select": name}
                        new = body + "  " + self.HIDDEN_MARK + nl
                    else:
                        if self.HIDDEN_MARK not in body:
                            return {"ok": True, "message": "slide is not hidden", "select": name}
                        new = re.sub(r"\s*" + re.escape(self.HIDDEN_MARK), "", body) + nl
                    edits.append(Edit(src.rel, a, b, new))
                    label = "hide slide" if op == "hide" else "unhide slide"
                elif op in ("up", "down"):
                    i = names.index(name)
                    j = i - 1 if op == "up" else i + 1
                    if not 0 <= j < len(names):
                        return {"ok": True, "message": "already at the " + ("start" if op == "up" else "end"), "select": name}
                    names[i], names[j] = names[j], names[i]
                    edits.append(self._order_edit(names))
                    final = names
                    label = "move slide"
                else:
                    return {"ok": False, "error": f"unknown slide operation {op}"}
                if numbering and final is not None:
                    edits += self._page_edits(final, numbering, skip={nn} if nn else set())
                written = self.project.apply(edits)
                self._sig_at = 0
            except Exception as exc:
                return {"ok": False, "error": str(exc)}
            self._commit(label, written)
            self.refresh_scenes()
            if op == "delete":
                shutil.rmtree(self.cache_dir / name, ignore_errors=True)
                self.results.pop(name, None)
            self.enqueue_all()
            return {"ok": True, "message": label, "select": select}

    LAYOUTS = ("title", "title_content", "two_content", "title_only", "blank")
    # PowerPoint's Office Theme boxes on a 13.333 x 7.5 in slide: (left, top, width, height) in inches, font size in pt
    LAYOUT_BOXES = {
        "title": [("title", (1.667, 1.227, 10.0, 2.61), 60), ("subtitle", (1.667, 3.938, 10.0, 1.81), 24)],
        "title_content": [("title", (0.917, 0.399, 11.5, 1.45), 44), ("body", (0.917, 1.996, 11.5, 4.76), 28)],
        "two_content": [("title", (0.917, 0.399, 11.5, 1.45), 44), ("body", (0.917, 1.996, 5.667, 4.76), 28),
                        ("body", (6.75, 1.996, 5.667, 4.76), 28)],
        "title_only": [("title", (0.917, 0.399, 11.5, 1.45), 44)],
    }
    PLACEHOLDER_MARK = "# manimble placeholder"
    PLACEHOLDER_RE = re.compile(r"^([ \t]*)# manimble placeholder (\w+) (-?[\d.]+) (-?[\d.]+) (-?[\d.]+) (-?[\d.]+) (\d+)[ \t]*$")
    PLACEHOLDER_PROMPTS = {"title": "Click to add title", "subtitle": "Click to add subtitle", "body": "Click to add text"}

    NEW_SLIDE_MARK = "# manimble new slide"

    def _layout_body(self, layout: str, scene: str | None = None) -> list[str]:
        """construct() statements (unindented) of a new slide with a PowerPoint-style layout: its empty text boxes
        are `# manimble placeholder` comments, which only the editor shows (nothing renders until one is typed into).
        It ends with a short `self.wait(0.1)`: manim-slides refuses to build a slide with no animation in it, and
        the statement keeps the placeholder comments inside the class."""
        boxes = self.LAYOUT_BOXES.get(layout, [] if layout == "blank" else self.LAYOUT_BOXES["title_content"])
        ux, uy, pw, ph = self._units(scene)
        fw, fh = ux * pw, uy * ph
        kx, ky = fw / 13.333, fh / 7.5                     # manim units per inch
        out = []
        for role, (l, t, w, h), pt in boxes:
            x0, y0 = l * kx - fw / 2, fh / 2 - t * ky
            out.append(f"{self.PLACEHOLDER_MARK} {role} {fmt(x0)} {fmt(y0)} {fmt(x0 + w * kx)} {fmt(y0 - h * ky)} {round(pt * ky)}")
        return out + [f"self.wait(0.1)  {self.NEW_SLIDE_MARK}"]

    def _placeholders(self, name: str) -> list[dict]:
        """The slide's empty layout boxes: {line, role, box: [x0, y0, x1, y1] (manim units, y up), size}."""
        try:
            s = self.scene(name)
            src, fn = self._construct(s)
        except Exception:                           # noqa: BLE001
            return []
        lines = src.data.decode("utf-8").split("\n")
        out = []
        for ln in range(fn.lineno + 1, self._body_end(lines, fn) + 1):
            m = self.PLACEHOLDER_RE.match(lines[ln - 1])
            if m:
                out.append({"line": ln, "role": m.group(2), "box": [float(m.group(i)) for i in range(3, 7)],
                            "size": int(m.group(7))})
        return out

    @staticmethod
    def _body_end(lines: list[str], fn) -> int:
        """Last line of a function's body, comments after its last statement included."""
        end = fn.end_lineno
        while end < len(lines):
            ln = lines[end]
            if ln.strip() and len(ln) - len(ln.lstrip()) <= fn.col_offset:
                break
            end += 1
        while end > fn.end_lineno and not lines[end - 1].strip():
            end -= 1
        return end

    def placeholder(self, req: dict) -> dict:
        """Type into a layout placeholder (`line`): it becomes a left-aligned Text anchored at the box's left edge
        (vertically centred for a title, at the top otherwise), so it grows to the right like PowerPoint's.
        op=remove deletes the placeholder."""
        from .srcedit import Edit
        name = req["scene"]
        with self.edit_lock:
            self._settle()
            self.refresh_scenes()
            try:
                src, fn = self._construct(self.scene(name))
            except (EditError, KeyError) as exc:
                return {"ok": False, "error": str(exc)}
            ln = int(req.get("line", 0))
            lines = src.data.decode("utf-8").split("\n")
            m = self.PLACEHOLDER_RE.match(lines[ln - 1]) if fn.lineno < ln <= self._body_end(lines, fn) else None
            if not m:
                return {"ok": False, "error": "that placeholder is gone; the slide changed"}
            a = src.line_starts[ln - 1]
            b = src.line_starts[ln] if ln < len(src.line_starts) else len(src.data)
            text = str(req.get("text") or "")
            if req.get("op") == "remove" or not text.strip():
                edits = [Edit(src.rel, a, b, "")]
                label = "remove placeholder"
            else:
                indent, role = m.group(1), m.group(2)
                x0, y0, x1, y1 = (float(m.group(i)) for i in range(3, 7))
                pad = BOX_PAD
                font = ", font=FONT" if self._font_const() else ""
                color = req.get("color")
                c = f", color={py_str(color)}" if isinstance(color, str) and re.fullmatch(r"#[0-9A-Fa-f]{6}", color) else ""
                if self._text_color():              # a themed deck: its colour beats the app's contrast guess
                    c = ", color=TEXT_COLOR"
                if role == "title":
                    at, edge = (x0 + pad, (y0 + y1) / 2), "LEFT"
                else:
                    at, edge = (x0 + pad, y0 - pad), "UL"
                code = (f"Text({py_str(text)}, font_size={int(m.group(7))}{font}{c})"
                        f".move_to(({fmt(at[0])}, {fmt(at[1])}, 0), aligned_edge={edge})")
                # the box stays a text frame of the layout's size: the text wraps inside it and keeps its alignment
                tag = box_tag({"w": x1 - x0, "h": y0 - y1, "x": x0, "y": y0, "v": "mid" if role == "title" else "top"})
                edits = [Edit(src.rel, a, b, f"{indent}self.add({code})  {tag}\n")]
                label = "add text"
            # a slide made before new slides ended in `self.wait(0.1)` has a `pass` that stays last while
            # placeholders remain (comments after a class's last statement fall outside its span, so moving or
            # duplicating the slide would leave them behind); then it goes
            if not any(p["line"] != ln for p in self._placeholders(name)):
                body = [st for st in fn.body if not self._is_preamble(src, st)]
                passes = [st for st in body if isinstance(st, ast.Pass)]
                if passes and (label == "add text" or len(body) > len(passes)):
                    edits += [Edit(src.rel, *_stmt_lines(src, st), "") for st in passes]
            try:
                written = self.project.apply(edits)
                self._sig_at = 0
            except Exception as exc:                # noqa: BLE001
                return {"ok": False, "error": f"could not patch source: {exc}"}
            new = self.render_now(name, interactive=True)
            if "error" in new:
                self._rollback(written)
                self.results.pop(name, None)
                self.render_now(name, interactive=True)
                return {"ok": False, "error": new["error"][-300:]}
            self._commit(label, written)
            return {"ok": True, "message": label, "line": ln, "file": src.rel, "changed": self.last_changed}

    # ------------------------------------------------------- slide numbers
    PAGE_MARK = "# manimble page number"
    PAGE_RE = re.compile(r"# manimble page number(?: pos=(\w+))?(?: start=(-?\d+))?(?: skip=([01]))?(?: total=([01]))?(?: size=(\d+))?(?: sub=([01]))?")
    PAGE_PLACES = {"DR": "to_corner(DR, buff=0.35)", "DOWN": "to_edge(DOWN, buff=0.35)", "DL": "to_corner(DL, buff=0.35)"}
    PAGE_DEFAULTS = {"pos": "DR", "start": 1, "skip": True, "total": True, "size": 24, "sub": False}
    SUB_RE = re.compile(r" · \d+/\d+$")

    @classmethod
    def _page_parse(cls, text: str) -> dict | None:
        m = cls.PAGE_RE.search(text)
        if not m:
            return None
        pos = m.group(1) or "DR"
        return {"pos": pos if pos in cls.PAGE_PLACES else "DR", "start": int(m.group(2) or 1),
                "skip": m.group(3) == "1", "total": m.group(4) == "1", "size": int(m.group(5) or 24),
                "sub": m.group(6) == "1"}

    def _page_settings(self) -> dict | None:
        """The slide-number options recorded in the deck's marker comments; None when the deck has no numbers."""
        for s in self.scenes:
            try:
                src, fn = self._construct(s)
            except Exception:                       # noqa: BLE001
                continue
            hit = self._page_stmt(src, fn)
            if hit:
                return self._page_parse(hit[2]) or dict(self.PAGE_DEFAULTS)
        return None

    def _touched_page_line(self, changed: dict) -> bool:
        """Whether an edit's changed lines include a slide-number line (so the app can offer it to every slide)."""
        if not changed or not changed.get("file"):
            return False
        try:
            lines = self.project.read(changed["file"]).decode("utf-8").split("\n")
        except Exception:                           # noqa: BLE001
            return False
        return any(self.PAGE_MARK in lines[i - 1] for a, b in changed.get("ranges") or []
                   for i in range(a, b + 1) if 0 < i <= len(lines))

    def _page_stmt(self, src, fn):
        """(start, end, text) of the slide-number statement Manimble wrote into construct(), if any."""
        for st in fn.body:
            a, b = _stmt_lines(src, st)
            text = src.data[a:b].decode("utf-8")
            if self.PAGE_MARK in text:
                return a, b, text
        return None

    def _background_is_light(self, src=None, fn=None) -> bool:
        """Whether the slide's background (set in construct(), else manim.cfg) is light, so dark text is needed."""
        color = self._default_background()
        if src is not None and fn is not None:
            try:
                info = self._bg_parse([t for _, _, t in self._bg_statements(src, fn)])
                if info["mode"] == "color" and info["color"]:
                    color = info["color"]
            except Exception:                       # noqa: BLE001
                pass
        try:
            r, g, b = (int(color[i:i + 2], 16) / 255 for i in (1, 3, 5))
        except (ValueError, IndexError):
            return False
        return 0.2126 * r + 0.7152 * g + 0.0722 * b > 0.6

    def _sub_label(self, label: str, stops: int) -> str:
        """`label` with its sub-slide count ("29 / 47 · 1/3") for a slide of `stops` builds; none for a single one."""
        label = self.SUB_RE.sub("", label)
        return f"{label} · 1/{stops}" if stops > 1 else label

    def _stop_count(self, name: str) -> int:
        """The slide's number of builds as last rendered (1 when it has not rendered yet)."""
        rec = self.results.get(name) or {}
        return len((rec.get("data") or {}).get("stops") or [None])

    def _page_line(self, n: int, total: int, st: dict, src=None, fn=None, stops: int = 1) -> str:
        label = f"{n} / {total}" if st["total"] else str(n)
        if st.get("sub"):
            label = self._sub_label(label, stops)
        font = ", font=FONT" if self._font_const() else ""
        color = '"#333333"' if self._background_is_light(src, fn) else '"#FFFFFF"'
        number = f"Text({py_str(label)}, font_size={st['size']}{font}, color={color}).{self.PAGE_PLACES[st['pos']]}"
        if st.get("sub"):                           # counts on at every next_slide() (manimble_helpers.py)
            number = f"sub_slides(self, {number})"
        return (f"self.add({number})"
                f"  {self.PAGE_MARK} pos={st['pos']} start={st['start']} skip={int(st['skip'])} total={int(st['total'])}"
                f" size={st['size']} sub={int(bool(st.get('sub')))}")

    def _sync_sub_count(self, name: str):
        """A slide whose number counts its sub-slides gained or lost a build: bring the "1/3" in step with the render.
        Folded into the last undo step when that step wrote this file, so undo/redo keep the two together."""
        from .srcedit import Edit
        with self.edit_lock:
            self._settle()
            try:
                s = self.scene(name)
                if self.results.get(name, {}).get("key") != self.scene_key(s):
                    return
                src, fn = self._construct(s)
            except Exception:                       # noqa: BLE001
                return
            hit = self._page_stmt(src, fn)
            st = self._page_parse(hit[2]) if hit else None
            if not st or not st["sub"]:
                return
            a, b, text = hit
            m = re.search(r'Text\("([^"\\]*)"', text)
            if not m:
                return
            want = self._sub_label(m.group(1), self._stop_count(name))
            if want == m.group(1):
                return
            try:
                written = self.project.apply([Edit(src.rel, a, b, text[:m.start(1)] + want + text[m.end(1):])])
            except Exception:                       # noqa: BLE001
                return
            self._sig_at = 0
            before, after = written[src.rel]
            last = self.history[-1]["files"].get(src.rel) if self.history else None
            if last and last[1] == before:
                self.history[-1]["files"][src.rel] = (last[0], after)
        self.enqueue(name, front=True)

    def _is_preamble(self, src, st) -> bool:
        """Statements that stay at the top of construct(): docstring, background, theme, slide number, speaker notes."""
        if isinstance(st, ast.Expr) and isinstance(st.value, ast.Constant) and isinstance(st.value.value, str):
            return True
        a, b = _stmt_lines(src, st)
        text = src.data[a:b].decode("utf-8")
        if self.BG_MARK in text or self.PAGE_MARK in text or self.NOTES_MARK in text or "# manimble theme" in text:
            return True
        return isinstance(st, ast.Assign) and len(st.targets) == 1 and ast.unparse(st.targets[0]) == "self.camera.background_color"

    def _preamble_end(self, src, fn) -> tuple[int, str]:
        """(offset, indent) for a new statement after construct()'s preamble."""
        for st in fn.body:
            if not self._is_preamble(src, st):
                return src.line_starts[st.lineno - 1], " " * st.col_offset
        last = fn.body[-1]
        at = src.line_starts[last.end_lineno] if last.end_lineno < len(src.line_starts) else len(src.data)
        return at, " " * last.col_offset

    def _page_edit(self, src, fn, want: str | None, rewrite: bool):
        """One edit that brings construct()'s slide-number line to `want` (None: no line). Unless `rewrite`,
        an existing line only gets its number replaced, so a moved or restyled number keeps its tweaks."""
        from .srcedit import Edit
        old = self._page_stmt(src, fn)
        if old:
            a, b, text = old
            if want is None:
                return Edit(src.rel, a, b, "")
            if rewrite:
                indent = text[:len(text) - len(text.lstrip(" "))]
                return Edit(src.rel, a, b, indent + want + "\n")
            label = re.search(r'Text\("[^"]*"', want).group(0)
            new = re.sub(r'Text\("[^"]*"', lambda m: label, text, count=1)
            return Edit(src.rel, a, b, new) if new != text else None
        if want is None or not fn.body:
            return None
        at, indent = self._preamble_end(src, fn)
        lead = "\n" if at == len(src.data) and not src.data.endswith(b"\n") else ""
        return Edit(src.rel, at, at, lead + indent + want + "\n")

    def _page_edits(self, names: list, st: dict, skip=()) -> list:
        """Renumber the slides of the show in this order (scenes in `skip` are handled by the caller)."""
        edits = []
        total = st["start"] + len(names) - 1
        for i, n in enumerate(names):
            if n in skip:
                continue
            try:
                src, fn = self._construct(self.scene(n))
            except Exception:                       # noqa: BLE001
                continue
            want = None if (st["skip"] and i == 0) else self._page_line(st["start"] + i, total, st, src, fn,
                                                                         self._stop_count(n))
            e = self._page_edit(src, fn, want, rewrite=False)
            if e:
                edits.append(e)
        return edits

    def _page_patch_text(self, text: str, n: int, total: int, st: dict) -> str:
        """The slide-number line applied to a class definition given as text (a new or duplicated slide)."""
        try:
            src = Src("chunk", text.encode("utf-8"))
        except SyntaxError:
            return text
        cls = next((n for n in src.tree.body if isinstance(n, ast.ClassDef)), None)
        fn = next((n for n in (cls.body if cls else []) if isinstance(n, ast.FunctionDef) and n.name == "construct"), None)
        if fn is None or not fn.body:
            return text
        want = self._page_line(n, total, st, src, fn)
        e = self._page_edit(src, fn, want, rewrite=False)
        if e is None:
            return text
        data = bytearray(src.data)
        data[e.start:e.end] = e.text.encode("utf-8")
        return bytes(data).decode("utf-8")

    def page_numbers(self, req: dict) -> dict:
        """Slide numbers: op=get reads the options; op=set writes `self.add(Text("3 / 10") ...)` into every slide of the
        show (pos DR|DOWN|DL, start, skip the title slide, show the total, font size); op=remove deletes them;
        op=spread copies `scene`'s number line (moved, restyled) to every numbered slide, each keeping its own label."""
        from .srcedit import Edit
        op = req.get("op", "get")
        self.refresh_scenes()
        if op == "get":
            st = self._page_settings()
            return {"on": st is not None, **(st or self.PAGE_DEFAULTS)}
        with self.edit_lock:
            self._settle()
            names = self._order_names()
            edits = []
            if op == "remove":
                for s in self.all_scenes:
                    try:
                        src, fn = self._construct(s)
                    except Exception:               # noqa: BLE001
                        continue
                    e = self._page_edit(src, fn, None, True)
                    if e:
                        edits.append(e)
                label = "remove slide numbers"
            elif op == "set":
                pos = str(req.get("pos") or "DR").upper()
                st = {"pos": pos if pos in self.PAGE_PLACES else "DR", "start": int(req.get("start", 1)),
                      "skip": bool(req.get("skip", True)), "total": bool(req.get("total", True)),
                      "size": max(6, min(200, int(req.get("size", 24) or 24))), "sub": bool(req.get("sub", False))}
                total = st["start"] + len(names) - 1
                helped = set()
                for i, n in enumerate(names):
                    try:
                        src, fn = self._construct(self.scene(n))
                    except Exception:               # noqa: BLE001
                        continue
                    want = None if (st["skip"] and i == 0) else self._page_line(st["start"] + i, total, st, src, fn,
                                                                                 self._stop_count(n))
                    e = self._page_edit(src, fn, want, rewrite=True)
                    if e:
                        edits.append(e)
                    if want and st["sub"] and src.rel not in helped:
                        helped.add(src.rel)
                        edits += [h for h in ensure_helpers(self.project, src, ["sub_slides"])
                                  if h.rel == src.rel or not any(x.rel == h.rel for x in edits)]
                label = "slide numbers"
            elif op == "spread":
                try:
                    src, fn = self._construct(self.scene(req.get("scene")))
                except Exception:                   # noqa: BLE001
                    return {"ok": False, "error": "no such slide"}
                hit = self._page_stmt(src, fn)
                if not hit:
                    return {"ok": False, "error": "this slide has no slide number"}
                template = hit[2].strip()
                code, mark = template.split(self.PAGE_MARK, 1)
                fs = re.search(r"font_size=(\d+(?:\.\d+)?)", code)
                if fs:                              # keep the dialog's font size in step with the restyled number
                    mark = re.sub(r" size=\d+", f" size={round(float(fs.group(1)))}", mark)
                template = code + self.PAGE_MARK + mark
                for n in names:
                    try:
                        src, fn = self._construct(self.scene(n))
                    except Exception:               # noqa: BLE001
                        continue
                    old = self._page_stmt(src, fn)
                    if not old:                     # the skipped title slide stays without a number
                        continue
                    a, b, text = old
                    own = re.search(r'Text\("[^"]*"', text)
                    if not own:
                        continue
                    indent = text[:len(text) - len(text.lstrip(" "))]
                    new = indent + re.sub(r'Text\("[^"]*"', lambda m: own.group(0), template, count=1) + "\n"
                    if new != text:
                        edits.append(Edit(src.rel, a, b, new))
                label = "slide number style on every slide"
            else:
                return {"ok": False, "error": f"unknown slide-number operation {op}"}
            if not edits:
                return {"ok": True, "message": "no change"}
            try:
                written = self.project.apply(edits)
                self._sig_at = 0
            except Exception as exc:                # noqa: BLE001
                return {"ok": False, "error": f"could not patch source: {exc}"}
            current = req.get("scene") if req.get("scene") in names else (names[0] if names else None)
            if current:
                new = self.render_now(current, interactive=True)
                if "error" in new:
                    self._rollback(written)
                    self.results.pop(current, None)
                    self.render_now(current, interactive=True)
                    return {"ok": False, "error": "The slide no longer renders with slide numbers, so they were undone: "
                            + new["error"][-300:]}
            self._commit(label, written)
            self.refresh_scenes()
            self.enqueue_all()
            return {"ok": True, "message": label, "changed": self.last_changed}

    # ------------------------------------------------------- one-file Python export
    def export_python(self, req: dict) -> dict:
        """Write the whole deck as one Python file: helper modules inlined, then the slides in show order.
        Deck-local imports are dropped (their code is in the file); everything else is kept as written."""
        self._settle()
        path = req.get("path")
        if not path:
            return {"ok": False, "error": "no destination"}
        self.refresh_scenes()
        include_hidden = bool(req.get("hidden", False))
        wanted = [s for s in self.scenes if include_hidden or not s.get("hidden")]
        scene_names = {s["name"] for s in self.all_scenes}
        local = {rel[:-3] for rel in self.project.py_files()}
        srcs = {}
        for rel in self.project.py_files():
            try:
                srcs[rel[:-3]] = self.project.src(rel)
            except SyntaxError as exc:
                return {"ok": False, "error": f"{rel}: {exc}"}

        def local_import(node) -> bool:
            if isinstance(node, ast.ImportFrom):
                return node.level == 0 and (node.module or "").split(".")[0] in local
            if isinstance(node, ast.Import):
                return all(a.name.split(".")[0] in local for a in node.names)
            return False

        def deps(mod) -> set:
            out = set()
            for n in srcs[mod].tree.body:
                if isinstance(n, ast.ImportFrom) and local_import(n):
                    out.add(n.module.split(".")[0])
                elif isinstance(n, ast.Import) and local_import(n):
                    out |= {a.name.split(".")[0] for a in n.names}
            return out & set(srcs) - {mod}

        def chunk(src, node) -> str:
            a = src.line_starts[node.lineno - 1]
            b = src.line_starts[node.end_lineno] if node.end_lineno < len(src.line_starts) else len(src.data)
            # decorators sit above the node's first line
            for d in getattr(node, "decorator_list", []):
                a = min(a, src.line_starts[d.lineno - 1])
            return src.data[a:b].decode("utf-8")

        # helper modules first, each after the ones it imports; then the non-scene code of the scene modules
        ordered, seen = [], set()

        def visit(mod):
            if mod in seen:
                return
            seen.add(mod)
            for d in sorted(deps(mod)):
                visit(d)
            ordered.append(mod)
        helpers = [m for m in sorted(srcs) if not any(isinstance(n, ast.ClassDef) and n.name in scene_names for n in srcs[m].tree.body)]
        scene_mods = [m for m in sorted(srcs) if m not in helpers]
        for m in helpers + scene_mods:
            visit(m)
        parts = [f'"""{os.path.basename(os.path.dirname(self.deck))}/{os.path.basename(self.deck)}: the whole deck in one file, '
                 f'written by Manimble.\n\nKeep it in the deck folder (or next to the deck\'s assets) so relative paths still work.\n"""\n']
        for mod in ordered:
            src = srcs[mod]
            body = []
            for n in src.tree.body:
                if local_import(n) or (isinstance(n, ast.ClassDef) and n.name in scene_names):
                    continue
                if isinstance(n, ast.Expr) and isinstance(n.value, ast.Constant) and isinstance(n.value.value, str) and n is src.tree.body[0]:
                    continue                                # module docstring
                if isinstance(n, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and body:
                    body.append("\n\n")
                body.append(chunk(src, n))
            text = "".join(body).strip("\n")
            if text:
                parts.append(f"\n# ---- {mod}.py\n\n{text}\n")
        parts.append("\n# ---- slides, in the order of the show\n")
        for s in wanted:
            src = srcs.get(s["module"])
            cls = next((n for n in src.tree.body if isinstance(n, ast.ClassDef) and n.name == s["name"]), None) if src else None
            if cls is None:
                continue
            parts.append("\n\n" + chunk(src, cls).rstrip("\n") + "\n")
        parts.append("\n\nSLIDES = [" + ", ".join(py_str(s["name"]) for s in wanted) + "]   # the show, in order\n")
        out = "".join(parts)
        try:
            ast.parse(out)
        except SyntaxError as exc:
            return {"ok": False, "error": f"the combined file does not parse: line {exc.lineno}: {exc.msg}"}
        try:
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(out)
        except OSError as exc:
            return {"ok": False, "error": str(exc)}
        return {"ok": True, "message": f"{len(wanted)} slides written to {os.path.basename(path)}", "path": path}

    # ------------------------------------------------------- speaker notes
    NOTES_MARK = "# manimble notes"

    def _notes_stmt(self, src, fn):
        """(statement, keyword) of the leading `self.next_slide(notes=...)` that holds the slide's speaker notes."""
        for st in fn.body:
            if isinstance(st, ast.Expr) and isinstance(st.value, ast.Call) and ast.unparse(st.value.func) == "self.next_slide":
                kw = next((k for k in st.value.keywords if k.arg == "notes"), None)
                if kw is not None and isinstance(kw.value, ast.Constant) and isinstance(kw.value.value, str):
                    return st, kw
                return None
            if not self._is_preamble(src, st):
                return None
        return None

    def _notes_of(self, name: str) -> str:
        try:
            src, fn = self._construct(self.scene(name))
            hit = self._notes_stmt(src, fn)
            return hit[1].value.value if hit else ""
        except Exception:                           # noqa: BLE001
            return ""

    def notes(self, req: dict) -> dict:
        """Speaker notes of a slide: op=get -> {text}; op=set writes `self.next_slide(notes="...")` at the top of
        construct() (what manim-slides' presenter shows for the first build), or removes it for empty text."""
        from .srcedit import Edit
        if req.get("stop") is not None:
            return self.build_notes(req)
        op = req.get("op", "get")
        name = req["scene"]
        self.refresh_scenes()
        if op == "get":
            return {"text": self._notes_of(name)}
        with self.edit_lock:
            self._settle()
            text = str(req.get("text") or "")
            try:
                src, fn = self._construct(self.scene(name))
            except (EditError, KeyError) as exc:
                return {"ok": False, "error": str(exc)}
            hit = self._notes_stmt(src, fn)
            if hit:
                st, kw = hit
                if kw.value.value == text:
                    return {"ok": True, "message": "no change"}
                if text:
                    a, b = src.span(kw.value)
                    edit = Edit(src.rel, a, b, py_str(text))
                elif not st.value.args and len(st.value.keywords) == 1:
                    a, b = _stmt_lines(src, st)
                    edit = Edit(src.rel, a, b, "")
                else:
                    edit = remove_kwargs(src, st.value, {kw})
            else:
                if not text.strip():
                    return {"ok": True, "message": "no change"}
                first = fn.body[0]
                doc = isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant) and isinstance(first.value.value, str)
                if doc and len(fn.body) > 1:
                    first = fn.body[1]
                indent = " " * first.col_offset
                line = f"self.next_slide(notes={py_str(text)})  {self.NOTES_MARK}"
                if doc and len(fn.body) == 1:
                    at = src.line_starts[first.end_lineno] if first.end_lineno < len(src.line_starts) else len(src.data)
                    lead = "\n" if at == len(src.data) and not src.data.endswith(b"\n") else ""
                    edit = Edit(src.rel, at, at, lead + indent + line + "\n")
                else:
                    at = src.line_starts[first.lineno - 1]
                    edit = Edit(src.rel, at, at, indent + line + "\n")
            try:
                written = self.project.apply([edit])
                self._sig_at = 0
            except Exception as exc:                # noqa: BLE001
                return {"ok": False, "error": f"could not patch source: {exc}"}
            new = self.render_now(name, interactive=True)
            if "error" in new:
                self._rollback(written)
                self.results.pop(name, None)
                self.render_now(name, interactive=True)
                return {"ok": False, "error": "The slide no longer renders with these notes (its class needs manim_slides' "
                        "next_slide), so they were undone: " + new["error"][-300:]}
            self._commit("speaker notes", written)
            self.refresh_scenes()
            self.enqueue_all()
            return {"ok": True, "message": "speaker notes", "changed": self.last_changed}

    # ------------------------------------------------------------- alt text
    def _alt_text_stmt(self, cls):
        """The `alt_text = "..."` class attribute that describes the slide for people who cannot see it."""
        for st in cls.body:
            if (isinstance(st, ast.Assign) and len(st.targets) == 1 and isinstance(st.targets[0], ast.Name)
                    and st.targets[0].id == "alt_text" and isinstance(st.value, ast.Constant)
                    and isinstance(st.value.value, str)):
                return st
        return None

    def _scene_class(self, name: str):
        s = self.scene(name)
        src = self.project.src(s["file"])
        cls = next((n for n in src.tree.body if isinstance(n, ast.ClassDef) and n.name == name), None)
        if cls is None:
            raise EditError(f"{name} is not a class in {s['file']}")
        return src, cls

    def _alt_text_of(self, name: str) -> str:
        try:
            st = self._alt_text_stmt(self._scene_class(name)[1])
            return st.value.value if st else ""
        except Exception:                           # noqa: BLE001
            return ""

    def alt_text(self, req: dict) -> dict:
        """A slide's alt text: op=get -> {text}; op=set writes `alt_text = "..."` at the top of its class (removed
        for empty text). Not drawn and left out of the scene's key, so nothing re-renders."""
        from .srcedit import Edit
        op = req.get("op", "get")
        name = req["scene"]
        self.refresh_scenes()
        if op == "get":
            return {"text": self._alt_text_of(name)}
        with self.edit_lock:
            self._settle()
            text = str(req.get("text") or "").strip()
            try:
                src, cls = self._scene_class(name)
            except (EditError, KeyError) as exc:
                return {"ok": False, "error": str(exc)}
            st = self._alt_text_stmt(cls)
            if st is not None:
                if st.value.value == text:
                    return {"ok": True, "message": "no change"}
                if text:
                    a, b = src.span(st.value)
                    edit = Edit(src.rel, a, b, py_str(text))
                else:
                    a, b = _stmt_lines(src, st)
                    edit = Edit(src.rel, a, b, "")
            else:
                if not text:
                    return {"ok": True, "message": "no change"}
                first = cls.body[0]
                doc = isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant) and isinstance(first.value.value, str)
                indent = " " * first.col_offset
                line = indent + f"alt_text = {py_str(text)}\n"
                if doc:                             # after the class docstring
                    at = src.line_starts[first.end_lineno] if first.end_lineno < len(src.line_starts) else len(src.data)
                    lead = "\n" if at == len(src.data) and not src.data.endswith(b"\n") else ""
                    edit = Edit(src.rel, at, at, lead + line)
                elif first.lineno == cls.lineno:    # `class A(Slide): pass` on one line
                    return {"ok": False, "error": f"{name}'s class is on one line; give it a body first"}
                else:
                    at = src.line_starts[first.lineno - 1]
                    edit = Edit(src.rel, at, at, line)
            try:
                written = self.project.apply([edit])
                self._sig_at = 0
            except Exception as exc:                # noqa: BLE001
                return {"ok": False, "error": f"could not patch source: {exc}"}
            self._commit("alt text", written)
            return {"ok": True, "message": "alt text", "changed": self.last_changed}

    # -------------------------------------------------------- build notes
    BUILD_NOTES_MARK = "# manimble build notes"

    def _first_build_notes_stmt(self, src, fn):
        """The `"..."  # manimble build notes` string statement at the top of construct() that holds the first
        build's notes (the leading next_slide(notes=...) already holds the slide's)."""
        for st in fn.body:
            if not self._is_preamble(src, st):
                return None
            if isinstance(st, ast.Expr) and isinstance(st.value, ast.Constant) and isinstance(st.value.value, str):
                a, b = _stmt_lines(src, st)
                if self.BUILD_NOTES_MARK in src.data[a:b].decode("utf-8"):
                    return st
        return None

    def _build_notes_call(self, src, fn, stops: list, k: int):
        """(call, notes keyword or None) of the plain `self.next_slide(...)` in construct() that starts build `k`
        (k >= 1), whose notes= Manim Slides shows for that build; EditError when there is no such call."""
        site = stops[k - 1].get("site")
        if not site or site.get("file") != src.rel:
            raise EditError("this build's pause is not in the slide's own code")
        key = lambda st: st.get("site") and (st["site"].get("file"), tuple(st["site"].get("pos") or ()))
        if sum(1 for st in stops if key(st) == key(stops[k - 1])) > 1:
            raise EditError("this build's next_slide() runs more than once")
        call = src.find_call(site["pos"])
        stmt = src.parent.get(call) if call is not None else None
        if not isinstance(stmt, ast.Expr) or ast.unparse(call.func) != "self.next_slide" \
                or src.enclosing(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)) is not fn \
                or src.enclosing(stmt, (ast.For, ast.AsyncFor, ast.While)) is not None:
            raise EditError("this build does not start with a plain self.next_slide() in construct()")
        kw = next((k for k in call.keywords if k.arg == "notes"), None)
        if kw is not None and not (isinstance(kw.value, ast.Constant) and isinstance(kw.value.value, str)):
            raise EditError("this build's notes are computed in the source")
        return call, kw

    def _first_build_notes(self, name: str) -> str:
        try:
            src, fn = self._construct(self.scene(name))
            st = self._first_build_notes_stmt(src, fn)
            return st.value.value if st is not None else ""
        except Exception:                           # noqa: BLE001
            return ""

    def _build_notes_of(self, name: str, stops: list) -> list[str]:
        """The notes of each build alone (Presenter View shows them under the slide's notes)."""
        out = [""] * len(stops)
        try:
            src, fn = self._construct(self.scene(name))
        except Exception:                           # noqa: BLE001
            return out
        st = self._first_build_notes_stmt(src, fn)
        if st is not None and out:
            out[0] = st.value.value
        for k in range(1, len(stops)):
            try:
                _, kw = self._build_notes_call(src, fn, stops, k)
                out[k] = kw.value.value if kw is not None else ""
            except Exception:                       # noqa: BLE001
                pass
        return out

    def build_notes(self, req: dict) -> dict:
        """Notes of one build of a slide (`notes` with a `stop`): op=get -> {text}; op=set writes them on the
        next_slide() that starts the build, or for the first build in `"..."  # manimble build notes` at the top
        of construct(); empty text removes them."""
        from .srcedit import Edit
        name = req["scene"]
        with self.edit_lock:
            self._settle()
            rec = self.fresh_record(name)
            if "error" in rec:
                return {"ok": False, "error": rec["error"]}
            stops = rec["data"]["stops"]
            k = int(req["stop"])
            if not 0 <= k < len(stops):
                return {"ok": False, "error": "no such build"}
            if req.get("op", "get") == "get":
                return {"text": self._build_notes_of(name, stops)[k]}
            text = str(req.get("text") or "")
            try:
                src, fn = self._construct(self.scene(name))
                if k == 0:
                    st = self._first_build_notes_stmt(src, fn)
                    if st is not None:
                        if st.value.value == text:
                            return {"ok": True, "message": "no change"}
                        a, b = _stmt_lines(src, st)
                        edit = Edit(src.rel, a, b, " " * st.col_offset + f"{py_str(text)}  {self.BUILD_NOTES_MARK}\n"
                                    if text else "")
                    elif not text.strip():
                        return {"ok": True, "message": "no change"}
                    else:
                        hit = self._notes_stmt(src, fn)
                        if hit:             # right after the slide's notes
                            a, b = _stmt_lines(src, hit[0])
                            at, indent = b, " " * hit[0].col_offset
                        else:
                            at, indent = self._preamble_end(src, fn)
                        lead = "\n" if at == len(src.data) and not src.data.endswith(b"\n") else ""
                        edit = Edit(src.rel, at, at, lead + indent + f"{py_str(text)}  {self.BUILD_NOTES_MARK}\n")
                else:
                    call, kw = self._build_notes_call(src, fn, stops, k)
                    if kw is not None and kw.value.value == text:
                        return {"ok": True, "message": "no change"}
                    if kw is not None and text:
                        edit = Edit(src.rel, *src.span(kw.value), py_str(text))
                    elif kw is not None and len(call.args) + len(call.keywords) == 1:
                        a, b = src.span(kw)
                        edit = Edit(src.rel, a, b, "")
                    elif kw is not None:
                        edit = remove_kwargs(src, call, {kw})
                    elif not text.strip():
                        return {"ok": True, "message": "no change"}
                    else:
                        edit = insert_kwarg(src, call, "notes", py_str(text))
            except (EditError, KeyError) as exc:
                return {"ok": False, "error": f"Build notes cannot be written here: {exc}"}
            try:
                written = self.project.apply([edit])
                self._sig_at = 0
            except Exception as exc:                # noqa: BLE001
                return {"ok": False, "error": f"could not patch source: {exc}"}
            new = self.render_now(name, interactive=True)
            if "error" in new:
                self._rollback(written)
                self.results.pop(name, None)
                self.render_now(name, interactive=True)
                return {"ok": False, "error": "The slide no longer renders with these notes, so they were undone: "
                        + new["error"][-300:]}
            self._commit(f"build {k + 1} notes", written)
            self.refresh_scenes()
            self.enqueue_all()
            return {"ok": True, "message": f"build {k + 1} notes", "changed": self.last_changed}

    def deck_pages(self, req: dict | None = None) -> dict:
        """Every build of every slide, in order, for the slideshow and Presenter View (hidden slides left out).

        Without `ahead`, every out-of-date slide is rendered before the reply. With `current` and `ahead`, only
        `current` and the `ahead - 1` slides after it are waited for; the other out-of-date slides go to the front
        of the background queue in show order (continuing after those, then from the top) and come back as
        {"pending": true, "pages": [], "builds": n}, n being their last render's build count (1 if never rendered).
        Each one's `rendered` event says it is time to ask again; `ahead` 0 waits for nothing."""
        req = req or {}
        self._settle()
        self.refresh_scenes()
        names = [s["name"] for s in self.visible_scenes()]
        ahead = req.get("ahead")
        if ahead is None:
            wait = set(names)
        else:
            start = names.index(req["current"]) if req.get("current") in names else 0
            wait = set(names[start:start + max(0, int(ahead))])
            order = names[start:] + names[:start]
            pending = [n for n in order if n not in wait and self.status(n) in ("pending", "stale", "queued")]
            with self.cv:
                for n in pending:
                    if n in self.queue:
                        self.queue.remove(n)
                self.queue[0:0] = pending
                self.cv.notify()
        return {"slides": [self._slide_pages(n, n in wait) for n in names]}

    def _wait_ready(self, name: str):
        """Render `name` on the interactive worker if it is out of date, or wait for the render in progress."""
        if self.status(name) in ("pending", "stale", "queued"):
            with self.cv:
                if name in self.queue:
                    self.queue.remove(name)
            if self.render_now(name, interactive=True).get("cancelled"):
                return
        deadline = time.time() + 120
        while self.status(name) in ("pending", "stale", "queued", "rendering") and time.time() < deadline:
            time.sleep(0.05)

    def _slide_pages(self, name: str, wait: bool) -> dict:
        """One slide's `deck_pages` entry, read straight from its render record: the editor's per-object analysis
        (what `scene` returns) is not needed to show the pictures."""
        if wait:
            self._wait_ready(name)
        rec = self.results.get(name)
        st = self.status(name)
        if st == "error":
            return {"scene": name, "error": (rec or {}).get("error", "not rendered"), "pages": []}
        if st != "ready" or not rec or "data" not in rec:
            builds = len(rec["data"]["stops"]) if rec and "data" in rec else 1
            return {"scene": name, "pages": [], "pending": True, "builds": max(1, builds)}
        base = str(self.cache_dir / name / rec["dir"]) + "/"
        data = rec["data"]
        self._write_pics(name, rec)
        links: list = [[] for _ in data["stops"]]
        if any(b"manimble_link" in self.project.src(rel).data for rel in self.project.py_files()):
            data = self._rebased(data)
            pw, ph = data["size"]
            urls: dict = {}
            for k, stop in enumerate(data["stops"]):
                for v in stop["visible"]:
                    oid = str(int(v[0]))
                    if oid not in urls:
                        o = data["objects"].get(oid)
                        urls[oid] = self.planner.link_of(o) if o and o["kind"] in ("text", "tex") else None
                    if urls[oid]:
                        links[k].append([v[1] / pw, v[3] / pw, v[2] / ph, v[4] / ph, urls[oid]])
        return {"scene": name, "pages": [base + st["png"] for st in data["stops"]], "notes": self._notes_of(name),
                "buildNotes": self._build_notes_of(name, data["stops"]), "links": links}

    def _write_pics(self, name: str, rec: dict):
        """pics.json beside a render's frames: where the inserted pictures sit on each build's frame (and on the
        thumbnail, which is the last build), as [x0, y0, x1, y1] fractions of the slide, y from the top. The app's dark mode and inverted colours put the original pixels back there, so a picture keeps its
        own colours in the navigator, slideshow and Presenter View as it does on the canvas."""
        d = self.cache_dir / name / rec["dir"]
        done = getattr(self, "_pics_done", None)
        if done is None:
            done = self._pics_done = set()
        if str(d) in done:
            return
        try:
            data = rec["data"]
            pw, ph = data["size"]
            objs = data.get("objects") or {}
            pages: dict = {}
            for st in data["stops"]:
                if not st.get("png"):
                    continue
                pages[st["png"]] = [[round(v[1] / pw, 5), round(v[2] / ph, 5), round(v[3] / pw, 5), round(v[4] / ph, 5)]
                                    for v in st.get("visible", [])
                                    if (objs.get(str(int(v[0]))) or {}).get("kind") in ("image", "video")]
            # the layers of the builds with pictures, bottom to top, so a picture keeps what shows through it:
            # [file, x, y, width, height (fractions of the slide), whether it is a picture]
            layers = {st["png"]: [[st["bg"], 0, 0, 1, 1, False]] + [
                [sp["file"], round(sp["x"] / pw, 6), round(sp["y"] / ph, 6), round(sp["w"] / pw, 6), round(sp["h"] / ph, 6),
                 (objs.get(str(int(sp["oid"]))) or {}).get("kind") in ("image", "video")] for sp in st.get("sprites", [])]
                for st in data["stops"] if st.get("png") and st.get("bg") and pages[st["png"]]}
            last = next((st["png"] for st in reversed(data["stops"]) if st.get("png")), None)
            if last:
                pages["thumb.jpg"] = pages[last]
                if last in layers:
                    layers["thumb.jpg"] = layers[last]
            f = d / "pics.json"
            if d.is_dir():
                body = json.dumps({"pages": pages, "layers": layers})
                if not f.exists() or f.read_text() != body:
                    f.write_text(body)
            done.add(str(d))
        except (OSError, KeyError, TypeError, ValueError, IndexError):
            pass

    @staticmethod
    def _stop_links(sc: dict, stop: dict, with_oid: bool = False) -> list:
        """Clickable regions of one build: [x0, x1, y0, y1, url] per linked text on screen, as fractions of the
        slide, y from the top (the animated player's link format); (oid, region) pairs with `with_oid`."""
        pw, ph = sc["size"]
        out = []
        for v in stop["visible"]:
            oid = str(int(v[0]))
            url = ((sc["objects"].get(oid) or {}).get("format") or {}).get("link")
            if url:
                r = [v[1] / pw, v[3] / pw, v[2] / ph, v[4] / ph, url]
                out.append((oid, r) if with_oid else r)
        return out

    # ------------------------------------------------------------ insert
    def _font_const(self) -> bool:
        return bool(self.project.top_level_assigns("FONT"))

    def _text_color_value(self) -> str | None:
        """The deck theme's TEXT_COLOR (see manimble/themes), when it is a plain '#RRGGBB' string."""
        hits = self.project.top_level_assigns("TEXT_COLOR")
        v = hits[0][1].value if hits and isinstance(hits[0][1], ast.Constant) else None
        return v if isinstance(v, str) and re.fullmatch(r"#[0-9A-Fa-f]{6}", v) else None

    def _theme_value(self) -> str | None:
        """The deck's THEME name (manimble/themes), when it has one."""
        hits = self.project.top_level_assigns("THEME")
        return hits[0][1].value if hits and isinstance(hits[0][1], ast.Constant) and isinstance(hits[0][1].value, str) else None

    def _text_color(self, preview: bool = False) -> str | None:
        """Source for new text in the theme's colour: the constant's name, or for a preview its value."""
        v = self._text_color_value()
        return None if v is None else py_str(v) if preview else "TEXT_COLOR"

    def _font_value(self) -> str | None:
        """The deck's FONT constant, when it is a plain string."""
        hits = self.project.top_level_assigns("FONT")
        return hits[0][1].value if hits and isinstance(hits[0][1], ast.Constant) and isinstance(hits[0][1].value, str) else None

    def _units(self, name: str | None):
        """(ux, uy, pw, ph): manim units per frame pixel and the frame size in pixels."""
        rec = self.results.get(name) if name else None
        data = (rec or {}).get("data")
        if data:
            (fw, fh), (pw, ph) = data["frame"], data["size"]
        else:
            fw, fh, pw, ph = 14.222222, 8.0, 1280, 720
        return fw / pw, fh / ph, pw, ph

    def _insert_code(self, kind: str, req: dict, preview: bool = False, ends=(None, None)) -> str | None:
        font = ""
        if self._font_const():
            if preview:
                hits = self.project.top_level_assigns("FONT")
                if hits and isinstance(hits[0][1], ast.Constant):
                    font = f", font={py_str(hits[0][1].value)}"
            else:
                font = ", font=FONT"
        ink = self._text_color(preview) or "WHITE"   # the theme's text colour for text, formulas and shapes
        tc = "" if ink == "WHITE" else f", color={ink}"
        origin = "(0, 0, 0)"
        # drawn on the canvas: start/end in frame pixels -> manim units
        a, b = (-1.5, 0.0), (1.5, 0.0)
        if req.get("sx") is not None:
            ux, uy, pw, ph = self._units(req.get("scene"))
            a = ((float(req["sx"]) - pw / 2) * ux, (ph / 2 - float(req["sy"])) * uy)
            b = ((float(req["ex"]) - pw / 2) * ux, (ph / 2 - float(req["ey"])) * uy)
            origin = f"({fmt((a[0] + b[0]) / 2)}, {fmt((a[1] + b[1]) / 2)}, 0)"
        w, h = max(abs(b[0] - a[0]), 0.05), max(abs(b[1] - a[1]), 0.05)
        pa, pb = f"({fmt(a[0])}, {fmt(a[1])}, 0)", f"({fmt(b[0])}, {fmt(b[1])}, 0)"
        pa, pb = ends[0] or pa, ends[1] or pb            # ends attached to objects (`rect.get_right()`)
        drawn = req.get("sx") is not None
        # pasted text comes with its words, and the bold, italics and colours of some of its characters
        value = str(req.get("value") or "Text")
        t2 = "".join(f", {k}={v}" for k, v in t2_literals(value, req.get("styles") or {}, {}).items() if v)
        codes = {
            "text": f'Text({py_str(value)}, font_size=36{font}{tc}{t2}).move_to({origin})',
            "formula": f'MathTex({py_tex(req.get("tex") or "x^2 + y^2 = z^2", True)}, font_size=48{tc}).move_to({origin})',
            "rectangle": f'Rectangle(width={fmt(w) if drawn else 3}, height={fmt(h) if drawn else 1.8}, color={ink}, stroke_width=4).move_to({origin})',
            "rounded": f'RoundedRectangle(width={fmt(w) if drawn else 3}, height={fmt(h) if drawn else 1.8}, corner_radius=0.25, color={ink}, stroke_width=4).move_to({origin})',
            "circle": f'Circle(radius={fmt(min(w, h) / 2) if drawn else 1}, color={ink}, stroke_width=4).move_to({origin})',
            "ellipse": f'Ellipse(width={fmt(w) if drawn else 3}, height={fmt(h) if drawn else 1.8}, color={ink}, stroke_width=4).move_to({origin})',
            "triangle": f'Triangle(color={ink}, stroke_width=4).scale(1.2).move_to({origin})',
            "line": f'Line({pa}, {pb}, color={ink}, stroke_width=4)',
            "arrow": f'Arrow({pa}, {pb}, buff=0, color={ink})',
            "darrow": f'DoubleArrow({pa}, {pb}, buff=0, color={ink})',
        }
        if kind == "table":
            r, c = max(1, int(req.get("rows", 3))), max(1, int(req.get("cols", 3)))
            words = req.get("style") == "word"         # Table of Paragraphs (plain text) vs MathTable (LaTeX cells)
            data = "[" + ", ".join("[" + ", ".join('""' for _ in range(c)) + "]" for _ in range(r)) + "]"
            codes["table"] = (f"{'Table' if words else 'MathTable'}({data}, include_outer_lines=True, "
                              f"element_to_mobject={BLANK_CELLS['word' if words else 'math']}).scale(0.7).move_to({origin})")
        if kind == "image":
            iw = fmt(w) if drawn else fmt(float(req.get("width") or 4))     # drawn / placed: the box's width in manim units
            where = (py_str(req["path"]) if preview
                     else f'str(__import__("pathlib").Path(__file__).resolve().parent / {py_str(req["file"])})')
            if str(req.get("file") or req.get("path") or "").lower().endswith(".svg"):
                # a vector picture (svg_icon's copy, 2 units high as made): scaled with its strokes, so a resize keeps
                # their weight in proportion
                from .svg_icon import aspect
                k = float(iw) / (2 * aspect(req["path"]))
                codes["image"] = f'SVGMobject({where}).scale({fmt(k, 4)}, scale_stroke=True).move_to({origin})'
            else:
                codes["image"] = f'ImageMobject({where}).set(width={iw}).move_to({origin})'
        if kind == "code":                 # pasted: code Copy took from another slide (copy_objects)
            return str(req.get("code") or "") or None
        if kind == "pen":
            pts = [p for p in (req.get("points") or []) if isinstance(p, (list, tuple)) and len(p) == 2]
            if len(pts) < 2:
                return None
            ux, uy, pw, ph = self._units(req.get("scene"))
            coords = ", ".join(f"({fmt((float(x) - pw / 2) * ux, 2)}, {fmt((ph / 2 - float(y)) * uy, 2)}, 0)" for x, y in pts)
            color = str(req.get("color") or "#FF3B30").upper()
            if not re.fullmatch(r"#[0-9A-F]{6}", color):
                color = "#FF3B30"
            width = fmt(min(max(float(req.get("width", 6) or 6), 0.5), 60), 1)
            codes["pen"] = f'VMobject(color={py_str(color)}, stroke_width={width}).set_points_smoothly([{coords}])'
        return codes.get(kind)

    def insert_sprite(self, req: dict) -> dict:
        """Instant raster of what an insert will look like (shown while the real insert renders)."""
        code = self._insert_code(req["kind"], req, preview=True)
        if code is None:
            return {"error": "unknown element"}
        return self.aux_worker.request({"cmd": "sprite", "kind": "code", "code": code, "out": str(self.cache_dir / "sprites")})

    def insert(self, req: dict) -> dict:
        with self.edit_lock:
            self._settle()
            name, kind = req["scene"], req["kind"]
            rec = self.fresh_record(name)
            if "error" in rec:
                return {"ok": False, "error": rec["error"]}
            req, gone = self._resolve_ids(name, rec, req)
            if gone:
                return {"ok": False, "error": gone}
            nstops = len(rec["data"]["stops"])
            code = self._insert_code(kind, req)
            if code is None:
                return {"ok": False, "error": f"unknown element {kind}"}
            try:
                stops = rec["data"]["stops"]
                si = min(int(req.get("stop", 0)), nstops - 1)
                scene = self.scene(name)
                site = stops[si].get("site") if si < nstops - 1 else None
                where = _insert_where(stops, si)
                edit, line = self.planner.plan_insert(scene, si, nstops, code, site, tag="pen" if kind == "pen" else "",
                                                      **where)
                extra = []
                if kind in ("line", "arrow", "darrow") and (req.get("startAnchor") or req.get("endAnchor")):
                    ends, extra = self._anchored_ends(rec["data"], scene, line, [req.get("startAnchor"), req.get("endAnchor")])
                    if extra or any(ends):
                        # redrawn every frame, so the attached ends follow the objects when they move later
                        code = f"always_redraw(lambda: {self._insert_code(kind, req, ends=ends)})"
                        edit, line = self.planner.plan_insert(scene, si, nstops, code, site, **where)
                        # naming an object (`shape1 = ...` + `self.add(shape1)`) above the insert pushes it down
                        src = self.project.src(edit.rel)
                        line += sum(e.text.count("\n") - src.data[e.start:e.end].count(b"\n")
                                    for e in extra if e.rel == edit.rel and e.start <= edit.start)
                written = self.project.apply([edit] + extra)
                self._sig_at = 0
            except Exception as exc:
                return {"ok": False, "error": str(exc)}
            new = self.render_now(name, interactive=True)
            if "error" in new:
                self._rollback(written)
                self.results.pop(name, None)
                self.render_now(name, interactive=True)
                return {"ok": False, "error": new["error"]}
            if kind == "code" and req.get("box"):
                written, new = self._place_pasted(name, si, edit.rel, line, req["box"], written, new)
            self._commit(f"insert {kind}", written)
            d = new["data"]
            vis = {v[0] for v in d["stops"][min(si, len(d["stops"]) - 1)]["visible"]}
            shown = any(oid in vis for oid in (int(k) for k, o in d["objects"].items()
                                                 if o["frames"][-1]["pos"][0] == line and o["frames"][-1]["file"] == edit.rel))
            return {"ok": True, "message": f"inserted {kind}", "line": line, "file": edit.rel,
                    "changed": self.last_changed, "hidden": not shown}

    def _place_pasted(self, name, stop, rel, line, want, written, new):
        """A pasted copy (code Copy took) moved so that what it makes sits where the copied objects did (`want`, their
        box in frame px): its code is placed by the centre of what the call returns, which can be more than they are
        (a helper's whole drawing). The `.move_to((x, y, 0))` ending the inserted line is corrected and the slide
        rendered again when they are more than 2 px apart."""
        d = new["data"]
        st = d["stops"][min(stop, len(d["stops"]) - 1)]
        boxes = [v for v in st["visible"] if (o := d["objects"].get(str(v[0]))) is not None
                 and o["frames"][-1]["file"] == rel and o["frames"][-1]["pos"][0] == line]
        if not boxes:
            return written, new
        dx = (want[0] + want[2]) / 2 - (min(b[1] for b in boxes) + max(b[3] for b in boxes)) / 2
        dy = (want[1] + want[3]) / 2 - (min(b[2] for b in boxes) + max(b[4] for b in boxes)) / 2
        if abs(dx) <= 2 and abs(dy) <= 2:
            return written, new
        src = self.project.src(rel)
        a = src.line_starts[line - 1]
        b = src.line_starts[line] if line < len(src.line_starts) else len(src.data)
        text = src.data[a:b].decode("utf-8")
        m = list(re.finditer(r"\.move_to\(\((-?[\d.]+), (-?[\d.]+), 0\)\)", text))
        if not m:
            return written, new
        ux, uy, _, _ = self._units(name)
        x, y = float(m[-1].group(1)) + dx * ux, float(m[-1].group(2)) - dy * uy
        start = a + len(text[:m[-1].start()].encode("utf-8"))
        end = a + len(text[:m[-1].end()].encode("utf-8"))
        from .srcedit import Edit
        again = self.project.apply([Edit(rel, start, end, f".move_to(({fmt(x)}, {fmt(y)}, 0))")])
        placed = self.render_now(name, interactive=True)
        if "error" in placed:
            self._rollback(again)
            self.results.pop(name, None)
            return written, self.render_now(name, interactive=True)
        for f, (before, after) in again.items():
            written[f] = (written[f][0] if f in written else before, after)
        return written, placed

    def _anchored_ends(self, data, scene, line, anchors):
        """Expressions for the ends of a line inserted at `line` of the scene's construct() that are attached to
        objects (`{"oid": 3, "at": "UR"}` -> `shape1.get_corner(UR)`), plus the edits naming those objects. An end
        whose object cannot be read there (no name, made in a loop or a helper) keeps its coordinates."""
        src = self.project.src(scene["file"])
        cls = next((n for n in src.tree.body if isinstance(n, ast.ClassDef) and n.name == scene["name"]), None)
        fn = next((n for n in (cls.body if cls else []) if isinstance(n, ast.FunctionDef) and n.name == "construct"), None)
        ends, edits, named = [None, None], [], {}
        for i, an in enumerate(anchors):
            obj = data["objects"].get(str((an or {}).get("oid")))
            if fn is None or obj is None:
                continue
            got = self.planner.anchor_point(obj, str(an.get("at")), src.rel, fn.lineno, line, named)
            if got:
                ends[i] = got[0]
                edits += got[1]
        return ends, edits

    def insert_many(self, req: dict) -> dict:
        """Insert several elements (`items`: one dict per element, as for `insert`) at the same build as one undo step.
        `replace_image` ({oid, file}) also points that picture at another file in the deck folder, in the same step
        (with no items it is the whole step: a Python plot run again)."""
        with self.edit_lock:
            self._settle()
            name = req["scene"]
            items = [it for it in (req.get("items") or []) if isinstance(it, dict) and it.get("kind")]
            if not items and not req.get("replace_image"):
                return {"ok": False, "error": "nothing to insert"}
            rec = self.fresh_record(name)
            if "error" in rec:
                return {"ok": False, "error": rec["error"]}
            req, gone = self._resolve_ids(name, rec, req)
            if gone:
                return {"ok": False, "error": gone}
            stops = rec["data"]["stops"]
            nstops = len(stops)
            si = min(int(req.get("stop", 0)), nstops - 1)
            site = stops[si].get("site") if si < nstops - 1 else None
            try:
                edits = []
                for it in items:
                    code = self._insert_code(it["kind"], dict(it, scene=name))
                    if code is None:
                        return {"ok": False, "error": f"unknown element {it['kind']}"}
                    edit, _ = self.planner.plan_insert(self.scene(name), si, nstops, code, site,
                                                       tag="pen" if it["kind"] == "pen" else "", **_insert_where(stops, si))
                    edits.append(edit)
                swap = req.get("replace_image")
                if isinstance(swap, dict) and swap.get("file"):
                    obj = rec["data"]["objects"].get(str(swap.get("oid")))
                    if obj is None or obj.get("kind") != "image":
                        return {"ok": False, "error": "the picture is no longer on the slide"}
                    edits = self.planner.plan_image_file(obj, str(swap["file"]), self.deck) + edits
                # edits at one offset land in reverse order of application: keep the items' order on the slide
                written = self.project.apply(list(reversed(edits)))
                self._sig_at = 0
            except Exception as exc:
                return {"ok": False, "error": str(exc)}
            new = self.render_now(name, interactive=True)
            if "error" in new:
                self._rollback(written)
                self.results.pop(name, None)
                self.render_now(name, interactive=True)
                return {"ok": False, "error": new["error"]}
            kinds = {it["kind"] for it in items}
            what = (f"{len(items)} {next(iter(kinds))}s" if len(kinds) == 1 else f"{len(items)} elements") if items else "new picture"
            self._commit(f"insert {what}" if items else "replace picture", written)
            return {"ok": True, "message": f"inserted {what}", "file": edits[0].rel, "changed": self.last_changed}

    def delete_build(self, req: dict) -> dict:
        """Remove one build of a slide: the next_slide() that ends it goes, so its frame is no longer a stop and
        what it showed carries on into the next build. The last build has no next_slide() of its own, so the one
        before it goes instead (the last two builds become one). Nothing on the slide is deleted."""
        with self.edit_lock:
            self._settle()
            name = req["scene"]
            rec = self.fresh_record(name)
            if "error" in rec:
                return {"ok": False, "error": rec["error"]}
            stops = rec["data"]["stops"]
            nstops = len(stops)
            if nstops < 2:
                return {"ok": False, "error": "this slide has only one build"}
            si = max(0, min(int(req.get("stop", 0)), nstops - 1))
            ender = min(si, nstops - 2)
            site = stops[ender].get("site")
            key = lambda st: st.get("site") and (st["site"].get("file"), tuple(st["site"].get("pos") or ()))
            if site and sum(1 for st in stops if key(st) == key(stops[ender])) > 1:
                return {"ok": False, "error": "this build's next_slide() runs more than once; remove it in the source instead"}
            try:
                written = self.project.apply(self.planner.plan_delete_stop(self.scene(name), site))
                self._sig_at = 0
            except Exception as exc:
                return {"ok": False, "error": str(exc)}
            new = self.render_now(name, interactive=True)
            if "error" in new:
                self._rollback(written)
                self.results.pop(name, None)
                self.render_now(name, interactive=True)
                return {"ok": False, "error": new["error"]}
            self._commit(f"delete build {si + 1}", written)
            left = len(new["data"]["stops"])
            return {"ok": True, "message": f"deleted build {si + 1}", "stop": min(ender, left - 1),
                    "changed": self.last_changed}

    NEW_BUILD_MARK = "# manimble new build"

    def new_build(self, req: dict) -> dict:
        """Add an empty build right after build `stop`: a `self.next_slide()` ends that build and a short
        `self.wait(0.1)` fills the new one (manim-slides skips a build with no animation in it). It shows what the
        build before it shows; the notes of the builds around it stay where they are. With `copy` (Duplicate Build)
        the new build also gets build `stop`'s notes, so it is a copy of that build: same picture, same notes."""
        from .srcedit import Edit, _after_stmt
        with self.edit_lock:
            self._settle()
            name = req["scene"]
            rec = self.fresh_record(name)
            if "error" in rec:
                return {"ok": False, "error": rec["error"]}
            stops = rec["data"]["stops"]
            k = max(0, min(int(req.get("stop", 0)), len(stops) - 1))
            copying = bool(req.get("copy"))
            notes = self._build_notes_of(name, stops)[k] if copying else ""
            pause = f"self.next_slide(notes={py_str(notes)})" if notes else "self.next_slide()"
            try:
                src, fn = self._construct(self.scene(name))
                if k < len(stops) - 1:              # before the next_slide() that ends build k
                    call, _ = self._build_notes_call(src, fn, stops, k + 1)
                    stmt = src.parent[call]
                    indent = " " * stmt.col_offset
                    at = src.line_starts[stmt.lineno - 1]
                    edit = Edit(src.rel, at, at, f"{indent}{pause}\n{indent}self.wait(0.1)  {self.NEW_BUILD_MARK}\n")
                else:                               # after the last build: at the end of construct()
                    last = fn.body[-1]
                    edit = _after_stmt(src, last, f"{pause}\n{' ' * last.col_offset}self.wait(0.1)  {self.NEW_BUILD_MARK}")
            except (EditError, KeyError) as exc:
                return {"ok": False, "error": f"A build cannot be added here: {exc}"}
            try:
                written = self.project.apply([edit])
                self._sig_at = 0
            except Exception as exc:                # noqa: BLE001
                return {"ok": False, "error": f"could not patch source: {exc}"}
            new = self.render_now(name, interactive=True)
            if "error" in new:
                self._rollback(written)
                self.results.pop(name, None)
                self.render_now(name, interactive=True)
                return {"ok": False, "error": new["error"]}
            if copying:
                self._commit(f"duplicate build {k + 1}", written)
                return {"ok": True, "message": f"duplicated build {k + 1}", "stop": k + 1, "changed": self.last_changed}
            self._commit(f"new build {k + 2}", written)
            return {"ok": True, "message": f"added build {k + 2}", "stop": k + 1, "changed": self.last_changed}

    # -------------------------------------------------------- background
    BG_MARK = "# manimble background"

    def _default_background(self) -> str:
        """The deck-wide background colour from manim.cfg (black when not set)."""
        import configparser
        cp = configparser.ConfigParser()
        try:
            cp.read(os.path.join(self.deck, "manim.cfg"), encoding="utf-8")
            v = cp.get("CLI", "background_color", fallback="#000000").strip().strip('"\'')
        except Exception:
            v = "#000000"
        return v.upper() if re.fullmatch(r"#[0-9A-Fa-f]{6}", v) else "#000000"

    def _construct(self, s: dict):
        src = self.project.src(s["file"])
        cls = next((n for n in src.tree.body if isinstance(n, ast.ClassDef) and n.name == s["name"]), None)
        fn = next((n for n in (cls.body if cls else []) if isinstance(n, ast.FunctionDef) and n.name == "construct"), None)
        if fn is None:
            raise EditError(f"{s['name']} has no construct()")
        return src, fn

    def _bg_statements(self, src, fn) -> list:
        """[(start, end, text)] of construct()'s top-level statements that set the slide background:
        lines Manimble wrote (marked) and plain `self.camera.background_color = ...` (e.g. from an import)."""
        out = []
        for st in fn.body:
            a = src.line_starts[st.lineno - 1]
            b = src.line_starts[st.end_lineno] if st.end_lineno < len(src.line_starts) else len(src.data)
            text = src.data[a:b].decode("utf-8")
            plain = (isinstance(st, ast.Assign) and len(st.targets) == 1
                     and ast.unparse(st.targets[0]) == "self.camera.background_color")
            if self.BG_MARK in text or plain:
                out.append((a, b, text))
        return out

    def _bg_parse(self, texts: list) -> dict:
        info = {"mode": "none", "color": None, "image": None, "transparency": 0.0}
        for t in texts:
            if "background_color" in t:
                m = re.search(r'["\'](#[0-9A-Fa-f]{6})["\']', t)
                info["color"] = m.group(1).upper() if m else None
                m = re.search(r"interpolate_color\(.*,\s*([0-9.]+)\s*\)", t)
                if info["mode"] == "none":
                    info["mode"] = "color"
                    info["transparency"] = float(m.group(1)) if m else 0.0
            elif "ImageMobject" in t:
                m = re.search(r'/\s*("(?:[^"\\]|\\.)*")\s*\)', t)
                if m:
                    info["image"] = str(Path(self.deck) / json.loads(m.group(1)))
                m = re.search(r"set_opacity\(\s*([0-9.]+)\s*\)", t)
                info["mode"] = "image"
                info["transparency"] = round(1 - float(m.group(1)), 3) if m else 0.0
        return info

    def _slide_background(self, s: dict) -> str:
        """The colour behind a slide's picture: its own background colour (mixed with the deck's by its
        transparency, as interpolate_color draws it), else the deck's. For the show, which paints it behind the clips."""
        base = self._default_background()
        try:
            src, fn = self._construct(s)
            info = self._bg_parse([t for _, _, t in self._bg_statements(src, fn)])
        except Exception:                           # noqa: BLE001
            return base
        if info["mode"] != "color" or not info["color"]:
            return base
        t = min(max(float(info["transparency"] or 0), 0.0), 1.0)
        mix = [round(int(info["color"][i:i + 2], 16) * (1 - t) + int(base[i:i + 2], 16) * t) for i in (1, 3, 5)]
        return "#" + "".join(f"{v:02X}" for v in mix)

    def _bg_code(self, req: dict, base: str) -> list[str]:
        mode = req.get("mode")
        t = min(max(float(req.get("transparency", 0) or 0), 0.0), 1.0)
        if mode == "color":
            c = str(req.get("color", "#000000")).upper()
            if not re.fullmatch(r"#[0-9A-F]{6}", c):
                raise EditError(f"not a colour: {c}")
            if t < 0.005:
                return [f'self.camera.background_color = "{c}"']
            return [f'self.camera.background_color = interpolate_color(ManimColor("{c}"), ManimColor("{base}"), {fmt(t)})']
        if mode == "image":
            f = req.get("file")
            if not f or not (Path(self.deck) / f).is_file():
                raise EditError("choose a picture first")
            opacity = f".set_opacity({fmt(1 - t)})" if t >= 0.005 else ""
            return [f'self.add(ImageMobject(str(__import__("pathlib").Path(__file__).resolve().parent / {py_str(f)}))'
                    f'.stretch_to_fit_width(config.frame_width).stretch_to_fit_height(config.frame_height)'
                    f'{opacity}.set_z_index(-1000))']
        raise EditError(f"unknown background mode {mode}")

    def background(self, req: dict) -> dict:
        """Read (op=get), set (op=set) or remove (op=reset) a slide's background; all=True for every slide."""
        from .srcedit import Edit
        op = req.get("op", "get")
        self.refresh_scenes()
        base = self._default_background()
        if op == "get":
            src, fn = self._construct(self.scene(req["scene"]))
            info = self._bg_parse([t for _, _, t in self._bg_statements(src, fn)])
            info["default"] = base
            return info
        with self.edit_lock:
            self._settle()
            name = req["scene"]
            targets = self.scenes if req.get("all") else [self.scene(name)]
            edits = []
            try:
                lines = self._bg_code(req, base) if op == "set" else []
                for s in targets:
                    src, fn = self._construct(s)
                    old = self._bg_statements(src, fn)
                    first = fn.body[0]
                    if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant) and isinstance(first.value.value, str) \
                            and len(fn.body) > 1:
                        first = fn.body[1]                    # keep the docstring on top
                    indent = " " * first.col_offset
                    new = "".join(f"{indent}{ln}  {self.BG_MARK}\n" for ln in lines)
                    if old:
                        edits.append(Edit(src.rel, old[0][0], old[0][1], new))
                        edits += [Edit(src.rel, a, b, "") for a, b, _ in old[1:]]
                    elif new:
                        at = src.line_starts[first.lineno - 1]
                        edits.append(Edit(src.rel, at, at, new))
                if not edits:
                    return {"ok": True, "message": "no change"}
                written = self.project.apply(edits)
                self._sig_at = 0
            except Exception as exc:
                return {"ok": False, "error": str(exc)}
            new = self.render_now(name, interactive=True)
            if "error" in new:
                self._rollback(written)
                self.results.pop(name, None)
                self.render_now(name, interactive=True)
                return {"ok": False, "error": "The slide no longer renders with this background, so it was undone: "
                        + new["error"][-300:]}
            label = "reset background" if op == "reset" else "set background"
            self._commit(label + (" (all slides)" if req.get("all") else ""), written)
            self.refresh_scenes()
            self.enqueue_all()
            n = len(targets)
            return {"ok": True, "message": label + (f" on {n} slides" if n > 1 else ""), "changed": self.last_changed}

    # -------------------------------------------------------- dark mode
    def dark_mode(self, req: dict) -> dict:
        """Write the dark-mode colour flip (mode "dark") or inverted colours (mode "invert") into the deck,
        as one undo step.

        1. every colour the mode changes that is written in the source (and manim.cfg's background) is mapped;
        2. every slide is re-rendered, and objects still showing their old colour (a default,
           e.g. Text without color=) get an explicit color= with the mapped value."""
        from . import darkmode as dm
        from .srcedit import insert_kwarg, locate
        emit = self.on_event or (lambda e: None)
        current = req.get("current")
        mode = req.get("mode", "dark")
        if mode not in ("dark", "invert"):
            return {"ok": False, "error": f"unknown colour mode {mode}"}
        named = {}
        if mode == "invert":
            named = self.aux_worker.request({"cmd": "colors"}).get("colors") or {}
        if not req.get("_nested"):
            self.job_start()
        with self.edit_lock:
            self._settle()
            self.refresh_scenes()
            names = [s["name"] for s in self.scenes]
            total = 2 * len(names)

            def prog(i, name):
                self.check_cancel()
                emit({"event": "darkmode", "phase": "building", "done": i, "total": total, "scene": name, "mode": mode})

            before = {}
            try:
                for i, n in enumerate(names):
                    prog(i, n)
                    rec = self.fresh_record(n)
                    if rec.get("cancelled"):
                        raise Cancelled(CANCELLED)
                    if "data" in rec:
                        before[n] = rec["data"]["objects"]
            except Cancelled:
                self.enqueue_all()
                return {"ok": False, "error": CANCELLED}
            edits, _ = dm.plan_literals(self.project, self.deck, mode, named)
            written = {}
            try:
                if edits:
                    written = self.project.apply(edits)
                    self._sig_at = 0
                    if "manim.cfg" in written:
                        self._restart_workers()
            except Exception as exc:                           # noqa: BLE001
                return {"ok": False, "error": f"could not patch source: {exc}"}

            def undo_all(why: str) -> dict:
                self._rollback(written)
                self.refresh_scenes()
                self.enqueue_all()
                return {"ok": False, "error": why}

            # objects whose neutral colour did not follow (a default): give them an explicit color=
            inserts: dict = {}
            skipped = 0
            broken = []
            self.refresh_scenes()
            for i, n in enumerate(names):
                try:
                    prog(len(names) + i, n)
                except Cancelled:
                    return undo_all(CANCELLED)
                rec = self.render_now(n, interactive=True)
                if rec.get("cancelled"):
                    return undo_all(CANCELLED)
                if "error" in rec:
                    if n in before:
                        broken.append(n)
                    continue
                old = before.get(n, {})
                for oid, o in rec["data"]["objects"].items():
                    p = old.get(oid)
                    c = (o.get("color") or "").upper()
                    if (not p or p["kind"] != o["kind"] or o["kind"] not in ("text", "tex", "shape", "line", "table")
                            or p["frames"][-1]["file"] != o["frames"][-1]["file"]
                            or p["frames"][-1]["pos"][0] != o["frames"][-1]["pos"][0] or not c or not dm.HEX.fullmatch(c)
                            or not dm.changes(c, mode) or (p.get("color") or "").upper() != c):
                        continue
                    lit = py_str(dm.map_hex(c, mode))
                    if o["kind"] == "table":
                        # a table's lines and cells take their colours from these two configs
                        ts = [locate(self.project, o["frames"], 0, k, None, resolve_globals=False)
                              for k in ("line_config", "element_to_mobject_config")]
                        if any(t.kind != "missing" for t in ts) or ts[0].call is not ts[1].call:
                            skipped += 1
                            continue
                        t = ts[0]
                        e = insert_kwarg(t.src, t.call, "line_config", f'{{"color": {lit}}}')
                        e.text += f', element_to_mobject_config={{"color": {lit}}}'
                    else:
                        t = locate(self.project, o["frames"], 0, "color", None, resolve_globals=False)
                        if t.kind != "missing":
                            skipped += 1                       # computed, or set in a way we cannot flip
                            continue
                        e = insert_kwarg(t.src, t.call, t.param or "color", lit)
                    inserts.setdefault((e.rel, e.start), (e, n))
            if broken:
                return undo_all(("Dark mode" if mode == "dark" else "Inverted colours") + " was not applied: these slides stop rendering with it: " + ", ".join(broken))
            added = 0
            if inserts:
                try:
                    w2 = self.project.apply([e for e, _ in inserts.values()])
                    self._sig_at = 0
                except Exception as exc:                       # noqa: BLE001
                    w2 = None
                    skipped += len(inserts)
                    print(f"dark mode: could not insert colours: {exc}", file=sys.stderr)
                if w2:
                    self.refresh_scenes()
                    failed = []
                    for n in sorted({n for _, n in inserts.values()}):
                        rec = self.render_now(n, interactive=True)
                        if rec.get("cancelled") or self._cancel.is_set():
                            self._rollback(w2)
                            return undo_all(CANCELLED)
                        if "error" in rec:
                            failed.append(n)
                    if failed:
                        self._rollback(w2)
                        self._sig_at = 0
                        skipped += len(inserts)
                    else:
                        added = len(inserts)
                        for rel, (b, a) in w2.items():
                            written[rel] = (written[rel][0], a) if rel in written else (b, a)
            if not written:
                return {"ok": True, "message": "no change"}
            what = "dark mode" if mode == "dark" else "inverted colours"
            self._commit("apply " + what, written)
            self.refresh_scenes()
            if current:
                self.enqueue(current, front=True)
            self.enqueue_all()
            msg = f"{what} written to the deck: {len(edits)} colours changed"
            if added:
                msg += f", {added} default colours set"
            if skipped:
                msg += f"; {skipped} computed colours left as they are"
            return {"ok": True, "message": msg, "changed": self.last_changed}

    def pages(self, req: dict) -> dict:
        """Frame images for exporting: every build or just the last build of each slide (hidden slides left out)."""
        self._settle()
        out = []
        for s in self.visible_scenes():
            sc = self.api_scene(s["name"])
            if sc.get("status") != "ready":
                return {"error": f"{s['name']}: {sc.get('error', 'not rendered')}"}
            stops = sc["stops"]
            for st in (stops if req.get("builds") else stops[-1:]):
                out.append(st["png"])
        return {"pages": out}

    # ---------------------------------------------------- undo / redo
    def undo(self) -> dict:
        with self.edit_lock:
            self._settle()
            if not self.history:
                return {"ok": False, "error": "nothing to undo"}
            before = self._slide_names()
            e = self.history[-1]
            try:
                plan = self._restore(e["files"], 0)
            except UndoConflict as exc:
                self.history.pop()
                return self._conflict_error(exc, f"undo {e['label']}", "Undo again goes on with the step before it.")
            self.history.pop()
            # redo takes the files from what undo left to what they were, other changes included
            e["files"] = {rel: (now, was) for rel, (now, was) in plan.items()}
            self.redo.append(e)
            self.last_changed = {}
            self._requeue_stale()
            return {"ok": True, "label": e["label"], **self._undo_where(before, plan)}

    def redo_(self) -> dict:
        with self.edit_lock:
            self._settle()
            if not self.redo:
                return {"ok": False, "error": "nothing to redo"}
            before = self._slide_names()
            e = self.redo[-1]
            try:
                plan = self._restore(e["files"], 1)
            except UndoConflict as exc:
                self.redo.clear()
                return self._conflict_error(exc, f"redo {e['label']}", "Nothing is left to redo.")
            self.redo.pop()
            e["files"] = {rel: (was, now) for rel, (now, was) in plan.items()}
            self.history.append(e)
            self.last_changed = self._diff_lines(e["files"])
            self._requeue_stale()
            return {"ok": True, "label": e["label"], **self._undo_where(before, plan)}

    def _slide_names(self) -> list:
        """The slides in navigator order (the show's, then the unused ones), read from the files as they are now."""
        self.refresh_scenes()
        shown = [s["name"] for s in self.scenes]
        return shown + [s["name"] for s in self.all_scenes if s["name"] not in set(shown)]

    def _undo_where(self, before: list, plan: dict) -> dict:
        """Where an undo or redo happened, so the app can take the user there: `scene`, the slide to show (one
        brought back, moved or changed; None when the step only removed slides or changed shared code), and the
        slides it `added` or `removed`, with `index`, the navigator position of the first removed one."""
        after = self._slide_names()
        gone = set(before) - set(after)
        new = set(after) - set(before)
        moved = []
        if not gone and not new and before != after:
            for tag, _, _, j1, j2 in difflib.SequenceMatcher(None, before, after, autojunk=False).get_opcodes():
                if tag != "equal":
                    moved += after[j1:j2]
        changed = []
        spans = {s["name"]: s for s in self.all_scenes}
        for rel, (now, was) in plan.items():
            if not rel.endswith(".py") or now is None or was is None:
                continue
            try:
                a, b = was.decode("utf-8").split("\n"), now.decode("utf-8").split("\n")
            except UnicodeDecodeError:
                continue
            for tag, _, _, j1, j2 in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
                if tag == "equal":
                    continue
                lo, hi = j1 + 1, max(j2, j1 + 1)
                for n in after:
                    s = spans.get(n)
                    if s and s["file"] == rel and n not in changed and s["line"] <= hi and lo <= (s.get("end") or s["line"]):
                        changed.append(n)
        added = [n for n in after if n in new]
        removed = [n for n in before if n in gone]
        target = (added or moved or [n for n in after if n in changed] or [None])[0]
        out = {"scene": target, "added": added, "removed": removed}
        if removed:
            out["index"] = before.index(removed[0])
        return out

    def clear_history(self) -> dict:
        """Forget every undo and redo step: the deck went back to its saved files (Revert), which no step leads from."""
        with self.edit_lock:
            self._settle()
            self.history.clear()
            self.redo.clear()
            self.last_changed = {}
            return {"ok": True}

    def undo_mark(self) -> dict:
        """Where the undo history stands now: pass it to `undo_merge` after a series of edits on several objects."""
        with self.edit_lock:
            self._settle()
            return {"mark": self._undo_seq}

    def undo_merge(self, req: dict) -> dict:
        """Fold the undo steps recorded since `mark` into one (a move, nudge or delete of a multi-object selection
        is sent as one edit per object), so one undo reverts them all."""
        with self.edit_lock:
            self._settle()
            mark = int(req["mark"])
            n = 0
            while n < len(self.history) and self.history[-1 - n].get("seq", 0) > mark:
                n += 1
            if n < 2:
                return {"ok": True, "merged": n}
            steps = self.history[-n:]
            files: dict = {}
            for e in steps:                       # oldest first: each file keeps its first before and its last after
                for rel, (b, a) in e["files"].items():
                    files[rel] = (files[rel][0] if rel in files else b, a)
            del self.history[-n:]
            self.history.append({"label": req.get("label") or steps[-1]["label"], "files": files, "seq": steps[-1]["seq"]})
            return {"ok": True, "merged": n}

    # ------------------------------------------------------------ misc
    def svg_icon(self, req: dict) -> dict:
        """{svg, png, out}: a manim-ready copy of a BioCartoon SVG when manim draws it like its PNG (svg_icon.prepare)."""
        return self.aux_worker.request(dict(req, cmd="svg_icon"))

    def copy_objects(self, req: dict) -> dict:
        """What Copy puts on the clipboard for objects of a slide (`oids`, at build `stop`), one entry per piece of code:
        the code that makes it again elsewhere in the deck (srcedit.portable_code; None, with `why`, when it cannot
        travel as code), where its centre is (`at`, manim units), its box (frame px), and the picture and box of each
        object it makes (`pictures`, to paste instead), with its text. One call that makes several objects (a helper
        drawing a scale bar with its labels) travels as code only when all of them are copied."""
        name = req["scene"]
        rec = self.fresh_record(name)
        if "error" in rec:
            return {"ok": False, "error": rec["error"]}
        req, gone = self._resolve_ids(name, rec, req)
        if gone:
            return {"ok": False, "error": gone}
        data = rec["data"]
        st = data["stops"][min(int(req.get("stop", 0)), len(data["stops"]) - 1)]
        vis = {str(v[0]): v for v in st["visible"]}
        sprites = {str(sp["oid"]): sp for sp in st["sprites"]}
        ux, uy, pw, ph = self._units(name)
        site = lambda o: (o["frames"][-1]["file"], tuple(o["frames"][-1]["pos"]))  # noqa: E731
        made = {}
        for k, o in data["objects"].items():
            if str(k) in vis and o["kind"] != "drawing":
                made.setdefault(site(o), []).append(str(k))
        groups: dict = {}                    # site -> the copied objects made there, in the order asked for
        for oid in req.get("oids") or []:
            o = data["objects"].get(str(oid))
            if o is not None and str(oid) in vis:
                groups.setdefault(site(o) if o["kind"] != "drawing" else ("drawing", oid), []).append(str(oid))
        items = []
        for key, oids in groups.items():
            objs = [data["objects"][k] for k in oids]
            whole = key in made and set(made[key]) <= set(oids)
            if objs[0]["kind"] == "drawing":
                code, why = None, "it is drawn by a loop"
            elif not whole:
                code, why = None, f"it is made together with {len(made[key]) - len(oids)} other element(s) by one call"
            else:
                code, why = self.planner.portable_code(objs[0])
            boxes = [vis[k] for k in oids]
            x0, y0 = min(b[1] for b in boxes), min(b[2] for b in boxes)
            x1, y1 = max(b[3] for b in boxes), max(b[4] for b in boxes)
            pics = [{"png": str(self.cache_dir / name / rec["dir"] / sprites[k]["file"]), "box": vis[k][1:5]}
                    for k in oids if k in sprites]
            texts = [o["value"] for o in objs if o["kind"] in ("text", "tex")]
            items.append({"kind": objs[0]["kind"], "code": code, "why": why,
                          "at": [round(((x0 + x1) / 2 - pw / 2) * ux, 3), round((ph / 2 - (y0 + y1) / 2) * uy, 3)],
                          "box": [x0, y0, x1, y1], "pictures": pics, "text": "\n".join(texts) or None})
        return {"ok": True, "items": items, "file": self.scene(name)["file"]}

    def sprite(self, req: dict) -> dict:
        """Rasterise a single text/formula for instant on-canvas preview."""
        req = dict(req, cmd="sprite", out=str(self.cache_dir / "sprites"))
        return self.aux_worker.request(req)

    # ------------------------------------------------------- PowerPoint / Keynote
    def export(self, req: dict) -> dict:
        if getattr(self, "_exporting", False):
            return {"ok": False, "error": "an export is already running"}
        self._exporting = True
        threading.Thread(target=self._export_job, args=(req,), daemon=True).start()
        return {"ok": True}

    def _export_job(self, req: dict):
        self.job_start()
        self._settle()
        from . import export as ex
        emit = self.on_event or (lambda e: None)
        try:
            def prog(i, n, name):
                self.check_cancel()
                emit({"event": "export", "phase": "building", "done": i, "total": n, "scene": name})
            builds, editable = bool(req.get("builds", True)), bool(req.get("editable", True))
            if req["kind"] == "pptx":
                r = ex.build_pptx(self, req["path"], builds, editable, prog)
            elif req["kind"] == "beamer":
                from .beamer import build_beamer
                r = build_beamer(self, req["path"], builds, editable, prog)
            else:
                import tempfile
                tmp = os.path.join(tempfile.mkdtemp(), "deck.pptx")
                r = ex.build_pptx(self, tmp, builds, editable, prog)
                if r.get("ok"):
                    emit({"event": "export", "phase": "keynote"})
                    r = ex.pptx_to_keynote(tmp, req["path"])
            self.check_cancel()
            emit({"event": "export", "phase": "done" if r.get("ok") else "error", "path": req["path"], "error": r.get("error"),
                  "pdfError": r.get("pdfError")})
        except Cancelled:
            emit({"event": "export", "phase": "cancelled"})
        except Exception as exc:                          # noqa: BLE001
            emit({"event": "export", "phase": "error", "error": str(exc)})
        finally:
            self._exporting = False

    # --------------------------------------------------- Manim Slides presenter
    def present(self, req: dict | None = None) -> dict:
        """Build whatever slides are out of date, then hand their clips to the app's native animated player.

        Runs in the background and reports through events: {"event": "present", "phase": ...}. The show can start
        with {"phase": "ready", "slides": [...], "sections": [...], "links": {...}}. Needs manim and manim_slides in
        the Python environment, but not Qt: nothing here imports the Manim Slides presenter.

        With `current` (a scene name) and `ahead`, `ready` comes once `current` and the `ahead - 1` visible slides
        after it are built. The slides still building are in it as `pending` image pages (their editor still when
        it is up to date, else no file), and they keep building, `BUILD_SLOTS` at a time, continuing in show order
        after the window and then from the top. Each finished one sends {"phase": "update", "slides": [...]} with
        the whole list again; one that fails sends {"phase": "failed", "scene", "error"} and is left out. A
        `present` while that background pass runs lets the builds in flight finish and starts again from there."""
        req = req or {}
        height = self._clip_height(req)
        with self._present_lock:
            if getattr(self, "_presenting", False):
                if getattr(self, "_present_bg", False) and not req.get("scene"):
                    self._present_restart = (req.get("current"), req.get("ahead"), height)
                    return {"ok": True}
                return {"ok": False, "error": "already building the presentation"}
            if req.get("scene"):
                try:
                    self.scene(req["scene"])
                except KeyError:
                    return {"ok": False, "error": f"unknown slide: {req['scene']}"}
            self._presenting = True
        threading.Thread(target=self._present_job, args=(req.get("scene"), height, req.get("current"), req.get("ahead")),
                         daemon=True).start()
        return {"ok": True}

    @property
    def _present_lock(self) -> threading.Lock:
        return self.__dict__.setdefault("_present_lock_", threading.Lock())

    def animation_preview(self, req: dict) -> dict:
        """Build one scene and send its clips to the native editor player."""
        if getattr(self, "_presenting", False):
            return {"ok": False, "error": "already building the presentation"}
        name = req.get("scene")
        if not name:
            return {"ok": False, "error": "choose a slide to preview"}
        try:
            self.scene(name)
        except KeyError:
            return {"ok": False, "error": f"unknown slide: {name}"}
        self._presenting = True
        threading.Thread(target=self._animation_preview_job, args=(name, self._clip_height(req)), daemon=True).start()
        return {"ok": True}

    # Build resolutions for the animated show, by frame height. 720p is the default (and what builds made before
    # the setting existed are); higher ones look sharper on big screens but take longer to build.
    CLIP_SIZES = {720: "1280,720", 1080: "1920,1080", 1440: "2560,1440", 2160: "3840,2160"}

    def _clip_height(self, req: dict) -> int:
        h = int(req.get("height") or 720)
        return h if h in self.CLIP_SIZES else 720

    def _animation_preview_job(self, name: str, height: int = 720):
        self.job_start()
        self._settle()
        emit = self.on_event or (lambda e: None)
        try:
            selected = [self.scene(name)]
            if not self._build_animation_slides(selected, "animation_preview", height):
                return
            manifest = Path(self.deck) / "slides" / f"{name}.json"
            data = json.loads(manifest.read_text())
            clips = []
            for slide in data.get("slides", []):
                relative = slide.get("file")
                if not isinstance(relative, str):
                    raise ValueError("animation manifest has a clip without a file")
                path = (Path(self.deck) / relative).resolve()
                if not path.is_file() or not path.is_relative_to(Path(self.deck).resolve()):
                    raise ValueError(f"animation clip is missing: {relative}")
                kind = slide.get("type", "video")
                if kind not in ("video", "image"):
                    raise ValueError(f"unsupported animation clip type: {kind}")
                clips.append({"path": str(path), "kind": kind,
                              "playbackRate": slide.get("playback_rate", 1.0)})
            if not clips:
                raise ValueError(f"{name} has no animation clips to play")
            emit({"event": "animation_preview", "phase": "ready", "scene": name, "clips": clips})
        except Cancelled:
            emit({"event": "animation_preview", "phase": "cancelled"})
        except Exception as exc:                          # noqa: BLE001
            emit({"event": "animation_preview", "phase": "error", "error": str(exc)})
        finally:
            self._presenting = False

    # How many slides build at once. A manim run keeps about one core busy, and the editor's background renders
    # and the show itself need the rest.
    BUILD_SLOTS = max(1, min(3, (os.cpu_count() or 2) // 2))

    def _build_media(self, slot: int) -> str:
        """Slot 0 builds in the deck's ../media as it always has. The others get media dirs of their own (LaTeX's
        cleanup deletes every non-SVG file in its tex dir, so two runs sharing one break each other); they all
        share SVGs through the editor workers' pool (MANIMBLE_SHARED_MEDIA, read by slides_render.py)."""
        return "../media" if slot == 0 else str(self.cache_dir / "media" / f"build-{slot}")

    def _build_animation_slides(self, selected: list[dict], event: str, height: int = 720, progress=None) -> bool:
        """Build the selected scenes with manim where their code (or the resolution asked for) changed since the
        last build, `BUILD_SLOTS` at a time, in the order given. The stamp file keeps each scene's key, with
        "@<height>p" added for builds above 720p.

        Without `progress` a failed build stops everything (the others are killed) and returns False. With it,
        `progress(todo, running, built, failed)` is called before each build starts and after each one ends (and
        every quarter second while builds run): `todo` is the list of scenes still to start, which it may reorder
        or empty, `running` the names building, `built` the name just finished (else None), and `failed` a dict
        name -> log tail. It returns the names whose failure is fatal (none, for the show); other failures go in
        `failed` (and a `failed` event) and the pass goes on."""
        emit = self.on_event or (lambda e: None)
        deck = Path(self.deck)
        slides_dir = deck / "slides"
        slides_dir.mkdir(exist_ok=True)
        stamp = slides_dir / ".manimble-built.json"
        try:
            built = json.loads(stamp.read_text())
        except Exception:
            built = {}
        def key_of(s):
            return self.scene_key(s) + self._reads_digest(s["name"]) + ("" if height == 720 else f"@{height}p")
        def is_stale(s):
            if not (slides_dir / f"{s['name']}.json").exists():
                return True
            have = built.get(s["name"])
            if have is None:                       # built outside Manimble: trusted at 720p unless edited since opening
                return height != 720 or self.scene_key(s) != self.baseline_keys.get(s["name"])
            return have != key_of(s)

        todo = [s for s in selected if is_stale(s)]
        total = len(todo)
        env = os.environ.copy()
        env["MANIMBLE_SHARED_MEDIA"] = str(Path(self.render_worker.media_dir).parent / "shared")
        logs = self.cache_dir / "present-logs"
        logs.mkdir(exist_ok=True)

        def build(s, slot):
            # what `manim-slides render` runs, without going through its CLI (slides_render.py: manim's command
            # line, with a slide that plays no animation still building). Cancelling kills it (Cancelled).
            log = logs / f"{s['name']}.log"
            with open(log, "w") as lf:
                code = self._run_cancellable([self.python, str(Path(__file__).with_name("slides_render.py")), "render",
                                              "--disable_caching", "-r", self.CLIP_SIZES[height],
                                              "--media_dir", self._build_media(slot), s["file"], s["name"]],
                                             cwd=self.deck, stdout=lf, stderr=subprocess.STDOUT, env=env)
            return code, log.read_text()[-700:] if code != 0 else ""

        failed: dict = {}
        fatal = {s["name"] for s in todo}
        running: dict = {}                         # future -> (scene, slot, key at start)
        free = list(range(self.BUILD_SLOTS))
        done = 0
        just_built = None
        abort = None
        with concurrent.futures.ThreadPoolExecutor(self.BUILD_SLOTS) as pool:
            try:
                while True:
                    if progress is not None and abort is None:
                        fatal = progress(todo, [r[0]["name"] for r in running.values()], just_built, failed)
                    just_built = None
                    while todo and free and abort is None:
                        self.check_cancel()
                        s, slot = todo.pop(0), free.pop(0)
                        emit({"event": event, "phase": "building", "done": done, "total": total, "scene": s["name"],
                              "running": len(running) + 1})
                        running[pool.submit(build, s, slot)] = (s, slot, key_of(s))
                    if not running:
                        break
                    finished, _ = concurrent.futures.wait(running, timeout=0.25,
                                                          return_when=concurrent.futures.FIRST_COMPLETED)
                    for fut in finished:
                        s, slot, key = running.pop(fut)
                        free.append(slot)
                        code, tail = fut.result()          # Cancelled when the build was cancelled
                        if abort is not None:
                            continue
                        done += 1
                        if code != 0:
                            if s["name"] in fatal:
                                abort = f"Building {s['name']} failed:\n{tail}"
                                for proc in list(self._job_procs):     # the other builds: no use finishing them
                                    try:
                                        proc.kill()
                                    except OSError:
                                        pass
                            else:
                                failed[s["name"]] = tail
                                emit({"event": event, "phase": "failed", "scene": s["name"],
                                      "error": f"Building {s['name']} failed:\n{tail}"})
                            continue
                        built[s["name"]] = key
                        stamp.write_text(json.dumps(built))
                        just_built = s["name"]
            finally:
                if running and abort is None:              # Cancelled: make sure nothing keeps running
                    for proc in list(self._job_procs):
                        try:
                            proc.kill()
                        except OSError:
                            pass
        if abort is not None:
            emit({"event": event, "phase": "error", "error": abort})
            return False
        for s in selected:
            if (slides_dir / f"{s['name']}.json").exists():
                built.setdefault(s["name"], key_of(s))
        stamp.write_text(json.dumps(built))
        return True

    def _present_job(self, only_scene: str | None = None, height: int = 720, current: str | None = None,
                     ahead: int | None = None):
        if not getattr(self, "_present_restarted", False):
            self.job_start()
        self._present_restarted = False
        self._settle()
        emit = self.on_event or (lambda e: None)
        restart = None
        try:
            if only_scene or ahead is None:
                selected = [self.scene(only_scene)] if only_scene else list(self.visible_scenes())
                if not self._build_animation_slides(selected, "present", height):
                    return
                self.check_cancel()
                emit({"event": "present", "phase": "ready", "onlyScene": only_scene,
                      "slides": self._present_slides(selected), **self._present_extras()})
                return
            self.refresh_scenes()
            selected = list(self.visible_scenes())
            names = [s["name"] for s in selected]
            if current not in names:
                # a hidden slide: start at the next visible one after it
                order = [s["name"] for s in self.scenes]
                at = order.index(current) if current in order else 0
                current = next((n for n in order[at:] if n in names), names[0] if names else None)
            start = names.index(current) if current in names else 0
            window = set(names[start:start + max(1, int(ahead))])
            rank = {n: i for i, n in enumerate(names[start:] + names[:start])}
            state = {"shown": False, "extras": None}

            def deck(pending, failed):
                if state["extras"] is None or not pending:
                    state["extras"] = self._present_extras()
                # a slide whose build fails plays as it looks in the editor, without its animations
                return {"slides": self._present_slides(selected, pending, stills=set(failed)), **state["extras"]}

            def progress(todo, running, just_built, failed):
                nonlocal restart
                with self._present_lock:
                    if self._present_restart is not None:
                        restart, self._present_restart = self._present_restart, None
                if restart is not None:
                    todo.clear()                           # let the builds in flight finish, then start over
                    return set()
                todo.sort(key=lambda s: rank.get(s["name"], len(rank)))
                pending = {s["name"] for s in todo} | set(running)
                if not state["shown"]:
                    if window & pending:                   # a slide that fails is skipped, as the stills show does
                        return set()
                    state["shown"] = True
                    with self._present_lock:
                        self._present_bg = True
                    emit({"event": "present", "phase": "ready", "onlyScene": None, **deck(pending, failed)})
                elif just_built is not None:
                    emit({"event": "present", "phase": "update", **deck(pending, failed)})
                return set()

            with self._present_lock:
                self._present_restart = None
            if not self._build_animation_slides(selected, "present", height, progress=progress):
                return
            if restart is None:
                emit({"event": "present", "phase": "built"})
        except Cancelled:
            restart = None
            emit({"event": "present", "phase": "cancelled"})
        except Exception as exc:                          # noqa: BLE001
            restart = None
            emit({"event": "present", "phase": "error", "error": str(exc)})
        finally:
            with self._present_lock:
                self._present_bg = False
                if restart is None and getattr(self, "_present_restart", None) is not None:
                    restart, self._present_restart = self._present_restart, None   # asked for after the last build
                if restart is None:
                    self._presenting = False
            if restart is not None:
                self._present_restarted = True
                threading.Thread(target=self._present_job, args=(None, restart[2], restart[0], restart[1] or 3),
                                 daemon=True).start()

    # ------------------------------------------------------- movie (.mp4) export
    def export_movie(self, req: dict) -> dict:
        """Write the animated show as one MP4 at `path`: every build of every visible slide (or of the slides named in
        `scenes`, in the order given) plays once, then holds its last frame `hold` seconds (default 2) at `fps`
        (default 30). Slides not yet built at `height` (720, 1080, 1440 or 2160; default 720) are built first, as for
        `present`. `holds` ({slide: {build index: seconds}}) overrides the hold of single builds. Runs in the background;
        progress by `export_movie` events, the last one `done` (its `segments` say where each build sits in the movie)
        or `error`."""
        if getattr(self, "_presenting", False):
            return {"ok": False, "error": "already building the presentation"}
        path = req.get("path")
        if not isinstance(path, str) or not path:
            return {"ok": False, "error": "choose where to save the movie"}
        names = req.get("scenes")
        if names is None:
            selected = self.visible_scenes()
        else:
            try:
                selected = [self.scene(n) for n in names]
            except KeyError as exc:
                return {"ok": False, "error": f"unknown slide: {exc.args[0]}"}
        if not selected:
            return {"ok": False, "error": "there are no slides to export"}
        try:
            hold = float(req.get("hold", 2.0))
            fps = int(req.get("fps", 30))
        except (TypeError, ValueError):
            return {"ok": False, "error": "the hold must be a number of seconds and the frame rate a whole number"}
        if not math.isfinite(hold) or hold < 0:
            return {"ok": False, "error": "the hold must be a nonnegative number of seconds"}
        if not 1 <= fps <= 120:
            return {"ok": False, "error": "the frame rate must be between 1 and 120"}
        holds: dict[tuple[str, int], float] = {}
        try:
            for scene, per in (req.get("holds") or {}).items():
                for build, h in per.items():
                    holds[(scene, int(build))] = float(h)
        except (TypeError, ValueError, AttributeError):
            return {"ok": False, "error": "holds must map slide names to {build: seconds}"}
        if any(not math.isfinite(h) or h < 0 for h in holds.values()):
            return {"ok": False, "error": "the hold must be a nonnegative number of seconds"}
        from . import movie
        if movie.find_ffmpeg() is None:
            return {"ok": False, "error": "ffmpeg is needed to write movies; install it (brew install ffmpeg or pip install imageio-ffmpeg) and try again"}
        self._presenting = True
        threading.Thread(target=self._export_movie_job, args=(selected, path, self._clip_height(req), hold, fps, holds),
                         daemon=True).start()
        return {"ok": True}

    def _export_movie_job(self, selected: list[dict], path: str, height: int, hold: float, fps: int,
                          holds: dict | None = None):
        self.job_start()
        self._settle()
        emit = self.on_event or (lambda e: None)
        from . import movie
        try:
            if not self._build_animation_slides(selected, "export_movie", height):
                return
            deck = Path(self.deck).resolve()
            clips = []
            for s in selected:
                data = json.loads((deck / "slides" / f"{s['name']}.json").read_text())
                builds = data.get("slides", [])
                if not builds:
                    raise ValueError(f"{s['name']} has no animation clips")
                for k, slide in enumerate(builds, 1):
                    kind = slide.get("type", "video")
                    if kind not in ("video", "image"):
                        raise ValueError(f"unsupported animation clip type: {kind}")
                    rel = slide.get("file") if kind == "video" else (slide.get("src") or slide.get("file"))
                    if not isinstance(rel, str):
                        raise ValueError(f"{s['name']} has a build without a clip file")
                    p = (deck / rel).resolve()           # Manim Slides writes paths relative to the deck folder
                    if not p.is_file() or not p.is_relative_to(deck):
                        raise ValueError(f"animation clip is missing: {rel}")
                    clips.append({"path": str(p), "kind": kind, "rate": float(slide.get("playback_rate") or 1.0),
                                  "label": f"{s['name']}" + (f" (build {k})" if len(builds) > 1 else ""),
                                  "scene": s["name"], "build": k - 1,
                                  "hold": (holds or {}).get((s["name"], k - 1), hold)})

            def prog(i, n, label):
                self.check_cancel()
                emit({"event": "export_movie", "phase": "encoding", "done": i, "total": n, "scene": label})
            lengths = movie.write_movie(clips, movie.SIZES[height], path, hold=hold, fps=fps, progress=prog,
                                        run=self._run_cancellable)
            # where each build sits in the movie (a scripted export lays its narration and pointer over the holds)
            segments, start = [], 0.0
            for c, n in zip(clips, lengths):
                segments.append({"scene": c["scene"], "build": c["build"], "start": start, "end": start + n,
                                 "hold": c["hold"]})
                start += n
            emit({"event": "export_movie", "phase": "done", "path": path, "builds": len(clips), "slides": len(selected),
                  "segments": segments})
        except Cancelled:
            emit({"event": "export_movie", "phase": "cancelled"})
        except Exception as exc:                          # noqa: BLE001
            emit({"event": "export_movie", "phase": "error", "error": str(exc)})
        finally:
            self._presenting = False

    def _present_slides(self, selected: list[dict], pending: set | None = None,
                        stills: set | None = None) -> list[dict]:
        """The built clips of the selected scenes, in show order, for the native player. `sceneIndex` is the
        scene's place in order.txt (what chapters and link regions refer to), `number` its place in this show.
        Scenes in `pending` (still building) get one `pending` image page per build: the editor's still when it is
        up to date, else no file. Scenes in `stills` (their build failed) get the editor's stills as ordinary pages,
        so they play as they look in the editor, without animations."""
        deck = Path(self.deck).resolve()
        order = [s["name"] for s in self.scenes]
        out = []
        for number, s in enumerate(selected):
            scene_notes = self._notes_of(s["name"])
            first_notes = self._first_build_notes(s["name"])
            background = self._slide_background(s)
            still = bool(stills) and s["name"] in stills
            if still or (pending and s["name"] in pending):
                try:
                    pages = self._slide_pages(s["name"], wait=still)
                except Exception:                         # noqa: BLE001
                    pages = {}
                if still and not pages.get("pages"):
                    continue                              # no editor still either (the slide errors): left out
                files = pages.get("pages") or [None] * max(1, int(pages.get("builds") or 1))
                build_notes = pages.get("buildNotes") or []
                for k, f in enumerate(files):
                    out.append({
                        "scene": s["name"], "sceneIndex": order.index(s["name"]) if s["name"] in order else number,
                        "number": number, "index": k, "count": len(files), "kind": "image", "file": f,
                        "revFile": None, "loop": False, "autoNext": False, "rate": 1.0, "revRate": 1.0,
                        "notes": scene_notes,
                        "buildNotes": first_notes if k == 0 else (build_notes[k] if k < len(build_notes) else ""),
                        "pending": not still, "background": background,
                    })
                continue
            data = json.loads((deck / "slides" / f"{s['name']}.json").read_text())
            for k, slide in enumerate(data.get("slides", [])):
                kind = slide.get("type", "video")
                if kind not in ("video", "image"):
                    raise ValueError(f"unsupported animation clip type: {kind}")
                def resolve(rel):
                    if not isinstance(rel, str):
                        return None
                    path = (deck / rel).resolve()        # Manim Slides writes paths relative to the deck folder
                    if not path.is_file() or not path.is_relative_to(deck):
                        raise ValueError(f"animation clip is missing: {rel}")
                    return str(path)
                out.append({
                    "scene": s["name"], "sceneIndex": order.index(s["name"]) if s["name"] in order else number,
                    "number": number, "index": k, "count": len(data["slides"]), "kind": kind,
                    "file": resolve(slide.get("src") if kind == "image" else slide.get("file")),
                    "revFile": resolve(slide.get("rev_file")) if kind == "video" else None,
                    "loop": bool(slide.get("loop")), "autoNext": bool(slide.get("auto_next")),
                    "rate": float(slide.get("playback_rate") or 1.0),
                    "revRate": float(slide.get("reversed_playback_rate") or 1.0),
                    # Manim Slides gives each build the notes= of the next_slide() before it: the slide's for the
                    # first build, which has its own in a `# manimble build notes` line
                    "notes": scene_notes, "buildNotes": first_notes if k == 0 else slide.get("notes") or "",
                    "background": background,
                })
        return out

    def _present_extras(self) -> dict:
        """Chapter jumps and clickable link regions for the animated player.

        Read from the deck's present.json ({"sections": [scene indices], "links": {scene index: [[x0, x1, y0, y1,
        url], ...]}}, coordinates as fractions of the slide, y from the top; scene indices count order.txt). Without
        one, the SECTION_SCENE_INDICES and REFERENCE_LINKS constants of a custom present.py are used, evaluated on
        their own so the Qt presenter it imports is never loaded."""
        deck = Path(self.deck)
        sections, links = [], {}
        try:
            if (deck / "present.json").exists():
                d = json.loads((deck / "present.json").read_text())
                sections, links = d.get("sections", []), d.get("links", {})
            elif (deck / "present.py").exists():
                tree = ast.parse((deck / "present.py").read_text())
                ns: dict = {}
                for node in tree.body:
                    if (isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name)
                            and node.targets[0].id in ("SECTION_SCENE_INDICES", "REFERENCE_LINKS")):
                        code = compile(ast.Expression(node.value), "present.py", "eval")
                        ns[node.targets[0].id] = eval(code, {"__builtins__": {}, "range": range})   # noqa: S307
                sections = list(ns.get("SECTION_SCENE_INDICES", ()))
                links = ns.get("REFERENCE_LINKS", {})
        except Exception:                                 # noqa: BLE001
            sections, links = [], {}
        n = len(self.scenes)
        links = {str(k): [list(r) for r in v] for k, v in links.items()}
        # hyperlinks set on text in the editor: each linked text's box in the last build that shows it
        for i, s in enumerate(self.scenes):
            if self.status(s["name"]) != "ready":
                continue
            try:
                sc = self.api_scene(s["name"], wait=False)
            except Exception:                             # noqa: BLE001
                continue
            if sc.get("status") != "ready":
                continue
            found: dict = {}
            for st in sc["stops"]:
                for oid, r in self._stop_links(sc, st, with_oid=True):
                    found[oid] = r
            if found:
                links.setdefault(str(i), []).extend(found.values())
        return {"sections": [int(i) for i in sections if 0 <= int(i) < n], "links": links}

# -------------------------------------------------------------------- HTTP
