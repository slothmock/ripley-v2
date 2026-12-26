"""Bounded, non-authoritative model suggestions; only a user can approve one."""

from dataclasses import dataclass
import json
import secrets
import time

from core.memory import normalize_key, validate_value

MARKER = "[[MEMORY_PROPOSAL]]"
TASK_MARKER = "[[TASK_PROPOSAL]]"
MARKERS = (MARKER, TASK_MARKER)
MAX_PROPOSAL_JSON = 1024


class ProposalStream:
    """Filter a single optional final marker from streamed assistant text."""

    def __init__(self):
        self.tail = ""
        self.payload = ""
        self.found = False
        self.marker = None
        self.invalid = False

    def feed(self, chunk):
        if self.found:
            self._capture(chunk)
            return ""
        text = self.tail + chunk
        self.tail = ""
        matches = [(text.find(marker), marker) for marker in MARKERS if marker in text]
        if matches:
            index, marker = min(matches)
            self.found = True
            self.marker = marker
            self._capture(text[index + len(marker):])
            return text[:index]
        # Retain a prefix of either marker across arbitrary chunk boundaries.
        for length in range(min(len(text), max(map(len, MARKERS)) - 1), 0, -1):
            if any(marker.startswith(text[-length:]) for marker in MARKERS):
                self.tail = text[-length:]
                return text[:-length]
        return text

    def _capture(self, text):
        if not self.invalid:
            if len(self.payload) + len(text) > (512 if self.marker == MARKER else MAX_PROPOSAL_JSON):
                self.invalid = True
                self.payload = ""
            else:
                self.payload += text

    def finish(self):
        return "" if self.found else self.tail

    def key(self):
        if self.marker != MARKER or self.invalid:
            return None
        try:
            data = json.loads(self.payload)
            if not isinstance(data, dict) or set(data) != {"key"}:
                return None
            return normalize_key(data["key"])
        except (ValueError, TypeError):
            return None


    def task(self):
        if self.marker != TASK_MARKER or self.invalid:
            return None
        try:
            data = json.loads(self.payload)
            if (not isinstance(data, dict) or set(data) != {"tool", "argument", "schedule"}
                    or any(not isinstance(value, str) for value in data.values())):
                return None
            return data
        except (ValueError, TypeError):
            return None


@dataclass(frozen=True)
class Proposal:
    id: str
    key: str
    value: str
    expires_at: float


class PendingProposals:
    """Ephemeral pending requests, shared by authorized clients, never auto-saved."""

    def __init__(self, *, clock=time.monotonic, ttl=900, capacity=20):
        self.clock = clock
        self.ttl = ttl
        self.capacity = capacity
        self.pending: dict[str, Proposal] = {}

    def _prune(self):
        now = self.clock()
        self.pending = {key: item for key, item in self.pending.items() if item.expires_at > now}

    def add(self, key, prompt) -> Proposal | None:
        self._prune()
        try:
            key, value = normalize_key(key), validate_value(prompt)
        except ValueError:
            return None
        for item in self.pending.values():
            if item.key == key and item.value == value:
                return item
        if len(self.pending) >= self.capacity:
            return None
        id = secrets.token_hex(4)
        while id in self.pending:
            id = secrets.token_hex(4)
        item = Proposal(id, key, value, self.clock() + self.ttl)
        self.pending[id] = item
        return item

    def list(self):
        self._prune()
        return list(self.pending.values())

    def clear(self):
        self.pending.clear()

    def get(self, id):
        self._prune()
        if not isinstance(id, str) or id not in self.pending:
            raise ValueError("Unknown or expired proposal ID.")
        return self.pending[id]

    def reject(self, id):
        self.get(id)
        del self.pending[id]

    def approve(self, id, memory):
        item = self.get(id)
        # Cannot replace an existing value via a model proposal.
        record, _ = memory.remember(item.key, item.value, replace=False, origin="proposal")
        del self.pending[id]
        return record
