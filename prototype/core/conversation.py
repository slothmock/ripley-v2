"""Bounded model context backed by the actual transcript, never invented summaries."""

import asyncio
import sqlite3
from collections.abc import AsyncIterator
from contextlib import aclosing

import httpx

from core.brain import Brain
from core.history import History, MemoryHistory, Turn
from core.personality import load_personality

# Deliberately conservative estimate, not a model-specific tokenizer.
# Count each UTF-8 byte as one unit, plus message/template overhead.
INPUT_BUDGET = 6400
TEMPLATE_RESERVE = 256
MESSAGE_RESERVE = 32
MAX_RECENT_TURNS = 24


class ContextBudgetError(ValueError):
    """The personality and current prompt alone exceed the safe input budget."""


def message_cost(content: str) -> int:
    return len(content.encode("utf-8")) + MESSAGE_RESERVE


def build_context(personality: str, turns: list[Turn], prompt: str,
                  budget: int = INPUT_BUDGET) -> list[dict[str, str]]:
    remaining = budget - TEMPLATE_RESERVE - message_cost(personality) - message_cost(prompt)
    if remaining < 0:
        raise ContextBudgetError("Message is too large for the context budget. Try a shorter message.")

    # Keep a contiguous recent suffix of complete pairs. Never split a turn,
    # invent a summary, or silently truncate the user's current message.
    selected = []
    for user, assistant in reversed(turns):
        cost = message_cost(user) + message_cost(assistant)
        if cost > remaining:
            break
        selected.append((user, assistant))
        remaining -= cost

    messages = [{"role": "system", "content": personality}]
    for user, assistant in reversed(selected):
        messages.extend((
            {"role": "user", "content": user},
            {"role": "assistant", "content": assistant},
        ))
    messages.append({"role": "user", "content": prompt})
    return messages


class Conversation:
    """Serialize turns and resets across all clients of this companion."""

    def __init__(self, brain: Brain | None = None, *, history: History | None = None):
        self.brain = brain if brain is not None else Brain()
        self.history = history if history is not None else MemoryHistory()
        self._lock = asyncio.Lock()

    async def reset(self) -> None:
        """Delete the current transcript; keep the personality."""
        async with self._lock:
            self.history.clear()

    async def reply(self, prompt: str) -> AsyncIterator[str]:
        """Stream a response, persist its completed pair before acknowledging done."""
        prompt = prompt.strip()
        if not prompt:
            raise ValueError("Prompt cannot be empty")

        async with self._lock:
            pending = build_context(
                load_personality(), self.history.recent(MAX_RECENT_TURNS), prompt
            )
            chunks: list[str] = []
            async with aclosing(self.brain.stream(pending)) as stream:
                async for chunk in stream:
                    chunks.append(chunk)
                    yield chunk

            reply = "".join(chunks)
            if not reply.strip():
                raise RuntimeError("Ollama returned an empty response")
            self.history.append(prompt, reply)


async def main() -> None:
    conversation = Conversation()
    print("Ripley is online (temporary standalone session). Use /reset or /exit.")

    while True:
        try:
            prompt = input("\nYou: ").strip()
        except EOFError:
            break

        if not prompt:
            continue

        if prompt.lower() == "/exit":
            break

        if prompt.lower() == "/reset":
            await conversation.reset()
            print("Conversation reset.")
            continue

        print("Ripley: ", end="", flush=True)
        try:
            async for chunk in conversation.reply(prompt):
                print(chunk, end="", flush=True)
            print()
        except (httpx.HTTPError, RuntimeError, ValueError, sqlite3.Error) as exc:
            print(f"\n[Request failed: {exc}]")
            print("The incomplete turn was not saved.")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\nRipley disconnected.")
