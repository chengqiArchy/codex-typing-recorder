import random
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "plugins" / "typing-recorder"))
from typing_recorder import text as T  # noqa: E402
from typing_recorder.composer import Composer  # noqa: E402
from typing_recorder.terminal import Key, Keys, Screen, width  # noqa: E402


class Text(unittest.TestCase):
    def test_cursor_decides_which_repeated_letter(self):
        self.assertEqual(T.diff("aa", "aaa", 2), (1, 0, "a"))
        self.assertEqual(T.diff("aaa", "aa", 1), (1, 1, ""))
        self.assertEqual(T.diff("aaa", "aa", 2), (2, 1, ""))

    def events(self, states):
        out, before = [], ""
        for i, s in enumerate(states):
            pos, n, ins = T.diff(before, s, len(s))
            out.append({"t": i, "op": "type", "pos": pos, "del": n, "ins": ins, "cur": len(s)})
            before = s
        return out

    def test_secret_typed_by_letter_and_deleted_is_masked(self):
        s = "use sk-abcdefghij1234567890"
        ev = self.events([s[:i] for i in range(1, len(s) + 1)] + [s[:i] for i in range(len(s) - 1, 3, -1)] + ["use env"])
        masked = T.mask_events(ev)
        self.assertNotIn("abcdef", "".join(e["ins"] for e in masked))
        self.assertEqual(T.replay(masked), "use env")

    def test_mask_keeps_length_and_ordinary_text(self):
        s = "mail bob@example.com password: hunter22 😀"
        self.assertEqual(len(T.mask(s)), len(s))
        self.assertNotRegex(T.mask(s), "bob|hunter22")
        plain = "fix the token counter in /src/main.ts, the password field is broken"
        self.assertEqual(T.mask(plain), plain)


class Input(unittest.TestCase):
    def keys(self, *chunks):
        k = Keys()
        return [(x.kind, x.value) for c in chunks for x in k.feed(c)]

    def test_encodings(self):
        self.assertEqual(self.keys(b"a", "你好".encode()), [("text", "a"), ("text", "你好")])
        self.assertEqual(self.keys("你".encode()[:2], "你".encode()[2:]), [("text", "你")])
        self.assertEqual(self.keys(b"\x1b[13;2u", b"\x1b[13;2:3u"), [("key", "shift+enter")])
        self.assertEqual(self.keys(b"\x1b[119;5u", b"\x17"), [("key", "ctrl+w")] * 2)
        self.assertEqual(self.keys(b"\x1b[1;5D", b"\x1bb", b"\x1b"), [("key", "ctrl+left"), ("key", "alt+b"), ("key", "esc")])
        self.assertEqual(self.keys(b"\x1b[97:65;2u"), [("text", "A")])

    def test_paste_split_over_reads(self):
        self.assertEqual(self.keys(b"\x1b[200~one\r", b"two\x1b[201~x"), [("paste", "one\ntwo"), ("text", "x")])

    def test_replies_focus_and_mouse_motion_are_not_keys(self):
        self.assertEqual(self.keys(b"\x1b[?0u\x1b[?62;c\x1b]11;rgb:10/10/10\x1b\\\x1b[I\x1b[12;5R\x1b[<35;10;5M"), [])


class FakeCodex:
    """A minimal editor that draws the way Codex does, to test Composer on random edits."""

    COLS, ROWS = 30, 30

    def __init__(self):
        self.text, self.cur = "", 0
        self.screen = Screen(self.ROWS, self.COLS)
        self.sent = []
        self.rec = Composer(self.sent.append)
        self.t = 0.0
        self.draw()

    def wrap(self):
        """(start, end) of rows; greedy by word, spaces hang."""
        w = self.COLS - 3
        rows, start = [], 0
        for line in self.text.split("\n"):
            a, end = start, start + len(line)
            while True:
                used, i, cut = 0, a, None
                while i < end and used + width(self.text[i]) <= w:
                    used += width(self.text[i])
                    i += 1
                    if i < end and (self.text[i - 1] == " " != self.text[i] or width(self.text[i]) == 2):
                        cut = i
                if i == end:
                    rows.append((a, end))
                    if used == w:
                        rows.append((end, end))
                    break
                if self.text[i] == " ":
                    while i < end and self.text[i] == " ":
                        i += 1
                    rows.append((a, i))
                else:
                    i = cut or i
                    rows.append((a, i))
                a = i
                if a == end:
                    rows.append((a, a))
                    break
            start = end + 1
        return rows

    def draw(self):
        rows = self.wrap()
        out = "\x1b[?2026h\x1b[H\x1b[0m\x1b[J\x1b[3;1H\x1b[48;5;236m" + " " * self.COLS
        cy = cx = 0
        for r, (a, b) in enumerate(rows):
            s = self.text[a:b]
            while sum(map(width, s)) > self.COLS - 3:
                s = s[:-1]
            if a <= self.cur:
                cy, cx = r, min(sum(map(width, self.text[a : self.cur])), self.COLS - 2)
            mark = "\x1b[1m›\x1b[22m " if r == 0 else "  "
            out += f"\x1b[{4 + r};1H{' ' * self.COLS}\x1b[{4 + r};1H{mark}{s}"
        if not self.text:
            out += "\x1b[4;3H\x1b[2mAsk Codex to do anything\x1b[22m"
        out += f"\x1b[{4 + len(rows)};1H{' ' * self.COLS}\x1b[0m\x1b[{6 + len(rows)};3Hgpt · ~/x"
        out += f"\x1b[{4 + cy};{3 + cx}H\x1b[?25h\x1b[?2026l"
        self.screen.feed(out.encode())
        self.rec.check(self.screen, self.t)

    def key(self, kind, value, edit, gap=0.1):
        self.t += gap
        self.rec.press(Key(kind, value), self.t)
        edit()
        self.t += 0.01
        self.draw()
        for _ in range(8):
            self.t += 0.05
            self.rec.check(self.screen, self.t)

    def insert(self, s, kind="text", value=None):
        def edit():
            self.text = self.text[: self.cur] + s + self.text[self.cur :]
            self.cur += len(s)

        self.key(kind, value or s, edit)

    def cut(self, a, b, name):
        def edit():
            self.text, self.cur = self.text[:a] + self.text[b:], a

        self.key("key", name, edit)

    def move(self, to, name):
        self.key("key", name, lambda: setattr(self, "cur", to))

    def enter(self):
        def edit():
            self.text, self.cur = "", 0

        self.key("key", "enter", edit)


class Process(unittest.TestCase):
    def check(self, f):
        want = f.text
        self.assertEqual(f.rec.text, want)
        self.assertEqual(f.rec.cur, f.cur)
        f.enter()
        sub = f.sent[-1]
        self.assertEqual(sub.text, want)
        self.assertEqual(T.replay(sub.draft.events), want)
        return sub.draft.events

    def test_typing_backspace_and_timing(self):
        f = FakeCodex()
        for c in "fix teh":
            f.insert(c)
        f.cut(6, 7, "backspace")
        ev = self.check(f)
        self.assertEqual([e["op"] for e in ev], ["type"] * 7 + ["delete"])
        self.assertEqual(ev[1]["t"] - ev[0]["t"], 510)

    def test_word_delete_and_completion_come_from_the_screen(self):
        f = FakeCodex()
        for c in "read @al":
            f.insert(c)
        f.cut(5, 8, "tab")
        f.insert("alpha_file.py ", "key", "tab")
        f.cut(5, 19, "ctrl+w")
        f.insert("it")
        self.assertEqual([e["op"] for e in self.check(f)][8:], ["complete", "complete", "delete", "type"])

    def test_large_paste_is_stored_in_full(self):
        f = FakeCodex()
        f.insert("a")
        big = "x y\n" * 400
        f.insert("[Pasted Content 1600 chars]", "paste", big)
        f.insert("b")
        f.enter()
        self.assertEqual(f.sent[0].text, "a" + big + "b")
        self.assertEqual(T.replay(f.sent[0].draft.events), "a" + big + "b")

    def test_keys_in_a_dialog_are_not_typing(self):
        f = FakeCodex()
        f.insert("a")
        f.screen.feed(b"\x1b[?25l")
        f.key("text", "y", lambda: None)
        f.insert("b")
        self.assertEqual([e["ins"] for e in self.check(f)], ["a", "b"])

    def test_typing_on_before_the_box_is_cleared(self):
        f = FakeCodex()
        for c in "one":
            f.insert(c)
        f.rec.press(Key("key", "enter"), f.t + 0.1)
        f.rec.press(Key("text", "t"), f.t + 0.2)
        f.t += 0.21
        f.rec.check(f.screen, f.t)
        f.text, f.cur = "t", 1
        f.draw()
        f.insert("wo")
        self.assertEqual(f.sent[0].text, "one")
        self.assertEqual(T.replay(self.check(f)), "two")

    def test_cleared_draft_is_dropped(self):
        f = FakeCodex()
        f.insert("secret plan")
        f.cut(0, 11, "ctrl+c")
        f.insert("ok")
        self.check(f)
        self.assertEqual([s.text for s in f.sent], ["ok"])

    def test_random_edits(self):
        rnd = random.Random(1)
        words = ["fix", "the", "parser", "你好", "a", "performance", "，", "x" * 40, "😀", "don't"]
        for run in range(150):
            f = FakeCodex()
            f.insert("go ")
            for _ in range(40):
                r, n = rnd.random(), len(f.text)
                if r < 0.55:
                    f.insert(rnd.choice(words) + rnd.choice(["", " "]))
                elif r < 0.6 and f.text.count("\n") < 6:
                    f.insert("\n", "key", "ctrl+j")
                elif r < 0.72 and f.cur:
                    f.cut(f.cur - 1, f.cur, "backspace")
                elif r < 0.8 and f.cur:
                    a = len(f.text[: f.cur].rstrip())
                    a = max(f.text.rfind(" ", 0, a), f.text.rfind("\n", 0, a)) + 1
                    if a < f.cur:
                        f.cut(a, f.cur, "ctrl+w")
                elif r < 0.9:
                    f.move(max(0, f.cur - 1), "left")
                else:
                    f.move(max(f.text.rfind("\n", 0, f.cur), -1) + 1, "ctrl+a")
                if len(f.wrap()) > 22:
                    break
                self.assertEqual(f.rec.text, f.text, (run, f.sent))
            if f.text.strip():
                self.check(f)


if __name__ == "__main__":
    unittest.main()
