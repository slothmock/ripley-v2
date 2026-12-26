"""Ripley background device: owns the gateway connection and TFT."""

import argparse
import asyncio
import json
import os
import signal
from contextlib import suppress
from pathlib import Path

from websockets.exceptions import WebSocketException
from device_ipc import REQUEST_LIMIT, SocketLease, default_socket
from pi_client import FaceScreen, GatewayConnection, SessionScreen, TerminalOnly, parse_command, receive_turn


class EventSink:
    """A departed or slow console cannot interrupt a gateway turn."""

    def __init__(self, writer):
        self.writer = writer
        self.active = True

    async def __call__(self, event):
        if not self.active:
            return
        try:
            self.writer.write((json.dumps(event, ensure_ascii=False) + "\n").encode())
            await asyncio.wait_for(self.writer.drain(), 2)
        except (OSError, TimeoutError):
            self.active = False
            self.writer.close()

    async def error(self, message):
        await self({"type": "error", "message": message})


class DeviceServer:
    def __init__(self, connection):
        self.connection = connection
        self.turn = asyncio.Lock()
        self.user_busy = False
        self.handlers = set()
        self.notifications = []
        self.notification_socket = None

    async def refresh_notifications(self):
        # A single reader owns the WebSocket at a time. Poll only between
        # ordinary turns; no unsolicited frames can corrupt chat streams.
        if self.user_busy or self.turn.locked():
            return
        async with self.turn:
            socket = self.connection.socket
            if socket is None or not self.connection.reminders_supported:
                return
            events = []

            async def collect(event):
                events.append(event)

            try:
                await socket.send(json.dumps({"type": "reminder.inbox"}))
                await asyncio.wait_for(receive_turn(socket, TerminalOnly(), emit=collect, local_output=False), 10)
                for event in events:
                    if event.get("type") == "reminder.inbox":
                        self.notifications = event["items"]
                        self.notification_socket = socket
                        setter = getattr(self.connection.screen, "set_notifications", None)
                        if setter:
                            setter(len(self.notifications))
            except (OSError, TimeoutError, WebSocketException, ValueError, KeyError):
                self.connection.offline(socket)
                with suppress(OSError, WebSocketException):
                    await socket.close()

    async def watch_notifications(self):
        while True:
            await self.refresh_notifications()
            await asyncio.sleep(2)


    async def handle(self, reader, writer):
        task = asyncio.current_task()
        self.handlers.add(task)
        emit = EventSink(writer)
        try:
            try:
                raw = await asyncio.wait_for(reader.readline(), 10)
                request = json.loads(raw)
                command = request.get("command") if isinstance(request, dict) else None
                if not isinstance(command, str) or not command.strip() or len(command) > 2000:
                    raise ValueError("Command must contain 1–2000 characters")
                command = command.strip()
                if command.lower() == "/status":
                    await emit({"type": "device.status", "connected": self.connection.socket is not None,
                                "busy": self.user_busy})
                    await emit({"type": "state", "state": "idle"})
                    return
                if command.lower() == "/notifications":
                    if (self.connection.socket is not None and
                            not self.connection.reminders_supported):
                        await emit.error("The connected gateway does not support reminders yet.")
                        return
                    await emit({"type": "reminder.inbox", "items": self.notifications,
                                "cached": (self.connection.socket is None or
                                           self.notification_socket is not self.connection.socket)})
                    await emit({"type": "state", "state": "idle"})
                    return
                if command.lower() in ("/exit", "/help"):
                    raise ValueError("This command belongs to the console")
                message = parse_command(command)
            except (ValueError, TimeoutError, UnicodeError) as exc:
                # Don't echo malformed input into the journal.
                await emit.error(str(exc) if isinstance(exc, ValueError) and not isinstance(exc, json.JSONDecodeError)
                                 else "Invalid local command")
                return
            if self.user_busy:
                await emit.error("Ripley is busy. Try again after the current turn.")
                return
            self.user_busy = True
            try:
                async with self.turn:
                    socket = self.connection.socket
                    if socket is None:
                        await emit.error("Offline: message not sent. Try again after reconnection.")
                        return
                    try:
                        await socket.send(json.dumps(message))
                        await receive_turn(socket, SessionScreen(self.connection, socket),
                                           emit=emit, local_output=False)
                    except (OSError, TimeoutError, WebSocketException, ValueError):
                        self.connection.offline(socket)
                        with suppress(OSError, WebSocketException):
                            await socket.close()
                        await emit.error("Turn interrupted. Not resent.")
                        await emit({"type": "state", "state": "idle"})
            finally:
                self.user_busy = False
        except (OSError, TimeoutError):
            pass
        finally:
            writer.close()
            with suppress(OSError, TimeoutError):
                await asyncio.wait_for(writer.wait_closed(), 2)
            self.handlers.discard(task)


async def serve_device(url, key, screen, path, stop, *, retry_initial=1, retry_max=30):
    connection = GatewayConnection(url, key, screen, retry_initial=retry_initial,
                                   retry_max=retry_max, background=True)
    device = DeviceServer(connection)
    server = await asyncio.start_unix_server(device.handle, path=str(path), limit=REQUEST_LIMIT)
    os.chmod(path, 0o600)
    print(f"Device service listening at {path}", flush=True)
    network = asyncio.create_task(connection.maintain())
    stopping = asyncio.create_task(stop.wait())
    notifications = asyncio.create_task(device.watch_notifications())
    try:
        done, _ = await asyncio.wait((network, stopping, notifications), return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
    finally:
        server.close()
        await server.wait_closed()
        tasks = [*device.handlers, network, stopping, notifications]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def run_application(url, key, screen, path):
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    service = asyncio.create_task(serve_device(url, key, screen, path, stop))
    animation = (asyncio.create_task(screen.animate(raise_on_error=True))
                 if isinstance(screen, FaceScreen) else None)
    tasks = [service] + ([animation] if animation else [])
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
        if stop.is_set() and animation:
            await screen.finish_exit()
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.remove_signal_handler(sig)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default=os.environ.get("RIPLEY_GATEWAY_URL"))
    parser.add_argument("--socket", type=Path, default=default_socket())
    parser.add_argument("--no-display", action="store_true")
    parser.add_argument("--fps", type=int, choices=range(5, 31), default=15, metavar="5-30")
    args = parser.parse_args()
    key = os.environ.get("RIPLEY_DEVICE_KEY", "").strip()
    if not args.url or not key:
        parser.error("Set RIPLEY_GATEWAY_URL and RIPLEY_DEVICE_KEY.")
    try:
        # The lock is acquired before claiming any hardware.
        with SocketLease(args.socket):
            if args.no_display:
                asyncio.run(run_application(args.url, key, TerminalOnly(), args.socket))
            else:
                from tft import TFTDisplay

                with TFTDisplay() as display:
                    asyncio.run(run_application(args.url, key, FaceScreen(display, fps=args.fps), args.socket))
    except (OSError, TimeoutError, WebSocketException, RuntimeError, ValueError) as exc:
        print(f"Ripley device failed: {exc}", flush=True)
        raise SystemExit(1)


if __name__ == "__main__":
    main()
