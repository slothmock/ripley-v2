"""Conservative, single-turn intent routing; no inferred external queries."""

import re
from dataclasses import dataclass


@dataclass(frozen=True)
class Intent:
    tool: str
    arguments: dict[str, str]


# Match entire utterances, not keywords embedded in discussion or quotations.
_PREFIX = r"(?:ripley,?\s+)?(?:(?:can|could|would|will) you\s+)?(?:please\s+)?"
_SUFFIX = r"(?:\s+please)?[?.!]*"
_CLOCK = {
    "time": r"(?:what(?:'s| is) the (?:current )?time|what time is it(?: now)?|tell me the (?:current )?time|give me the (?:current )?time|current time)",
    "date": r"(?:what(?:'s| is) (?:today's|the current|the) date|what date is it(?: today)?|what day is it(?: today)?|what day is today|tell me (?:today's|the current|the) date|current date)",
}
_READ = {
    "memory.list": r"(?:what do you remember (?:about me|about us)|(?:show|list|tell) me (?:your|my|the|all(?: your)?|approved) (?:approved )?memories|list (?:approved )?memories)",
    "knowledge.list": r"(?:(?:show|list) (?:me )?(?:your |the |all )?(?:reviewed |verified )?knowledge(?: base)?|what(?:'s| is) in (?:your|the) knowledge base)",
}
_RUNTIME = {
    "status": r"(?:how long have you been (?:online|running|connected)|how long has ripley been online|what(?:'s| is) your (?:runtime )?status|(?:show|tell) me your (?:runtime )?status|are you (?:online|connected)|runtime status)",
    "capabilities": r"(?:what are you capable of|what can you do|what tools (?:do you have|can you use)|(?:show|list) (?:me )?your capabilities)",
    "tasks": r"(?:what tasks are you working on|what are you (?:working on|doing right now)|what tasks (?:are running|do you have)|(?:show|list) (?:me )?(?:your |the )?running tasks)",
    "notifications": r"(?:have you got any (?:outstanding |unread )?notifications|do you have any (?:outstanding |unread )?notifications|how many (?:unread |outstanding )?notifications (?:do you have|are there))",
    "permissions": r"(?:what permissions (?:have i given you|do you have)|(?:show|list) (?:me )?(?:your |the )?(?:active |approved )?permissions)",
    "metrics": r"(?:how(?:'s| is) the mainframe performing|how(?:'s| is) the (?:mainframe|gpu|cpu|ram) (?:doing|performing)|how (?:is|are) your (?:gpu|cpu|ram|system resources)|(?:show|list) (?:me )?(?:the |your )?(?:mainframe|system|gpu|cpu|ram) (?:metrics|usage|stats|temperature)|mainframe metrics)",
}
_RESEARCH = re.compile(
    _PREFIX + r"(?:research\s+|look up\s+|find out\s+(?=(?:when|where|what|who|why|how|whether|if)\b)|search (?:the web|online|the internet) for\s+|"
    r"(?:check|verify) (?:online|on the web)\s+)(?P<query>.+)", re.I
)
_REMINDER = re.compile(
    _PREFIX + r"remind me (?P<schedule>(?:in|every) [1-9][0-9]{0,5} (?:seconds?|minutes?|hours?|days?)|"
    r"(?:today|tomorrow) at \d{2}:\d{2}|at \d{4}-\d{2}-\d{2} \d{2}:\d{2}|"
    r"every (?:day|monday|tuesday|wednesday|thursday|friday|saturday|sunday) at \d{2}:\d{2})"
    r" to (?P<message>.+)", re.I
)
_TASK_SCHEDULE = (r"(?:in|every) [1-9][0-9]{0,5} (?:seconds?|minutes?|hours?|days?)|"
                  r"(?:today|tomorrow) at \d{2}:\d{2}|at \d{4}-\d{2}-\d{2} \d{2}:\d{2}|"
                  r"every (?:day|monday|tuesday|wednesday|thursday|friday|saturday|sunday) at \d{2}:\d{2}")
_TASK = re.compile(_PREFIX + r"schedule research (?P<schedule>" + _TASK_SCHEDULE +
                   r") (?:on|about|for) (?P<query>.+)", re.I)
_REPEAT_RESEARCH = re.compile(_PREFIX + r"research (?P<query>.+?) (?P<schedule>" +
                              _TASK_SCHEDULE + r")[?.!]?", re.I)
_REMEMBER = re.compile(_PREFIX + r"remember (?:that\s+|this:\s*)(?P<note>.+)", re.I)


def route_intent(prompt: str) -> Intent | None:
    """Only route current, clear requests. No history, model output or source text."""
    text = prompt.strip()
    if not text or not text.isprintable() or text.startswith(("/", '"', "'")):
        return None
    # Mixed requests require normal conversation. Never split and execute
    # multiple actions or interpret quoted examples as tool instructions.
    if re.search(r"(?:;|\b(?:and then|then please|also please)\b)", text, re.I):
        return None
    for kind, pattern in _CLOCK.items():
        if re.fullmatch(_PREFIX + pattern + _SUFFIX, text, re.I):
            return Intent("clock", {"kind": kind})
    for section, pattern in _RUNTIME.items():
        if re.fullmatch(_PREFIX + pattern + _SUFFIX, text, re.I):
            return Intent("runtime.inspect", {"section": section})
    for name, pattern in _READ.items():
        if re.fullmatch(_PREFIX + pattern + _SUFFIX, text, re.I):
            return Intent(name, {})
    match = _REMINDER.fullmatch(text)
    if match:
        return Intent("reminder.create", {"schedule": match["schedule"], "message": match["message"]})
    if re.match(_PREFIX + r"remind me\b", text, re.I):
        return Intent("reminder.help", {})
    if re.fullmatch(_PREFIX + r"(?:show me|list|show) (?:my |the )?(?:scheduled tasks|reminders)" + _SUFFIX, text, re.I):
        return Intent("reminder.list", {})
    match = _REMEMBER.fullmatch(text)
    if match:
        # Preserve the original user utterance exactly; no model-written value.
        return Intent("memory.propose", {})
    match = _TASK.fullmatch(text) or _REPEAT_RESEARCH.fullmatch(text)
    if match:
        return Intent("task.propose", {"tool": "research", "argument": match["query"],
                                      "schedule": match["schedule"]})
    match = _RESEARCH.fullmatch(text)
    if match:
        query = match["query"].strip()
        # A requested schedule that doesn't match our exact grammar should
        # be handled in chat, not accidentally executed as a live lookup.
        if re.search(r"\b(?:every (?:[0-9]+|day|week|monday|tuesday|wednesday|thursday|friday|saturday|sunday)|each (?:day|week)|(?:daily|weekly|tomorrow|routinely|regularly)[?.!]*$)", query, re.I):
            return None
        # A request to research private conversation or credentials must be
        # clarified locally rather than forwarded to an outside provider.
        if re.search(r"\b(?:my|our|your)\s+(?:password|api key|device key|secret|private|memories|chat|conversation|address|phone number|account|personal|bank)\b", query, re.I):
            return None
        return Intent("research", {"query": query})
    return None
