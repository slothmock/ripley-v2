"""Windows/Linux virtual Ripley device with opt-in half-duplex listening."""
import asyncio
import base64
import getpass
import json
import os
import re
import threading

from websockets.asyncio.client import connect
from websockets.exceptions import WebSocketException
from core.audio import MAX_SECONDS, MAX_OUTPUT, make_wav, validate_wav
from core.voice_activity import capture_utterance

RATE = 48000
PLAYBACK_GUARD_SECONDS = 0.35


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
    confirmation = True  # Fail closed against older gateways.
    buffer = None
    expected = 0
    wav = None
    while True:
        event = json.loads(await ws.recv())
        kind = event.get("type")
        if kind == "state" and event.get("state") == "idle":
            if buffer is not None:
                raise ValueError("Incomplete audio response.")
            return transcript, wav, confirmation
        if kind == "state":
            print(f"[{event.get('state')}]")
        elif kind == "audio.transcript":
            transcript = event["text"]
            confirmation = event.get("requires_confirmation") is not False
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


async def transcribe(ws, wav):
    await ws.send(json.dumps({"type": "audio.transcribe", "data":
                              base64.b64encode(wav).decode("ascii")}))
    draft, _, confirmation = await receive_turn(ws)
    return draft, confirmation


async def confirm(draft):
    print(f"Transcript: {draft}")
    edit = await asyncio.to_thread(input, "Enter to confirm, edit, /cancel: ")
    if edit.strip() == "/cancel":
        return None
    return edit.strip() or draft


async def reply(ws, prompt=None):
    if prompt is None:
        await ws.send(json.dumps({"type": "audio.continue"}))
    else:
        if not prompt.strip() or len(prompt) > 2000:
            print("Use 1–2000 characters.")
            return
        await ws.send(json.dumps({"type": "chat", "text": prompt, "audio": True}))
    _, wav, _ = await receive_turn(ws)
    if wav:
        print("[Speaking]")
        await playback(wav)
        # Let residual speaker sound decay before reopening the microphone.
        await asyncio.sleep(PLAYBACK_GUARD_SECONDS)


async def listen_once(ws):
    """Close the microphone on silence, termination, disconnect or cancellation."""
    import sounddevice as sd
    try:
        import webrtcvad
    except ImportError as exc:
        raise ValueError("Install the updated requirements-audio-client.txt for listening mode.") from exc

    stop = threading.Event()

    def capture():
        vad = webrtcvad.Vad(2)
        with sd.RawInputStream(samplerate=RATE, channels=1, dtype="int16",
                               blocksize=RATE * 30 // 1000) as stream:
            def read_frame(samples):
                data, overflow = stream.read(samples)
                if overflow:
                    raise ValueError("Microphone overflow; please try again.")
                return bytes(data)
            return capture_utterance(read_frame, vad.is_speech, stop, rate=RATE,
                                     on_speech=lambda: print("[Speech detected]", flush=True))

    task = asyncio.create_task(asyncio.to_thread(capture))
    closed = asyncio.create_task(ws.wait_closed())
    try:
        done, _ = await asyncio.wait((task, closed), return_when=asyncio.FIRST_COMPLETED)
        if closed in done:
            raise ConnectionError("Gateway disconnected during listening; recording discarded.")
        return task.result()
    finally:
        stop.set()
        closed.cancel()
        # A to_thread worker cannot be stopped by cancelling its future.
        # Wait for its cooperative exit so the input stream is closed.
        await asyncio.gather(closed, return_exceptions=True)
        await asyncio.gather(asyncio.shield(task), return_exceptions=True)


def stop_phrase(text):
    return re.fullmatch(r"(?:ripley[ ,]+)?stop listening[.!?]*", text.strip(), re.I) is not None


async def continuous_conversation(ws):
    """An explicit listening session, never simultaneous capture/playback."""
    print("Continuous mode. Say 'stop listening', or wait 30 seconds, to return to the menu.")
    print("Ctrl+C exits the client. Only speak when listening is displayed.")
    while True:
        print("[Listening — microphone active]", flush=True)
        try:
            result = await listen_once(ws)
        except (ValueError, ImportError) as exc:
            print(f"[Listening stopped: {exc}]")
            return
        if result.reason == "timeout":
            print("[Listening timed out — microphone off]")
            return
        if result.reason == "too_long":
            print("[Recording exceeded 15 seconds; discarded. Try again.]")
            continue
        if result.reason != "speech":
            return
        print("[Microphone off — transcribing]")
        draft, confirmation = await transcribe(ws, result.wav)
        del result
        if not draft:
            print("No speech recognised.")
            continue
        if stop_phrase(draft):
            await ws.send(json.dumps({"type": "audio.discard"}))
            await receive_turn(ws)
            print("[Listening stopped — microphone off]")
            return
        if confirmation:
            # The microphone stays closed during human confirmation.
            prompt = await confirm(draft)
            if prompt is None:
                # Invalidate the single-use draft, even though the
                # next transcription would also replace it.
                await ws.send(json.dumps({"type": "audio.discard"}))
                await receive_turn(ws)
                continue
            await reply(ws, prompt)
        else:
            print(f"You: {draft}")
            await reply(ws)


async def run(url, key):
    async with connect(url, additional_headers={"Authorization": f"Bearer {key}",
                       "X-Ripley-Client": "voice-console", "X-Ripley-Audio": "wav-v1",
                       "X-Ripley-Audio-Mode": "continuous-v1"},
                       max_size=1_048_576, proxy=None, open_timeout=10) as ws:
        hello = json.loads(await ws.recv())
        if hello.get("state") != "idle":
            raise ValueError("Unexpected gateway handshake.")
        capabilities = json.loads(await ws.recv())
        if capabilities.get("type") != "audio.capabilities" or not capabilities.get("enabled"):
            raise ValueError("Gateway audio is disabled. Configure RIPLEY_PIPER_VOICE.")
        while True:
            choice = (await asyncio.to_thread(input, "\nEnter to record, /listen continuous, /text to type, /quit: ")).strip()
            if choice == "/quit":
                return
            if choice == "/listen":
                if capabilities.get("continuous") is not True:
                    print("Continuous mode requires the updated gateway.")
                    continue
                await continuous_conversation(ws)
                continue
            if choice == "/text":
                prompt = await asyncio.to_thread(input, "You: ")
            elif not choice:
                wav = await record()
                draft, _ = await transcribe(ws, wav)
                del wav
                if not draft:
                    print("No speech recognised.")
                    continue
                prompt = await confirm(draft)
                if prompt is None:
                    if capabilities.get("continuous") is True:
                        await ws.send(json.dumps({"type": "audio.discard"}))
                        await receive_turn(ws)
                    continue
            else:
                continue
            await reply(ws, prompt)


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
