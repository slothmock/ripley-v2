import random
import unittest

from face import BACKGROUND, EXPRESSIONS, Face, POSES, RESET_DURATION, EXIT_DURATION


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


class FaceTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.face = Face(clock=self.clock, rng=random.Random(3))

    def test_all_expressions_have_distinct_frames(self):
        frames = []
        for name in EXPRESSIONS:
            frame = Face(name, clock=self.clock).render()
            self.assertEqual(frame.size, (128, 160))
            self.assertEqual(frame.mode, "RGB")
            self.assertEqual(frame.getpixel((0, 0)), BACKGROUND)
            frames.append(frame.tobytes())
        self.assertEqual(len(set(frames)), len(EXPRESSIONS))

    def test_transition_and_interrupt_have_no_jump(self):
        self.face.set_expression("replying", duration=1)
        self.assertEqual(self.face.pose(), POSES["neutral"])
        self.clock.now = 0.5
        middle = self.face.pose()
        self.assertNotEqual(middle, POSES["neutral"])
        self.assertNotEqual(middle, POSES["replying"])
        self.face.set_expression("error", duration=1)
        self.assertEqual(self.face.pose(), middle)
        self.clock.now = 1.5
        self.assertEqual(self.face.pose(), POSES["error"])

    def test_immediate_expression_and_invalid_input(self):
        self.face.set_expression("thinking", duration=0)
        self.assertEqual(self.face.pose(), POSES["thinking"])
        with self.assertRaises(ValueError):
            self.face.set_expression("missing")
        for invalid in (-1, float("nan"), float("inf")):
            with self.assertRaises(ValueError):
                self.face.set_expression("neutral", duration=invalid)

    def test_blink_closes_and_opens(self):
        self.face._gaze_at = 100
        start = self.face._blink_at
        eye_area = (15, 45, 113, 95)
        before = self.face.render(start - 0.1).crop(eye_area)
        closed = self.face.render(start + 0.1).crop(eye_area)
        opened = self.face.render(start + 0.25).crop(eye_area)
        def count(im):
            return sum(n for n, color in im.getcolors(im.width * im.height)
                       if color != BACKGROUND)
        self.assertLess(count(closed), count(before) / 4)
        self.assertEqual(before.tobytes(), opened.tobytes())
        self.assertGreater(self.face._blink_at, start + 0.25)

    def test_reset_closes_and_reopens_without_extra_expression(self):
        self.face.play_effect("reset")
        before = self.face.render(0).crop((15, 45, 113, 95))
        closed = self.face.render(0.3).crop((15, 45, 113, 95))
        opened = self.face.render(RESET_DURATION).crop((15, 45, 113, 95))
        def count(im):
            return sum(n for n, color in im.getcolors(im.width * im.height)
                       if color != BACKGROUND)
        self.assertLess(count(closed), count(before) / 4)
        self.assertEqual(before.tobytes(), opened.tobytes())
        self.assertIsNone(self.face._effect)
        self.assertEqual(self.face.expression, "neutral")

    def test_exit_fades_all_pixels_to_black(self):
        self.face.play_effect("exit")
        start = self.face.render(0)
        middle = self.face.render(0.9)
        final = self.face.render(EXIT_DURATION)
        self.assertGreater(sum(start.getpixel((0, 0))), sum(middle.getpixel((0, 0))))
        self.assertEqual(final.getcolors(), [(128 * 160, (0, 0, 0))])
        self.assertEqual(self.face.render(EXIT_DURATION + 10).tobytes(), final.tobytes())

    def test_gaze_moves_smoothly_and_stays_in_bounds(self):
        self.face._gaze_at = 1.0
        old = self.face._gaze(0.9)
        self.assertEqual(self.face._gaze(1.0), old)
        # Explicitly choose a target to make the interpolation deterministic.
        self.face._gaze_to = (6, -4)
        self.assertAlmostEqual(self.face._gaze(1.14)[0], 3)
        self.assertEqual(self.face._gaze(1.3), (6, -4))
        for now in range(2, 100):
            x, y = self.face._gaze(now)
            self.assertLessEqual(abs(x), 6)
            self.assertLessEqual(abs(y), 4)


if __name__ == "__main__":
    unittest.main()
