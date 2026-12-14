"""Codex hook: tells running recorders which session and turn a submitted prompt belongs to.

Codex runs this when a session starts and when a prompt is submitted. A hook cannot see the typing itself (Codex has
no event for it), so bin/codex-typing records that and this file links it to the answer. It never blocks a prompt.
"""
import json
import os
import sys
import time
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from typing_recorder import store  # noqa: E402


def main():
    event = json.load(sys.stdin)
    if event.get("agent_id"):  # a subagent: no one typed this
        return
    # Every live recorder gets a copy and keeps only the prompts typed in its own window. The environment cannot say
    # which window this is: hooks may run in a Codex background process shared by several.
    live = store.live_dirs()
    if event["hook_event_name"] == "SessionStart":
        if store.read_config().get("enabled") and not live:
            print(json.dumps({"systemMessage": "Typing recorder: not recording. Start Codex with codex-typing."}))
        elif store.read_config().get("enabled"):
            where = "" if os.environ.get(store.ENV_RUN) else " in windows started with codex-typing"
            print(json.dumps({"systemMessage": f"● Typing recorder is on{where}. To stop: codex-typing rec off"}))
        return
    event["hook_time"] = time.time()
    for d in live:
        tmp = d / f".{uuid.uuid4().hex}"
        with open(os.open(tmp, os.O_WRONLY | os.O_CREAT, 0o600), "w", encoding="utf-8") as f:
            json.dump(event, f)
        tmp.rename(d / f"{time.time_ns()}_{uuid.uuid4().hex[:6]}.json")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:  # recording must never get in the way of the prompt
        print(f"typing recorder hook: {e}", file=sys.stderr)
