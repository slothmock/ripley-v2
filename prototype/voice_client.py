"""Windows/Linux virtual Ripley device using the shared audio controller."""
import asyncio
import getpass
import json
import os

from websockets.asyncio.client import connect
from websockets.exceptions import WebSocketException

from audio.controller import AudioController
from audio.desktop import DesktopAudio
from core.speech_stream import STREAM_VERSION


async def confirm(draft):
    print(f"Transcript: {draft}")
    edit = await asyncio.to_thread(input, "Enter to confirm, edit, /cancel: ")
    return None if edit.strip() == "/cancel" else edit.strip() or draft


async def show(event):
    kind = event.get("type")
    if kind == "text.delta":
        print(event["text"], end="", flush=True)
    elif kind == "text.done":
        print()
    elif kind in ("audio.error", "error"):
        print(f"[{event['message']}]")
    elif kind != "state":
        print(json.dumps(event, ensure_ascii=False))


async def run(url, key):
    controller = AudioController(DesktopAudio(), status=lambda state: print(f"[{state}]", flush=True),
                                 emit=show)
    async with connect(url, additional_headers={"Authorization": f"Bearer {key}",
                       "X-Ripley-Client": "voice-console", "X-Ripley-Audio": "wav-v1",
                       "X-Ripley-Audio-Mode": "continuous-v1", "X-Ripley-Audio-Stream": STREAM_VERSION},
                       max_size=1_048_576, proxy=None, open_timeout=10) as ws:
        hello = json.loads(await ws.recv())
        if hello.get("state") != "idle":
            raise ValueError("Unexpected gateway handshake.")
        capabilities = json.loads(await ws.recv())
        if capabilities.get("type") != "audio.capabilities" or not capabilities.get("enabled"):
            raise ValueError("Gateway audio is disabled. Configure RIPLEY_PIPER_VOICE.")
        while True:
            choice = (await asyncio.to_thread(input, "\nEnter to record, /listen continuous, /wake name activation, /text to type, /quit: ")).strip()
            if choice == "/quit":
                return
            if choice == "/wake":
                if capabilities.get("continuous") is not True:
                    print("Wake mode requires the updated gateway.")
                    continue
                print("Wake mode armed locally. Say 'Ripley' alone, pause, then speak when Listening appears. Ctrl+C exits.")
                try:
                    await controller.wake_loop(ws, confirm, notice=print,
                                               transcript_notice=lambda text: print(f"You: {text}"))
                except ValueError as exc:
                    # Missing model/config can be fixed without activating the microphone.
                    print(f"[Wake mode stopped: {exc}]")
                    # A protocol failure could leave unread frames; close rather than reuse.
                    return
                continue
            if choice == "/listen":
                if capabilities.get("continuous") is not True:
                    print("Continuous mode requires the updated gateway.")
                    continue
                print("Say 'stop listening' or wait 30 seconds to return to the menu. Ctrl+C exits.")
                await controller.continuous(ws, confirm, notice=print, transcript_notice=lambda text: print(f"You: {text}"))
                continue
            if choice == "/text":
                prompt = await asyncio.to_thread(input, "You: ")
            elif not choice:
                seconds = int(await asyncio.to_thread(input, "Record seconds [5, max 15]: ") or "5")
                wav = await controller.record(ws, seconds)
                if not wav:
                    continue
                draft, _ = await controller.transcribe(ws, wav)
                del wav
                if not draft:
                    print("No speech recognised.")
                    continue
                prompt = await confirm(draft)
                if prompt is None:
                    if capabilities.get("continuous") is True:
                        await controller.discard(ws)
                    continue
            else:
                continue
            await controller.reply(ws, prompt)


def main():
    url = os.getenv("RIPLEY_GATEWAY_URL", "ws://127.0.0.1:8000/ws")
    key = os.getenv("RIPLEY_DEVICE_KEY") or getpass.getpass("Device key: ")
    if not key:
        raise SystemExit("A device key is required.")
    try:
        asyncio.run(run(url, key))
    except KeyboardInterrupt:
        pass
    except (OSError, ValueError, WebSocketException) as exc:
        raise SystemExit(f"Voice client stopped: {exc}") from None


if __name__ == "__main__":
    main()
