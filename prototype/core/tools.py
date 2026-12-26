"""Allowlisted companion tools with explicit origin and argument validation."""

import hashlib
import re
from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Awaitable, Callable

from core.memory import normalize_key, validate_value
from core.research import analyze, draft_payload


class ToolError(ValueError):
    """A tool request was refused or could not be completed."""


@dataclass(frozen=True)
class ToolResult:
    answer: str
    events: tuple[dict, ...] = ()
    # Research already renders its conversational answer in its report.
    report_only: bool = False


@dataclass(frozen=True)
class ToolSpec:
    name: str
    required: frozenset[str]
    origins: frozenset[str]
    handler: Callable[..., Awaitable[ToolResult]]


class ToolRegistry:
    """No arbitrary functions, protocol commands, or dynamic tool names."""

    def __init__(self, specs: list[ToolSpec], *, scheduled_authorizer=None):
        self._scheduled_authorizer = scheduled_authorizer
        self._specs = {spec.name: spec for spec in specs}
        if len(self._specs) != len(specs):
            raise ValueError("Duplicate tool name")

    @property
    def names(self):
        return frozenset(self._specs)

    async def invoke(self, name, arguments, *, origin, prompt, run_id=None):
        spec = self._specs.get(name) if isinstance(name, str) else None
        if spec is None:
            raise ToolError("Unknown tool.")
        if origin not in spec.origins:
            raise ToolError("This tool requires an explicit user request.")
        if (not isinstance(arguments, dict) or set(arguments) != spec.required
                or any(not isinstance(value, str) for value in arguments.values())):
            raise ToolError("Invalid tool arguments.")
        if origin == "scheduled":
            if (self._scheduled_authorizer is None or
                    not self._scheduled_authorizer(run_id, name, arguments) or prompt):
                raise ToolError("No valid permission for this scheduled invocation.")
        # The original user prompt comes from the authenticated gateway,
        # never from model-controlled arguments.
        return await spec.handler(arguments, prompt)


def build_registry(*, brain, memory, knowledge, proposals, research, search_provider,
                   now=lambda: datetime.now().astimezone(), reminders=None, automation=None, runtime=None):
    async def clock(args, prompt):
        current = now()
        if args["kind"] == "time":
            zone = current.strftime("%Z") or "local time"
            return ToolResult(f"It's {current.strftime('%H:%M')} ({zone}, UTC{current.strftime('%z')}).")
        if args["kind"] == "date":
            return ToolResult(f"Today is {current.strftime('%A, %d %B %Y')} (mainframe local date).")
        raise ToolError("Clock tool supports time or date only.")

    async def list_memory(args, prompt):
        records = memory.list()
        answer = ("I don't have any approved long-term memories yet." if not records else
                  "Here's what you've approved for me to remember:\n" +
                  "\n".join(f"- {item.key}: {item.value}" for item in records[:10]))
        if len(records) > 10:
            answer += f"\nShowing 10 of {len(records)} entries; use /memories for the full list."
        return ToolResult(answer)

    async def list_knowledge(args, prompt):
        records = knowledge.list()
        answer = ("There isn't any user-reviewed knowledge in my knowledge base yet." if not records else
                  "Here's the user-reviewed knowledge I have (not independently guaranteed):\n" +
                  "\n".join(f"- {item.key}: {item.statement} | Source reference: {item.reference}"
                            for item in records[:10]))
        if len(records) > 10:
            answer += f"\nShowing 10 of {len(records)} entries; use /knowledge for the full list."
        return ToolResult(answer)

    async def propose(args, prompt):
        value = validate_value(prompt)
        if "key" in args:
            key = normalize_key(args["key"])
        else:
            # A readable, stable key from literal text. The hash prevents
            # collisions without asking the model to invent a fact.
            slug = re.sub(r"[^a-z0-9]+", "_", value.lower()).strip("_")[:30].rstrip("_")
            digest = hashlib.sha256(value.encode()).hexdigest()[:8]
            key = normalize_key(f"note_{slug or 'memory'}_{digest}")
        if any(item.key == key for item in memory.list()):
            raise ToolError("That memory already exists; use /remember to explicitly replace it.")
        pending = proposals.add(key, value)
        if pending is None:
            raise ToolError("Couldn't create a memory proposal; check the proposal queue.")
        return ToolResult("I'll remember that if you approve the exact memory proposal.",
                          ({"type": "memory.proposal", "id": pending.id,
                            "key": pending.key, "value": pending.value},))

    async def search(args, prompt):
        try:
            query = validate_value(args["query"])
        except ValueError as exc:
            raise ToolError("Enter a public research query of 1–400 UTF-8 bytes.") from exc
        sources = await search_provider.search(query)
        assessment = await analyze(query, sources, brain)
        candidate = assessment.candidate
        draft = research.add(candidate) if candidate else None
        report = {
            "type": "research.result", "query": query, "answer": assessment.answer,
            "sources": [asdict(source) for source in sources],
            "draft": draft_payload(draft) if draft else None,
            "reason": None if draft else (
                "Pending research queue is full." if candidate else
                "No claim passed the source quotation and model review checks."
            ),
        }
        return ToolResult(assessment.answer, (report,), report_only=True)

    async def create_reminder(args, prompt):
        item = reminders.create(args["schedule"], args["message"])
        return ToolResult(f"Reminder set for {item['due']}: {item['message']} (ID {item['id']})."
                          + (" Repeats." if item["rule"] else ""))

    async def help_reminders(args, prompt):
        return ToolResult("I need an explicit schedule, for example: remind me in 5 minutes to check the oven, "
                          "or remind me every day at 09:00 to check my calendar. "
                          "You can also use /remind schedule | message. No reminder was created.")

    async def list_reminders(args, prompt):
        reminders.tick()
        items = reminders.tasks()
        answer = "No scheduled reminders." if not items else "Scheduled reminders:\n" + "\n".join(
            f"- {item['due']}: {item['message']} ({item['id']})" for item in items[:10])
        if len(items) > 10:
            answer += "\nUse /reminders for the full list."
        return ToolResult(answer)

    async def propose_task(args, prompt):
        item = automation.propose(args["tool"], args["argument"], args["schedule"],
                                  origin="model" if not prompt else "user")
        return ToolResult("A task proposal is ready for approval. It has not been scheduled.",
                          ({"type": "task.proposal", "item": item},))

    async def inspect_runtime(args, prompt):
        return ToolResult(runtime.describe(args["section"]))

    user = frozenset({"user_intent"})
    specs = [
        ToolSpec("clock", frozenset({"kind"}), frozenset({"user_intent", "scheduled"}), clock),
        ToolSpec("memory.list", frozenset(), user, list_memory),
        ToolSpec("knowledge.list", frozenset(), user, list_knowledge),
        ToolSpec("memory.propose", frozenset(), user, propose),
        ToolSpec("memory.suggest", frozenset({"key"}), frozenset({"model_proposal"}), propose),
        ToolSpec("research", frozenset({"query"}), frozenset({"user_intent", "explicit_command", "scheduled"}), search),
    ]
    if reminders is not None:
        specs.extend([
            ToolSpec("reminder.create", frozenset({"schedule", "message"}),
                     frozenset({"user_intent", "explicit_command"}), create_reminder),
            ToolSpec("reminder.list", frozenset(), user, list_reminders),
            ToolSpec("reminder.help", frozenset(), user, help_reminders),
        ])
    if automation is not None:
        specs.append(ToolSpec("task.propose", frozenset({"tool", "argument", "schedule"}),
                              frozenset({"user_intent", "explicit_command", "model_proposal"}), propose_task))
    if runtime is not None:
        specs.append(ToolSpec("runtime.inspect", frozenset({"section"}),
                              frozenset({"user_intent", "explicit_command"}), inspect_runtime))
    return ToolRegistry(specs, scheduled_authorizer=automation.authorized if automation else None)
