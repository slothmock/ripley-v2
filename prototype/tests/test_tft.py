import os
import unittest
from unittest.mock import patch

from tft import TFTDisplay, calibration_frame


class TFTTests(unittest.TestCase):
    def test_defaults(self):
        with patch.dict(os.environ, {}, clear=True):
            display = TFTDisplay()
        self.assertEqual((display.x_offset, display.y_offset, display.bgr), (1, 1, True))

    def test_override(self):
        with patch.dict(os.environ, {
            "RIPLEY_TFT_X_OFFSET": "2", "RIPLEY_TFT_Y_OFFSET": "0",
            "RIPLEY_TFT_BGR": "0",
        }):
            display = TFTDisplay()
        self.assertEqual((display.x_offset, display.y_offset, display.bgr), (2, 0, False))

    def test_calibration_frame(self):
        frame = calibration_frame()
        self.assertEqual(frame.size, (128, 160))
        for x, y in ((0, 80), (127, 80), (64, 0), (64, 159)):
            self.assertEqual(frame.getpixel((x, y)), (255, 255, 255))
        self.assertEqual(frame.getpixel((100, 20)), (255, 0, 0))
        self.assertEqual(frame.getpixel((100, 70)), (0, 255, 0))
        self.assertEqual(frame.getpixel((100, 120)), (0, 0, 255))
