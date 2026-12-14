"""Pairs each typed prompt with what the agent did, read from the session file Codex itself writes."""
import hashlib
import json
import queue
import re
import sys
import threading
import time
import uuid
from datetime import datetime

from . import store
from .text import clip, mask, mask_deep, mask_events, replay

SCHEMA = "typing_record_v1"  # shared with the Pi recorder
PREV_ANSWER_CHARS = 4000
TOOL_INPUT_CHARS = 2000  # per string inside a tool call's arguments
# How Codex starts the output of a command or script that failed
_FAILED = re.compile(r"Script failed|(?:(?!Output:).*\n){0,6}?Process exited with code (?!0\b)")


def _time(line):
    return datetime.fromisoformat(line["timestamp"].replace("Z", "+00:00")).timestamp()


def _text(content):
    if isinstance(content, str):
        return content
    parts = content if isinstance(content, list) else []
    return "\n".join(p["text"] for p in parts if isinstance(p, dict) and isinstance(p.get("text"), str))


class Session:
    """Follows one session file and splits it into answers, one per user message."""

    def __init__(self, path):
        self.path, self.offset, self.rest = path, 0, b""
        self.version = self.provider = None
        self.answers = []  # dicts, oldest first
        self.runs = []  # [turn id, start, end or None]
        self.model = self.effort = None
        self.total = None

    def poll(self):
        try:
            with open(self.path, "rb") as f:
                f.seek(self.offset)
                data = f.read()
        except FileNotFoundError:
            return
        self.offset += len(data)
        *lines, self.rest = (self.rest + data).split(b"\n")
        for line in lines:
            try:
                row = json.loads(line)
                self._line(row["type"], row["payload"], _time(row))
            except (ValueError, KeyError, TypeError, AttributeError):
                continue  # a line of a kind we do not know

    def _line(self, kind, p, t):
        if kind == "session_meta":
            self.version, self.provider = p.get("cli_version"), p.get("model_provider")
        elif kind == "turn_context":
            self.model, self.effort = p.get("model"), p.get("effort")
            if self.answers and self.answers[-1]["end"] is None:
                self.answers[-1].update(model=self.model, effort=self.effort)
        elif kind == "event_msg":
            self._event(p.get("type"), p, t)
        elif kind == "response_item":
            self._item(p, t)

    def _event(self, what, p, t):
        a = self.answers[-1] if self.answers and self.answers[-1]["end"] is None else None
        if what == "task_started":
            self.runs.append([p.get("turn_id"), t, None])
        elif what in ("task_complete", "turn_aborted"):
            if self.runs:
                self.runs[-1][2] = t
            if a:
                a["end"] = t
                a["status"] = "aborted" if what == "turn_aborted" else "error" if a["error"] and not a["round_text"] else "completed"
        elif what == "item_completed" and p["item"]["type"] == "UserMessage":
            content = p["item"].get("content") or []
            if a:  # sent while the agent worked: what follows answers this message
                a["end"], a["status"] = t, "interrupted"
            self.answers.append(
                {
                    "turn": p.get("turn_id"), "text": _text(content), "start": t, "end": None, "status": "incomplete",
                    "images": sum(c.get("type") != "text" for c in content), "steps": [], "calls": {}, "seen": set(),
                    "round": 1, "round_text": "", "error": None, "model": self.model, "effort": self.effort,
                    "usage": {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0},
                }
            )  # fmt: skip
        elif what == "item_completed" and p["item"]["type"] == "AgentMessage" and a:
            self._says(a, p["item"].get("id"), _text(p["item"].get("content")), p.get("started_at_ms", t * 1000) / 1000, t)
        elif what == "item_completed" and a and (p["item"].get("exit_code") or p["item"].get("status") == "failed"):
            # A command started from a script has an id of its own; it belongs to the call still open.
            still = [s for s in a["calls"].values() if "end" not in s]
            step = a["calls"].get(p["item"].get("id")) or (still[-1] if still else None)
            if step:
                step["failed"] = True
        elif what == "error" and a:
            a["error"] = p.get("message") or "unknown error"
        elif what == "token_count" and p.get("info"):
            total = p["info"].get("total_token_usage")
            if total != self.total and a:
                u = p["info"].get("last_token_usage") or {}
                a["usage"]["input"] += u.get("input_tokens", 0) - u.get("cached_input_tokens", 0)
                a["usage"]["output"] += u.get("output_tokens", 0)
                a["usage"]["cache_read"] += u.get("cached_input_tokens", 0)
                a["usage"]["cache_write"] += u.get("cache_write_input_tokens", 0)
                a["round"] += 1
                a["round_text"] = ""
            self.total = total

    def _says(self, a, key, text, start, end):
        if text and (key is None or key not in a["seen"]):
            a["seen"].add(key)
            a["round_text"] = text
            a["steps"].append({"kind": "text", "round": a["round"], "start": start, "end": end, "text": text})

    def _item(self, p, t):
        a = self.answers[-1] if self.answers and self.answers[-1]["end"] is None else None
        if not a:
            return
        what = p.get("type", "")
        if what == "message" and p.get("role") == "assistant":
            self._says(a, p.get("id"), _text(p.get("content")), t, t)
        elif what.endswith("_output"):
            step = a["calls"].get(p.get("call_id"))
            if step:
                out = p.get("output")
                step["end"], step["result"] = t, out if isinstance(out, str) else _text(out)
                step["failed"] = step.get("failed", False) or bool(_FAILED.match(step["result"]))
        elif what.endswith("_call"):
            args = next((p[k] for k in ("arguments", "input", "action") if p.get(k) is not None), None)
            if isinstance(args, str):
                try:
                    args = json.loads(args)
                except ValueError:
                    pass
            step = {"kind": "tool", "round": a["round"], "start": t, "name": p.get("name") or what[:-5], "input": args}
            a["steps"].append(step)
            a["calls"][p.get("call_id")] = step

    # ------------------------------------------------------------ what stood there at time t

    def running(self, t):
        return next((r[0] for r in self.runs if r[1] <= t and (r[2] is None or r[2] > t)), None)

    def before(self, t):
        """The last answer text finished before t, the end of the last run, and the number of earlier prompts."""
        text = next(
            (s["text"] for a in reversed(self.answers) for s in reversed(a["steps"]) if s["kind"] == "text" and s["end"] <= t), ""
        )
        end = max((r[2] for r in self.runs if r[2] and r[2] <= t), default=None)
        return text, end, sum(a["start"] <= t for a in self.answers)


class Pairing(threading.Thread):
    """Matches submissions from the composer with prompts reported by the hook, waits for the answer and saves."""

    def __init__(self, live, out, config, to_wall, cwd):
        super().__init__(daemon=True)
        self.live, self.out, self.config, self.to_wall, self.cwd = live, out, config, to_wall, cwd
        self.started = time.time()
        self.inbox = queue.SimpleQueue()
        self.submissions = []
        self.matched = []  # (submission, hook event, session)
        self.reports = []  # hook events not matched yet
        self.sessions = {}
        self.known = {}  # earlier prompts, for the composer
        self.hooks = self.saved = 0
        self.unsaved = None
        self.stopping = threading.Event()

    def stop(self):
        """Saves what is left. Codex has exited, so its session file is complete."""
        self.stopping.set()
        self.join(5)

    def run(self):
        while not self.stopping.wait(0.2):
            self._safely(False)
        self._safely(True)

    def _safely(self, last):
        try:
            self._step(last)
        except Exception as e:
            self.unsaved = f"{type(e).__name__}: {e}"

    def _step(self, last):
        while not self.inbox.empty():
            self.submissions.append(self.inbox.get())
        for path in sorted(self.live.glob("[0-9]*.json")):
            event = json.loads(path.read_text(encoding="utf-8"))
            path.unlink()
            self.hooks += 1
            self.known["".join(event["prompt"].split())] = event["prompt"]
            self.reports.append(event)
        # A report can arrive before the composer has seen the box empty, so it stays for a while. One that never
        # finds a submission was typed in another window, or not typed at all.
        self.reports = [e for e in self.reports if not self._claim(e) and time.time() - e["hook_time"] < 5]
        for s in {id(m[2]): m[2] for m in self.matched}.values():
            s.poll()
        waiting = []
        for m in self.matched:
            a = self._answer(*m)
            if last or (a and a["end"] is not None):
                self._save(*m, a)
            else:
                waiting.append(m)
        self.matched = waiting

    def _claim(self, event):
        prompt = event["prompt"]
        squeezed = "".join(prompt.split())
        # Oldest first: equal prompts are delivered in the order they were typed.
        same = [s for s in self.submissions if "".join(s.text.split()) == squeezed and self.to_wall(s.at) <= event["hook_time"]]
        if not same:
            return False
        sub = next((s for s in same if s.text.strip() == prompt.strip()), same[0])
        self.submissions.remove(sub)
        path = event.get("transcript_path")
        if path:
            session = self.sessions.setdefault(path, Session(path))
            self.matched.append((sub, event, session))
        return True

    @staticmethod
    def _answer(_sub, event, session):
        for a in session.answers:
            if a["turn"] == event["turn_id"] and a["start"] >= event["hook_time"] - 0.5 and a.get("for", event) is event:
                if a["text"].strip() == event["prompt"].strip() or a.get("for"):
                    a["for"] = event
                    return a
        return None

    # ------------------------------------------------------------ record

    def _save(self, sub, event, session, a):
        if not store.read_config().get("enabled"):
            return
        store.append(self.out, self.record(sub, event, session, a))
        self.saved += 1

    def record(self, sub, event, session, a):
        began, sent = self.to_wall(sub.draft.t0), self.to_wall(sub.at)
        prev, idle, turns = session.before(began)
        raw = sub.draft.events
        events = mask_events(raw)
        ok = replay(raw).strip() == event["prompt"].strip()
        busy = session.running(sent)
        person = self.config["participant"]

        def since(t):
            return None if t is None else round(t - sent, 3)

        steps = []
        for s in a["steps"] if a else []:
            step = {"kind": s["kind"], "round": s["round"], "t_s": since(s["start"])}
            if s["kind"] == "text":
                step.update(end_s=since(s["end"]), text=mask(s["text"]))
            else:
                step.update(name=s["name"], input=mask_deep(s["input"], TOOL_INPUT_CHARS))
                if "result" in s:
                    step.update(
                        duration_s=round(s["end"] - s["start"], 3), is_error=s["failed"], result_chars=len(s["result"])
                    )
                    if self.config["tool_result_chars"]:
                        step["result"] = clip(mask(s["result"]), self.config["tool_result_chars"])
            steps.append(step)
        texts = [s for s in steps if s["kind"] == "text"]
        model = (a and a["model"]) or event.get("model")
        return {
            "schema": SCHEMA,
            "id": str(uuid.uuid4()),
            "participant": person,
            "session": event["session_id"],
            "project": hashlib.sha256(f"{person}:{event.get('cwd') or self.cwd}".encode()).hexdigest()[:12],
            "turn_index": turns,
            "timestamp": store.iso(began),
            "codex_version": session.version,
            "platform": sys.platform,
            "prompt": replay(events).strip() if ok else mask(event["prompt"]),
            "images": a["images"] if a else 0,
            "prev_answer": mask(prev)[-PREV_ANSWER_CHARS:],
            "typing": {
                "replay_ok": ok,
                "submit_ms": round((sub.at - sub.draft.t0) * 1000),
                # null if the agent was working or had not run yet in this window
                "since_prev_answer_ms": round((began - idle) * 1000)
                if idle and idle >= self.started and not session.running(began)
                else None,
                "agent_busy_at_start": bool(session.running(began)),
                "agent_busy_at_submit": bool(busy),
                "typed_chars": sum(len(e["ins"]) for e in raw if e["op"] == "type"),
                "pasted_chars": sum(len(e["ins"]) for e in raw if e["op"] == "paste"),
                "deleted_chars": sum(e["del"] for e in raw if e["op"] == "delete"),
                "events": events,
            },
            "answer": {
                "status": a["status"] if a else "not_delivered",
                **({"error": mask(str(a["error"]))} if a and a["error"] else {}),
                "delivery": "prompt" if not busy else "steer" if busy == event["turn_id"] else "followUp",
                "model": f"{session.provider}/{model}" if session.provider and model else model,
                "thinking": a["effort"] if a else session.effort,
                "delivered_s": since(a["start"]) if a else None,
                "first_text_s": texts[0]["t_s"] if texts else None,
                "end_s": since(a["end"] or time.time()) if a else None,
                "final_answer": texts[-1]["text"] if texts else "",
                "steps": steps,
                "usage": a["usage"] if a else None,
            },
        }
