"""codex-typing: runs Codex unchanged inside a pseudo-terminal and records the prompts typed in it."""
import errno
import fcntl
import json
import os
import pty
import re
import select
import shutil
import signal
import sys
import termios
import time
import tty
import uuid
from pathlib import Path

from . import store
from .text import clip

HELP = """codex-typing [codex arguments]   start Codex and record the prompts you type
codex-typing rec                 state of the recorder
codex-typing rec on | off        start or stop recording, also for windows that are open
codex-typing rec show            the last record
codex-typing rec delete          delete the last record
codex-typing rec export [file]   write all records to one file"""

CONSENT = """Record your typing for research?

For each prompt you send, this saves on this computer:
  • every edit and its time, including text you deleted or pasted
  • the agent's answer and its tool calls (names and arguments)
Not saved: drafts you clear, / and ! commands, dialogs, anything outside this Codex window.
Nothing is uploaded. Common key formats, emails and your account name are masked, but masking
can miss things: do not type secrets. "codex-typing rec off" stops; "codex-typing rec delete" removes.
"""

# Codex subcommands that have no prompt box
NO_TYPING = {
    "exec", "e", "review", "login", "logout", "mcp", "plugin", "app-server", "remote-control", "completion", "update",
    "doctor", "sandbox", "debug", "apply", "a", "queue", "archive", "delete", "migrate-rollouts", "migrate-nfs-db",
    "unarchive", "cloud", "exec-server", "features", "help", "--help", "-h", "--version", "-V",
}  # fmt: skip


def main(argv):
    if argv[:1] == ["rec"]:
        return rec(argv[1:])
    codex = os.environ.get("CODEX_BIN") or shutil.which("codex")
    if not codex:
        sys.exit("codex-typing: codex was not found. Install the Codex CLI or set CODEX_BIN.")
    command = [codex, *argv]
    person_types = sys.stdin.isatty() and sys.stdout.isatty() and not (argv and argv[0] in NO_TYPING)
    if person_types and not os.environ.get(store.ENV_RUN):
        if "enabled" not in store.read_config():
            print(CONSENT)
            try:
                answer = input("Type yes to record, anything else to continue without: ")
            except (EOFError, KeyboardInterrupt):
                print()
                return 130
            store.set_enabled(answer.strip().lower() in ("y", "yes"))
        # Also when off, so that "rec on" takes effect in this window.
        return run(command)
    os.execv(codex, command)


# ------------------------------------------------------------ running Codex


class Recorder:
    """Everything that looks at the streams. A fault here ends the recording and never touches Codex."""

    def __init__(self, rows, cols):
        from .answers import Pairing
        from .composer import Composer
        from .terminal import Keys, Screen

        self.offset = time.time() - time.monotonic()
        self.live = store.open_live()
        config = store.read_config()
        out = store.RECORDS / f"{store.stamp()}_{uuid.uuid4().hex[:6]}.jsonl"
        self.keys, self.screen = Keys(), Screen(rows, cols)
        self.pairing = Pairing(self.live, out, config, lambda t: t + self.offset, os.getcwd())
        self.composer = Composer(self._submitted)
        self.composer.known = self.pairing.known
        self.backlog = bytearray()
        self.error = None
        self.count = 0  # submissions that were not commands
        self.pairing.start()

    def _submitted(self, sub):
        if sub.text.strip() and store.read_config().get("enabled"):
            self.count += sub.text.lstrip()[0] not in "/!"
            self.pairing.inbox.put(sub)

    def _guard(self, f, *args):
        if self.error is None:
            try:
                f(*args)
            except Exception as e:
                self.error = f"{type(e).__name__}: {e}"
                self.backlog.clear()

    def typed(self, data, t):
        # Without the alternate screen Codex draws below earlier output; its terminal query tells where that is.
        place = self.screen.asked and re.search(rb"\x1b\[(\d+);(\d+)R", data)
        if place:
            self._guard(self.screen.place, int(place[1]) - 1, int(place[2]) - 1)
        self._guard(lambda: [self.composer.press(k, t) for k in self.keys.feed(data)])

    def drawn(self, data):
        if self.error is None:
            self.backlog += data

    def work(self):
        """Reads a slice of the output, small enough not to delay the next key."""

        def step():
            part = bytes(self.backlog[:4096])
            del self.backlog[:4096]
            # Stop at the end of each frame so that no drawn state is skipped.
            for frame in part.replace(b"\x1b[?2026l", b"\x1b[?2026l\0").split(b"\0"):
                if frame:
                    self.screen.feed(frame)
                    self.composer.check(self.screen, time.monotonic())

        self._guard(step)

    def tick(self):
        self._guard(lambda: self.composer.check(self.screen, time.monotonic()))

    def resize(self, rows, cols):
        self._guard(self.screen.resize, rows, cols)

    def close(self):
        while self.backlog and self.error is None:
            self.work()
        self.pairing.stop()
        shutil.rmtree(self.live, ignore_errors=True)
        return self.error or self.pairing.unsaved


def _window():
    size = fcntl.ioctl(sys.stdin.fileno(), termios.TIOCGWINSZ, b"\0" * 8)
    return size, int.from_bytes(size[:2], sys.byteorder) or 24, int.from_bytes(size[2:4], sys.byteorder) or 80


def _write(fd, data):
    while data:
        try:
            data = data[os.write(fd, data) :]
        except BlockingIOError:
            select.select([], [fd], [])


def run(command):
    stdin, stdout = sys.stdin.fileno(), sys.stdout.fileno()
    size, rows, cols = _window()
    recorder, problem = None, None
    try:
        recorder = Recorder(rows, cols)
    except Exception as e:
        problem = f"{type(e).__name__}: {e}"
    pid, fd = pty.fork()
    if pid == 0:
        try:
            fcntl.ioctl(0, termios.TIOCSWINSZ, size)
            os.environ[store.ENV_RUN] = "1"
            os.execv(command[0], command)
        except Exception as e:
            os.write(2, f"codex-typing: {e}\r\n".encode())
        os._exit(127)

    os.set_blocking(fd, False)
    wake_r, wake_w = os.pipe()
    os.set_blocking(wake_w, False)
    signal.set_wakeup_fd(wake_w)
    signal.signal(signal.SIGWINCH, lambda *_: None)
    signal.signal(signal.SIGCHLD, lambda *_: None)
    for s in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(s, lambda n, _: os.kill(pid, n))

    saved = termios.tcgetattr(stdin)
    status = None
    to_codex = b""
    read_from = [stdin, fd, wake_r]
    try:
        tty.setraw(stdin)
        while True:
            busy = recorder and recorder.backlog
            wait = 0 if busy else 0.05 if recorder and recorder.composer.waiting() else None if status is None else 0
            ready, writable, _ = select.select(read_from, [fd] if to_codex else [], [], wait)
            if stdin in ready:
                now = time.monotonic()
                try:
                    data = os.read(stdin, 65536)
                except OSError:  # the terminal is gone; Codex gets SIGHUP
                    data = b""
                if data:
                    to_codex += data
                    writable = [fd]
                    if recorder:
                        recorder.typed(data, now)
                else:
                    read_from.remove(stdin)
            if to_codex and writable:
                try:
                    to_codex = to_codex[os.write(fd, to_codex) :]
                except BlockingIOError:
                    pass
                except OSError:
                    to_codex = b""
            if wake_r in ready:
                os.read(wake_r, 4096)
                try:
                    new, rows, cols = _window()
                    if new != size:
                        size = new
                        if recorder:
                            recorder.resize(rows, cols)
                        fcntl.ioctl(fd, termios.TIOCSWINSZ, size)
                except OSError:
                    pass
                if status is None:
                    done, code = os.waitpid(pid, os.WNOHANG)
                    status = code if done else None
            if fd in ready:
                try:
                    data = os.read(fd, 65536)
                except BlockingIOError:
                    continue
                except OSError as e:
                    if e.errno != errno.EIO:
                        raise
                    data = b""
                if not data:
                    break
                _write(stdout, data)
                if recorder:
                    recorder.drawn(data)
            elif busy:
                recorder.work()
            elif status is not None:  # exited, and everything it drew has been shown
                break
            elif recorder and not ready:
                recorder.tick()
    finally:
        termios.tcsetattr(stdin, termios.TCSADRAIN, saved)
        signal.set_wakeup_fd(-1)
        os.close(fd)
        if status is None:
            status = os.waitpid(pid, 0)[1]
        if recorder:
            problem = recorder.close()
    if recorder and store.read_config().get("enabled"):
        saved_now = recorder.pairing.saved
        if saved_now:
            print(f"Typing recorder: {saved_now} prompt{'s' * (saved_now > 1)} saved. See the last one: codex-typing rec show")
        elif recorder.count and not recorder.pairing.hooks:
            print(
                "Typing recorder: NOTHING was saved, because Codex did not run the plugin's hooks.\n"
                "In Codex, open /hooks and trust the two typing-recorder hooks."
            )
    if problem:
        print(f"Typing recorder stopped early: {problem}", file=sys.stderr)
    return os.WEXITSTATUS(status) if os.WIFEXITED(status) else 128 + os.WTERMSIG(status)


# ------------------------------------------------------------ codex-typing rec


def _sure(question):
    print(question)
    return input("Type yes to delete: ").strip().lower() in ("y", "yes")


def rec(args):
    cmd, rest = (args[0] if args else ""), args[1:]
    files = [f for f in store.record_files() if store.lines(f)]
    if cmd in ("on", "off") and not rest:
        store.set_enabled(cmd == "on")
        print("Typing recorder is on." if cmd == "on" else "Typing recorder is off. Saved records are kept.")
    elif cmd == "" and not rest:
        config = store.read_config()
        n = sum(len(store.lines(f)) for f in files)
        print(f"Typing recorder is {'on' if config.get('enabled') else 'off'} · {n} records · participant {config['participant']}")
        print(f"{store.RECORDS}\n\n{HELP}")
    elif cmd in ("show", "delete", "export") and not files:
        print("No records yet.")
    elif cmd == "show" and not rest:
        r = json.loads(store.lines(files[-1])[-1])
        k, a = r["typing"], r["answer"]
        tools = sum(s["kind"] == "tool" for s in a["steps"])
        print(f"Last record: {clip(r['prompt'], 300)}")
        print(
            f"typing {k['submit_ms'] / 1000:.1f} s · {len(k['events'])} events · typed {k['typed_chars']} · "
            f"deleted {k['deleted_chars']} · pasted {k['pasted_chars']}"
        )
        print(f"answer {a['status']} · {a['end_s'] if a['end_s'] is not None else '–'} s · {tools} tool calls")
        print(files[-1])
    elif cmd == "delete" and not rest:
        gone = store.lines(files[-1])[-1]
        if _sure(f"The last saved prompt:\n{clip(json.loads(gone)['prompt'], 300)}"):
            kept = store.lines(files[-1])  # read again: an open window may have added to it
            kept.remove(gone)
            store.rewrite(files[-1], kept)
            print("Deleted.")
    elif cmd == "export" and len(rest) < 2:
        every = [x for f in files for x in store.lines(f)]
        out = Path(rest[0] if rest else f"typing-{store.read_config()['participant']}-{store.stamp()}.jsonl").absolute()
        try:
            store.write_new(out, "\n".join(every) + "\n")
        except OSError as e:
            sys.exit(f"Export failed: {e}")
        print(f"Exported {len(every)} records to {out}\nRead the file before you share it.")
    else:
        print(HELP)
        return 2
    return 0
