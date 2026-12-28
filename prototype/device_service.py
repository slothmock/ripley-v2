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
from audio.controller import AudioController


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
    def __init__(self, connection, audio_backend=None):
        self.connection = connection
        self.audio_backend = audio_backend
        self.voice_task = None
        self.voice_state = "disabled" if audio_backend is None else "idle"
        self.voice_draft = None
        self.voice_error = None
        self.closing = False
        self.turn = asyncio.Lock()
        self.user_busy = False
        self.handlers = set()
        self.notifications = []
        self.notification_socket = None

    def current_draft(self):
        draft = self.voice_draft
        if (draft is not None and (draft[0] is not self.connection.socket
                                  or asyncio.get_running_loop().time() >= draft[2])):
            self.voice_draft = None
        return self.voice_draft

    async def stop_voice(self):
        self.voice_draft = None
        task = self.voice_task
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        if self.audio_backend is not None:
            self.voice_state = "idle"

    async def voice_session(self, socket, prompt=None, *, wake=False):
        """Passive wake detection never reserves the gateway reader."""
        screen = SessionScreen(self.connection, socket)
        owns_turn = False
        passive = False
        set_armed = getattr(self.connection.screen, "set_wake_armed", lambda armed: None)

        def status(state):
            nonlocal passive
            self.voice_state = "armed" if state == "Wake" else state.lower()
            if state == "Wake":
                passive = True
                set_armed(True)
                # Do not overwrite a concurrently running text command.
                return
            if passive:
                passive = False
                set_armed(False)
                if not owns_turn:
                    return
            screen.set_status(state)

        async def event(value):
            if value.get("type") in ("error", "audio.error"):
                self.voice_error = "Gateway rejected a voice operation; check mainframe logs."

        controller = AudioController(self.audio_backend, status=status, emit=event)

        async def active_conversation():
            nonlocal owns_turn
            # A trigger while a typed turn is in flight is intentionally ignored.
            if wake:
                if socket is not self.connection.socket:
                    raise ConnectionError("Wake session connection ended.")
                if self.user_busy:
                    return None
                self.user_busy = True
            try:
                async with self.turn:
                    if socket is not self.connection.socket:
                        if wake:
                            raise ConnectionError("Wake session connection ended.")
                        return None
                    owns_turn = True
                    if prompt is not None:
                        await controller.reply(socket, prompt)
                        return None
                    return await controller.continuous(socket)
            except BaseException:
                # A cancelled or failed turn may have unread gateway events.
                if owns_turn:
                    self.connection.offline(socket)
                    with suppress(OSError, WebSocketException):
                        await socket.close()
                raise
            finally:
                owns_turn = False
                if wake:
                    self.user_busy = False

        try:
            if wake:
                draft = await controller.wake_loop(socket, conversation=active_conversation)
            else:
                draft = await active_conversation()
            if draft and socket is self.connection.socket:
                self.voice_draft = (socket, draft, asyncio.get_running_loop().time() + 60)
        except asyncio.CancelledError:
            raise
        except Exception:
            self.voice_state = "error"
            self.voice_error = ("Wake session interrupted. Check the local Vosk model, USB audio and gateway."
                                if wake else "Audio interrupted. Check USB device selection and gateway connection.")
            print("[Audio session ended with an error; not replayed.]", flush=True)
        finally:
            if wake:
                set_armed(False)
            if self.voice_state != "error":
                self.voice_state = "idle"
            if not wake or not self.user_busy:
                screen.set_status("Ready")

    def start_voice(self, socket, prompt=None, *, wake=False):
        if not wake:
            self.user_busy = True
        self.voice_state = "starting"
        self.voice_error = None
        task = asyncio.create_task(self.voice_session(socket, prompt, wake=wake))
        self.voice_task = task

        def finished(completed):
            if self.voice_task is completed:
                self.voice_task = None
                if not wake:
                    self.user_busy = False
                if self.voice_state == "starting":
                    self.voice_state = "idle"
            if not completed.cancelled():
                completed.exception()
        task.add_done_callback(finished)

    async def voice_command(self, command, emit):
        name, _, edit = command.partition(" ")
        name = name.lower()
        if edit and name != "/voice-confirm":
            await emit.error(f"Usage: {name}")
            return
        if name == "/voice-status":
            draft = self.current_draft()
            await emit({"type": "device.audio", "state": "confirmation required" if draft else self.voice_state,
                        "draft": draft[1] if draft else None, "error": self.voice_error})
        elif name == "/stop-listening":
            await self.stop_voice()
            await emit({"type": "device.audio", "state": self.voice_state})
        elif name == "/voice-cancel":
            self.voice_draft = None
            await emit({"type": "device.audio", "state": self.voice_state})
        elif name in ("/listen", "/wake", "/voice-confirm"):
            if self.closing:
                await emit.error("Device service is shutting down.")
                return
            if self.audio_backend is None:
                await emit.error("RipleyAudio is disabled.")
                return
            if self.user_busy or (self.voice_task is not None and not self.voice_task.done()):
                await emit.error("Ripley is busy or armed. Stop listening or wait for the current turn.")
                return
            socket = self.connection.socket
            if socket is None or not self.connection.audio_supported:
                await emit.error("Gateway audio unavailable.")
                return
            draft = self.current_draft()
            if name == "/voice-confirm":
                if draft is None:
                    await emit.error("No current voice draft to confirm.")
                    return
                prompt = edit.strip() or draft[1]
                self.voice_draft = None
                self.start_voice(socket, prompt)
            else:
                if draft is not None:
                    await emit.error("Review the pending draft with /voice-status or /voice-cancel.")
                    return
                self.start_voice(socket, wake=name == "/wake")
            await emit({"type": "device.audio", "state": self.voice_state})
        await emit({"type": "state", "state": "idle"})

    async def refresh_notifications(self):
        self.current_draft()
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
                if command.partition(" ")[0].lower() in ("/listen", "/wake", "/stop-listening", "/voice-status",
                                                          "/voice-confirm", "/voice-cancel"):
                    await self.voice_command(command, emit)
                    return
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


async def serve_device(url, key, screen, path, stop, *, retry_initial=1, retry_max=30, audio_backend=None):
    connection = GatewayConnection(url, key, screen, retry_initial=retry_initial,
                                   retry_max=retry_max, background=True, audio=audio_backend is not None)
    device = DeviceServer(connection, audio_backend)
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
        device.closing = True
        server.close()
        await server.wait_closed()
        await device.stop_voice()
        tasks = [*device.handlers, network, stopping, notifications]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def run_application(url, key, screen, path, audio_backend=None):
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    service = asyncio.create_task(serve_device(url, key, screen, path, stop, audio_backend=audio_backend))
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
            audio_backend = None
            if os.getenv("RIPLEY_AUDIO_ENABLED", "").strip() == "1":
                from audio.ripley_audio import RipleyAudio
                try:
                    audio_backend = RipleyAudio.from_environment()
                except ValueError:
                    print("[Audio disabled: configure RIPLEY_AUDIO_INPUT and RIPLEY_AUDIO_OUTPUT.]", flush=True)
            if args.no_display:
                asyncio.run(run_application(args.url, key, TerminalOnly(), args.socket, audio_backend))
            else:
                from tft import TFTDisplay

                with TFTDisplay() as display:
                    asyncio.run(run_application(args.url, key, FaceScreen(display, fps=args.fps), args.socket, audio_backend))
    except (OSError, TimeoutError, WebSocketException, RuntimeError, ValueError) as exc:
        print(f"Ripley device failed: {exc}", flush=True)
        raise SystemExit(1)


if __name__ == "__main__":
    main()
