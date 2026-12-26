"""Ripley Pi MVP: authenticated WebSocket client and 128x160 TFT renderer."""

import argparse
import asyncio
import json
import os
import time

from websockets.asyncio.client import connect
from websockets.exceptions import WebSocketException


class Screen:
    """Render status and the most recent lines of a streamed reply."""

    def __init__(self):
        import board
        import digitalio
        from adafruit_rgb_display import st7735
        from PIL import Image, ImageDraw, ImageFont

        self.Image = Image
        self.ImageDraw = ImageDraw
        self.display = st7735.ST7735R(
            board.SPI(),
            cs=digitalio.DigitalInOut(board.D23),
            dc=digitalio.DigitalInOut(board.D24),
            rst=digitalio.DigitalInOut(board.D25),
            width=128,
            height=160,
            baudrate=8_000_000,
            rotation=0,
        )
        try:
            self.font = ImageFont.truetype(
                "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 11
            )
        except OSError:
            self.font = ImageFont.load_default()

    def wrap(self, draw, text, width):
        lines = []
        for paragraph in text.split("\n"):
            line = ""
            for word in paragraph.split():
                candidate = f"{line} {word}" if line else word
                if draw.textlength(candidate, font=self.font) <= width:
                    line = candidate
                    continue
                if line:
                    lines.append(line)
                    line = ""
                for character in word:
                    candidate = line + character
                    if line and draw.textlength(candidate, font=self.font) > width:
                        lines.append(line)
                        line = character
                    else:
                        line = candidate
            lines.append(line)
        return lines

    def render(self, status, text=""):
        image = self.Image.new("RGB", (128, 160), "#0b1420")
        draw = self.ImageDraw.Draw(image)
        colors = {
            "Connecting": "#eab308",
            "Ready": "#22c55e",
            "Thinking": "#a78bfa",
            "Replying": "#38bdf8",
            "Offline": "#ef4444",
            "Error": "#ef4444",
        }
        draw.rectangle((0, 0, 127, 24), fill="#193044")
        draw.ellipse((5, 9, 11, 15), fill=colors.get(status, "#94a3b8"))
        draw.text((16, 6), "Ripley", font=self.font, fill="white")
        draw.text((123 - draw.textlength(status, font=self.font), 6),
                  status, font=self.font, fill=colors.get(status, "white"))
        lines = self.wrap(draw, text, 116)
        line_height = 14
        max_lines = (160 - 30 - 3) // line_height
        visible_lines = lines[-max_lines:]
        if len(lines) > max_lines:
            draw.text((5, 27), "...", font=self.font, fill="#94a3b8")
            visible_lines = lines[-(max_lines - 1):]
            y = 44
        else:
            y = 30
        for line in visible_lines:
            draw.text((6, y), line, font=self.font, fill="#e2e8f0")
            y += line_height
        self.display.image(image)


class TerminalOnly:
    """Allow networking to be tested without claiming the GPIO pins."""

    def render(self, status, text=""):
        pass


async def receive_turn(socket, screen):
    """Receive one reply or reset acknowledgement until the gateway is idle."""
    reply = ""
    error = None
    printed = False
    last_draw = 0.0
    thinking = False
    while True:
        event = json.loads(await socket.recv())
        kind = event.get("type")
        if kind == "state":
            state = event.get("state")
            if state == "thinking":
                thinking = True
                screen.render("Thinking", "Please wait...")
            elif state == "idle":
                if printed:
                    print()
                screen.render("Error" if error else "Ready", error or reply)
                return
        elif kind == "text.delta":
            chunk = event.get("text", "")
            if not printed:
                print("Ripley: ", end="", flush=True)
                printed = True
            print(chunk, end="", flush=True)
            reply += chunk
            now = time.monotonic()
            if now - last_draw >= 0.125:
                screen.render("Replying", reply)
                last_draw = now
        elif kind == "text.done":
            screen.render("Replying", reply)
        elif kind == "error":
            if printed:
                print()
                printed = False
            error = event.get("message", "Request failed")
            print(f"[Error] {error}")
            screen.render("Error", error)
            # Input validation errors have no trailing state event.
            # Inference errors follow thinking and are followed by idle.
            if not thinking:
                return


async def run(url, key, screen):
    screen.render("Connecting", "Contacting mainframe...")
    async with connect(
        url,
        additional_headers={"Authorization": f"Bearer {key}"},
        proxy=None,
        max_size=1_048_576,
        open_timeout=10,
    ) as socket:
        initial = json.loads(await socket.recv())
        if initial.get("type") != "state" or initial.get("state") != "idle":
            raise RuntimeError("Unexpected handshake from Ripley gateway")
        screen.render("Ready", "Connected to mainframe.")
        print("Ripley connected. Use /reset or /exit.")

        while True:
            try:
                prompt = (await asyncio.to_thread(input, "\nYou: ")).strip()
            except EOFError:
                break
            if not prompt:
                continue
            if prompt.lower() == "/exit":
                break
            if prompt.lower() == "/reset":
                await socket.send(json.dumps({"type": "reset"}))
            else:
                if len(prompt) > 2000:
                    print("[Error] Message must be 2000 characters or fewer.")
                    continue
                await socket.send(json.dumps({"type": "chat", "text": prompt}))
            await receive_turn(socket, screen)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", default=os.environ.get("RIPLEY_GATEWAY_URL"))
    parser.add_argument("--no-display", action="store_true")
    args = parser.parse_args()
    key = os.environ.get("RIPLEY_DEVICE_KEY", "").strip()
    if not args.url or not key:
        parser.error("Set RIPLEY_GATEWAY_URL and RIPLEY_DEVICE_KEY.")
    screen = TerminalOnly() if args.no_display else Screen()
    try:
        asyncio.run(run(args.url, key, screen))
    except (OSError, TimeoutError, WebSocketException, RuntimeError, ValueError) as exc:
        print(f"Connection failed: {exc}")
        screen.render("Offline", "Connection failed. Check the terminal.")
        raise SystemExit(1)
    except KeyboardInterrupt:
        print("\nDisconnected.")
    screen.render("Offline", "Disconnected.")


if __name__ == "__main__":
    main()
