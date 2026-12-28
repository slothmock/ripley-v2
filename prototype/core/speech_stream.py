"""Bounded, ordered sentence synthesis concurrent with model text generation."""
import asyncio
import logging
import re

from core.audio import MAX_OUTPUT, MAX_TEXT, send_audio

MAX_SEGMENTS = 48
MAX_SEGMENT_TEXT = 320
MAX_SEGMENT_BYTES = 2 * 1024 * 1024
QUEUE_SIZE = 3
STREAM_VERSION = "sentence-v1"
logger = logging.getLogger(__name__)

# Keep a little lookahead for decimals, initials, abbreviations and closing
# quotes. This is a heuristic, not a linguistic sentence tokenizer.
_END = re.compile(r'[.!?]+["\'”’\)\]]*(?=\s)')
_ABBREVIATIONS = {"mr.", "mrs.", "ms.", "dr.", "prof.", "sr.", "jr.", "st.",
                  "vs.", "etc.", "e.g.", "i.e.", "a.m.", "p.m."}


class SentenceBuffer:
    def __init__(self):
        self.pending = ""

    def feed(self, text):
        self.pending += text
        return self._drain()

    def finish(self):
        pieces = self._drain()
        if self.pending.strip():
            pieces.append(self.pending.strip())
        self.pending = ""
        return pieces

    def _drain(self):
        pieces = []
        while self.pending.strip():
            boundary = None
            for match in _END.finditer(self.pending):
                prefix = self.pending[:match.end()].rstrip('"\'”’)]')
                last = prefix.split()[-1].lower()
                if last in _ABBREVIATIONS or re.fullmatch(r"[a-z]\.", last):
                    continue
                if match.end() <= MAX_SEGMENT_TEXT:
                    boundary = match.end()
                    break
            if boundary is None and len(self.pending) >= MAX_SEGMENT_TEXT:
                # For long sentences or code, prefer a word boundary but
                # always make progress on pathological unbroken strings.
                boundary = self.pending.rfind(" ", 0, MAX_SEGMENT_TEXT + 1)
                if boundary <= 0:
                    boundary = MAX_SEGMENT_TEXT
            if boundary is None:
                break
            part = self.pending[:boundary].strip()
            self.pending = self.pending[boundary:].lstrip()
            if part:
                pieces.append(part)
        # Whitespace alone must not accumulate.
        if not self.pending.strip():
            self.pending = ""
        return pieces


class SentenceSpeech:
    """One worker synthesizes in order; the producer has a bounded text queue."""
    def __init__(self, speech, send):
        self.speech = speech
        self.send = send
        self.buffer = SentenceBuffer()
        self.queue = asyncio.Queue(QUEUE_SIZE)
        self.worker = None
        self.cancel_requested = False
        self.failed = False
        self.aborted = False
        self.limit_hit = False
        self.text_count = 0
        self.queued = 0
        self.sent = 0
        self.bytes = 0

    async def start(self):
        await self.send({"type": "audio.stream.start", "format": "wav"})
        self.worker = asyncio.create_task(self._work())

    async def _offer(self, item):
        if self.worker.done():
            self.worker.result()
            raise RuntimeError("Speech worker stopped early.")
        put = asyncio.create_task(self.queue.put(item))
        try:
            done, _ = await asyncio.wait((put, self.worker), return_when=asyncio.FIRST_COMPLETED)
            if self.worker in done and not put.done():
                self.worker.result()
                raise RuntimeError("Speech worker stopped early.")
            await put
        finally:
            if not put.done():
                put.cancel()
                await asyncio.gather(put, return_exceptions=True)

    async def _piece(self, part):
        if self.failed or self.limit_hit:
            return
        if self.queued >= MAX_SEGMENTS:
            self.limit_hit = True
            return
        self.queued += 1
        await self._offer(part)

    async def feed(self, text):
        if self.failed or self.limit_hit:
            return
        remaining = MAX_TEXT - self.text_count
        # Never speak a truncated word or claim that the entire long reply
        # was spoken. The text path remains intact.
        if len(text) > remaining:
            self.limit_hit = True
            self.buffer.pending = ""
            return
        self.text_count += len(text)
        for part in self.buffer.feed(text):
            await self._piece(part)

    async def _abort(self, message):
        if not self.aborted:
            await self.send({"type": "audio.error", "message": message})
            await self.send({"type": "audio.stream.abort"})
            self.aborted = True

    async def _work(self):
        while True:
            part = await self.queue.get()
            if part is None:
                return
            if self.failed:
                continue
            try:
                wav = await self.speech.synthesize(part)
                if len(wav) > MAX_SEGMENT_BYTES or self.bytes + len(wav) > MAX_OUTPUT:
                    raise ValueError("Speech output exceeds the streaming size limit.")
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.warning("Sentence speech synthesis failed or exceeded audio limits")
                self.failed = True
                await self._abort("Speech synthesis interrupted; the text reply is still available.")
                continue
            # Network errors propagate; never retry partially delivered audio.
            await send_audio(None, wav, send=self.send, segment=self.sent)
            self.sent += 1
            self.bytes += len(wav)

    async def finish(self, success):
        if not success:
            # Signal cancellation before waiting for a CPU synthesis thread to
            # finish. A cancelled worker will not emit another segment.
            self._cancel_worker()
            try:
                await self._abort("Reply interrupted; remaining speech discarded.")
            finally:
                await self.close()
            return
        if not self.failed and not self.limit_hit:
            for part in self.buffer.finish():
                await self._piece(part)
        await self._offer(None)
        await self.worker
        if self.failed:
            return
        if self.limit_hit:
            await self.send({"type": "audio.error", "message": "Reply exceeded the speech limit; remaining text was not spoken."})
        await self.send({"type": "audio.stream.done", "segments": self.sent})

    def _cancel_worker(self):
        if self.worker is not None and not self.worker.done() and not self.cancel_requested:
            self.cancel_requested = True
            self.worker.cancel()

    async def close(self):
        self._cancel_worker()
        if self.worker is not None:
            await asyncio.gather(asyncio.shield(self.worker), return_exceptions=True)
