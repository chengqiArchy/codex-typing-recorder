"""The two byte streams of a terminal: what the person sends (Keys) and what Codex draws (Screen)."""
import codecs
import re
import unicodedata
from typing import NamedTuple


def width(c):
    if c < "̀":
        return 1
    if unicodedata.combining(c) or unicodedata.category(c) in ("Mn", "Me", "Cf"):
        return 0
    return 2 if unicodedata.east_asian_width(c) in "WF" else 1


# ---------------------------------------------------------------- input


class Key(NamedTuple):
    kind: str  # text | paste | key
    value: str  # the text, or a name such as "ctrl+w"


_CSI = re.compile(r"\x1b\[([<=>?]?)([0-9;:]*)([ -/]*)([@-~])")
_STRING = re.compile(r"\x1b[\]P_^X].*?(?:\x07|\x1b\\)", re.S)  # replies to terminal queries
_FINAL = {"A": "up", "B": "down", "C": "right", "D": "left", "H": "home", "F": "end"}
_TILDE = {1: "home", 7: "home", 4: "end", 8: "end", 2: "insert", 3: "delete", 5: "pageup", 6: "pagedown", 18: "f7"}
_CODE = {13: "enter", 9: "tab", 27: "esc", 127: "backspace", 8: "backspace", 57414: "enter"}
_CTRL = {"\r": "enter", "\n": "ctrl+j", "\t": "tab", "\x7f": "backspace", "\x08": "ctrl+h", "\x00": "ctrl+space"}


def _name(base, mods):
    held = [n for bit, n in ((4, "ctrl"), (2, "alt"), (1, "shift"), (8, "super")) if mods & bit]
    return "+".join(held + [base])


class Keys:
    """Splits terminal input into keys. Understands plain, xterm and kitty encodings, as Codex may turn on the last."""

    def __init__(self):
        self.decode = codecs.getincrementaldecoder("utf-8")("replace").decode
        self.rest = ""

    def feed(self, data):
        s = self.rest + self.decode(data)
        self.rest = ""
        out = []
        i = 0
        while i < len(s):
            c = s[i]
            if c != "\x1b":
                j = i
                while j < len(s) and s[j] >= " " and s[j] != "\x7f":
                    j += 1
                if j > i:
                    out.append(Key("text", s[i:j]))
                    i = j
                    continue
                out.append(Key("key", _CTRL.get(c) or "ctrl+" + chr(ord(c) + 96 if ord(c) < 27 else ord(c) + 64)))
                i += 1
                continue
            if s.startswith("\x1b[200~", i):
                end = s.find("\x1b[201~", i)
                if end < 0:
                    self.rest = s[i:]
                    break
                out.append(Key("paste", s[i + 6 : end].replace("\r\n", "\n").replace("\r", "\n")))
                i = end + 6
                continue
            m = _CSI.match(s, i) or _STRING.match(s, i)
            if m and m.re is _STRING:
                i = m.end()
                continue
            if m:
                key = self._csi(*m.groups())
                if key:
                    out.append(key)
                i = m.end()
                continue
            if i + 1 == len(s):
                out.append(Key("key", "esc"))
                break
            n = s[i + 1]
            if n == "O" and i + 2 < len(s):
                out.append(Key("key", _FINAL.get(s[i + 2], "other")))
                i += 3
            elif n in "[]P_^X" and len(s) - i < 4096 and (n != "[" or re.fullmatch(r"\x1b\[[0-9;:<=>? -/]*", s[i:])):
                self.rest = s[i:]  # cut in the middle of a sequence
                break
            else:
                name = _CTRL.get(n) or (n.lower() if n > " " else "ctrl+" + chr(ord(n) + 96))
                out.append(Key("key", ("alt+shift+" if n.isupper() else "alt+") + name))
                i += 2
        return _merge_burst(out)

    @staticmethod
    def _csi(lead, params, _mid, final):
        if lead == "<":  # mouse; bit 32 = movement only
            return Key("key", "mouse") if final in "Mm" and not int(params.split(";")[0] or 0) & 32 else None
        if lead:
            return None
        p = [[int(x) if x else 0 for x in f.split(":")] for f in params.split(";")]
        mods, event = 0, 1
        if len(p) > 1:
            mods = max(0, p[1][0] - 1) & 15  # without caps lock and num lock
            event = p[1][1] if len(p[1]) > 1 else 1
        if event == 3:  # key release
            return None
        if final in _FINAL:
            return Key("key", _name(_FINAL[final], mods))
        if final == "Z":
            return Key("key", "shift+tab")
        if final == "~":
            return Key("key", _name(_TILDE.get(p[0][0], "other"), mods))
        if final != "u":
            return None
        code = p[0][0]
        if code in _CODE:
            return Key("key", _name(_CODE[code], mods))
        if code < 32 or 57344 <= code <= 63743:  # modifier, media and keypad keys
            keypad = {**{57399 + d: str(d) for d in range(10)}, 57409: ".", 57410: "/", 57411: "*", 57412: "-", 57413: "+"}
            return Key("text", keypad[code]) if code in keypad else None
        if mods & ~1:
            return Key("key", _name(chr(code), mods))
        if len(p) > 2 and p[2][0]:
            return Key("text", "".join(map(chr, p[2])))
        shifted = p[0][1] if len(p[0]) > 1 and p[0][1] else 0
        return Key("text", (chr(shifted) if shifted else chr(code).upper()) if mods & 1 else chr(code))


def _merge_burst(keys):
    """Text with line breaks in one read was pasted by a terminal without bracketed paste."""
    texts = [k for k in keys if k.kind == "text" or k.value in ("enter", "ctrl+j", "tab")]
    if len(keys) > 2 and len(texts) == len(keys) and sum(len(k.value) for k in keys if k.kind == "text") > 20:
        plain = {"enter": "\n", "ctrl+j": "\n", "tab": "\t"}
        return [Key("paste", "".join(k.value if k.kind == "text" else plain[k.value] for k in keys))]
    return [Key("paste", k.value) if k.kind == "text" and len(k.value) > 20 else k for k in keys]


# ---------------------------------------------------------------- output

_TOKEN = re.compile(
    r"(?P<text>[^\x00-\x1f\x7f]+)"
    r"|\x1b\[(?P<lead>[<=>?]?)(?P<params>[0-9;:]*)(?P<mid>[ -/]*)(?P<final>[@-~])"
    r"|\x1b[\]P_^X](?:[^\x07\x1b]|\x1b(?!\\))*(?:\x07|\x1b\\)"
    r"|\x1b[()*+][0-9A-Za-z]"
    r"|\x1b(?P<esc>[^\[\]P_^X()*+])"
    r"|(?P<ctl>[\x00-\x1a\x1c-\x1f\x7f])"
)
BLANK = (" ", None, False)  # character ("" = right half of a wide one), background, dim


class Screen:
    """The part of a terminal emulator needed to read Codex's input box: characters, background, dim, cursor."""

    def __init__(self, rows, cols):
        self.decode = codecs.getincrementaldecoder("utf-8")("replace").decode
        self.rest = ""
        self.drawing = False  # inside a synchronized update
        self.cursor_on = True
        self.asked = False  # the program waits for the cursor's position
        self.y = self.x = 0
        self.bg, self.dim = None, False
        self.saved = (0, 0)
        self.resize(rows, cols)

    def resize(self, rows, cols):
        self.rows, self.cols = rows, cols
        self.cells = [[BLANK] * cols for _ in range(rows)]
        self.top, self.bottom = 0, rows - 1
        self.y, self.x = min(self.y, rows - 1), min(self.x, cols - 1)

    def place(self, y, x):
        """The terminal's own answer to where the cursor is."""
        self.asked = False
        self.y, self.x = min(y, self.rows - 1), min(x, self.cols - 1)

    def feed(self, data):
        s = self.rest + self.decode(data)
        i = 0
        while i < len(s):
            m = _TOKEN.match(s, i)
            if not m:
                if len(s) - i > 1 << 20:  # not a cut sequence but one we cannot read
                    i += 1
                    continue
                break
            i = m.end()
            if m["text"]:
                self._write(m["text"])
            elif m["final"]:
                self._csi(m["lead"], m["params"], m["mid"], m["final"])
            elif m["ctl"]:
                self._control(m["ctl"])
            elif m["esc"]:
                self._escape(m["esc"])
        self.rest = s[i:]

    def _write(self, text):
        row = self.cells[self.y]
        for c in text:
            w = width(c)
            if w == 0:
                x = max(0, self.x - 1)
                while x and row[x][0] == "":
                    x -= 1
                row[x] = (row[x][0] + c, *row[x][1:])
                continue
            if self.x + w > self.cols:
                self.x = 0
                self._line_feed()
                row = self.cells[self.y]
            row[self.x] = (c, self.bg, self.dim)
            if w == 2:
                row[self.x + 1] = ("", self.bg, self.dim)
            self.x += w

    def _blank(self, n):
        return [(" ", self.bg, False)] * n

    def _scroll(self, n, top=None):
        """Moves the region's lines up by n (down if negative)."""
        top = self.top if top is None else top
        region = self.cells[top : self.bottom + 1]
        n = max(-len(region), min(len(region), n))
        new = [self._blank(self.cols) for _ in range(abs(n))]
        self.cells[top : self.bottom + 1] = region[n:] + new if n > 0 else new + region[: len(region) + n]

    def _line_feed(self):
        if self.y == self.bottom:
            self._scroll(1)
        elif self.y < self.rows - 1:
            self.y += 1

    def _control(self, c):
        if c == "\r":
            self.x = 0
        elif c in "\n\x0b\x0c":
            self._line_feed()
        elif c == "\b":
            self.x = max(0, min(self.x, self.cols - 1) - 1)
        elif c == "\t":
            self.x = min(self.cols - 1, (self.x // 8 + 1) * 8)

    def _escape(self, c):
        if c == "7":
            self.saved = (self.y, self.x)
        elif c == "8":
            self.y, self.x = self.saved
        elif c == "M":
            if self.y == self.top:
                self._scroll(-1)
            else:
                self.y = max(0, self.y - 1)
        elif c in "DE":
            self._line_feed()
            if c == "E":
                self.x = 0
        elif c == "c":
            self.bg, self.dim = None, False
            self.y = self.x = 0
            self.resize(self.rows, self.cols)

    def _csi(self, lead, params, mid, f):
        if mid or lead not in ("", "?"):
            return
        if lead == "?":
            if f in "hl":
                for p in params.split(";"):
                    if p == "2026":
                        self.drawing = f == "h"
                    elif p == "25":
                        self.cursor_on = f == "h"
                    elif p in ("1049", "1047", "47"):
                        self.cells = [[BLANK] * self.cols for _ in range(self.rows)]
            return
        if f == "m":
            return self._style(params)
        p = [int(x.split(":")[0] or 0) for x in params.split(";")] if params else [0]
        n = max(1, p[0])
        row, x = self.cells[self.y], min(self.x, self.cols - 1)
        if f in "Hf":
            self.y = min(self.rows, n) - 1
            self.x = min(self.cols, max(1, p[1] if len(p) > 1 else 1)) - 1
        elif f == "A":
            self.y = max(0, self.y - n)
        elif f == "B":
            self.y = min(self.rows - 1, self.y + n)
        elif f == "C":
            self.x = min(self.cols - 1, x + n)
        elif f == "D":
            self.x = max(0, x - n)
        elif f == "E":
            self.y, self.x = min(self.rows - 1, self.y + n), 0
        elif f == "F":
            self.y, self.x = max(0, self.y - n), 0
        elif f == "G":
            self.x = min(self.cols, n) - 1
        elif f == "d":
            self.y = min(self.rows, n) - 1
        elif f == "K":
            a, b = [(x, self.cols), (0, x + 1), (0, self.cols)][min(p[0], 2)]
            row[a:b] = self._blank(b - a)
        elif f == "J":
            if p[0] == 0:
                row[x:] = self._blank(self.cols - x)
            elif p[0] == 1:
                row[: x + 1] = self._blank(x + 1)
            a, b = [(self.y + 1, self.rows), (0, self.y), (0, self.rows), (0, 0)][min(p[0], 3)]
            self.cells[a:b] = [self._blank(self.cols) for _ in range(b - a)]
        elif f == "X":
            n = min(n, self.cols - x)
            row[x : x + n] = self._blank(n)
        elif f == "P":
            del row[x : x + n]
            row += self._blank(self.cols - len(row))
        elif f == "@":
            row[x:x] = self._blank(n)
            del row[self.cols :]
        elif f in "LM" and self.top <= self.y <= self.bottom:
            self._scroll(n if f == "M" else -n, self.y)
        elif f == "S":
            self._scroll(n)
        elif f == "T":
            self._scroll(-n)
        elif f == "r":
            self.top = min(self.rows, n) - 1
            self.bottom = min(self.rows, p[1] if len(p) > 1 and p[1] else self.rows) - 1
            self.y = self.x = 0
        elif f == "n":
            self.asked = p[0] == 6
        elif f == "s":
            self.saved = (self.y, self.x)
        elif f == "u":
            self.y, self.x = self.saved

    def _style(self, params):
        p = [int(x or 0) for x in re.split("[;:]", params)]
        i = 0
        while i < len(p):
            v = p[i]
            if v == 0:
                self.bg, self.dim = None, False
            elif v == 2:
                self.dim = True
            elif v == 22:
                self.dim = False
            elif v == 49:
                self.bg = None
            elif 40 <= v <= 47 or 100 <= v <= 107:
                self.bg = v
            elif v in (38, 48, 58) and i + 1 < len(p):
                n = 3 if p[i + 1] == 5 else 5
                if v == 48:
                    self.bg = tuple(p[i + 1 : i + n])
                i += n - 1
            i += 1


# ---------------------------------------------------------------- input box


class Box(NamedTuple):
    """Codex's input box as drawn. Rows hold (text, columns before each character)."""

    rows: list
    cur_row: int
    cur_col: int
    width: int  # columns a row can hold
    shell: bool  # "!" mode
    at_top: bool  # reaches the top of the screen, so it may be scrolled


PROMPT = {"›": False, "!": True}


def read_box(screen):
    """The input box holding the cursor, or None: a dialog or another view has the keyboard."""
    if not screen.cursor_on or screen.x < 2:
        return None
    cells, y = screen.cells, screen.y
    top = col = None
    for r in range(y, -1, -1):
        row = cells[r]
        if row[0][1] != cells[y][0][1]:  # another background: above the box
            return None
        # Only the box's first row has a marker; the two marker columns of later rows are empty.
        c = next((i for i, x in enumerate(row) if x[0] != " "), None)
        if c is None:
            continue
        if row[c][0] in PROMPT and c + 2 <= screen.x and row[c + 1][0] == " " and not row[c][2]:
            top, col = r, c
            break
        if c < 2:
            return None
    if top is None:
        return None
    bg = cells[top][col][1]
    right = screen.cols
    if bg is not None:
        right = col
        while right < screen.cols and cells[top][right][1] == bg:
            right += 1
    last = y
    for r in range(y + 1, screen.rows):
        row = cells[r]
        if bg is not None:
            if row[col][1] != bg:  # the box's own margin row ends it
                last = max(y, r - 2)
                break
        elif row[col][0] != " " or row[col + 1][0] != " " or all(x[0] == " " for x in row):
            break
        last = r
    rows = []
    for r in range(top, last + 1):
        text, cols, at = [], [], 0
        for ch, _, dim in cells[r][col + 2 : right]:
            if ch:
                # Dim text is the placeholder or a scroll mark, not input.
                for c in " " if dim else ch:
                    text.append(c)
                    cols.append(at)
            at += 1
        s = "".join(text).rstrip(" ")
        rows.append((s, cols[: len(s)]))
    return Box(rows, y - top, screen.x - col - 2, right - col - 3, PROMPT[cells[top][col][0]], top <= 2)
