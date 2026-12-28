"""Persistent, exact-scope permissions and at-most-once scheduled tool attempts."""

from contextlib import closing
import json
import re
import secrets
import sqlite3
import time

from core.memory import validate_value
from core.reminders import parse_schedule, next_calendar, local_time, MAX_RECORDS

PROPOSAL_TTL = 900
GRANT_TTL = 30 * 86400
MAX_RUNS = 10
MAX_ACTIVE = 20
# No shell, memory, knowledge writes, scheduling, filesystem or arbitrary URLs.
ALLOWED = {"research": "query", "clock": "kind"}


def validate_scope(tool, argument, schedule, now):
    if not isinstance(tool, str) or tool not in ALLOWED:
        raise ValueError("Scheduled tools are restricted to research and clock.")
    argument = validate_value(argument)
    if tool == "clock" and argument not in ("time", "date"):
        raise ValueError("Clock argument must be time or date.")
    if not isinstance(schedule, str):
        raise ValueError("Schedule must be text.")
    schedule = validate_value(schedule).lower()
    due, rule = parse_schedule(schedule, now)
    if due >= now + GRANT_TTL:
        raise ValueError("First run must be before the 30-day permission expiry.")
    if rule.startswith("interval ") and int(rule.split()[1]) < 3600:
        raise ValueError("Autonomous tasks may repeat at most once per hour.")
    return {ALLOWED[tool]: argument}, schedule, due, rule


class AutomationStore:
    def __init__(self, path, *, clock=time.time):
        self.path, self.clock = path, clock
        with closing(self.connect()) as db, db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS automation_tasks (
                    id TEXT PRIMARY KEY, tool TEXT NOT NULL, args TEXT NOT NULL,
                    schedule TEXT NOT NULL, origin TEXT NOT NULL, status TEXT NOT NULL,
                    created REAL NOT NULL, proposal_expires REAL NOT NULL,
                    approved REAL, expires REAL, due REAL, rule TEXT,
                    remaining INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS automation_runs (
                    id TEXT PRIMARY KEY, task_id TEXT NOT NULL, tool TEXT NOT NULL,
                    args TEXT NOT NULL, due REAL NOT NULL, started REAL NOT NULL,
                    finished REAL, status TEXT NOT NULL, result TEXT
                );
            """)

    def connect(self):
        db = sqlite3.connect(self.path, timeout=5)
        db.row_factory = sqlite3.Row
        return db

    @staticmethod
    def task_payload(row):
        data = dict(row)
        data["args"] = json.loads(data["args"])
        for key in ("created", "proposal_expires", "approved", "expires", "due"):
            if data[key] is not None:
                data[key] = local_time(data[key])
        return data

    @staticmethod
    def run_payload(row):
        data = dict(row)
        data["args"] = json.loads(data["args"])
        if data["result"]:
            data["result"] = json.loads(data["result"])
        for key in ("due", "started", "finished"):
            if data[key] is not None:
                data[key] = local_time(data[key])
        return data

    def expire(self, db, now):
        db.execute("UPDATE automation_tasks SET status='expired' WHERE status='pending' AND proposal_expires<=?", (now,))
        db.execute("UPDATE automation_tasks SET status='expired' WHERE status='active' AND expires<=?", (now,))

    def propose(self, tool, argument, schedule, *, origin):
        if origin not in ("user", "model"):
            raise ValueError("Invalid proposal origin.")
        now = self.clock()
        args, schedule, _, rule = validate_scope(tool, argument, schedule, now)
        args = json.dumps(args, sort_keys=True)
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            self.expire(db, now)
            existing = db.execute("""SELECT * FROM automation_tasks
                WHERE status='pending' AND tool=? AND args=? AND schedule=?""",
                (tool, args, schedule)).fetchone()
            if existing:
                return self.task_payload(existing)
            if db.execute("SELECT count(*) FROM automation_tasks WHERE status IN ('pending','active')").fetchone()[0] >= MAX_ACTIVE:
                raise ValueError("Task permission queue is full. Reject or revoke existing tasks.")
            id = secrets.token_hex(6)
            db.execute("""INSERT INTO automation_tasks(id,tool,args,schedule,origin,status,created,proposal_expires,remaining)
                         VALUES (?,?,?,?,?,'pending',?,?,?)""",
                       (id, tool, args, schedule, origin, now, now + PROPOSAL_TTL, MAX_RUNS if rule else 1))
            return self.task_payload(db.execute("SELECT * FROM automation_tasks WHERE id=?", (id,)).fetchone())

    def approve(self, id):
        now = self.clock()
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            self.expire(db, now)
            row = self.lookup(db, id, "pending")
            args = json.loads(row["args"])
            _, _, due, rule = validate_scope(row["tool"], args[ALLOWED[row["tool"]]], row["schedule"], now)
            db.execute("""UPDATE automation_tasks SET status='active',approved=?,expires=?,due=?,rule=?,remaining=?
                         WHERE id=?""", (now, now + GRANT_TTL, due, rule, MAX_RUNS if rule else 1, id))
            return self.task_payload(db.execute("SELECT * FROM automation_tasks WHERE id=?", (id,)).fetchone())

    @staticmethod
    def lookup(db, id, status):
        if not isinstance(id, str) or not re.fullmatch(r"[0-9a-f]{12}", id):
            raise ValueError("Invalid task ID.")
        row = db.execute("SELECT * FROM automation_tasks WHERE id=? AND status=?", (id, status)).fetchone()
        if row is None:
            raise ValueError(f"No {status} task with that ID.")
        return row

    def change(self, id, *, reject=False):
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            self.expire(db, self.clock())
            self.lookup(db, id, "pending" if reject else "active")
            db.execute("UPDATE automation_tasks SET status=? WHERE id=?", ("rejected" if reject else "revoked", id))

    def tasks(self):
        with closing(self.connect()) as db, db:
            self.expire(db, self.clock())
            rows = db.execute("SELECT * FROM automation_tasks ORDER BY (status IN ('pending','active')) DESC, created DESC LIMIT 100").fetchall()
            return [self.task_payload(row) for row in rows]

    def runs(self, id=None):
        with closing(self.connect()) as db:
            if id is None:
                rows = db.execute("SELECT * FROM automation_runs ORDER BY started DESC LIMIT 10")
            else:
                if not isinstance(id, str) or not re.fullmatch(r"[0-9a-f]{12}", id):
                    raise ValueError("Invalid run ID.")
                rows = db.execute("SELECT * FROM automation_runs WHERE id=?", (id,))
            return [self.run_payload(row) for row in rows]

    def claim(self):
        """Consume one use, advance the schedule, and write a run before any I/O."""
        now = self.clock()
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            self.expire(db, now)
            # Keep the existing inbox bounded; leave due work queued if full.
            count = db.execute("SELECT (SELECT count(*) FROM reminder_tasks)+(SELECT count(*) FROM reminder_inbox)").fetchone()[0]
            if count >= MAX_RECORDS:
                return None
            row = db.execute("""SELECT * FROM automation_tasks WHERE status='active' AND remaining>0
                AND due<=? AND expires>? AND NOT EXISTS
                (SELECT 1 FROM automation_runs WHERE automation_runs.task_id=automation_tasks.id AND status IN ('running','executing'))
                ORDER BY due LIMIT 1""", (now, now)).fetchone()
            if row is None:
                return None
            rule, due = row["rule"], row["due"]
            next_due = None
            if rule.startswith("interval "):
                interval = int(rule.split()[1])
                next_due = due + (int((now - due) // interval) + 1) * interval
            elif rule:
                next_due = next_calendar(rule, now)
            # Keep status active during the last attempt so revocation still
            # works until it actually finishes; no further claim is possible.
            db.execute("UPDATE automation_tasks SET due=?,remaining=remaining-1 WHERE id=?", (next_due, row["id"]))
            id = secrets.token_hex(6)
            db.execute("""INSERT INTO automation_runs(id,task_id,tool,args,due,started,status)
                VALUES (?,?,?,?,?,?,'running')""", (id, row["id"], row["tool"], row["args"], due, now))
            return {"id": id, "tool": row["tool"], "args": json.loads(row["args"])}

    def authorized(self, run_id, tool, args):
        """Verify exact immutable scope and current approval immediately before invocation."""
        if not isinstance(run_id, str) or tool not in ALLOWED:
            return False
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("""SELECT r.tool,r.args,t.tool AS approved_tool,t.args AS approved_args
                FROM automation_runs r JOIN automation_tasks t ON r.task_id=t.id
                WHERE r.id=? AND r.status='running' AND t.status='active' AND t.expires>?""",
                             (run_id, self.clock())).fetchone()
            if not (row and row["tool"] == row["approved_tool"] == tool and
                    json.loads(row["args"]) == json.loads(row["approved_args"]) == args):
                return False
            # Consume the execution ticket once; even a repeated internal call
            # cannot reuse the same permission for a second provider request.
            db.execute("UPDATE automation_runs SET status='executing' WHERE id=?", (run_id,))
            return True

    def _finish(self, db, run_id, status, result):
        now = self.clock()
        row = db.execute("SELECT * FROM automation_runs WHERE id=? AND status IN ('running','executing')", (run_id,)).fetchone()
        if row is None:
            return
        db.execute("UPDATE automation_runs SET status=?,finished=?,result=? WHERE id=?",
                   (status, now, json.dumps(result, ensure_ascii=False), run_id))
        db.execute("""UPDATE automation_tasks SET status='completed' WHERE id=? AND status='active'
                   AND (remaining=0 OR due IS NULL OR due>=expires)""", (row["task_id"],))
        # The run ID is the inbox task_id. Outcome and notification commit
        # together; user can inspect the full report even after acknowledging it.
        preview = " ".join(str(result.get("answer", "")).split())
        preview = "".join(ch for ch in preview if ch.isprintable())
        preview = preview.encode("utf-8")[:220].decode("utf-8", errors="ignore")
        message = f"Scheduled {row['tool']} {status}: {preview} | /task-run {run_id}"
        db.execute("INSERT INTO reminder_inbox VALUES (?,?,?,?,1)",
                   (secrets.token_hex(6), run_id, message, now))

    def finish(self, run_id, status, result):
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            self._finish(db, run_id, status, result)

    def recover(self):
        """An interrupted process may already have used the provider. Never replay it."""
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            for row in db.execute("SELECT id FROM automation_runs WHERE status IN ('running','executing')").fetchall():
                self._finish(db, row["id"], "interrupted", {"answer": "Interrupted by mainframe shutdown; not retried.", "events": []})
