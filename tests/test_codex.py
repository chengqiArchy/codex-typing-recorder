"""Types into the real Codex CLI through codex-typing, with a local stand-in for the model. Skipped without codex."""
import fcntl
import json
import os
import pty
import re
import select
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import termios
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

PLUGIN = Path(__file__).resolve().parent.parent / "plugins" / "typing-recorder"
sys.path.insert(0, str(PLUGIN))
from typing_recorder.terminal import Screen  # noqa: E402
from typing_recorder.text import replay  # noqa: E402


class Model(BaseHTTPRequestHandler):
    """RUNTOOL in the last message -> a shell command first, ASKTOOL -> one that needs approval,
    BADTOOL -> one that fails. SLOW -> three seconds before the answer."""

    def log_message(self, *_):
        pass

    def do_GET(self):
        self.send_response(404)
        self.end_headers()

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["content-length"])))
        last = json.dumps(body.get("input", [])[-1:])
        self.send_response(200)
        self.send_header("content-type", "text/event-stream")
        self.end_headers()
        n = time.time_ns()

        def send(kind, **data):
            self.wfile.write(f"event: {kind}\ndata: {json.dumps({'type': kind, **data})}\n\n".encode())
            self.wfile.flush()

        try:
            send("response.created", response={"id": f"r{n}"})
            if re.search("RUNTOOL|ASKTOOL|BADTOOL", last):
                args = {"cmd": "exit 3" if "BADTOOL" in last else "sleep 0.5; echo done > made.txt; cat made.txt"}
                if "ASKTOOL" in last:
                    args.update(sandbox_permissions="require_escalated", justification="Write it?")
                args = json.dumps(args)
                item = {"type": "function_call", "id": f"f{n}", "call_id": f"c{n}", "name": "exec_command", "arguments": args}
            else:
                if "SLOW" in last:
                    time.sleep(3)
                item = {"type": "message", "role": "assistant", "id": f"m{n}", "content": []}
                send("response.output_item.added", output_index=0, item=item)
                send("response.output_text.delta", item_id=f"m{n}", output_index=0, content_index=0, delta="Fine.")
                item = {**item, "content": [{"type": "output_text", "text": "Fine."}]}
            send("response.output_item.done", output_index=0, item=item)
            usage = {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15}
            send("response.completed", response={"id": f"r{n}", "usage": usage})
        except OSError:
            pass


class Terminal:
    def __init__(self, command, env, cwd, colors=True, rows=30, cols=100, line=0):
        self.colors = colors
        self.screen = Screen(rows, cols)
        self.screen.y = line
        self.sent = []  # (time, bytes)
        self.pid, self.fd = pty.fork()
        if self.pid == 0:
            os.chdir(cwd)
            os.execve(command[0], command, {**os.environ, **env, "TERM": "xterm-256color"})
        self.size(rows, cols)

    def size(self, rows, cols):
        fcntl.ioctl(self.fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
        self.screen.resize(rows, cols)

    def wait(self, seconds, until=None):
        end = time.monotonic() + seconds
        while (left := end - time.monotonic()) > 0:
            if until and re.search(until, self.text()):
                return True
            if not select.select([self.fd], [], [], min(left, 0.2))[0]:
                continue
            try:
                data = os.read(self.fd, 65536)
            except OSError:
                return False
            self.screen.feed(data)
            replies = [(b"\x1b[6n", f"\x1b[{self.screen.y + 1};{self.screen.x + 1}R".encode()), (b"\x1b[c", b"\x1b[?62;c"), (b"\x1b[?u", b"\x1b[?0u")]
            if self.colors:
                replies += [(b"\x1b]11;?", b"\x1b]11;rgb:1010/1010/1010\x1b\\"), (b"\x1b]10;?", b"\x1b]10;rgb:ee/ee/ee\x1b\\")]
            for ask, reply in replies:
                if ask in data:
                    os.write(self.fd, reply)
        return until is None

    def text(self):
        return "\n".join("".join(c[0] for c in row).rstrip() for row in self.screen.cells)

    def key(self, data, wait=0.15):
        self.sent.append((time.monotonic(), data))
        os.write(self.fd, data.encode())
        self.wait(wait)

    def type(self, text, gap=0.04):
        for c in text:
            self.key(c, gap)


# The fields of the Pi recorder, in its order, so that records from both can be read the same way.
# Only the version field differs: pi_version there, codex_version here.
RECORD = """schema id participant session project turn_index timestamp codex_version platform prompt images prev_answer
typing answer""".split()
TYPING = """replay_ok submit_ms since_prev_answer_ms agent_busy_at_start agent_busy_at_submit typed_chars pasted_chars
deleted_chars events""".split()
ANSWER = "status delivery model thinking delivered_s first_text_s end_s final_answer steps usage".split()
STEP = {
    "text": "kind round t_s end_s text".split(),
    "tool": "kind round t_s name input duration_s is_error result_chars".split(),
}


@unittest.skipUnless(shutil.which("codex"), "the Codex CLI is not installed")
class RealCodex(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Model)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def start(self, *args, config="", approval="never", sandbox="danger-full-access", server=None, **terminal):
        self.dir = Path(tempfile.mkdtemp(prefix="typing-"))
        self.addCleanup(shutil.rmtree, self.dir, True)
        home, cwd = self.dir / "home", self.dir / "work"
        cwd.mkdir()
        (cwd / "alpha_file.py").touch()
        (home / "typing-recorder").mkdir(parents=True)
        (home / "typing-recorder" / "config.json").write_text('{"participant": "p_test", "enabled": true, "tool_result_chars": 0}')
        (home / "config.toml").write_text(
            f'model = "gpt-5.5"\nmodel_provider = "mock"\napproval_policy = "{approval}"\nsandbox_mode = "{sandbox}"\n'
            f"check_for_update_on_startup = false\n{config}\n"
            f'[model_providers.mock]\nname = "mock"\nbase_url = "http://127.0.0.1:{self.server.server_port}/v1"\n'
            f'wire_api = "responses"\n[projects."{cwd}"]\ntrust_level = "trusted"\n'
            '[notice.model_migrations]\n"gpt-5.5" = "gpt-6-sol"\n'
        )
        self.env = {"CODEX_HOME": str(home)}
        self.env["TYPING_RECORDER_DIR"] = str(home / "typing-recorder")
        for c in (["marketplace", "add", str(PLUGIN.parent.parent)], ["add", "typing-recorder@typing-recorder"]):
            subprocess.run(["codex", "plugin", *c], env={**os.environ, **self.env}, check=True, capture_output=True)
        trust = "--dangerously-bypass-hook-trust"
        if server:
            # The server runs only hooks that were trusted, so do that first, as a person would.
            t = Terminal([shutil.which("codex")], self.env, cwd)
            self.assertTrue(t.wait(20, "Trust all"), t.text())
            t.wait(1)
            t.key("2", 0.5)
            t.key("\r", 3)
            t.key("\x03", 0.5)
            t.key("\x03", 5)
            os.waitpid(t.pid, 0)
            args = ("--remote", server, *args)
            process = subprocess.Popen(
                ["codex", "app-server", "--listen", server],
                cwd=cwd, env={**os.environ, **self.env}, stdout=subprocess.DEVNULL, stderr=open(self.dir / "server.log", "w"),
            )  # fmt: skip
            self.addCleanup(process.wait)
            self.addCleanup(process.kill)
            time.sleep(3)
        else:
            args = (trust, *args)
        command = [str(PLUGIN / "bin" / "codex-typing"), *args]
        self.term = Terminal(command, self.env, cwd, **terminal)
        self.addCleanup(self.kill)
        self.assertTrue(self.term.wait(20, "Ask Codex|Describe|›|Implement"), self.term.text())
        self.term.wait(1.5)
        return self.term

    def kill(self):
        try:
            os.kill(self.term.pid, signal.SIGKILL)
            os.waitpid(self.term.pid, 0)
        except (ProcessLookupError, ChildProcessError):
            pass

    def finish(self):
        t = self.term
        t.key("\x03", 0.5)
        t.key("\x03", 0.5)
        t.wait(8)
        files = list((self.dir / "home" / "typing-recorder" / "records").glob("*.jsonl"))
        self.assertEqual(len(files), 1, t.text())
        records = [json.loads(x) for x in files[0].read_text().splitlines()]
        for r in records:
            self.assertTrue(r["typing"]["replay_ok"], r["prompt"])
            self.assertEqual(replay(r["typing"]["events"]).strip(), r["prompt"])
            self.assertEqual((list(r), list(r["typing"]), list(r["answer"])), (RECORD, TYPING, ANSWER))
            for e in r["typing"]["events"]:
                self.assertEqual(list(e), ["t", "op", "pos", "del", "ins", "cur"])
            for s in r["answer"]["steps"]:
                self.assertEqual(list(s), STEP[s["kind"]])
            self.assertEqual(list(r["answer"]["usage"]), ["input", "output", "cache_read", "cache_write"])
        self.assertEqual(list((self.dir / "home" / "typing-recorder" / "live").iterdir()), [])
        return records

    def ops(self, record):
        out = []
        for e in record["typing"]["events"]:
            if not out or out[-1] != e["op"]:
                out.append(e["op"])
        return out

    def ordinary(self, **start):
        t = self.start(**start)
        first = len(t.sent)
        t.type("fix teh")
        t.key("\x7f")
        t.key("\x7f")
        t.type("he 你好 RUNTOOL")
        keys = t.sent[first:]
        t.key("\r", 3)
        t.type("see @alph", 0.06)
        t.wait(1)
        t.key("\t", 0.4)
        t.key("\x1b[200~" + "big line\n" * 200 + "\x1b[201~", 0.4)
        t.type("ok")
        t.key("\r", 2)
        t.type("word " * 30, 0.02)
        t.key("\x17")
        t.key("\n")
        t.type("last")
        t.key("\x01")
        t.type("the ")
        t.key("\r", 2)
        a, b, c = self.finish()
        self.assertEqual(a["prompt"], "fix the 你好 RUNTOOL")
        events = a["typing"]["events"]
        self.assertEqual([e["op"] for e in events], ["type"] * 7 + ["delete"] * 2 + ["type"] * 13)
        off = [abs(e["t"] - 1000 * (s[0] - keys[0][0])) for e, s in zip(events, keys)]
        self.assertLess(sorted(off)[len(off) // 2], 5, off)
        self.assertEqual([s["kind"] for s in a["answer"]["steps"]], ["tool", "text"])
        self.assertEqual(a["answer"]["model"], "mock/gpt-5.5")
        self.assertIs(a["answer"]["steps"][0]["is_error"], False)
        self.assertEqual((a["answer"]["status"], a["answer"]["final_answer"]), ("completed", "Fine."))
        self.assertEqual(self.ops(b), ["type", "complete", "paste", "type"])
        self.assertEqual(b["typing"]["pasted_chars"], 1800)
        self.assertEqual(b["prev_answer"], "Fine.")
        self.assertEqual(c["prompt"], "word " * 29 + "\nthe last")
        self.assertEqual(self.ops(c), ["type", "delete", "type", "move", "type"])

    def test_ordinary(self):
        self.ordinary()

    def test_terminal_without_colors(self):
        self.ordinary(colors=False)

    def test_inline_screen(self):
        self.ordinary(config="[tui]\nalternate_screen = \"never\"", line=12)

    def test_hooks_run_in_a_background_server(self):
        """Codex may keep one server for all windows: hooks then do not see this window's environment."""
        sock = Path(tempfile.mkdtemp(prefix="ty-")) / "s"
        self.addCleanup(shutil.rmtree, sock.parent, True)
        self.ordinary(server=f"unix://{sock}")

    def test_steer_queue_interrupt_and_commands(self):
        t = self.start()
        t.type("be SLOW")
        t.key("\r", 0.7)
        t.type("also this")
        t.key("\r", 0.7)
        t.type("then this")
        t.key("\t", 5)
        t.type("/status")
        t.key("\r", 1)
        t.type("drop me")
        t.key("\x03", 0.5)
        t.type("again SLOW")
        t.key("\r", 1)
        t.key("\x1b", 2)
        t.key("\x1b[A", 0.5)
        t.type("er")
        t.key("\r", 2)
        records = self.finish()
        got = [(r["prompt"], r["answer"]["delivery"], r["answer"]["status"]) for r in records]
        self.assertEqual(got[0][0], "be SLOW")
        self.assertEqual(got[1][:2], ("also this", "steer"))
        self.assertEqual(got[2][0], "then this")
        self.assertIn(("again SLOW", "prompt", "aborted"), got)
        self.assertNotIn("drop me", [g[0] for g in got])

    def test_approval_dialog_resize_and_kitty_keys(self):
        t = self.start(approval="on-request", sandbox="read-only")
        t.type("go ASKTOOL")
        t.key("\r", 2)
        self.assertRegex(t.text(), "(?i)yes|allow|approve")
        t.key("y", 3)
        t.type("a somewhat longer prompt that will wrap once the window is narrow")
        t.size(24, 50)
        t.wait(1)
        t.key("\x1b[13;2u")  # shift+enter
        t.key("\x1b[13;2:3u")
        t.type("more text in the narrow window, also wrapping")
        t.key("\x1b[119;5u")  # ctrl+w
        t.key("\x1b[13u", 2)
        a, b = self.finish()
        self.assertEqual(a["prompt"], "go ASKTOOL")
        self.assertEqual(b["prompt"], "a somewhat longer prompt that will wrap once the window is narrow\nmore text in the narrow window, also")

    def test_vim_mode(self):
        t = self.start(config="[tui]\nvim_mode_default = true")
        t.type("BADTOOL")
        t.key("\r", 2)
        t.type("one two three")
        t.key("\x1b", 0.4)
        for k in "bdw":
            t.key(k, 0.4)
        t.key("i", 0.4)
        t.type("four")
        t.key("\r", 2)
        bad, r = self.finish()
        self.assertIs(bad["answer"]["steps"][0]["is_error"], True)
        self.assertEqual(r["prompt"], "one two four")


if __name__ == "__main__":
    unittest.main()
