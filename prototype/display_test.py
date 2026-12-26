"""Check the display independently from the gateway."""

import time

from pi_client import Screen


def main():
    screen = Screen()
    try:
        screen.render("Ready", "Ripley display test\n128 x 160\nCS: GPIO23")
        time.sleep(5)
        screen.render("Thinking", "Testing status...")
        time.sleep(2)
        screen.render("Ready", "Display test complete.")
    except KeyboardInterrupt:
        screen.render("Offline", "Test stopped.")


if __name__ == "__main__":
    main()
