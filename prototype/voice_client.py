"""Push-to-talk Windows/Linux virtual Ripley device; no background capture."""
import asyncio
import base64
import getpass
import json
import os

from websockets.asyncio.client import connect
from websockets.exceptions import WebSocketException
from core.audio import MAX_SECONDS, MAX_OUTPUT, make_wav, validate_wav

RATE = 48000


async def record():
    import sounddevice as sd
    # Push Enter to start, then capture a bounded fixed-duration utterance.
    # No microphone stream is opened outside this function.
    seconds = await asyncio.to_thread(input, "Record seconds [5, max 15]: ")
    duration = int(seconds or "5")
    if not 1 <= duration <= MAX_SECONDS:
        raise ValueError("Recording duration must be 1–15 seconds.")
    print("Speak now...")
    def capture():
        with sd.RawInputStream(samplerate=RATE, channels=1, dtype="int16") as stream:
            data, overflow = stream.read(duration * RATE)
            if overflow:
                raise ValueError("Microphone overflow; please try again.")
            return make_wav(bytes(data), RATE)
    return await asyncio.to_thread(capture)


async def playback(wav):
    import sounddevice as sd
    rate, pcm = validate_wav(wav, input_audio=False)
    def play():
        with sd.RawOutputStream(samplerate=rate, channels=1, dtype="int16") as stream:
            stream.write(pcm)
    await asyncio.to_thread(play)


async def receive_turn(ws):
    transcript = None
    buffer = None
    expected = 0
    wav = None
    while True:
        event = json.loads(await ws.recv())
        kind = event.get("type")
        if kind == "state" and event.get("state") == "idle":
            if buffer is not None:
                raise ValueError("Incomplete audio response.")
            return transcript, wav
        if kind == "state":
            print(f"[{event.get('state')}]")
        elif kind == "audio.transcript":
            transcript = event["text"]
        elif kind == "text.delta":
            print(event["text"], end="", flush=True)
        elif kind == "text.done":
            print()
        elif kind == "audio.start":
            expected = event["bytes"]
            if buffer is not None or not isinstance(expected, int) or not 0 < expected <= MAX_OUTPUT:
                raise ValueError("Invalid audio response size.")
            buffer = bytearray()
        elif kind == "audio.chunk":
            if buffer is None:
                raise ValueError("Unexpected audio chunk.")
            buffer.extend(base64.b64decode(event["data"], validate=True))
            if len(buffer) > expected:
                raise ValueError("Oversized audio response.")
        elif kind == "audio.done":
            if buffer is None or len(buffer) != expected:
                raise ValueError("Incomplete audio response.")
            wav = bytes(buffer)
            buffer = None
        elif kind in ("audio.error", "error"):
            print(f"[{event['message']}]")
        else:
            # Proposals, reminders, and tool reports remain visible, never auto-approved.
            print(json.dumps(event, ensure_ascii=False))


async def run(url, key):
    async with connect(url, additional_headers={"Authorization": f"Bearer {key}",
                       "X-Ripley-Client": "voice-console", "X-Ripley-Audio": "wav-v1"},
                       max_size=1_048_576, proxy=None, open_timeout=10) as ws:
        hello = json.loads(await ws.recv())
        if hello.get("state") != "idle":
            raise ValueError("Unexpected gateway handshake.")
        capabilities = json.loads(await ws.recv())
        if capabilities.get("type") != "audio.capabilities" or not capabilities.get("enabled"):
            raise ValueError("Gateway audio is disabled. Configure RIPLEY_PIPER_VOICE.")
        while True:
            choice = (await asyncio.to_thread(input, "\nEnter to record, /text to type, /quit: ")).strip()
            if choice == "/quit":
                return
            if choice == "/text":
                prompt = await asyncio.to_thread(input, "You: ")
            elif not choice:
                wav = await record()
                await ws.send(json.dumps({"type": "audio.transcribe", "data":
                                          base64.b64encode(wav).decode("ascii")}))
                del wav
                draft, _ = await receive_turn(ws)
                if not draft:
                    print("No speech recognised.")
                    continue
                print(f"Transcript: {draft}")
                edit = await asyncio.to_thread(input, "Enter to confirm, edit, /cancel: ")
                if edit.strip() == "/cancel":
                    continue
                prompt = edit.strip() or draft
            else:
                continue
            if not prompt.strip() or len(prompt) > 2000:
                print("Use 1–2000 characters.")
                continue
            await ws.send(json.dumps({"type": "chat", "text": prompt, "audio": True}))
            _, wav = await receive_turn(ws)
            if wav:
                await playback(wav)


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
