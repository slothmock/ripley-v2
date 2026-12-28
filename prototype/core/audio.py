"""Bounded, opt-in speech adapters. No audio files are retained."""
import asyncio
import base64
import binascii
import io
import os
import wave
from pathlib import Path

MAX_SECONDS = 15
INPUT_RATES = (16000, 48000)
MAX_INPUT = 48_000 * 2 * MAX_SECONDS + 4096
MAX_OUTPUT = 8 * 1024 * 1024
MAX_TEXT = 4000
CHUNK_BYTES = 24 * 1024


def validate_wav(data, *, input_audio=True):
    limit = MAX_INPUT if input_audio else MAX_OUTPUT
    if not isinstance(data, bytes) or len(data) > limit:
        raise ValueError("Audio exceeds the size limit.")
    try:
        with wave.open(io.BytesIO(data), "rb") as wav:
            rate, frames = wav.getframerate(), wav.getnframes()
            if (wav.getnchannels() != 1 or wav.getsampwidth() != 2
                    or rate not in (INPUT_RATES if input_audio else range(8000, 48001))
                    or not frames or (input_audio and frames > rate * MAX_SECONDS)):
                raise ValueError("Expected mono 16-bit PCM WAV within the audio limits.")
            pcm = wav.readframes(frames)
            if len(pcm) != frames * 2:
                raise ValueError("Incomplete WAV audio.")
    except (wave.Error, EOFError, OverflowError, ValueError) as exc:
        raise ValueError("Invalid or unsupported PCM WAV.") from exc
    return rate, pcm


def decode_input(encoded):
    if not isinstance(encoded, str) or len(encoded) > (MAX_INPUT + 2) // 3 * 4:
        raise ValueError("Missing or oversized audio payload.")
    try:
        data = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError("Invalid base64 audio.") from exc
    validate_wav(data)
    return data


def make_wav(pcm, rate):
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(rate)
        wav.writeframes(pcm)
    return buffer.getvalue()


class LocalSpeech:
    """Load models on first use. CPU inference does not consume Ollama VRAM."""
    def __init__(self, model, voice):
        self.model_name = model
        self.voice_path = voice
        self._whisper = None
        self._voice = None

    def transcribe(self, wav):
        from faster_whisper import WhisperModel
        if self._whisper is None:
            self._whisper = WhisperModel(self.model_name, device="cpu", compute_type="int8",
                                         cpu_threads=4)
        segments, _ = self._whisper.transcribe(io.BytesIO(wav), language="en",
                                               vad_filter=True, condition_on_previous_text=False,
                                               beam_size=3)
        return " ".join(s.text.strip() for s in segments).strip()

    def synthesize(self, text):
        # Piper renamed its module; retain compatibility with older 1.x releases.
        try:
            from piper_tts import PiperVoice
        except ModuleNotFoundError as exc:
            if exc.name != "piper_tts":
                raise
            from piper import PiperVoice
        if self._voice is None:
            self._voice = PiperVoice.load(str(self.voice_path))
        output = io.BytesIO()
        with wave.open(output, "wb") as wav:
            self._voice.synthesize_wav(text, wav)
        return output.getvalue()


class SpeechService:
    """Serialize CPU model access, including if a client disconnects mid-job."""
    def __init__(self, backend):
        self.backend = backend
        self.lock = asyncio.Lock()

    async def _run(self, fn, argument):
        async with self.lock:
            job = asyncio.create_task(asyncio.to_thread(fn, argument))
            try:
                return await asyncio.shield(job)
            except asyncio.CancelledError:
                # A thread cannot be cancelled. Do not release its model lock early.
                await asyncio.gather(job, return_exceptions=True)
                raise

    async def transcribe(self, wav):
        text = await self._run(self.backend.transcribe, wav)
        if not isinstance(text, str) or len(text) > 2000:
            raise ValueError("Invalid or oversized transcription.")
        return text.strip()

    async def synthesize(self, text):
        if not text.strip() or len(text) > MAX_TEXT:
            raise ValueError("Reply is empty or too long for speech.")
        data = await self._run(self.backend.synthesize, text)
        validate_wav(data, input_audio=False)
        return data


def configured_speech():
    voice = os.getenv("RIPLEY_PIPER_VOICE", "").strip()
    if not voice:
        return None
    path = Path(voice).expanduser().resolve()
    if not path.is_file() or not Path(str(path) + ".json").is_file():
        raise RuntimeError("RIPLEY_PIPER_VOICE must point to an ONNX voice with its .onnx.json file.")
    return LocalSpeech(os.getenv("RIPLEY_WHISPER_MODEL", "base.en"), path)


async def send_audio(websocket, wav, *, send=None, segment=None):
    """Send one WAV; older clients retain their exact event schema."""
    send = send if send is not None else websocket.send_json
    metadata = {} if segment is None else {"segment": segment}
    await send({"type": "audio.start", "format": "wav", "bytes": len(wav), **metadata})
    for offset in range(0, len(wav), CHUNK_BYTES):
        await send({"type": "audio.chunk", "data": base64.b64encode(
            wav[offset:offset + CHUNK_BYTES]).decode("ascii"), **metadata})
    await send({"type": "audio.done", **metadata})
