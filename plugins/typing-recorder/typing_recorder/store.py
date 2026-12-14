"""Files on disk: settings, saved records and the folders through which hooks reach a running recorder."""
import json
import os
import shutil
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

ENV_RUN = "CODEX_TYPING_RUN"
CODEX_HOME = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
DIR = Path(os.environ.get("TYPING_RECORDER_DIR") or CODEX_HOME / "typing-recorder")
CONFIG = DIR / "config.json"
RECORDS = DIR / "records"
LIVE = DIR / "live"


def iso(t):
    return datetime.fromtimestamp(t, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def stamp():
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")


def _private(path, text, mode="w"):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    flags = os.O_WRONLY | os.O_CREAT | (os.O_APPEND if mode == "a" else os.O_EXCL if mode == "x" else os.O_TRUNC)
    with open(os.open(path, flags, 0o600), mode if mode == "a" else "w", encoding="utf-8") as f:
        f.write(text)


def read_config():
    """enabled is missing until the person has answered the consent question."""
    fresh = {"participant": f"p_{uuid.uuid4().hex[:8]}", "tool_result_chars": 0}
    try:
        return {**fresh, **json.loads(CONFIG.read_text(encoding="utf-8"))}
    except FileNotFoundError:
        return fresh


def set_enabled(on):
    config = {**read_config(), "enabled": on, "decided_at": iso(time.time())}
    _private(CONFIG, json.dumps(config, indent=2) + "\n")
    return config


# ------------------------------------------------------------ records


def record_files():
    """Oldest first."""
    return sorted(RECORDS.glob("*.jsonl"))


def lines(path):
    return [x for x in path.read_text(encoding="utf-8").split("\n") if x]


def append(path, record):
    _private(path, json.dumps(record, ensure_ascii=False) + "\n", "a")


def rewrite(path, kept):
    if kept:
        _private(path, "\n".join(kept) + "\n")
    else:
        path.unlink()


def write_new(path, text):
    _private(path, text, "x")


# ------------------------------------------------------------ live recorders


def _alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def open_live():
    """A folder where hooks leave the prompts submitted while this process runs."""
    live_dirs()  # clears folders left by killed recorders, which may hold prompt text
    d = LIVE / f"{os.getpid()}_{uuid.uuid4().hex[:6]}"
    d.mkdir(parents=True, mode=0o700)
    return d


def live_dirs():
    alive = []
    for d in LIVE.glob("*_*"):
        if _alive(int(d.name.split("_")[0])):
            alive.append(d)
        else:
            shutil.rmtree(d, ignore_errors=True)
    return alive
