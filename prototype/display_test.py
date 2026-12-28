"""Check the calibrated display independently of the gateway."""

import time

from tft import TFTDisplay, calibration_frame


def main():
    try:
        with TFTDisplay() as display:
            display.image(calibration_frame())
            print("Check the RGB bars and all four edges. Ctrl+C to exit.")
            while True:
                time.sleep(1)
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
