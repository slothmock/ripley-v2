"""Shared Raspberry Pi TFT configuration; hardware is opened explicitly."""

import os
from contextlib import ExitStack


class TFTDisplay:
    def __init__(self):
        # Panel-specific calibration. Override on the Pi without editing code.
        self.x_offset = int(os.getenv("RIPLEY_TFT_X_OFFSET", "1"))
        self.y_offset = int(os.getenv("RIPLEY_TFT_Y_OFFSET", "1"))
        bgr = os.getenv("RIPLEY_TFT_BGR", "1")
        if bgr not in ("0", "1"):
            raise ValueError("RIPLEY_TFT_BGR must be 0 or 1")
        if self.x_offset < 0 or self.y_offset < 0:
            raise ValueError("TFT offsets must be non-negative")
        self.bgr = bgr == "1"

    def __enter__(self):
        import board
        import digitalio
        from adafruit_rgb_display import st7735

        self._resources = ExitStack()
        try:
            spi = board.SPI()
            self._resources.callback(spi.deinit)
            cs = digitalio.DigitalInOut(board.D23)  # Physical header pin 16
            self._resources.callback(cs.deinit)
            dc = digitalio.DigitalInOut(board.D24)
            self._resources.callback(dc.deinit)
            rst = digitalio.DigitalInOut(board.D25)
            self._resources.callback(rst.deinit)
            self.display = st7735.ST7735R(
                spi, cs=cs, dc=dc, rst=rst, width=128, height=160,
                baudrate=8_000_000, rotation=0,
                x_offset=self.x_offset, y_offset=self.y_offset, bgr=self.bgr,
            )
        except BaseException:
            self._resources.close()
            raise
        return self

    def image(self, frame):
        self.display.image(frame)

    def __exit__(self, *exc):
        self._resources.close()


def calibration_frame():
    """RGB test bars and a one-pixel white border for panel alignment."""
    from PIL import Image, ImageDraw

    frame = Image.new("RGB", (128, 160), (8, 15, 21))
    draw = ImageDraw.Draw(frame)
    draw.rectangle((0, 0, 127, 159), outline="white")
    for y, color, label in ((12, "red", "RED"), (62, "lime", "GREEN"),
                             (112, "blue", "BLUE")):
        draw.rectangle((12, y, 115, y + 35), fill=color)
        draw.text((18, y + 10), label, fill="white" if color != "lime" else "black")
    return frame


if __name__ == "__main__":
    import time

    try:
        with TFTDisplay() as display:
            display.image(calibration_frame())
            print("Check RGB bars and all four white edges. Ctrl+C to exit.")
            while True:
                time.sleep(1)
    except KeyboardInterrupt:
        pass
