"""Local testing console. Closing it does not stop the Ripley device service."""

import argparse
import asyncio
import json
from contextlib import suppress
from pathlib import Path

from device_ipc import RESPONSE_LIMIT, default_socket
from pi_client import TerminalOnly, print_help, read_prompt, receive_turn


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


async def console(path, single=None):
    if single is None:
        print("Ripley testing console. /help for commands; /exit closes only this console.")
    while True:
        try:
            command = (single if single is not None else await read_prompt()).strip()
        except EOFError:
            return
        if command.lower() == "/exit":
            return
        if command.lower() == "/help":
            print_help()
            print("/status               Device connection and busy status")
        elif command:
            if len(command) > 2000:
                print("[Error] Message must be 2000 characters or fewer.")
            else:
                await submit(path, command)
        if single is not None:
            return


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
