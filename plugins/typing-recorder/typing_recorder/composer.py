"""Rebuilds the typing process from keys and the drawn input box.

Keys give exact times and say what was pressed. The box shows what Codex made of them: completions, recalled prompts,
word deletion, Vim commands and remapped keys all come out right without copying Codex's editor. So each key's effect
is predicted, the prediction is compared with the box, and where they differ the box wins.
"""
import re
from dataclasses import dataclass, field

from .terminal import read_box, width
from .text import diff

LARGE_PASTE = 1000  # longer pastes are drawn as "[Pasted Content N chars]"
SETTLE = 0.04  # seconds Codex gets to draw a key's effect before an unchanged box counts as "no effect"
LAG = 0.25  # seconds before a box that differs from the prediction is believed
_PASTED = re.compile(r"\[Pasted Content \d+ chars\](?: #\d+)?")

NEWLINE = {"ctrl+j", "ctrl+m", "shift+enter", "alt+enter"}
CLEARS = {"ctrl+c", "esc", "ctrl+d", "ctrl+l"}
OPS = {
    "tab": "complete",
    "enter": "complete",
    "mouse": "complete",
    "alt+z": "undo",
    "alt+shift+z": "undo",
    "super+z": "undo",
    "f7": "undo",
    "ctrl+y": "yank",
    "up": "history",
    "down": "history",
    "ctrl+p": "history",
    "ctrl+n": "history",
    "ctrl+r": "history",
    "ctrl+s": "history",
    "ctrl+g": "external",
    "paste": "paste",
}


def _squeeze(s):
    return "".join(s.split())


@dataclass
class Draft:
    """One prompt being typed, from the first change of an empty box to submit."""

    t0: float
    events: list = field(default_factory=list)


@dataclass
class Submission:
    draft: Draft
    text: str
    at: float


@dataclass
class Press:
    t: float
    name: str  # "text", "paste" or a key name
    value: str = ""

    @property
    def plain(self):
        return self.name in ("text", "paste") or self.name in NEWLINE


def locate(box, text, near=None):
    """Reads `text` against the drawn rows. Returns the cursor's place in it, or None if the box shows another text.
    `near` is where the cursor should be; it decides between spaces hidden behind the right edge."""
    shown = text[1:] if box.shell else text
    if box.shell and not text.startswith("!"):
        return None
    shown = shown.replace("\t", " ")
    pos, cursor = 0, None
    for r, (row, cols) in enumerate(box.rows):
        if shown[pos : pos + len(row)] != row:
            return None
        end = pos + len(row)
        stop = end
        while stop < len(shown) and shown[stop] == " ":
            stop += 1
        if r == box.cur_row:
            at = sum(c < box.cur_col for c in cols)
            if at == len(row):  # in or after the spaces the row ends with
                used = cols[-1] + width(row[-1]) if cols else 0
                extra = box.cur_col - used
                if extra > stop - end:
                    return None
                at += max(0, extra)
            cursor = pos + at
            if box.cur_col >= box.width and near is not None and cursor <= near - box.shell <= stop:
                cursor = near - box.shell
        pos = stop
        if r < len(box.rows) - 1 and pos < len(shown) and shown[pos] == "\n":
            # A completely filled line is followed by an empty row for the cursor, which is not a line break.
            full = sum(map(width, row)) + stop - end >= box.width
            pos += not (full and not box.rows[r + 1][0])
    if pos != len(shown) or cursor is None:
        return None
    return cursor + box.shell


def extract(box, old, known):
    """The box's text and cursor when no prediction fits. Rows hide whether they end in a space, a line break or
    neither, so there the spacing comes from the old text, or from an equal prompt used before, where possible."""
    chars, gaps, unsure = [], [""], [False]  # gaps[i] = spacing before chars[i]; the last one ends the text
    for r, (row, cols) in enumerate(box.rows):
        if r:
            before = box.rows[r - 1][0]
            first = re.match(r"\S*", row).group()
            if first and width(first[0]) == 2:
                first = first[0]
            used = sum(map(width, before))
            unsure[-1] = True
            if r == len(box.rows) - 1 and not row and used >= box.width:
                pass  # a full row is followed by an empty one for the cursor
            elif not before or not row or used + 1 + sum(map(width, first)) <= box.width:
                gaps[-1] += "\n"
            elif used < box.width and width(before[-1]) == 1 and width(row[0]) == 1:
                gaps[-1] += " "
        for c in row:
            if c == " ":
                gaps[-1] += c
            else:
                chars.append(c)
                gaps.append("")
                unsure.append(False)
        if r == box.cur_row:
            at = len(chars) - sum(x >= box.cur_col and c != " " for c, x in zip(row, cols))
            spaces = max(0, box.cur_col - (cols[-1] + width(row[-1]) if cols else 0))
            gaps[-1] += " " * spaces
            if r == len(box.rows) - 1:
                unsure[-1] = unsure[-1] and not spaces
    if box.cur_row < len(box.rows) - 1 or box.cur_col < (box.rows[-1][1] or [-1])[-1] + 1:
        unsure[-1] = True  # spaces at the end are visible only when the cursor is behind them

    squeezed = "".join(chars)
    if known.get(squeezed):
        text = known[squeezed]
    else:
        was = [c for c in old if not c.isspace()]
        was_gaps = re.split(r"\S", old)
        most = min(len(was), len(chars))
        head = 0
        while head < most and was[head] == chars[head]:
            head += 1
        tail = 0
        while tail < most - head and was[-1 - tail] == chars[-1 - tail]:
            tail += 1
        for i, u in enumerate(unsure):
            # Between two characters that were neighbours before as well
            if u and (i < head or i == len(chars) == head == len(was)):
                gaps[i] = was_gaps[i]
            elif u and i > len(chars) - tail:
                gaps[i] = was_gaps[len(was) - len(chars) + i]
            elif u:  # at the edge of the edit: keep hidden spaces if the line break is still there
                for g in (was_gaps[min(i, head)], was_gaps[len(was) - tail]):
                    if "\n" in g and g.count("\n") == gaps[i].count("\n"):
                        gaps[i] = g
                        break
        text = "".join(g + c for g, c in zip(gaps, chars + [""]))
    if box.shell:
        text = "!" + text
    found = locate(box, text)
    if found is None:  # right behind the last character before the cursor
        ends = [m.end() for m in re.finditer(r"\S", text)]
        found = ends[min(at, len(ends)) - 1] if at and ends else 0
    return text, found


class Composer:
    """Feed it keys and screens; it calls submitted(Submission) for every text that left the box by a submit key."""

    def __init__(self, submitted):
        self.submitted = submitted
        self.text, self.cur = "", 0  # as drawn, with placeholders for large pastes
        self.ready = False  # the box has been seen once
        self.pending = []  # keys whose effect has not been confirmed
        self.last = None  # the last key, for changes that show up late
        self.draft = None
        self.pastes = {}
        self.known = {}  # earlier prompts without spaces -> as they were

    # ------------------------------------------------------------ input

    def press(self, key, t):
        p = Press(t, key.value if key.kind == "key" else key.kind, key.value if key.kind != "key" else "")
        if p.name == "paste" and not p.value:
            p = Press(t, "ctrl+v")  # an image on the clipboard
        self.last = p
        self.pending.append(p)

    def waiting(self):
        return bool(self.pending)

    def check(self, screen, now):
        """Compares with the screen. Call after each drawn frame, and on a timer while waiting() is true."""
        if screen.drawing:
            return
        box = read_box(screen)
        if box is None:
            self._hidden(now)
            return
        if not self.ready:
            self.ready = True
            self.pending = [p for p in self.pending if p.plain and locate(box, "") is None]
        if not self.pending:
            at = locate(box, self.text, self.cur)
            if at is None:
                self._adopt(box, now)
            elif at != self.cur:
                self._move(at, now)
            return
        waited = now - self.pending[-1].t
        sent = self._split_submit(box)
        if sent is not None:
            before, enter, after = sent
            self._commit(before)
            self._leave(enter)
            self._commit(after)
            self._finish(box)
            return
        text, cur = self._predict(self.text, self.cur, self.pending)
        at = locate(box, text, cur)
        if at is not None and (text != self.text or all(p.plain for p in self.pending) or waited >= SETTLE):
            # Enter on a text that still stands: Codex may just be slow to take it.
            if any(p.name == "enter" for p in self.pending) and text == self.text and text and waited < LAG:
                return
            # A space at the end shows only in the cursor, so a frame from before the key looks almost right.
            if at != cur and waited < SETTLE:
                return
            self._commit(self.pending)
            self._finish(box)
        elif at is None and waited >= (SETTLE if not self.pending[-1].plain else LAG):
            self._adopt(box, now)

    def _finish(self, box):
        at = locate(box, self.text, self.cur)
        if at is not None and at != self.cur:
            self._move(at, self.pending[-1].t if self.pending else self.last.t)
        self.pending = []

    def _hidden(self, now):
        """No input box: the keys go to a dialog. What was submitted to open it has left the box."""
        if not self.pending or now - self.pending[-1].t < SETTLE:
            return
        for i, p in enumerate(self.pending):
            if p.name == "enter":
                self._commit(self.pending[:i])
                self._leave(p)
                break
        self.pending = []

    # ------------------------------------------------------------ prediction

    def _placeholder(self, text, content):
        base = f"[Pasted Content {len(content)} chars]"
        used = [m for m in _PASTED.findall(text) if m == base or m.startswith(base + " #")]
        return f"{base} #{max([int(m[len(base) + 2 :] or 1) for m in used]) + 1}" if used else base

    def _effect(self, text, cur, p):
        """The text and cursor after one key, or None where only the screen can tell."""
        if p.plain:
            s = p.value if p.name in ("text", "paste") else "\n"
            if p.name == "paste" and len(s) > LARGE_PASTE:
                name = self._placeholder(text, s)
                self.pastes[name] = s
                s = name
            return text[:cur] + s + text[cur:], cur + len(s)
        if p.name in ("backspace", "ctrl+h", "shift+backspace"):
            return text[: max(0, cur - 1)] + text[cur:], max(0, cur - 1)
        if p.name in ("delete", "shift+delete"):
            return text[:cur] + text[cur + 1 :], cur
        if p.name in ("left", "ctrl+b"):
            return text, max(0, cur - 1)
        if p.name in ("right", "ctrl+f"):
            return text, min(len(text), cur + 1)
        return None

    def _predict(self, text, cur, presses):
        for p in presses:
            text, cur = self._effect(text, cur, p) or (text, cur)
        return text, cur

    def _split_submit(self, box):
        """If the pending keys include the one that emptied the box: (keys before, that key, keys after)."""
        for i in range(len(self.pending) - 1, -1, -1):
            p = self.pending[i]
            if "enter" not in p.name and p.name != "tab" and p.name not in CLEARS:
                continue
            before = self._predict(self.text, self.cur, self.pending[:i])[0]
            after = self._predict("", 0, self.pending[i + 1 :])[0]
            if before and before != after and locate(box, after) is not None:
                if p.name in NEWLINE and locate(box, self._predict(self.text, self.cur, self.pending)[0]) is not None:
                    continue
                return self.pending[:i], p, self.pending[i + 1 :]
        return None

    # ------------------------------------------------------------ changes

    def _expand(self, text):
        return _PASTED.sub(lambda m: self.pastes.get(m.group(), m.group()), text)

    def _tokens(self, text):
        """Characters, with each large paste as one unit."""
        out, at = [], 0
        for m in _PASTED.finditer(text):
            if m.group() in self.pastes:
                out += text[at : m.start()]
                out.append(m.group())
                at = m.end()
        return out + list(text[at:])

    def _change(self, t, op, text, cur):
        """Records the edit from the current text to `text`."""
        before, self.text, self.cur = self.text, text, cur
        if text == before:
            return
        if self.draft is None:
            if before:  # only whole processes: skip a text that was there when recording began
                return
            self.draft = Draft(t)
        a, b = self._tokens(before), self._tokens(text)
        pos, gone, ins = diff(a, b, len(self._tokens(text[:cur])))
        removed = len(self._expand("".join(a[pos : pos + gone])))
        added = self._expand("".join(ins))
        self._event(
            t,
            op or ("replace" if removed and added else "delete" if removed else "type"),
            len(self._expand("".join(a[:pos]))),
            removed,
            added,
        )

    def _event(self, t, op, pos, gone, ins):
        last = self.draft.events[-1]["t"] if self.draft.events else 0
        ms = max(last, round((t - self.draft.t0) * 1000))
        cur = len(self._expand(self.text[: self.cur]))
        self.draft.events.append({"t": ms, "op": op, "pos": pos, "del": gone, "ins": ins, "cur": cur})

    def _move(self, at, t):
        self.cur = at
        if self.draft is not None:
            self._event(t, "move", len(self._expand(self.text[:at])), 0, "")

    def _commit(self, presses):
        for p in presses:
            after = self._effect(self.text, self.cur, p)
            if after is None:
                continue
            if after[0] != self.text:
                self._change(p.t, "paste" if p.name == "paste" else None, *after)
            elif after[1] != self.cur:
                self._move(after[1], p.t)

    def _adopt(self, box, now):
        """The box differs from the prediction: take its text and credit the key that can explain it."""
        keys, self.pending = self.pending, []
        if not keys and self.last and now - self.last.t < 2:
            keys = [Press(self.last.t, self.last.name)] if not self.last.plain else []
        shown = "".join(r for r, _ in box.rows)
        if box.at_top and _squeeze(shown) and _squeeze(shown) in _squeeze(self._predict(self.text, self.cur, keys)[0]):
            self._commit(keys)  # a scrolled box shows only part of the text
            return
        # Everything typed before the first special key arrived as typed.
        special = [i for i, p in enumerate(keys) if not p.plain]
        if special:
            self._commit(keys[: special[0]])
            keys = keys[special[0] :]
        text, cur = (special and self._deletion(box)) or extract(box, self.text, self.known)
        if not text and self.text and keys:
            submit = next((p for p in keys if "enter" in p.name or p.name == "tab"), None)
            if submit or any(p.name in CLEARS for p in keys):
                return self._leave(submit or keys[-1])
        if not keys:
            if not text:  # emptied without a key: sent or cleared by Codex itself
                return self._leave(None)
            return self._change(now, "external", text, cur)
        # Plain typing after the special key stands right before the cursor: keep its times.
        tail = []
        rest, at = text, cur
        while len(keys) > 1 and keys[-1].name == "text" and rest[:at].endswith(keys[-1].value):
            p = keys.pop()
            tail.insert(0, p)
            rest, at = rest[: at - len(p.value)] + rest[at:], at - len(p.value)
        p = keys[-1]
        if rest != self.text:
            self._change(p.t, OPS.get(p.name), rest, at)
        elif at != self.cur:
            self._move(at, p.t)
        self._commit(tail)

    def _deletion(self, box):
        """The smallest deletion next to the cursor that gives the box's text; exact about spaces, unlike extract."""
        t, c = self.text, self.cur
        near = [(t[:j] + t[c:], j) for j in range(c - 1, max(-1, c - 2000), -1)]
        near += [(t[:c] + t[j:], c) for j in range(c + 1, min(len(t), c + 2000) + 1)]
        return next((x for x in near if locate(box, *x) == x[1]), None)

    def _leave(self, key):
        """The box was emptied as a whole. Submit keys hand the text over; what is not a prompt is sorted out later."""
        draft, text = self.draft, self._expand(self.text)
        self.draft, self.text, self.cur = None, "", 0
        if draft and key and key.name not in CLEARS:
            self.submitted(Submission(draft, text, key.t))
