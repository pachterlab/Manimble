"""A video on a slide that plays in parts, so the slide can pause it at chosen times (added by Manimble).

    clip = Video("clip.mp4").set(width=12)
    self.add(clip)
    self.play(clip.play_to(3.2))         # plays to 0:03.2 and holds that frame
    self.next_slide()                    # ... until the presenter clicks
    self.play(clip.play_to_end())

Plain Manim code (it reads the file with PyAV, which Manim installs); edit it as you like. The sound is not played.
"""

from pathlib import Path

import av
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

    def __init__(self, path, **kwargs):
        self.video_path = str(Path(__file__).resolve().parent / path)
        self.time = 0.0
        super().__init__(_Reader.of(self.video_path).at(0.0), **kwargs)

    @property
    def duration(self):
        return _Reader.of(self.video_path).duration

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
        self.begin_at, self.end_at = video.time, end
        run_time = max((end - video.time) / speed, 1 / config.frame_rate)
        super().__init__(video, run_time=run_time, rate_func=linear)

    def interpolate_mobject(self, alpha):
        self.mobject.go_to(self.begin_at + alpha * (self.end_at - self.begin_at))


if not hasattr(Camera.display_image_mobject, "draws_video"):
    _display = Camera.display_image_mobject

    def _display_image(self, image_mobject, pixel_array):
        draw = getattr(image_mobject, "draw_on", None)
        if draw is None or not draw(self, pixel_array):
            _display(self, image_mobject, pixel_array)

    _display_image.draws_video = True
    Camera.display_image_mobject = _display_image
