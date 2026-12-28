"""Local testing console. Closing it does not stop the Ripley device service."""

import argparse
import asyncio
import json
from contextlib import suppress
from pathlib import Path

from device_ipc import RESPONSE_LIMIT, default_socket
from pi_client import TerminalOnly, print_help, print_reminder_item, read_prompt, receive_turn


class LocalResponse:
    def __init__(self, reader):
        self.reader = reader

    async def recv(self):
        line = await self.reader.readline()
        if not line:
            raise ConnectionError("Device service disconnected")
        return line


async def submit(path, command):
    try:
        reader, writer = await asyncio.open_unix_connection(str(path), limit=RESPONSE_LIMIT)
    except OSError:
        print("[Device service unavailable. Start device_service.py or ripley-device.service.]")
        return
    try:
        writer.write((json.dumps({"command": command}) + "\n").encode())
        await writer.drain()
        await receive_turn(LocalResponse(reader), TerminalOnly())
    except (OSError, ValueError) as exc:
        print(f"[Console interrupted: {exc}. Not resent.]")
    finally:
        writer.close()
        with suppress(OSError):
            await writer.wait_closed()


async def watch_notifications(path, output_lock):
    seen = {}
    while True:
        try:
            reader, writer = await asyncio.open_unix_connection(str(path), limit=RESPONSE_LIMIT)
            try:
                writer.write(b'{"command":"/notifications"}\n')
                await writer.drain()
                # Local, cached inbox only. Never competes for gateway reads.
                raw = await asyncio.wait_for(reader.readline(), 3)
                event = json.loads(raw)
                if event.get("type") == "reminder.inbox":
                    items = event.get("items", [])
                    current = {item["id"]: item["occurrences"] for item in items}
                    async with output_lock:
                        fresh = [item for item in items if current[item["id"]] > seen.get(item["id"], 0)]
                        for item in fresh:
                            print_reminder_item(item, notification=True)
                        if fresh:
                            print("You: ", end="", flush=True)
                    seen = current
            finally:
                writer.close()
                with suppress(OSError):
                    await writer.wait_closed()
        except (OSError, ValueError, TimeoutError, KeyError):
            pass
        await asyncio.sleep(2)


async def console(path, single=None):
    output_lock = asyncio.Lock()
    watcher = None
    if single is None:
        print("Ripley testing console. /help for commands; /exit closes only this console.")
        watcher = asyncio.create_task(watch_notifications(path, output_lock))
    try:
        while True:
            try:
                command = (single if single is not None else await read_prompt()).strip()
            except EOFError:
                return
            if command.lower() == "/exit":
                return
            async with output_lock:
                if command.lower() == "/help":
                    print_help()
                    print("/status               Device connection and busy status")
                    print("/listen               Start RipleyAudio continuous conversation")
                    print("/wake                 Arm local Ripley name detection")
                    print("/stop-listening       Stop listening or playback")
                    print("/voice-status         Check audio state and pending transcript")
                    print("/voice-confirm [text] Confirm or edit a pending transcript")
                    print("/voice-cancel         Discard the pending transcript")
                elif command:
                    if len(command) > 2000:
                        print("[Error] Message must be 2000 characters or fewer.")
                    else:
                        await submit(path, command)
            if single is not None:
                return
    finally:
        if watcher:
            watcher.cancel()
            await asyncio.gather(watcher, return_exceptions=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--socket", type=Path, default=default_socket())
    parser.add_argument("--command", help="Submit one command and exit")
    args = parser.parse_args()
    try:
        asyncio.run(console(args.socket, args.command))
    except KeyboardInterrupt:
        print("\nConsole closed. Device service still running.")


if __name__ == "__main__":
    main()
