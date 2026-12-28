"""Read-only, bounded companion state; host measurements are never guessed."""

import csv
from contextlib import closing
from datetime import datetime
import io
import math
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import time

from core.reminders import local_time

SAMPLE_INTERVAL = 10
STALE_AFTER = 35
SECTIONS = ("status", "capabilities", "tasks", "notifications", "permissions", "metrics")


def numeric(value, *, minimum=0, maximum=None):
    try:
        value = float(value)
        if math.isfinite(value) and value >= minimum and (maximum is None or value <= maximum):
            return round(value, 1)
    except (ValueError, TypeError):
        pass
    return None


def gpu_rows(output):
    """Parse only the fixed read-only nvidia-smi query, not arbitrary commands."""
    result = []
    for row in csv.reader(io.StringIO(output)):
        if len(row) != 5:
            continue
        name, utilization, used, total, temperature = (column.strip() for column in row)
        result.append({"name": "".join(c for c in name if c.isprintable())[:100],
                       "utilization_percent": numeric(utilization, maximum=100),
                       "memory_used_mib": numeric(used), "memory_total_mib": numeric(total),
                       "temperature_c": numeric(temperature, minimum=-50, maximum=200)})
        if len(result) >= 8:
            break
    return result


class SystemSampler:
    """Run outside the event loop; no model-provided arguments, no shell."""

    def __init__(self):
        try:
            import psutil
        except ImportError:
            psutil = None
        self.psutil = psutil
        self.nvidia = shutil.which("nvidia-smi")
        if not self.nvidia and os.name == "nt":
            program_files = os.getenv("ProgramFiles", "")
            if program_files:
                candidate = Path(program_files) / "NVIDIA Corporation" / "NVSMI" / "nvidia-smi.exe"
                if candidate.is_file():
                    self.nvidia = str(candidate)

    def __call__(self):
        data = {"cpu_percent": None, "memory_used_mib": None, "memory_total_mib": None,
                "cpu_temperature_c": None, "gpus": None}
        if self.psutil is not None:
            try:
                data["cpu_percent"] = numeric(self.psutil.cpu_percent(interval=0.1), maximum=100)
                memory = self.psutil.virtual_memory()
                # Available memory is cross-platform; total minus available
                # measures physical memory not currently available.
                data["memory_used_mib"] = round((memory.total - memory.available) / 1048576)
                data["memory_total_mib"] = round(memory.total / 1048576)
            except (OSError, RuntimeError, AttributeError, self.psutil.Error):
                pass
            try:
                sensors = self.psutil.sensors_temperatures()
                readings = [numeric(entry.current, minimum=-50, maximum=200)
                            for label in ("coretemp", "k10temp", "cpu_thermal")
                            for entry in sensors.get(label, [])]
                valid = [value for value in readings if value is not None]
                if valid:
                    data["cpu_temperature_c"] = max(valid)
            except (OSError, RuntimeError, AttributeError, self.psutil.Error):
                pass
        if self.nvidia:
            try:
                output = subprocess.run(
                    [self.nvidia, "--query-gpu=name,utilization.gpu,memory.used,memory.total,temperature.gpu",
                     "--format=csv,noheader,nounits"],
                    capture_output=True, text=True, timeout=3, check=True, shell=False,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                data["gpus"] = gpu_rows(output.stdout) or None
            except (OSError, subprocess.SubprocessError, UnicodeError):
                pass
        return data


class RuntimeState:
    def __init__(self, path, *, brain, research_configured, now=lambda: datetime.now().astimezone(),
                 monotonic=time.monotonic, speech_configured=False):
        self.path, self.now, self.monotonic = path, now, monotonic
        self.started = monotonic()
        self.model = getattr(brain, "model", None)
        self.research_configured = research_configured
        self.sessions = {}
        self.speech_configured = speech_configured
        self.audio_sessions = set()
        self.workers = {"reminders": "starting", "automation": "starting"}
        self.tools = frozenset()
        self.measurements = None
        self.sample_at = None

    def connect(self, session, role, display, *, audio=False):
        role = role if role in ("pi-service", "standalone", "voice-console") else "unidentified"
        # This is a self-reported device hint, not hardware verification.
        display = display if display in ("enabled", "disabled") else "unknown"
        self.sessions[session] = (role, display, self.monotonic())
        if audio:
            self.audio_sessions.add(session)

    def disconnect(self, session):
        self.sessions.pop(session, None)
        self.audio_sessions.discard(session)

    def set_metrics(self, data):
        self.measurements = data
        self.sample_at = self.monotonic()

    def metrics(self):
        if self.sample_at is None:
            return None, None
        age = max(0, int(self.monotonic() - self.sample_at))
        return (self.measurements if age <= STALE_AFTER else None), age

    def database(self):
        """One read-only snapshot. No expire/tick, no mutation of permissions."""
        stamp = self.now().timestamp()
        try:
            with closing(sqlite3.connect(self.path, timeout=1)) as db:
                db.row_factory = sqlite3.Row
                db.execute("PRAGMA query_only=ON")
                db.execute("BEGIN")
                counts = {}
                for key, sql in (
                    ("reminders", "SELECT count(*) FROM reminder_tasks"),
                    ("unread", "SELECT count(*) FROM reminder_inbox"),
                    ("pending", "SELECT count(*) FROM automation_tasks WHERE status='pending' AND proposal_expires>?"),
                    ("approved", "SELECT count(*) FROM automation_tasks WHERE status='active' AND expires>?"),
                    ("running", "SELECT count(*) FROM automation_runs WHERE status IN ('running','executing')"),
                ):
                    counts[key] = db.execute(sql, (stamp,) if "?" in sql else ()).fetchone()[0]
                permissions = [dict(row) for row in db.execute("""SELECT id,tool,args,schedule,due,remaining,expires
                    FROM automation_tasks WHERE status='active' AND expires>? ORDER BY due LIMIT 20""", (stamp,))]
                runs = [dict(row) for row in db.execute("""SELECT id,tool,status,started FROM automation_runs
                    WHERE status IN ('running','executing') ORDER BY started LIMIT 20""")]
                return counts, permissions, runs
        except sqlite3.Error:
            return None, [], []

    def compact(self):
        """Only trusted scalar facts, no task text/IDs, keys, IPs or results."""
        counts, _, _ = self.database()
        metrics, age = self.metrics()
        info = {
            "gateway_uptime_s": int(self.monotonic() - self.started),
            "authenticated_sessions": len(self.sessions),
            "pi_sessions_reported": sum(role == "pi-service" for role, _, _ in self.sessions.values()),
            "research_configured": self.research_configured,
            "speech_configured": self.speech_configured,
            "audio_clients_reported": len(self.audio_sessions),
            "scheduler": dict(self.workers),
            "counts": counts,
        }
        if metrics is not None:
            info["metrics_age_s"] = age
            info["cpu_percent"] = metrics.get("cpu_percent")
            total = metrics.get("memory_total_mib")
            used = metrics.get("memory_used_mib")
            if total and used is not None:
                info["ram_percent"] = round(100 * used / total, 1)
            gpus = metrics.get("gpus")
            if gpus:
                info["gpu0_percent"] = gpus[0].get("utilization_percent")
                info["gpu0_temp_c"] = gpus[0].get("temperature_c")
        return info

    def describe(self, section):
        if section not in SECTIONS:
            raise ValueError("Use status, capabilities, tasks, notifications, permissions or metrics.")
        if section == "capabilities":
            lines = ["My configured capabilities (not a live provider health check):"]
            features = (
                ("clock", "Mainframe date and time"),
                ("memory.list", "Approved personal memory"),
                ("knowledge.list", "User-reviewed knowledge"),
                ("reminder.create", "Persistent reminders and notifications"),
                ("task.propose", "Scoped, explicitly approved scheduled clock/research tasks"),
                ("runtime.inspect", "Read-only runtime and mainframe metrics"),
            )
            lines.extend(f"- {label}" for tool, label in features if tool in self.tools)
            lines.append("- Public research: " + ("configured; provider availability unverified" if self.research_configured else "not configured"))
            lines.append("- Speech: " + ("configured for opt-in audio clients; model and physical hardware readiness unverified"
                                           if self.speech_configured else "not configured"))
            lines.append("- No camera or unrestricted shell capability.")
            return "\n".join(lines)
        if section == "metrics":
            metrics, age = self.metrics()
            if metrics is None:
                return "Mainframe metrics are unavailable or stale; I won't estimate them."
            def fmt(value, suffix=""):
                return "unavailable" if value is None else f"{value:g}{suffix}"
            lines = [f"Mainframe metrics sampled {age}s ago (whole machine, not just Ripley):",
                     f"- CPU: {fmt(metrics.get('cpu_percent'), '%')}; temperature: {fmt(metrics.get('cpu_temperature_c'), '°C')}",
                     f"- RAM: {fmt(metrics.get('memory_used_mib'), ' MiB')} / {fmt(metrics.get('memory_total_mib'), ' MiB')}"]
            if metrics.get("gpus"):
                for gpu in metrics["gpus"]:
                    lines.append(f"- {gpu['name']}: {fmt(gpu['utilization_percent'], '%')} utilization, "
                                 f"{fmt(gpu['memory_used_mib'], ' MiB')} / {fmt(gpu['memory_total_mib'], ' MiB')} VRAM, "
                                 f"{fmt(gpu['temperature_c'], '°C')}")
            else:
                lines.append("- NVIDIA GPU telemetry unavailable.")
            return "\n".join(lines)
        counts, permissions, runs = self.database()
        if section == "status":
            uptime = int(self.monotonic() - self.started)
            roles = [row for row in self.sessions.values() if row[0] == "pi-service"]
            lines = [f"Gateway has been running for {uptime // 3600}h {(uptime % 3600) // 60}m {uptime % 60}s.",
                     f"Authenticated connections: {len(self.sessions)}; reporting Pi device service: {len(roles)}.",
                     f"Configured model: {self.model or 'not reported'} (not a live readiness check).",
                     f"Scheduler: reminders {self.workers['reminders']}, automation {self.workers['automation']}."]
            for _, display, connected in roles:
                lines.append(f"Pi session connected for {int(self.monotonic() - connected)}s; display reported {display}.")
            lines.append("Pi session duration is not Pi boot uptime or a physical display check.")
            lines.append(f"Audio-capable clients reported: {len(self.audio_sessions)}; "
                         "this does not verify microphone, speaker or active listening.")
            if counts is not None:
                lines.append(f"Unread notifications: {counts['unread']}; scheduled tool runs in progress: {counts['running']}.")
            else:
                lines.append("Saved task and notification counts unavailable.")
            return "\n".join(lines)
        if counts is None:
            return "Saved task and notification state is unavailable; I can't determine the current counts."
        if section == "notifications":
            return f"I have {counts['unread']} unread notification(s). Use /notifications to inspect them."
        if section == "tasks":
            lines = [f"Scheduled reminders: {counts['reminders']}; approved task permissions: {counts['approved']}; pending approvals: {counts['pending']}."]
            lines.append(f"Scheduled tool runs in progress: {counts['running']}.")
            for run in runs:
                lines.append(f"- {run['tool']} ({run['status']}, run {run['id']}, started {local_time(run['started'])})")
            lines.append("Use /reminders, /tasks or /task-runs for full details.")
            return "\n".join(lines)
        import json
        lines = [f"Active scoped permissions: {counts['approved']}; pending proposals: {counts['pending']} (not authorized)."]
        for item in permissions:
            args = ", ".join(f"{key}={value}" for key, value in json.loads(item["args"]).items())
            lines.append(f"- {item['id']}: {item['tool']} ({args}); {item['schedule']}; "
                         f"{item['remaining']} attempts left; expires {local_time(item['expires'])}.")
        lines.append("No blanket authorization; /revoke-task ID stops future attempts.")
        return "\n".join(lines)
