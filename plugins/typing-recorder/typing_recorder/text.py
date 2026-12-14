"""Text diffs, replay and masking. Positions and lengths count Unicode code points, as Python strings do."""
import getpass
import re

# An event: at `t` ms after the first one, remove `del` characters at `pos` and insert `ins` there; cursor then at `cur`.
# op: type | delete | paste | complete | undo | yank | history | replace | external | move


def diff(before, after, cursor):
    """The single edit between two sequences. The cursor settles which of several equal letters was typed."""
    most = min(len(before), len(after), max(0, len(after) - cursor))
    suffix = 0
    while suffix < most and before[-1 - suffix] == after[-1 - suffix]:
        suffix += 1
    most = min(len(before), len(after)) - suffix
    prefix = 0
    while prefix < most and before[prefix] == after[prefix]:
        prefix += 1
    return prefix, len(before) - suffix - prefix, after[prefix : len(after) - suffix]


def replay(events):
    text = ""
    for e in events:
        text = text[: e["pos"]] + e["ins"] + text[e["pos"] + e["del"] :]
    return text


# ------------------------------------------------------------ masking

MASK = "█"
try:
    _user = getpass.getuser()
except Exception:
    _user = ""

# Group 1, when present, is the part to hide; otherwise the whole match is.
_SENSITIVE = [
    re.compile(p, f)
    for p, f in [
        (r"\bsk-[\w-]{8,}", re.A),
        (r"\bhf_[A-Za-z0-9]{8,}", re.A),
        (r"\bgh[pousr]_[A-Za-z0-9]{8,}", re.A),
        (r"\bgithub_pat_\w{8,}", re.A),
        (r"\bAKIA[0-9A-Z]{12,}", re.A),
        (r"\bAIza[\w-]{20,}", re.A),
        (r"\bxox[baprs]-[\w-]{8,}", re.A),
        (r"\beyJ[\w-]{10,}\.[\w-]{10,}\.[\w-]{10,}", re.A),
        (r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)", re.A),
        (r"\bBearer\s+([\w.~+/-]{12,})", re.A | re.I),
        (r"(?:api[_-]?key|secret|token)[\"']?\s*[=:]\s*[\"']?([\w\-./+]{16,})", re.A | re.I),
        (r"(?:password|passwd)[\"']?\s*[=:]\s*[\"']?([^\s\"']{4,})", re.A | re.I),
        (r"://[^\s:@/]+:([^\s@/]+)@", re.A),
        (r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+", re.A),
    ]
    + ([(r"/(?:home|Users)/(%s)(?![\w-])" % re.escape(_user), re.A)] if len(_user) > 1 else [])
]


def _spans(text):
    """Where secrets, email addresses and the account name in home paths stand."""
    text = re.sub(r"[^\S\x00-\x7f]", " ", text)  # the patterns know only ASCII spaces
    return [m.span(1 if r.groups else 0) for r in _SENSITIVE for m in r.finditer(text)]


def _hide(c):
    return c if c.isspace() else MASK


def mask(text):
    """Replaces each sensitive character with █, so lengths and positions stay the same."""
    spans = _spans(text)
    if not spans:
        return text
    out = list(text)
    for a, b in spans:
        out[a:b] = map(_hide, out[a:b])
    return "".join(out)


def clip(s, limit):
    return s[:limit] + "…" if len(s) > limit else s


def mask_deep(value, limit):
    if isinstance(value, str):
        return clip(mask(value), limit)
    if isinstance(value, list):
        return [mask_deep(v, limit) for v in value]
    if isinstance(value, dict):
        return {k: mask_deep(v, limit) for k, v in value.items()}
    return value


def mask_events(events):
    """Masks a typing process. A secret typed key by key is spread over many events, and may have been deleted again
    before submit, so the text is rebuilt and checked whenever the person stops appending and once at the end."""
    ins = [list(e["ins"]) for e in events]
    text = []  # (character, event, index in that event's ins)

    def check():
        for a, b in _spans("".join(c for c, _, _ in text)):
            for c, e, i in text[a:b]:
                ins[e][i] = _hide(c)

    append_at, dirty = 0, False
    for k, e in enumerate(events):
        if e["op"] == "move":
            continue
        if dirty and (e["del"] or e["pos"] != append_at):
            check()
            dirty = False
        text[e["pos"] : e["pos"] + e["del"]] = [(c, k, i) for i, c in enumerate(e["ins"])]
        append_at = e["pos"] + len(e["ins"])
        dirty = dirty or bool(e["ins"])
    check()
    return [{**e, "ins": "".join(x)} for e, x in zip(events, ins)]
