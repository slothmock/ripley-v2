"""Ripley Pi client: console chat and an animated, gateway-driven TFT face."""

import argparse
import asyncio
import json
import os
import time
from contextlib import suppress

from websockets.asyncio.client import connect
from websockets.exceptions import WebSocketException


STATUSES = {
    "Connecting": "thinking",
    "Ready": "neutral",
    "Thinking": "thinking",
    "Replying": "replying",
    "Offline": "error",
    "Error": "error",
}


class FaceScreen:
    """Map client status to local expressions; never display conversation text."""

    def __init__(self, display, *, fps=15, clock=time.monotonic):
        from face import Face

        self.display = display
        self.clock = clock
        self.fps = fps
        self.face = Face("thinking", clock=clock)
        self._status = "Connecting"
        self._neutral_at = None

    def set_status(self, status):
        expression = STATUSES[status]
        # Give even a very fast streamed reply time to be visible.
        if status == "Ready" and self._status == "Replying":
            self._neutral_at = self.clock() + 0.6
        else:
            self._neutral_at = None
            self.face.set_expression(expression)
        self._status = status

    def frame(self):
        now = self.clock()
        if self._neutral_at is not None and now >= self._neutral_at:
            self._neutral_at = None
            self.face.set_expression("neutral")
        return self.face.render(now)

    async def animate(self):
        # Separate task: blinking and gaze continue during inference and input.
        try:
            while True:
                start = self.clock()
                self.display.image(self.frame())
                await asyncio.sleep(max(0, 1 / self.fps - (self.clock() - start)))
        except Exception as exc:
            # A display fault should not stop text chat.
            print(f"\n[Display stopped: {exc}]", flush=True)


class TerminalOnly:
    """Test networking without importing Pillow or claiming GPIO."""

    def set_status(self, status):
        pass


async def receive_turn(socket, screen):
    """Receive a sequential turn until the gateway is idle."""
    failed = False
    printed = False
    thinking = False
    try:
        while True:
            event = json.loads(await socket.recv())
            kind = event.get("type")
            if kind == "state":
                state = event.get("state")
                if state == "thinking":
                    thinking = True
                    screen.set_status("Thinking")
                elif state == "idle":
                    screen.set_status("Error" if failed else "Ready")
                    return
            elif kind == "text.delta":
                chunk = event.get("text", "")
                if chunk:
                    if not printed:
                        screen.set_status("Replying")
                        print("Ripley: ", end="", flush=True)
                        printed = True
                    print(chunk, end="", flush=True)
            elif kind == "text.done":
                # Wait for idle; completion alone doesn't end the gateway turn.
                continue
            elif kind == "error":
                if printed:
                    print()
                    printed = False
                failed = True
                print(f"[Error] {event.get('message', 'Request failed')}")
                screen.set_status("Error")
                # Validation errors have no trailing idle event.
                if not thinking:
                    return
    finally:
        if printed:
            print()


async def run(url, key, screen):
    screen.set_status("Connecting")
    async with connect(
        url,
        additional_headers={"Authorization": f"Bearer {key}"},
        proxy=None,
        max_size=1_048_576,
        open_timeout=10,
    ) as socket:
        initial = json.loads(await asyncio.wait_for(socket.recv(), timeout=10))
        if initial.get("type") != "state" or initial.get("state") != "idle":
            raise RuntimeError("Unexpected handshake from Ripley gateway")
        screen.set_status("Ready")
        print("Ripley connected. Use /reset or /exit.")

        async def monitor_connection():
            await socket.wait_closed()
            screen.set_status("Offline")
            print("\n[Connection closed. Press Enter to exit.]", flush=True)

        monitor = asyncio.create_task(monitor_connection())
        try:
            while True:
                try:
                    prompt = (await asyncio.to_thread(input, "\nYou: ")).strip()
                except EOFError:
                    break
                if monitor.done():
                    raise RuntimeError("Gateway connection closed")
                if not prompt:
                    continue
                if prompt.lower() == "/exit":
                    break
                if prompt.lower() == "/reset":
                    await socket.send(json.dumps({"type": "reset"}))
                else:
                    if len(prompt) > 2000:
                        print("[Error] Message must be 2000 characters or fewer.")
                        screen.set_status("Error")
                        continue
                    await socket.send(json.dumps({"type": "chat", "text": prompt}))
                await receive_turn(socket, screen)
        finally:
            monitor.cancel()
            with suppress(asyncio.CancelledError):
                await monitor


async def run_with_display(url, key, fps):
    from tft import TFTDisplay

    with TFTDisplay() as display:
        screen = FaceScreen(display, fps=fps)
        animation = asyncio.create_task(screen.animate())
        try:
            await run(url, key, screen)
        except Exception:
            screen.set_status("Offline")
            # Leave the failure expression visible before releasing GPIO.
            await asyncio.sleep(0.45)
            raise
        else:
            screen.set_status("Ready")
            await asyncio.sleep(1)
        finally:
            animation.cancel()
            with suppress(asyncio.CancelledError):
                await animation


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default=os.environ.get("RIPLEY_GATEWAY_URL"))
    parser.add_argument("--no-display", action="store_true")
    parser.add_argument("--fps", type=int, choices=range(5, 31), default=15, metavar="5-30")
    args = parser.parse_args()
    key = os.environ.get("RIPLEY_DEVICE_KEY", "").strip()
    if not args.url or not key:
        parser.error("Set RIPLEY_GATEWAY_URL and RIPLEY_DEVICE_KEY.")
    try:
        if args.no_display:
            asyncio.run(run(args.url, key, TerminalOnly()))
        else:
            asyncio.run(run_with_display(args.url, key, args.fps))
    except (OSError, TimeoutError, WebSocketException, RuntimeError, ValueError) as exc:
        print(f"Ripley client failed: {exc}")
        raise SystemExit(1)
    except KeyboardInterrupt:
        print("\nDisconnected.")


if __name__ == "__main__":
    main()
