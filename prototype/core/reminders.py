"""Durable, notification-only schedules and an explicitly acknowledged inbox."""

from contextlib import closing
from datetime import datetime, timedelta
import re
import secrets
import sqlite3
import time

from core.memory import validate_value

MAX_RECORDS = 200
WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")


def local_time(timestamp):
    return datetime.fromtimestamp(timestamp).astimezone().strftime("%Y-%m-%d %H:%M:%S %Z")


def local_timestamp(day, hhmm):
    """Use the host's rules for the target date, rejecting DST ambiguity."""
    hour, minute = map(int, hhmm.split(":"))
    naive = datetime.combine(day, datetime.min.time()).replace(hour=hour, minute=minute)
    options = {naive.replace(fold=fold).timestamp() for fold in (0, 1)}
    valid = {candidate for candidate in options if datetime.fromtimestamp(candidate) == naive}
    if len(valid) != 1:
        raise ValueError("That local time is ambiguous or skipped by a clock change.")
    return valid.pop()


def next_calendar(rule, after):
    cadence, hhmm = rule.split(" ", 1)
    day = datetime.fromtimestamp(after).date()
    for offset in range(15):
        candidate = day + timedelta(days=offset)
        if cadence != "daily" and candidate.weekday() != WEEKDAYS.index(cadence):
            continue
        try:
            stamp = local_timestamp(candidate, hhmm)
        except ValueError:
            # Skip ambiguous/nonexistent occurrences rather than guess.
            continue
        if stamp > after:
            return stamp
    raise ValueError("Couldn't find an unambiguous next occurrence.")


def parse_schedule(spec, now):
    spec = spec.strip().lower()
    match = re.fullmatch(r"(?:in|every) ([1-9][0-9]{0,5}) (second|minute|hour|day)s?", spec)
    if match:
        amount = int(match[1]) * {"second": 1, "minute": 60, "hour": 3600, "day": 86400}[match[2]]
        repeat = spec.startswith("every")
        if amount > 366 * 86400 or (repeat and amount < 60):
            raise ValueError("Use an interval up to 366 days; recurring intervals must be at least one minute.")
        return now + amount, f"interval {amount}" if repeat else ""
    match = re.fullmatch(r"(?:at )?(\d{4}-\d{2}-\d{2}) (\d{2}:\d{2})", spec)
    relative = re.fullmatch(r"(today|tomorrow) at (\d{2}:\d{2})", spec)
    if match or relative:
        try:
            day = (datetime.strptime(match[1], "%Y-%m-%d").date() if match else
                   datetime.fromtimestamp(now).date() + timedelta(days=relative[1] == "tomorrow"))
            stamp = local_timestamp(day, (match or relative)[2])
        except (ValueError, OverflowError, OSError) as exc:
            raise ValueError("Enter a valid, unambiguous local date and 24-hour time.") from exc
        if not now < stamp <= now + 366 * 86400:
            raise ValueError("Reminder must be in the future, at most 366 days away.")
        return stamp, ""
    match = re.fullmatch(r"every (day|monday|tuesday|wednesday|thursday|friday|saturday|sunday) at (\d{2}:\d{2})", spec)
    if match:
        try:
            datetime.strptime(match[2], "%H:%M")
        except ValueError as exc:
            raise ValueError("Enter a valid 24-hour time.") from exc
        rule = f"{'daily' if match[1] == 'day' else match[1]} {match[2]}"
        return next_calendar(rule, now), rule
    raise ValueError("Use in 5 minutes, tomorrow at 09:00, at YYYY-MM-DD HH:MM, every 2 hours, or every monday at 09:00.")


class ReminderStore:
    def __init__(self, path, *, clock=time.time):
        self.path, self.clock = path, clock
        with closing(self.connect()) as db, db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS reminder_tasks (
                    id TEXT PRIMARY KEY, message TEXT NOT NULL, due REAL NOT NULL, rule TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS reminder_inbox (
                    id TEXT PRIMARY KEY, task_id TEXT NOT NULL UNIQUE, message TEXT NOT NULL,
                    due REAL NOT NULL, occurrences INTEGER NOT NULL
                );
            """)

    def connect(self):
        db = sqlite3.connect(self.path, timeout=5)
        db.row_factory = sqlite3.Row
        return db

    @staticmethod
    def payload(row):
        data = dict(row)
        data["due"] = local_time(data["due"])
        return data

    def create(self, spec, message):
        if not isinstance(spec, str):
            raise ValueError("Schedule must be text.")
        message = validate_value(message)
        due, rule = parse_schedule(spec, self.clock())
        id = secrets.token_hex(6)
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            count = db.execute("SELECT (SELECT count(*) FROM reminder_tasks) + (SELECT count(*) FROM reminder_inbox)").fetchone()[0]
            if count >= MAX_RECORDS:
                raise ValueError("Reminder storage is full. Cancel tasks or acknowledge notifications.")
            db.execute("INSERT INTO reminder_tasks VALUES (?, ?, ?, ?)", (id, message, due, rule))
        return self.payload({"id": id, "message": message, "due": due, "rule": rule})

    def tick(self):
        """Atomically materialize due occurrences, coalescing unread repeats."""
        now = self.clock()
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            for task in db.execute("SELECT * FROM reminder_tasks WHERE due <= ? ORDER BY due", (now,)).fetchall():
                due, rule = task["due"], task["rule"]
                count = 1
                if rule.startswith("interval "):
                    interval = int(rule.split()[1])
                    count = int((now - due) // interval) + 1
                    next_due = due + count * interval
                elif rule:
                    next_due = next_calendar(rule, due)
                    # Bound catch-up work after long outages; missed occurrences
                    # are represented by a single notification.
                    while next_due <= now and count < 400:
                        count += 1
                        next_due = next_calendar(rule, next_due)
                    if next_due <= now:
                        next_due = next_calendar(rule, now)
                db.execute("""INSERT INTO reminder_inbox VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(task_id) DO UPDATE SET occurrences = occurrences + excluded.occurrences""",
                    (secrets.token_hex(6), task["id"], task["message"], due, count))
                if rule:
                    db.execute("UPDATE reminder_tasks SET due=? WHERE id=?", (next_due, task["id"]))
                else:
                    db.execute("DELETE FROM reminder_tasks WHERE id=?", (task["id"],))

    def tasks(self):
        with closing(self.connect()) as db:
            return [self.payload(row) for row in db.execute("SELECT * FROM reminder_tasks ORDER BY due")]

    def inbox(self):
        with closing(self.connect()) as db:
            return [self.payload(row) for row in db.execute("SELECT * FROM reminder_inbox ORDER BY due")]

    def cancel(self, id):
        return self._remove("reminder_tasks", id)

    def acknowledge(self, id):
        return self._remove("reminder_inbox", id)

    def _remove(self, table, id):
        if not isinstance(id, str) or not re.fullmatch(r"[0-9a-f]{12}", id):
            raise ValueError("Invalid reminder ID.")
        with closing(self.connect()) as db, db:
            return db.execute(f"DELETE FROM {table} WHERE id=?", (id,)).rowcount == 1
