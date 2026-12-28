from pathlib import Path

SOUL_PATH = Path(__file__).resolve().parents[1] / "SOUL.md"


def load_personality() -> str:
    personality = SOUL_PATH.read_text(encoding="utf-8-sig").strip()
    if not personality:
        raise ValueError("SOUL.md is empty")
    return personality
