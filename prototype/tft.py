"""Shared Raspberry Pi TFT configuration; hardware is opened explicitly."""

from contextlib import ExitStack


class TFTDisplay:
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
            )
        except BaseException:
            self._resources.close()
            raise
        return self

    def image(self, frame):
        self.display.image(frame)

    def __exit__(self, *exc):
        self._resources.close()
