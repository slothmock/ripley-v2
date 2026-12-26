"""Ripley's local expression renderer. No network or GPIO needed to import."""

from __future__ import annotations

import argparse
import math
import random
import time
from dataclasses import dataclass
from pathlib import Path

from PIL import Image, ImageDraw

WIDTH, HEIGHT = 128, 160
BACKGROUND = (8, 15, 21)


@dataclass(frozen=True)
class Pose:
    # (width, height, vertical offset, tilt, curvature)
    left: tuple[float, ...]
    right: tuple[float, ...]
    # (width, height, curvature)
    mouth: tuple[float, ...]
    color: tuple[int, ...]


MINT = (84, 230, 186)
POSES = {
    "neutral": Pose((28, 34, 0, 0, 0), (28, 34, 0, 0, 0), (22, 4, 0), MINT),
    "happy": Pose((28, 8, -2, 0, -9), (28, 8, -2, 0, -9), (26, 4, 8), MINT),
    "thinking": Pose((23, 34, -5, 0, 0), (23, 34, -5, 0, 0), (15, 4, 0), (154, 175, 255)),
    "curious": Pose((28, 43, -3, 0, 0), (28, 23, 5, 0, 0), (9, 7, 0), MINT),
    "annoyed": Pose((28, 24, 3, 20, 0), (28, 24, 3, -20, 0), (22, 4, 0), (240, 187, 101)),
    "sleepy": Pose((28, 6, 7, 0, 0), (28, 6, 7, 0, 0), (10, 6, 0), (112, 141, 158)),
}
EXPRESSIONS = tuple(POSES)


def smooth(t: float) -> float:
    t = max(0.0, min(1.0, t))
    return t * t * (3 - 2 * t)


def mix(a, b, amount):
    return tuple(x + (y - x) * amount for x, y in zip(a, b))


def blend(a: Pose, b: Pose, amount: float) -> Pose:
    return Pose(
        mix(a.left, b.left, amount),
        mix(a.right, b.right, amount),
        mix(a.mouth, b.mouth, amount),
        tuple(round(v) for v in mix(a.color, b.color, amount)),
    )


class Face:
    """Time-based animation with injectable clock and randomness for testing."""

    def __init__(self, expression="neutral", *, clock=time.monotonic, rng=None):
        self.clock = clock
        self.rng = rng if rng is not None else random.Random()
        now = self.clock()
        self.expression = expression
        self._from = self._to = POSES[expression]
        self._transition_at = now
        self._transition_duration = 0.0
        self._blink_at = now + self.rng.uniform(2.5, 5.5)
        self._gaze_at = now + self.rng.uniform(1.5, 4.0)
        self._gaze_start = now
        self._gaze_from = self._gaze_to = (0.0, 0.0)

    def pose(self, now=None):
        now = self.clock() if now is None else now
        if not self._transition_duration:
            return self._to
        amount = smooth((now - self._transition_at) / self._transition_duration)
        return blend(self._from, self._to, amount)

    def set_expression(self, expression, duration=0.3):
        if expression not in POSES:
            raise ValueError(f"Unknown expression: {expression}")
        if not math.isfinite(duration) or duration < 0:
            raise ValueError("Duration must be finite and non-negative")
        if expression == self.expression:
            return
        now = self.clock()
        self._from = self.pose(now)
        self._to = POSES[expression]
        self.expression = expression
        self._transition_at = now
        self._transition_duration = duration

    def _eyelid(self, now):
        elapsed = now - self._blink_at
        if elapsed >= 0.24:
            self._blink_at = now + self.rng.uniform(2.5, 5.5)
            return 1.0
        if elapsed < 0:
            return 1.0
        # Close quickly, hold briefly, reopen a little more slowly.
        if elapsed < 0.08:
            return 1.0 - smooth(elapsed / 0.08)
        if elapsed < 0.12:
            return 0.0
        return smooth((elapsed - 0.12) / 0.12)

    def _gaze(self, now):
        amount = smooth((now - self._gaze_start) / 0.28)
        current = mix(self._gaze_from, self._gaze_to, amount)
        if now >= self._gaze_at:
            self._gaze_from = current
            self._gaze_to = self.rng.choice(((0, 0), (-6, 0), (6, 0), (0, -4), (0, 3)))
            self._gaze_start = now
            self._gaze_at = now + self.rng.uniform(1.8, 4.5)
        return current

    def render(self, now=None):
        """Return one 128x160 RGB Pillow frame, without accessing hardware."""
        now = self.clock() if now is None else now
        pose = self.pose(now)
        lid = self._eyelid(now)
        gx, gy = self._gaze(now)
        image = Image.new("RGB", (WIDTH, HEIGHT), BACKGROUND)
        draw = ImageDraw.Draw(image)
        for x, eye in ((35, pose.left), (93, pose.right)):
            w, h, y, angle, curve = eye
            _shape(draw, x + gx, 70 + y + gy, w, max(2, h * lid),
                   angle, curve * lid, pose.color)
        w, h, curve = pose.mouth
        _shape(draw, 64, 108, w, h, 0, curve, pose.color)
        return image


def _shape(draw, cx, cy, width, height, angle, curve, color):
    """Draw a smoothly deformable rounded shape with tilt and vertical curve."""
    hw, hh = width / 2, height / 2
    radius = min(hw, hh, 11)
    radians = math.radians(angle)
    cos, sin = math.cos(radians), math.sin(radians)
    outline = []
    for x, y, start in (
        (hw - radius, -hh + radius, -90),
        (hw - radius, hh - radius, 0),
        (-hw + radius, hh - radius, 90),
        (-hw + radius, -hh + radius, 180),
    ):
        for step in range(5):
            a = math.radians(start + step * 90 / 4)
            outline.append((x + radius * math.cos(a), y + radius * math.sin(a)))

    points = []
    for p, q in zip(outline, outline[1:] + outline[:1]):
        steps = max(1, math.ceil(math.dist(p, q) / 3))
        for step in range(steps):
            px, py = mix(p, q, step / steps)
            py += curve * (1 - (px / hw) ** 2)
            points.append((round(cx + px * cos - py * sin),
                           round(cy + px * sin + py * cos)))
    draw.polygon(points, fill=color)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--expression", choices=EXPRESSIONS, default="neutral")
    parser.add_argument("--demo", action="store_true", help="Cycle through every expression")
    parser.add_argument("--fps", type=int, choices=range(5, 31), default=15, metavar="5-30")
    parser.add_argument("--preview", type=Path, help="Save a contact sheet without GPIO")
    args = parser.parse_args()
    if args.preview:
        sheet = Image.new("RGB", (WIDTH * 3, HEIGHT * 2), BACKGROUND)
        for i, expression in enumerate(EXPRESSIONS):
            sheet.paste(Face(expression).render(), ((i % 3) * WIDTH, (i // 3) * HEIGHT))
        sheet.save(args.preview)
        return

    from tft import TFTDisplay

    face = Face(args.expression)
    index = EXPRESSIONS.index(args.expression)
    next_expression = time.monotonic() + 4
    try:
        with TFTDisplay() as display:
            while True:
                start = time.monotonic()
                if args.demo and start >= next_expression:
                    index = (index + 1) % len(EXPRESSIONS)
                    face.set_expression(EXPRESSIONS[index])
                    next_expression = start + 4
                    print(EXPRESSIONS[index], flush=True)
                display.image(face.render(start))
                time.sleep(max(0, 1 / args.fps - (time.monotonic() - start)))
    except KeyboardInterrupt:
        print("\nRipley face stopped.")


if __name__ == "__main__":
    main()
