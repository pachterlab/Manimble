"""Videos that pause (engine/manimble/video.py, manimble_video.py): insert one with pauses, change the pauses, move,
resize and delete it, and build the slide's clips. Needs the engine's Python (manim, manim-slides)."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from fractions import Fraction
from pathlib import Path
from unittest import mock

ENGINE = Path(__file__).resolve().parents[1] / "engine"
sys.path.insert(0, str(ENGINE))

try:
    import av
    import manim  # noqa: F401
    import manim_slides  # noqa: F401
    import numpy as np
except ImportError:
    av = None

SLIDES = '''from manim import *
from manim_slides import Slide


class Demo(Slide):
    skip_reversing = True

    def construct(self):
        self.wait(0.1)


class Busy(Slide):
    skip_reversing = True

    def construct(self):
        title = Text("Title").to_edge(UP)
        self.play(FadeIn(title))
        self.next_slide()
        self.play(FadeOut(title))
'''


def make_clip(path, seconds=6, rate=10, size=(320, 180), sound=True):
    """A clip whose grey level says the time, 30 per second, and so does its tone: 300 Hz, then 500, 700, ..."""
    with av.open(str(path), "w") as f:
        s = f.add_stream("libx264", rate=rate)
        s.width, s.height, s.pix_fmt = *size, "yuv420p"
        a = f.add_stream("aac", rate=44100, layout="mono") if sound else None
        for i in range(seconds * rate):
            frame = av.VideoFrame.from_ndarray(np.full((size[1], size[0], 3), 30 + 30 * (i // rate), np.uint8), format="rgb24")
            f.mux(s.encode(frame))
        f.mux(s.encode())
        if sound:
            t = np.arange(seconds * 44100) / 44100
            wave = 0.5 * np.sin(2 * np.pi * (300 + 200 * np.floor(t)) * t).astype(np.float32)
            for i in range(0, len(wave), 1024):
                frame = av.AudioFrame.from_ndarray(np.ascontiguousarray(wave[None, i:i + 1024]), format="fltp", layout="mono")
                frame.sample_rate, frame.pts, frame.time_base = 44100, i, Fraction(1, 44100)
                f.mux(a.encode(frame))
            f.mux(a.encode())


def tones(path, times):
    """The tone heard around each time of a movie, in Hz (0: silence), or None when it has no sound track."""
    with av.open(str(path)) as f:
        if not f.streams.audio:
            return None
        even = av.AudioResampler(format="fltp", layout="mono", rate=48000)
        out = np.zeros(int((f.duration / av.time_base + 1) * 48000))
        for frame in f.decode(audio=0):
            at = round(float(frame.pts * frame.time_base) * 48000)
            for piece in even.resample(frame):
                x = piece.to_ndarray()[0]
                if at >= 0:
                    out[at:at + len(x)] = x[:len(out) - at]
                at += len(x)
    got = []
    for t in times:
        x = out[int((t - 0.05) * 48000):int((t + 0.05) * 48000)]
        loud = np.sqrt(np.mean(x ** 2)) > 0.02
        got.append(int(np.argmax(np.abs(np.fft.rfft(x * np.hanning(len(x)))))) * 10 if loud else 0)
    return got


def grey(image):
    from PIL import Image
    im = Image.open(image).convert("L")
    return im.getpixel((im.width // 2, im.height // 2))


@unittest.skipIf(av is None, "needs manim and manim-slides")
class VideoTests(unittest.TestCase):
    def setUp(self):
        from manimble.core import Manimble
        # no background renders: each test renders the slide it looks at
        quiet = mock.patch.object(Manimble, "enqueue", lambda *a, **k: None)
        quiet.start()
        self.addCleanup(quiet.stop)
        self.tmp = tempfile.TemporaryDirectory()
        self.deck = Path(self.tmp.name).resolve() / "talk" / "deck"
        self.deck.mkdir(parents=True)
        (self.deck / "slides.py").write_text(SLIDES)
        (self.deck / "manim.cfg").write_text("[CLI]\npixel_width = 640\npixel_height = 360\nframe_rate = 10\n")
        make_clip(self.deck / "clip.mp4")
        self.m = Manimble(str(self.deck), sys.executable, str(Path(self.tmp.name) / "cache"))

    def tearDown(self):
        self.m.close()
        self.tmp.cleanup()

    def code(self):
        return (self.deck / "slides.py").read_text()

    def scene(self, name="Demo"):
        self.assertNotIn("error", self.m.render_now(name, interactive=True))
        return self.m.api_scene(name)

    def video(self, name="Demo"):
        return next((int(k), o) for k, o in self.scene(name)["objects"].items() if o["kind"] == "video")

    def insert(self, name="Demo", stop=0, pauses=None):
        from manimble import video
        r = video.insert(self.m, {"scene": name, "stop": stop, "file": "clip.mp4", "aspect": 16 / 9, "pauses": pauses
                                  if pauses is not None else [{"time": 2.5, "text": "First"}, {"time": 4.5, "text": ""}]})
        self.assertTrue(r.get("ok"), r)
        return r

    def change(self, pauses, name="Demo"):
        from manimble import video
        return video.set_pauses(self.m, {"scene": name, "oid": self.video(name)[0], "pauses": pauses})

    def test_insert_and_undo(self):
        before = self.code()
        self.insert()
        sc = self.scene()
        self.assertEqual([abs(grey(s["png"]) - g) < 6 for s, g in zip(sc["stops"], (90, 150, 180))], [True] * 3)
        oid, o = self.video()
        self.assertEqual((o["value"], o["siblings"]), ("clip.mp4", 1))
        self.assertAlmostEqual(o["video"]["duration"], 6, delta=0.11)
        self.assertEqual(o["video"]["pauses"], [{"time": 2.5, "text": "First"}, {"time": 4.5, "text": ""}])
        shown = [{sc["objects"][str(v[0])]["kind"] for v in s["visible"]} for s in sc["stops"]]
        self.assertEqual(shown, [{"video", "text"}, {"video"}, {"video"}])
        self.m.undo()
        self.assertEqual(self.code(), before)

    def test_text_inserted_at_a_pause_comes_after_the_part(self):
        self.insert()
        self.assertTrue(self.m.insert({"scene": "Demo", "stop": 1, "kind": "text", "value": "Later"})["ok"])
        code = self.code()
        self.assertLess(code.index("play_to(4.5)"), code.index('"Later"'))
        self.assertLess(code.index('"Later"'), code.index("play_to_end"))

    def test_between_builds(self):
        self.insert("Busy", 0, [{"time": 1, "text": "Hi"}])
        sc = self.scene("Busy")
        self.assertEqual(len(sc["stops"]), 3)
        self.assertNotIn("from manimble_video", self.code().split("class Demo")[1])
        self.assertEqual(self.video("Busy")[1]["video"]["pauses"], [{"time": 1, "text": "Hi"}])

    def test_change_pauses(self):
        self.insert()
        r = self.change([{"time": 1, "text": "New"}, {"id": 0, "time": 2, "text": "Changed"},
                         {"time": 3.5, "text": "Also new"}, {"id": 1, "time": 4.5, "text": "Now text"}])
        self.assertTrue(r.get("ok"), r)
        self.assertEqual([tuple(p.values()) for p in self.video()[1]["video"]["pauses"]],
                         [(1, "New"), (2, "Changed"), (3.5, "Also new"), (4.5, "Now text")])
        sc = self.scene()
        self.assertEqual([abs(grey(s["png"]) - g) < 6 for s, g in zip(sc["stops"], (60, 90, 120, 150, 180))], [True] * 5)
        texts = [[sc["objects"][str(v[0])]["value"] for v in s["visible"] if sc["objects"][str(v[0])]["kind"] == "text"]
                 for s in sc["stops"]]
        self.assertEqual(texts, [["New"], ["Changed"], ["Also new"], ["Now text"], []])
        r = self.change([{"id": 1, "time": 2, "text": ""}])
        self.assertTrue(r.get("ok"), r)
        self.assertEqual(self.video()[1]["video"]["pauses"], [{"time": 2, "text": ""}])
        self.assertEqual(len(self.scene()["stops"]), 2)
        self.assertNotIn("Text(", self.code().split("class Busy")[0])
        r = self.change([])
        self.assertTrue(r.get("ok"), r)
        self.assertEqual(len(self.scene()["stops"]), 1)

    def test_bad_pauses(self):
        self.insert()
        code = self.code()
        self.assertFalse(self.change([{"id": 1, "time": 1}, {"id": 0, "time": 2}])["ok"])
        self.assertFalse(self.change([{"time": 1}, {"time": 1.01}])["ok"])
        self.assertEqual(self.code(), code)

    def test_move_resize_delete(self):
        self.insert()
        helper = (self.deck / "manimble_video.py").read_bytes()
        oid, _ = self.video()
        for req in ({"op": "move", "dx": 40, "dy": -20}, {"op": "resize", "ratio": 0.5}):
            r = self.m.edit(dict(req, scene="Demo", stop=0, oid=oid, optimistic=False))
            self.assertTrue(r.get("ok"), r)
        box = next(v for v in self.scene()["stops"][2]["visible"] if v[0] == self.video()[0])
        self.assertAlmostEqual(box[3] - box[1], 320, delta=2)
        self.assertAlmostEqual((box[1] + box[3]) / 2, 360, delta=2)
        r = self.m.edit({"op": "delete", "scene": "Demo", "stop": 0, "oid": self.video()[0]})
        self.assertTrue(r.get("ok"), r)
        self.assertNotIn("video1", self.code())
        self.assertEqual(len(self.scene()["stops"]), 3)
        self.assertEqual((self.deck / "manimble_video.py").read_bytes(), helper)

    def test_slide_depends_on_the_file(self):
        self.insert()
        self.assertIn(str(self.deck / "clip.mp4"), [p for p, _, _ in self.m.results["Demo"]["read_stats"]])

    def build(self):
        r = subprocess.run([sys.executable, str(ENGINE / "manimble" / "slides_render.py"), "render", "--disable_caching",
                            "slides.py", "Demo"], cwd=self.deck, capture_output=True, text=True,
                           env=dict(os.environ, COLUMNS="200"))
        self.assertEqual(r.returncode, 0, r.stdout[-2000:] + r.stderr[-2000:])
        return [dict(p, file=str(self.deck / p["file"])) for p in
                json.loads((self.deck / "slides" / "Demo.json").read_text())["slides"]]

    def test_clips(self):
        self.insert()
        parts = self.build()
        levels = []
        for p in parts:
            with av.open(p["file"]) as f:
                frames = [fr.to_ndarray(format="gray")[180, 320] for fr in f.decode(video=0)]
            levels.append((int(frames[0]), int(frames[-1])))
        want = [(30, 90), (90, 150), (150, 180)]
        for got, exp in zip(levels, want, strict=True):
            for g, e in zip(got, exp):
                self.assertAlmostEqual(g, e, delta=6)
        # 0.1 s wait, the video to 2.5, 0.4 s of text | 0.3 s of text leaving, 2.5 to 4.5, 0.1 s wait | 4.5 to the end
        self.assertEqual(tones(parts[0]["file"], [0.5, 1.5, 2.35, 2.85]), [300, 500, 700, 0])
        self.assertEqual(tones(parts[1]["file"], [0.15, 0.55, 1.3, 2.1]), [0, 700, 900, 1100])
        self.assertEqual(tones(parts[2]["file"], [0.25, 1.0]), [1100, 1300])
        for p in parts:                                 # the sound does not outlast the picture
            with av.open(p["file"]) as f:
                v, a = f.streams.video[0], f.streams.audio[0]
                end = max(float(q.pts * q.time_base) for q in f.demux(v) if q.pts is not None) + 0.1    # 10 frames a second
                self.assertAlmostEqual(float(a.duration * a.time_base), end, delta=0.05)

    def test_movie_export(self):
        from manimble import movie
        self.insert()
        parts = self.build()
        image = self.deck / "still.png"
        from PIL import Image
        Image.new("RGB", (640, 360)).save(image)
        clips = [{"path": parts[0]["file"], "kind": "video", "rate": 1}, {"path": str(image), "kind": "image", "rate": 1},
                 {"path": parts[1]["file"], "kind": "video", "rate": 2}, {"path": parts[2]["file"], "kind": "video", "rate": 1}]
        out = Path(self.tmp.name) / "out.mp4"
        lengths = movie.write_movie(clips, (640, 360), str(out), hold=1, fps=10)
        at = [sum(lengths[:i]) for i in range(5)]
        self.assertEqual(tones(out, [0.5, 1.5, at[1] - 0.5, at[1] + 0.5, at[2] + 0.28, at[2] + 0.65, at[3] - 0.5,
                                     at[3] + 0.25, at[3] + 1.0, at[4] - 0.5]),
                         [300, 500, 0, 0, 700, 900, 0, 1100, 1300, 0])

    def test_sound_off_and_on(self):
        from manimble import video
        self.insert()
        self.assertIs(self.video()[1]["video"]["sound"], True)
        pauses = [dict(p, id=i) for i, p in enumerate(self.video()[1]["video"]["pauses"])]
        for on in (False, True):
            r = video.set_pauses(self.m, {"scene": "Demo", "oid": self.video()[0], "pauses": pauses, "sound": on})
            self.assertTrue(r.get("ok"), r)
            self.assertIs(self.video()[1]["video"]["sound"], on)
            self.assertIn(f'Video("clip.mp4", sound={on})', self.code())
            self.assertEqual(tones(self.build()[0]["file"], [0.5]), [300] if on else None)

    def test_file_without_sound(self):
        make_clip(self.deck / "clip.mp4", sound=False)
        self.insert()
        self.assertIsNone(self.video()[1]["video"]["sound"])
        self.assertIsNone(tones(self.build()[0]["file"], [0.5]))

    def test_file_info(self):
        from manimble import video
        got = video.file_info(str(self.deck / "clip.mp4"))
        self.assertEqual((got["ok"], got["rotation"], got["sound"]), (True, 0, True))
        self.assertAlmostEqual(got["duration"], 6, delta=0.05)
        self.assertAlmostEqual(got["aspect"], 16 / 9, places=3)
        (self.deck / "not.mp4").write_text("hello")
        self.assertFalse(video.file_info(str(self.deck / "not.mp4"))["ok"])
        self.assertFalse(video.file_info(str(self.deck / "missing.mp4"))["ok"])

    @unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg is required")
    def test_upright_phone_video(self):
        from manimble import video
        side = self.deck / "side.mp4"                   # filmed on its side: to be turned clockwise to stand up
        subprocess.run(["ffmpeg", "-v", "error", "-display_rotation", "-90", "-i", str(self.deck / "clip.mp4"), "-c", "copy", str(side)], check=True)
        got = video.file_info(str(side))
        self.assertEqual(got["rotation"], 90)
        self.assertAlmostEqual(got["aspect"], 9 / 16, places=3)
        r = video.insert(self.m, {"scene": "Demo", "stop": 0, "file": "side.mp4", "pauses": []})       # no aspect: from the file
        self.assertTrue(r.get("ok"), r)
        self.assertIn("set(width=4.5)", self.code())

    def test_speed(self):
        self.insert()
        (self.deck / "slides.py").write_text(self.code().replace("play_to(2.5)", "play_to(2.5, speed=2.5)"))
        self.assertEqual(tones(self.build()[0]["file"], [0.3, 0.7, 1.0, 1.3]), [300, 500, 700, 0])


if __name__ == "__main__":
    unittest.main()
