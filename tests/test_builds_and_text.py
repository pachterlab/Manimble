"""Text that a helper or an expression makes is retyped in the source, a move made in one build is carried on into the
later ones, and a closed deck stops rendering. Needs the engine's Python (manim, manim-slides)."""

import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ENGINE = Path(__file__).resolve().parents[1] / "engine"
sys.path.insert(0, str(ENGINE))

try:
    import manim  # noqa: F401
    import manim_slides  # noqa: F401
except ImportError:
    manim = None

SLIDES = r'''from manim import *
from manim_slides import Slide

TITLE = "Shared: one\nShared: two"


def centred(text, size=24):
    lines = [Text(line, font_size=size) for line in text.split("\n")]
    for i, line in enumerate(lines):
        line.move_to((0, -i * size * 0.0155, 0))
    return VGroup(*lines)


class Made(Slide):
    skip_reversing = True

    def construct(self):
        n = 3
        a = centred('First line\nit\'s second').move_to((-3, 2, 0))
        b = centred("same\nsame").move_to((3, 2, 0))
        c = Text(f"{n} items here").move_to((0, 0, 0))
        d = Text("Total: " + str(n)).move_to((0, -1, 0))
        e = Text("shout".upper()).move_to((0, -2, 0))
        f = centred(TITLE).move_to((3, -2, 0))
        self.add(a, b, c, d, e, f)
        for i in range(2):
            self.add(Text(f"loop {i}").move_to((-5, -i - 1, 0)))
        self.wait(0.1)


class Builds(Slide):
    skip_reversing = True

    def construct(self):
        box = centred("one\ntwo").move_to((-3, 1, 0))
        self.add(box)
        self.wait(0.1)
        self.next_slide()
        x = Square().move_to((3, 0, 0))
        self.add(x)
        self.wait(0.1)
        self.next_slide()
        box.shift(DOWN)
        self.wait(0.1)
        self.next_slide()
        box.shift(UP)
        self.wait(0.1)
'''


@unittest.skipIf(manim is None, "needs manim and manim-slides")
class EditTests(unittest.TestCase):
    def setUp(self):
        from manimble.core import Manimble
        quiet = mock.patch.object(Manimble, "enqueue", lambda *a, **k: None)      # no background renders
        quiet.start()
        self.addCleanup(quiet.stop)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.deck = Path(self.tmp.name).resolve() / "talk" / "deck"
        self.deck.mkdir(parents=True)
        (self.deck / "slides.py").write_text(SLIDES)
        (self.deck / "manim.cfg").write_text("[CLI]\npixel_width = 640\npixel_height = 360\nframe_rate = 10\n")
        self.m = Manimble(str(self.deck), sys.executable, str(Path(self.tmp.name) / "cache"))
        self.addCleanup(self.m.close)

    def code(self):
        return (self.deck / "slides.py").read_text()

    def objects(self, name):
        sc = self.m.api_scene(name)
        self.assertEqual(sc["status"], "ready", sc.get("error"))
        return sc["objects"]

    def oid(self, name, value, nth=0):
        return [int(k) for k, o in sorted(self.objects(name).items(), key=lambda kv: int(kv[0])) if o["value"] == value][nth]

    def retype(self, old, new, nth=0):
        return self.m.edit({"scene": "Made", "op": "text", "oid": self.oid("Made", old, nth), "value": new, "stop": 0})

    def test_made_text(self):
        for value, o in ((o["value"], o) for o in self.objects("Made").values()):
            if value.startswith("loop"):
                self.assertFalse(o["textOk"], value)
            else:
                self.assertTrue(o["textOk"] and o["textMade"], value)
        for old, new, nth, line in (
                ("First line", "A 'new' line", 0, r"centred('A \'new\' line\nit\'s second')"),
                ("it's second", "2nd", 0, r'line\n2nd")'),
                ("same", "other", 1, r'centred("same\nother")'),
                ("3 items here", "3 things {here}", 0, 'Text(f"{n} things {{here}}")'),
                ("Total: 3", "Sum: 3", 0, 'Text("Sum: " + str(n))'),
                ("SHOUT", "Quiet", 0, 'Text("Quiet")'),
                ("Shared: two", "Mine", 0, r'TITLE = "Shared: one\nMine"')):
            r = self.retype(old, new, nth)
            self.assertTrue(r["ok"], (old, r))
            self.assertIn(line, self.code())
        before = self.code()
        self.assertTrue(self.m.undo()["ok"])
        self.assertIn(r"Shared: two", self.code())
        self.assertFalse(self.retype("loop 1", "x")["ok"])
        self.assertNotEqual(before, self.code())

    def test_computed_part_is_written_out(self):
        r = self.retype("3 items here", "4 items here")
        self.assertTrue(r["ok"], r)
        self.assertIn("in place of the code", r["message"])
        self.assertIn('Text("4 items here")', self.code())

    def test_a_line_can_become_two(self):
        self.assertTrue(self.retype("First line", "First\nline")["ok"])
        self.assertIn(r"centred('First\nline\nit\'s second')", self.code())

    def boxes(self, oid):
        self.m._settle()
        data = self.m.fresh_record("Builds")["data"]
        return [next((round(v[1]), round(v[2])) for v in st["visible"] if str(v[0]) == str(oid)) for st in data["stops"]]

    def test_move_carried_into_later_builds(self):
        oid = self.oid("Builds", "one")
        was = self.boxes(oid)
        self.assertEqual(was[0], was[3])
        move = {"scene": "Builds", "op": "move", "oid": oid, "dx": 40, "dy": 20, "stop": 0, "build": True}
        self.assertTrue(self.m.edit(move)["oneBuild"])
        at = (was[0][0] + 40, was[0][1] + 20)
        self.assertEqual(self.boxes(oid), [at] + was[1:])
        self.assertEqual(self.objects("Builds")[str(oid)]["laterBuilds"], [0])
        r = self.m.edit({"scene": "Builds", "op": "spread_later", "oid": oid, "stop": 0})
        self.assertTrue(r["ok"], r)
        self.assertEqual(self.boxes(oid), [at, at, was[2], at])          # build 3 has it elsewhere: kept
        self.assertIsNone(self.objects("Builds")[str(oid)]["laterBuilds"])
        # a second move of the same build is carried on by itself
        self.assertTrue(self.m.edit(dict(move, dx=0, dy=-30))["ok"])
        self.assertTrue(self.m.edit({"scene": "Builds", "op": "spread_later", "oid": oid, "stop": 0})["ok"])
        at = (at[0], at[1] - 30)
        self.assertEqual(self.boxes(oid), [at, at, was[2], at])
        self.assertFalse(self.m.edit({"scene": "Builds", "op": "spread_later", "oid": oid, "stop": 0})["ok"])

    def test_missing_pictures_are_drawn_again(self):
        self.objects("Builds")
        rec = self.m.results["Builds"]
        shutil.rmtree(self.m.cache_dir / "Builds" / rec["dir"])
        self.assertEqual(self.m.status("Builds"), "stale")
        self.assertTrue(Path(self.m.api_scene("Builds")["stops"][0]["png"]).exists())

    def test_closed_deck_leaves_the_cache_alone(self):
        from manimble.core import Manimble
        self.objects("Builds")
        self.m.close()
        again = Manimble(str(self.deck), sys.executable, str(self.m.cache_dir))
        self.addCleanup(again.close)
        png = Path(again.api_scene("Builds")["stops"][0]["png"])
        self.assertEqual(self.m.render_now("Builds", force=True).get("error"), "cancelled")
        self.assertTrue(png.exists())
        self.assertIsNone(self.m.render_worker.proc)

    def test_picture_layers(self):
        from PIL import Image
        Image.new("RGBA", (20, 20), (255, 0, 0, 128)).save(self.deck / "p.png")
        code = self.code().replace("        x = Square()", "        self.add(ImageMobject(str(__import__('pathlib').Path(__file__).parent / 'p.png')))\n        x = Square()")
        (self.deck / "slides.py").write_text(code)
        self.m._sig_at = 0
        self.m.refresh_scenes()
        first = Path(self.m.api_scene("Builds")["stops"][0]["png"])
        self.m.api_state()
        pics = json.loads((first.parent / "pics.json").read_text())
        self.assertNotIn(first.name, pics["layers"])
        self.assertEqual([x[5] for x in pics["layers"]["thumb.jpg"]].count(True), 1)


if __name__ == "__main__":
    unittest.main()
