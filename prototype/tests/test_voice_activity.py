import threading
import unittest

from core.audio import validate_wav
from core.voice_activity import (UtteranceDetector, capture_utterance, START_FRAMES,
                                 END_FRAMES, MAX_FRAMES, WAIT_FRAMES)
from core.voice_policy import requires_confirmation


class DetectorTests(unittest.TestCase):
    rate = 48000
    quiet = bytes(2880)
    voiced = b"\x01\x00" * 1440

    def test_preroll_and_pause(self):
        vad = UtteranceDetector(self.rate)
        for _ in range(11):
            self.assertIsNone(vad.feed(self.quiet, False))
        for _ in range(START_FRAMES + 5):
            self.assertIsNone(vad.feed(self.voiced, True))
        for _ in range(END_FRAMES - 1):
            self.assertIsNone(vad.feed(self.quiet, False))
        # Speech resuming before the silence threshold extends the same turn.
        self.assertIsNone(vad.feed(self.voiced, True))
        for _ in range(END_FRAMES - 1):
            self.assertIsNone(vad.feed(self.quiet, False))
        result = vad.feed(self.quiet, False)
        self.assertEqual(result.reason, "speech")
        rate, pcm = validate_wav(result.wav)
        self.assertEqual(rate, self.rate)
        self.assertEqual(pcm[:7 * len(self.quiet)], self.quiet * 7)
        self.assertEqual(pcm.count(self.voiced), START_FRAMES + 6)

    def test_isolated_noise_and_short_false_start_do_not_submit(self):
        vad = UtteranceDetector(self.rate)
        vad.feed(self.voiced, True)
        vad.feed(self.quiet, False)
        for _ in range(START_FRAMES):
            vad.feed(self.voiced, True)
        for _ in range(END_FRAMES):
            self.assertIsNone(vad.feed(self.quiet, False))
        self.assertFalse(vad.active)

    def test_silent_timeout(self):
        vad = UtteranceDetector(self.rate)
        for _ in range(WAIT_FRAMES - 1):
            self.assertIsNone(vad.feed(self.quiet, False))
        result = vad.feed(self.quiet, False)
        self.assertEqual(result.reason, "timeout")
        self.assertIsNone(result.wav)

    def test_long_speech_discarded_not_truncated(self):
        vad = UtteranceDetector(self.rate)
        for _ in range(MAX_FRAMES - 1):
            self.assertIsNone(vad.feed(self.voiced, True))
        result = vad.feed(self.voiced, True)
        self.assertEqual(result.reason, "too_long")
        self.assertIsNone(result.wav)

    def test_cancel_discards_frame_and_does_not_classify(self):
        stop = threading.Event()
        def read(samples):
            stop.set()
            return self.voiced
        def classify(*args):
            self.fail("Cancelled audio should not be classified.")
        result = capture_utterance(read, classify, stop)
        self.assertEqual(result.reason, "cancelled")
        self.assertIsNone(result.wav)

    def test_invalid_frame(self):
        with self.assertRaises(ValueError):
            UtteranceDetector().feed(b"short", False)


class VoicePolicyTests(unittest.TestCase):
    def test_ordinary_chat_and_clock(self):
        for text in ("How are you?", "What time is it?", "Tell me a joke."):
            self.assertFalse(requires_confirmation(text), text)

    def test_actions(self):
        for text in ("Remind me in 1 minute to check the door", "Research snakes",
                     "Remember that my favourite colour is blue", "Approve task",
                     "Could you delete my reminder?", "What do you remember about me?",
                     "/reset", "schedule research tomorrow", "Find out what happened"):
            self.assertTrue(requires_confirmation(text), text)
