"""A video on a slide that plays in parts, so the slide can pause it at chosen times (added by Manimble).

    clip = Video("clip.mp4").set(width=12)
    self.add(clip)
    self.play(clip.play_to(3.2))         # plays to 0:03.2 and holds that frame
    self.next_slide()                    # ... until the presenter clicks
    self.play(clip.play_to_end())

Plain Manim code (it reads the file with PyAV, which Manim installs); edit it as you like. Manim Slides' clips are
silent, so each part's sound is added to the clips once they are written (`_add_sound`); `Video(..., sound=False)` plays
without it.
"""

import json
import os
from fractions import Fraction
from pathlib import Path

import av
import av.filter
import numpy as np
from manim import Animation, Camera, ImageMobject, config, linear
from PIL import Image


class _Reader:
    """The frames of a video file by time: quick going forward, with a seek to go back or far ahead."""

    cache = {}          # path -> _Reader; not on the mobject, which Manim copies

    def __init__(self, path):
        with open(path, "rb"):      # a clear error when the file is missing, and Manimble sees the slide needs it
            pass
        self.file = av.open(path)
        if not self.file.streams.video:
            raise ValueError(f"{Path(path).name} has no video in it")
        self.stream = self.file.streams.video[0]
        self.stream.thread_type = "AUTO"
        self.base = self.stream.time_base
        self.start = self.stream.start_time or 0
        if self.stream.duration:
            self.duration = float(self.stream.duration * self.base)
        else:
            self.duration = (self.file.duration or 0) / av.time_base
        self.has_sound = bool(self.file.streams.audio)
        self.now = self.next = None
        self.shown = (None, None)
        self._seek(0)

    @classmethod
    def of(cls, path):
        if path not in cls.cache:
            cls.cache[path] = cls(path)
        return cls.cache[path]

    def _time(self, frame):
        return float((frame.pts - self.start) * self.base)

    def _seek(self, t):
        self.file.seek(int(t / self.base) + self.start, stream=self.stream)
        self.frames = (f for f in self.file.decode(self.stream) if f.pts is not None)
        first = next(self.frames, None)
        if first is None and self.now is None:
            raise ValueError("the video has no frames")
        if first is not None:
            self.now, self.next = first, next(self.frames, None)

    def at(self, t):
        """The picture on screen at `t` seconds (RGBA); past the end, the last one."""
        if t < self._time(self.now) and self._time(self.now) > 0 or t > self._time(self.now) + 2 and self.next is not None:
            self._seek(max(t, 0))
        while self.next is not None and self._time(self.next) <= t + 1e-6:
            self.now, self.next = self.next, next(self.frames, None)
        if self.shown[0] is not self.now:
            pixels = self.now.to_ndarray(format="rgba")
            turns = round((getattr(self.now, "rotation", 0) or 0) / 90) % 4      # a phone held upright
            self.shown = (self.now, np.ascontiguousarray(np.rot90(pixels, turns)) if turns else pixels)
        return self.shown[1]


class Video(ImageMobject):
    """A video file as a picture of the frame it is at. `path` is relative to the deck's folder."""

    def __init__(self, path, sound=True, **kwargs):
        self.video_path = str(Path(__file__).resolve().parent / path)
        self.sound = sound
        self.time = 0.0
        super().__init__(_Reader.of(self.video_path).at(0.0), **kwargs)

    @property
    def duration(self):
        return _Reader.of(self.video_path).duration

    @property
    def has_sound(self):
        """Whether the file has sound in it."""
        return _Reader.of(self.video_path).has_sound

    def go_to(self, time):
        """Show the frame at `time` seconds."""
        self.time = float(time)
        pixels = _Reader.of(self.video_path).at(self.time)
        if self.stroke_opacity < 1:                  # ImageMobject.set_opacity() keeps the opacity here
            pixels = pixels.copy()
            pixels[:, :, 3] = pixels[:, :, 3] * self.stroke_opacity
        self.pixel_array = pixels
        return self

    def play_to(self, time, speed=1.0):
        """An animation that plays the video from where it is to `time` seconds."""
        return PlayVideo(self, float(time), speed)

    def play_to_end(self, speed=1.0):
        return PlayVideo(self, self.duration, speed)

    def draw_on(self, camera, canvas):
        """Draw straight onto the frame when the video is upright and opaque: many times faster than Manim's general
        path, which warps the picture and blends the whole frame. False when that path is needed."""
        if self.stroke_opacity < 1 or len(self.points) < 4:
            return False
        ul, ur, dl, dr = camera.points_to_subpixel_coords(self, self.points)[:4]
        if max(abs(ul[1] - ur[1]), abs(dl[1] - dr[1]), abs(ul[0] - dl[0]), abs(ur[0] - dr[0])) > 0.01:
            return False
        x0, y0, x1, y1 = (int(round(v)) for v in (ul[0], ul[1], dr[0], dr[1]))
        if x1 <= x0 or y1 <= y0 or not (self.pixel_array[:, :, 3] == 255).all():
            return False
        high, wide = canvas.shape[:2]
        a0, b0, a1, b1 = max(x0, 0), max(y0, 0), min(x1, wide), min(y1, high)       # the part on the slide
        if a1 <= a0 or b1 <= b0:
            return True
        h, w = self.pixel_array.shape[:2]
        kx, ky = w / (x1 - x0), h / (y1 - y0)
        part = Image.fromarray(self.pixel_array).resize(
            (a1 - a0, b1 - b0), Image.Resampling.BICUBIC,
            box=((a0 - x0) * kx, (b0 - y0) * ky, min((a1 - x0) * kx, w), min((b1 - y0) * ky, h)))
        canvas[b0:b1, a0:a1] = np.asarray(part)
        return True


class PlayVideo(Animation):
    def __init__(self, video, end, speed=1.0):
        self.begin_at, self.end_at, self.speed = video.time, end, speed
        run_time = max((end - video.time) / speed, 1 / config.frame_rate)
        super().__init__(video, run_time=run_time, rate_func=linear)

    def _setup_scene(self, scene):
        super()._setup_scene(scene)
        if self.mobject.sound and self.mobject.has_sound:
            _note_sound(scene, self)

    def interpolate_mobject(self, alpha):
        self.mobject.go_to(self.begin_at + alpha * (self.end_at - self.begin_at))


# ---------------------------------------------------------------- sound
RATE = 48000                # samples a second, in stereo


def _note_sound(scene, part):
    """Remember that the animation about to play has sound, and add it when Manim Slides has written the clips."""
    if not hasattr(scene, "_save_slides") or scene._base_slide_config.skip_animations:
        return                                       # the editor's preview, or a plain Manim Scene
    if not hasattr(scene, "_video_parts"):
        scene._video_parts = []
        save = scene._save_slides

        def save_with_sound(*args, **kwargs):
            save(*args, **kwargs)
            _add_sound(scene)

        scene._save_slides = save_with_sound
    scene._video_parts.append((scene._current_animation, part.mobject.video_path, part.begin_at, part.end_at, part.speed))


def _frame_times(path):
    """When each picture of a clip comes up, in seconds, and when the last one ends."""
    with av.open(str(path)) as f:
        s = f.streams.video[0]
        times = sorted(float(p.pts * s.time_base) for p in f.demux(s) if p.pts is not None)
        end = float(s.duration * s.time_base) if s.duration else 0.0
        return times + [max(end, times[-1] + 1 / float(s.average_rate or 30))] if times else [0.0]


def _add_sound(scene):
    """Give each clip with a part of a video in it that part's sound."""
    clips = json.loads((scene._output_folder / f"{scene}.json").read_text(encoding="utf-8"))["slides"]
    written = [s for s in scene._slides if not s.skip_animations]
    skipped = scene._start_at_animation_number or 0
    animations = scene._partial_movie_files
    for slide, clip in zip(written, clips):
        if slide.src:
            continue
        first, last = slide.start_animation, slide.end_animation
        parts = [(i - skipped, *part) for i, *part in scene._video_parts if first <= i - skipped < last]
        if not parts:
            continue
        # from the clip itself, by counting pictures: joining the animations can shift them a little
        times = _frame_times(clip["file"])
        starts, n = {}, 0
        for i in range(first, last):
            starts[i] = times[min(n, len(times) - 1)]
            n += len(_frame_times(animations[i])) - 1
        track = np.zeros((2, round(times[-1] * RATE)), np.float32)
        for i, path, begin, end, speed in parts:
            at = round(starts[i] * RATE)
            sound = _sound(path, begin, end, speed)[:, :track.shape[1] - at]
            track[:, at:at + sound.shape[1]] += sound
        _write_sound(Path(clip["file"]), np.clip(track, -1, 1))


def _sound(path, begin, end, speed):
    """The sound of a file from `begin` to `end` seconds, as (2, samples) floats; its pitch stays at any `speed`."""
    with av.open(path) as f:
        stream, picture = f.streams.audio[0], f.streams.video[0]
        zero = float((picture.start_time or 0) * picture.time_base)
        out = np.zeros((2, max(round((end - begin) * RATE), 0)), np.float32)
        even = av.AudioResampler(format="fltp", layout="stereo", rate=RATE)
        f.seek(int(max(zero + begin - 0.5, 0) * av.time_base))
        at = None                                    # where the next samples go: after the last ones, from the first's time
        for frame in f.decode(stream):
            if at is None:
                if frame.pts is None:
                    continue
                at = round((float(frame.pts * frame.time_base) - zero - begin) * RATE)
            for piece in even.resample(frame):
                samples = piece.to_ndarray()
                a, b = max(at, 0), min(at + samples.shape[1], out.shape[1])
                if b > a:
                    out[:, a:b] = samples[:, a - at:b - at]
                at += samples.shape[1]
            if at >= out.shape[1]:
                break
    if speed != 1:
        out = _at_speed(out, speed)
    n = min(RATE // 100, out.shape[1] // 2)          # 10 ms in and out: cutting a sound short would click
    if n:
        ramp = np.linspace(0, 1, n, dtype=np.float32)
        out[:, :n] *= ramp
        out[:, -n:] *= ramp[::-1]
    return out


def _at_speed(samples, speed):
    graph = av.filter.Graph()
    source = graph.add_abuffer(format="fltp", sample_rate=RATE, layout="stereo", time_base=Fraction(1, RATE))
    chain = [source]
    while speed > 2 or speed < 0.5:                  # what one atempo filter takes
        step = 2.0 if speed > 2 else 0.5
        chain.append(graph.add("atempo", str(step)))
        speed /= step
    chain += [graph.add("atempo", str(speed)), graph.add("aformat", "sample_fmts=fltp"), graph.add("abuffersink")]
    for a, b in zip(chain, chain[1:]):
        a.link_to(b)
    graph.configure()
    frame = av.AudioFrame.from_ndarray(np.ascontiguousarray(samples), format="fltp", layout="stereo")
    frame.sample_rate, frame.pts, frame.time_base = RATE, 0, Fraction(1, RATE)
    graph.push(frame)
    graph.push(None)
    out = []
    while True:
        try:
            out.append(graph.pull().to_ndarray())
        except (av.error.BlockingIOError, av.error.EOFError):
            return np.concatenate(out, axis=1) if out else samples[:, :0]


def _write_sound(clip, track):
    """Put a sound track in a clip; its pictures are copied as they are."""
    done = clip.with_name(clip.stem + "_sound" + clip.suffix)
    with av.open(str(clip)) as f, av.open(str(done), "w") as out:
        picture = f.streams.video[0]
        copy = out.add_stream_from_template(picture)
        sound = out.add_stream("aac" if clip.suffix != ".webm" else "libopus", rate=RATE, layout="stereo")
        sound.bit_rate = 192000
        for packet in f.demux(picture):
            if packet.dts is not None:
                packet.stream = copy
                out.mux(packet)
        for i in range(0, track.shape[1], 1024):
            part = np.ascontiguousarray(track[:, i:i + 1024])
            frame = av.AudioFrame.from_ndarray(part, format="fltp", layout="stereo")
            frame.sample_rate, frame.pts, frame.time_base = RATE, i, Fraction(1, RATE)
            out.mux(sound.encode(frame))
        out.mux(sound.encode())
    os.replace(done, clip)


if not hasattr(Camera.display_image_mobject, "draws_video"):
    _display = Camera.display_image_mobject

    def _display_image(self, image_mobject, pixel_array):
        draw = getattr(image_mobject, "draw_on", None)
        if draw is None or not draw(self, pixel_array):
            _display(self, image_mobject, pixel_array)

    _display_image.draws_video = True
    Camera.display_image_mobject = _display_image
