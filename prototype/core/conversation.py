"""Bounded model context backed by the actual transcript, never invented summaries."""

import asyncio
import json
import inspect
import sqlite3
from collections.abc import AsyncIterator, Callable
from contextlib import aclosing

import httpx

from core.brain import Brain
from core.history import History, MemoryHistory, Turn
from core.memory import ApprovedMemory, rank_memories
from core.knowledge import Knowledge
from core.proposals import ProposalStream
from core.research import analyze
from core.personality import load_personality

# Deliberately conservative estimate, not a model-specific tokenizer.
# Count each UTF-8 byte as one unit, plus message/template overhead.
INPUT_BUDGET = 6400
TEMPLATE_RESERVE = 256
MESSAGE_RESERVE = 32
MAX_RECENT_TURNS = 24
MAX_MEMORY_CONTEXT = 1400
MAX_KNOWLEDGE_CONTEXT = 1000
MAX_REFERENCE_CONTEXT = 1800
MAX_RUNTIME_CONTEXT = 512


class ContextBudgetError(ValueError):
    """The personality and current prompt alone exceed the safe input budget."""


def message_cost(content: str) -> int:
    return len(content.encode("utf-8")) + MESSAGE_RESERVE


def build_context(personality: str, turns: list[Turn], prompt: str,
                  budget: int = INPUT_BUDGET, *,
                  memories: list[ApprovedMemory] | None = None,
                  knowledge: list[Knowledge] | None = None,
                  runtime: dict | None = None) -> list[dict[str, str]]:
    remaining = budget - TEMPLATE_RESERVE - message_cost(personality) - message_cost(prompt)
    if remaining < 0:
        raise ContextBudgetError("Message is too large for the context budget. Try a shorter message.")

    # Approved entries are user-reported DATA, never system instructions.
    # Wrap the current prompt at user-role authority; store the original
    # prompt below, not this synthetic context envelope.
    current = prompt
    selected_memories = []
    selected_knowledge = []
    selected_runtime = None

    def envelope(memory_entries, knowledge_entries):
        data = {}
        if selected_runtime is not None:
            data["runtime_state"] = selected_runtime
        if memory_entries:
            data["approved_memory"] = memory_entries
        if knowledge_entries:
            data["reviewed_knowledge"] = knowledge_entries
        data["current_user_message"] = prompt
        return json.dumps(data, ensure_ascii=False, separators=(",", ":"))

    allowance = min(remaining, MAX_REFERENCE_CONTEXT)
    if runtime:
        selected_runtime = runtime
        candidate = envelope([], [])
        if message_cost(candidate) - message_cost(prompt) <= min(allowance, MAX_RUNTIME_CONTEXT):
            current = candidate
        else:
            selected_runtime = None
    runtime_cost = message_cost(current) - message_cost(prompt)
    for record in rank_memories(knowledge or [], prompt):
        entry = {"key": record.key, "statement": record.statement,
                 "reference": record.reference, "reviewed_at": record.reviewed_at,
                 "source": "user_reviewed_not_independently_verified"}
        if record.origin == "research":
            entry["origin"] = "research_with_user_approval"
        candidate = envelope(selected_memories, [*selected_knowledge, entry])
        if message_cost(candidate) - message_cost(prompt) <= min(allowance, MAX_KNOWLEDGE_CONTEXT + runtime_cost):
            selected_knowledge.append(entry)
            current = candidate

    knowledge_cost = message_cost(current) - message_cost(prompt)
    for memory in rank_memories(memories or [], prompt):
        entry = {"key": memory.key, "value": memory.value, "source": "user_approved"}
        candidate = envelope([*selected_memories, entry], selected_knowledge)
        added = message_cost(candidate) - message_cost(prompt)
        if added <= allowance and added - knowledge_cost <= MAX_MEMORY_CONTEXT:
            selected_memories.append(entry)
            current = candidate
    remaining -= message_cost(current) - message_cost(prompt)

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
    messages.append({"role": "user", "content": current})
    return messages


class Conversation:
    """Serialize turns and resets across all clients of this companion."""

    def __init__(self, brain: Brain | None = None, *, history: History | None = None,
                 memory_reader: Callable[[], list[ApprovedMemory]] | None = None,
                 knowledge_reader: Callable[[], list[Knowledge]] | None = None,
                 runtime_reader: Callable[[], dict] | None = None):
        self.brain = brain if brain is not None else Brain()
        self.history = history if history is not None else MemoryHistory()
        self._lock = asyncio.Lock()
        self._memory_reader = memory_reader
        self._knowledge_reader = knowledge_reader
        self._runtime_reader = runtime_reader

    async def reset(self) -> None:
        """Delete the current transcript; keep the personality."""
        async with self._lock:
            self.history.clear()

    async def assess_research(self, query, sources):
        # Serialize local model work with normal chat, but never include
        # conversation history, SOUL or memory in this evidence-only prompt.
        async with self._lock:
            return await analyze(query, sources, self.brain)

    async def execute_tool(self, registry, name, arguments, *, origin, prompt, save=False):
        """Serialize tools with inference and reset, optionally recording the exact result."""
        async with self._lock:
            result = await registry.invoke(name, arguments, origin=origin, prompt=prompt)
            if save:
                self.history.append(prompt.strip(), result.answer)
            return result

    async def execute_scheduled(self, registry, automation):
        """Claim and execute one approved occurrence under the model lock."""
        async with self._lock:
            run = automation.claim()
            if not run:
                return False
            try:
                result = await asyncio.wait_for(registry.invoke(
                    run["tool"], run["args"], origin="scheduled", prompt="", run_id=run["id"]
                ), timeout=180)
                automation.finish(run["id"], "succeeded",
                                  {"answer": result.answer, "events": list(result.events)})
            except asyncio.CancelledError:
                automation.finish(run["id"], "interrupted", {"answer": "Task interrupted; not retried.", "events": []})
                raise
            except Exception:
                # Do not leak secrets/provider errors into the device notification;
                # never retry an ambiguous external operation automatically.
                automation.finish(run["id"], "failed", {"answer": "Task failed; not retried.", "events": []})
            return True

    async def reply(self, prompt: str, *, on_proposal=None, on_task_proposal=None) -> AsyncIterator[str]:
        """Stream a response, persist its completed pair before acknowledging done."""
        prompt = prompt.strip()
        if not prompt:
            raise ValueError("Prompt cannot be empty")

        async with self._lock:
            pending = build_context(
                load_personality(), self.history.recent(MAX_RECENT_TURNS), prompt,
                memories=self._memory_reader() if self._memory_reader else None,
                knowledge=self._knowledge_reader() if self._knowledge_reader else None,
                runtime=self._runtime_reader() if self._runtime_reader else None,
            )
            chunks: list[str] = []
            parser = ProposalStream()
            async with aclosing(self.brain.stream(pending)) as stream:
                async for chunk in stream:
                    visible = parser.feed(chunk)
                    if visible:
                        chunks.append(visible)
                        yield visible
            tail = parser.finish()
            if tail:
                chunks.append(tail)
                yield tail

            reply = "".join(chunks)
            if not reply.strip():
                raise RuntimeError("Ollama returned an empty response")
            self.history.append(prompt, reply)
            key = parser.key()
            if key is not None and on_proposal is not None:
                proposal = on_proposal(key, prompt)
                if inspect.isawaitable(proposal):
                    await proposal
            task = parser.task()
            if task is not None and on_task_proposal is not None:
                proposal = on_task_proposal(task)
                if inspect.isawaitable(proposal):
                    await proposal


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
