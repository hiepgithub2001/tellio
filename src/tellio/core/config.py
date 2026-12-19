"""Project paths and JSON configuration."""

import os
from pathlib import Path

ROOT = Path(os.environ.get("TELLIO_ROOT", Path(__file__).resolve().parents[3])).resolve()
CONFIG = ROOT / "config"
QUEUE_DATABASE = ROOT / "state" / "tasks.sqlite3"


def load_config(name):
    """Config files may hold "_comment" keys for people; code ignores them."""
    from tellio.core.storage import load_json

    data = load_json(CONFIG / name)
    return {k: v for k, v in data.items() if not k.startswith("_")}
