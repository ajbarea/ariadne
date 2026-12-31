# The canonical copy is in techne (plugins/techne/skills/logging/templates/shared/); edit it
# there and run sync_logger.py, never a copy. The two switches below keep a repo's own ruff
# from rewriting the copy; techne's tests lint and format-check the canonical file without them.
# ruff: noqa
# fmt: off
"""One logger for every program: JSON lines in a private, rotated file, plain lines on stderr.

It plugs into the standard library's logging, so `logging.getLogger(__name__).info(...)` in any
module, and in any library, ends up in the same file. Only a program's entry point sets it up:

    import applog
    applog.setup("keryx", "1.4.0")

    log = logging.getLogger(__name__)
    log.info("listening on %s", path)                     # a plain call: event is null
    applog.event(log, logging.WARNING, "pane.claim_refused",
                 "the pane belongs to another session", pane="%1", owner="%7")
    with applog.unit(log, "corpus.fetched", source=url) as facts:
        facts["rows"] = fetch(url)                        # one line: outcome and duration_ms

Every line holds ts, level, target, event, message, service, version and run_id, then trace_id
and span_id when TRACEPARENT is valid, then its own fields with their real types. The keys and
limits are in log_schema.json; log_samples.jsonl holds what a writer in any language must produce.

- Logging never raises into the program, never writes to stdout and never changes an exit code. A
  line that cannot be written is named once on stderr and counted in the goodbye line.
- Several processes may share one file, which Python's own handlers do not support. Each line is one
  O_APPEND write, which a local Linux or macOS file system keeps whole, and a lock is tried, never
  waited for, to rotate. Windows, NFS and the Windows drives WSL mounts have no atomic append, so
  there (and on any Linux file system not known to be local) every write takes the lock; a line that
  does not get it in five seconds is given up and counted, never written over another. macOS network
  drives are not recognised: pass lock_writes=True.
- process.start and process.stop always reach the file, whatever the level. A run with a start and
  no stop was killed, or left through os._exit or exec, or is still running.
- A value under a name that looks secret is masked, in nested objects, raw header lists and the text
  of other objects too. A string or bytes value is searched only when it starts as JSON does: { or
  [, then a quote, another bracket, a number, null, true or false. In it a name counts as a key, as
  the first of a list, before =, or before : where a string or a line starts; prose such as "bad
  token: expired" stays. Other strings, message text, exception text and command lines are not
  searched for names.
- A token whose form its vendor publishes is masked wherever it stands in a line, on stderr too:
  sk-ant-, gh?_, github_pat_, AKIA and ASIA, xox?-, xapp-, xwfp-. A token cut short with its
  text is as well.
- A field that breaks the schema's type for its name (outcome="allow") is written as field.outcome.
- The exit code is not logged, since Python does not tell it to an exit handler. A program that ends
  with sys.exit("why") logs the reason itself.
- A forked child keeps its parent's run_id and says no goodbye. A child that starts afresh (a
  spawned worker) calls setup itself. multiprocessing catches a worker's
  exception and prints it, so no hook sees that crash: do a worker's work inside applog.unit, which
  logs how it ended.

Standard library only, Python 3.9 or newer.
"""

from __future__ import annotations

import atexit
import errno
import json
import logging
import os
import re
import stat
import sys
import threading
import time
import traceback
from collections import deque
from collections.abc import Callable, Iterable, Mapping, Set, ValuesView
from functools import lru_cache
from itertools import islice

if sys.platform == "win32":
    import msvcrt
else:
    import fcntl

__all__ = ["Log", "event", "log_dir", "secret_name", "setup", "unit"]

MAX_TEXT = 4096  # characters in one value
MAX_STACK = 16384  # characters in a traceback; its end, which names the error, is kept
MAX_ITEMS = 100  # entries in one list or object
MAX_DEPTH = 6  # objects inside objects
MAX_LINE = 131072  # bytes; past it the line's own fields go, and it says so
MASK = "[masked]"
LOCK_WAIT = 5.0  # seconds a write waits for the lock where every write takes it
HUNG = 5.0  # seconds one rotation may take before its lock counts as kept

# --- values ----------------------------------------------------------------------------------

# Published token forms. A name such as daily_highs_and_lows is none: GitHub's have 16 letters and
# digits in a row, or since 2026 an app's id and a JWT.
# research(2026-12): docs.github.com about-authentication-to-github (prefixes, ghs_APPID_JWT, no
# fixed length), docs.slack.dev/authentication/tokens, AWS IAM reference_identifiers (AKIA, ASIA),
# platform.claude.com admin-api-keys (sk-ant-admin01-).
_TOKEN = re.compile(
    r"sk-ant-[A-Za-z0-9_-]{16,}"
    r"|(?:gh[pousr]|github_pat)_(?:[A-Za-z0-9]{16,}|[A-Za-z0-9]+_eyJ)[A-Za-z0-9_.-]*"
    r"|x(?:ox[a-z]|app|wfp)[.-][A-Za-z0-9_.%-]{16,}"
    r"|A[KS]IA[0-9A-Z]{16}"
)
_TOKEN_START = re.compile(r"sk-ant-|gh[pousr]_|github_pat_|x(?:ox[a-z]|app|wfp)[.-]|A[KS]IA")
_IN_TOKEN = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_.%-"
_HINTS = (
    "sk-ant-", "ghp_", "gho_", "ghu_", "ghs_", "ghr_", "github_pat_", "xox", "xapp", "xwfp", "AKIA",
    "ASIA",
)  # fmt: skip


def _no_tokens(text: str) -> str:
    for hint in _HINTS:  # finding none costs far less than the pattern does
        if hint in text:
            return _TOKEN.sub(MASK, text)
    return text


def _head(text: str, limit: int) -> str:
    """The first limit characters. A token the cut goes through may be too short to be known by
    its form, so its start alone counts here."""
    text = text[:limit]
    whole = len(text.rstrip(_IN_TOKEN))
    begun = _TOKEN_START.search(text, whole)
    return text[: begun.start()] + MASK if begun else text


_SECRET = {
    "password", "passwd", "passphrase", "passcode", "pwd", "secret", "token", "apikey",
    "authorization", "cookie", "cred", "creds", "credential", "credentials", "bearer", "jwt", "otp",
    "dsn", "accesskey", "secretkey", "privatekey",
}  # fmt: skip
_SECRETS = {"passwords", "passphrases", "secrets", "tokens", "apikeys", "cookies"}
_ENDINGS = ("password", "passwd", "passphrase", "secret", "token", "apikey")  # PGPASSWORD
_SECRET_PAIRS = {
    ("api", "key"), ("private", "key"), ("access", "key"), ("secret", "key"), ("signing", "key"),
    ("encryption", "key"), ("auth", "key"), ("master", "key"), ("session", "key"), ("ssh", "key"),
    ("account", "key"), ("shared", "key"), ("auth", "header"), ("connection", "string"),
    ("database", "url"), ("db", "pass"), ("smtp", "pass"), ("mail", "pass"), ("user", "pass"),
    ("admin", "pass"), ("root", "pass"), ("ftp", "pass"), ("proxy", "pass"), ("login", "pass"),
}  # fmt: skip
# After the secret word, one of these describes the secret instead of holding it: token_count.
_DESCRIBES = {
    "count", "counts", "len", "length", "size", "type", "types", "name", "names", "kind", "path",
    "paths", "file", "files", "dir", "env", "var", "field", "label", "limit", "budget", "usage",
    "total", "prefix", "hint", "present", "exists", "missing", "set", "ok", "expiry", "expires",
    "ttl", "scope", "scopes", "id", "ids", "per", "char", "chars", "index", "position", "offset",
    "status", "valid", "source", "age", "cost", "rate", "loss", "accuracy",
}  # fmt: skip
_WORD = re.compile(r"[A-Z]+(?=[A-Z][a-z])|[A-Z]?[a-z]+|[A-Z]+|\d+")


@lru_cache(maxsize=4096)
def secret_name(name: str) -> str:
    """ "one" when a field of this name would hold a secret, "many" for a plural (tokens), which
    may also be a count, and "" for any other name."""
    words = [w.lower() for w in _WORD.findall(name)]
    one = many = -1  # where the last secret word of each kind stands
    for i, word in enumerate(words):
        pair = (words[i - 1], word) if i else ("", "")
        if word in _SECRET or word.endswith(_ENDINGS) or pair in _SECRET_PAIRS:
            one = i
        elif word.endswith("s") and (
            word in _SECRETS
            or word[:-1].endswith(_ENDINGS)
            or (pair[0], word[:-1]) in _SECRET_PAIRS
        ):
            many = i
    if _DESCRIBES & set(words[max(one, many) + 1 :]):
        return ""
    return "one" if one >= 0 else "many" if many >= 0 else ""


def _cut(text: str, limit: int = MAX_TEXT) -> str:
    if len(text) > limit:
        text = f"{_head(text, limit)}[cut, {limit} of {len(text)} characters]"
    if not text.isascii():
        # Half a surrogate pair (an undecodable file name) is no valid text to a JSON reader.
        text = text.encode("utf-8", "backslashreplace").decode("utf-8")
    return text


def _text(value: object) -> str:
    try:
        # str() of a str Enum is its member's name; what it stands for is its value.
        return _cut(str.__str__(value) if isinstance(value, str) else str(value))
    except Exception as e:
        return f"[{type(value).__name__}: str() raised {type(e).__name__}]"


# In a text, a name and what stands between it and its value: password=, "token": and, as raw
# headers are kept, ('Authorization', with any spaces and line ends, which a string inside a
# string holds as a backslash and a letter. Their number is bounded to keep the search linear.
_GAP = r"\s*(?:\\+[nrt]\s*){0,8}"
_NAME_IN_TEXT = re.compile(
    rf"""(?:(?<![\w.-])([\w.-]+)(\\*["'])?|(["'])([\w .-]+)\\*\3){_GAP}([:=]){_GAP}"""
    rf"""|[(\[]{_GAP}[bBuU]?(\\*["'])([\w .-]+)\6{_GAP}(,){_GAP}"""
)
_NEXT = r"[ \t]+[\w.-]+=[^\s=,)\]}>]"  # name=value after a space; s3cr3t== is no name
_ENDS = rf"(?=[ \t]*(?:[,)\]}}>\r\n]|\\+[nr]|\Z)|{_NEXT})"
# A quoted value counts as one only when it surely ends: in a string inside a string (JSON in a
# field) a quote may belong to the secret, and then all that follows is taken.
_QUOTED = re.compile(
    r"""[bBuUrR]{0,2}(?:(?:'(?:[^'\\]|\\[^\\]|\\{2,}(?![\\"']))*(?:'|\\?\Z)"""
    r"""|"(?:[^"\\]|\\[^\\]|\\{2,}(?![\\"']))*(?:"|\\?\Z))"""
    rf"""{_ENDS}|\\*["'].*)""",
    re.S,
)
_UNSET = r"""None|null|[Tt]rue|[Ff]alse|(\\*["'])\1"""
_SHOWN = {  # values that hide nothing: an unset one, and under a plural a count
    "one": re.compile(f"(?:{_UNSET}){_ENDS}"),
    "many": re.compile(rf"(?:{_UNSET}|-?\d+(?:\.\d+)?){_ENDS}"),
}
# Where a value without quotes ends is not certain once it opens a bracket or meets an escaped line
# end, so all that follows is taken.
_BARE = {
    # name=value ends at the next name or a bracket
    "=": re.compile(r"(?:(?!,\s*[\w.-]+\s*=|\\[nr])[^)\]}(\[{\n])*(?:(?:[(\[{]|\\[nr]).*)?", re.S),
    ":": re.compile(r"[^\n(\[{]*(?:[(\[{].*)?", re.S),  # name: value at the end of the line
    ",": re.compile(r"(?:(?!\\[nr])[^,)\]}(\[{\n])*(?:(?:[(\[{]|\\[nr]).*)?", re.S),
}


_IN_STRING = re.compile(r'(?:[^"\\]|\\.)*', re.S)  # the rest of the JSON string a value stands in


def _is_json(text: str) -> bool:
    try:
        json.loads(text)
        return True
    except (ValueError, RecursionError):
        return False


def _starts(before: str) -> bool:
    """Whether a name after this text is the first of a string, a line or an object."""
    before = before.rstrip(" \t")
    return before[-1:] in tuple("\"'{\r\n\\") or before[-2:] in ("\\n", "\\r", "\\t")


def _scrubbed(text: str, body: bool = False) -> str:
    """text with what follows a secret-looking name masked. A value whose end is not certain is
    masked to the end of the text (see _BARE). In a JSON body a name without quotes is part of a
    string: before a colon it may be prose, and if the whole text is JSON its value ends with that
    string."""
    out, done, at, valid = [], 0, 0, None
    while True:
        found = _NAME_IN_TEXT.search(text, at)
        if found is None:
            return "".join(out) + text[done:]
        bare, quote, _, quoted, mark, _, first, comma = found.groups()
        start = found.end()  # of the value
        # After a plain name go on from its separator: with no value there, the gap before the
        # next name may hold the line end that name is read by (login:\\ntoken=).
        at = found.end(5 if mark else 8)
        kind = secret_name(bare or quoted or first)
        if (
            not kind
            and bare
            and bare[0] in "nrt"
            and text[found.start() - 1 : found.start()] == "\\"
        ):
            kind = secret_name(bare[1:])  # its first letter ends an escaped line end: \\ncookie:
        if not kind or _SHOWN[kind].match(text, start):
            continue
        value = None
        if body and bare and not quote:
            if mark == ":" and not _starts(text[: found.start()]):
                continue
            valid = _is_json(text) if valid is None else valid
            if valid:
                value = _IN_STRING.match(text, start)
                if value and _SHOWN[kind].match(value.group()):
                    continue
        value = value or _QUOTED.match(text, start)
        taken = value or _BARE[mark or comma].match(text, start)
        end = taken.end() if taken else start
        if body and not value and mark == "=" and text[end : end + 1] in tuple(")]}"):
            valid = _is_json(text) if valid is None else valid
            if not valid:  # cut short: the bracket may be the secret's own
                end = len(text)
        if not text[start:end].strip():
            continue
        out += [text[done:start], MASK]
        done = at = end


def _searched(text: str, whole: str = "", body: bool = False) -> str:
    """text cut as any value is, with the values under secret-looking names in it masked. whole is
    the size of the value, when text is only its start."""
    if len(text) > MAX_TEXT:
        whole = whole or f"{len(text)} characters"
    head = _head(text, MAX_TEXT) if whole else text
    head = _cut(_scrubbed(head, body), 2 * MAX_TEXT)
    return f"{head}[cut, {MAX_TEXT} of {whole}]" if whole else head


def _object(value: object) -> str:
    """The text of an object this module has no JSON for, such as a dataclass or a namespace."""
    try:
        return _searched(str(value))
    except Exception:
        return _text(value)  # it says what str() raised


# What a JSON body starts with, and a tag ([ERROR]), a template ({name}) or a path does not.
_JSON_TEXT = re.compile(
    rf"""\ufeff?[ \t\r\n]*[{{\[]{_GAP}(?:[bBuU]?\\*["']|[{{\[(\]}}]|-?\d"""
    r"""|(?:null|true|false|None|True|False)\b)"""
)


def _key(name: object) -> str:
    return _text(name.decode("latin-1") if isinstance(name, bytes) else name)


_LISTS = (list, tuple, deque, Set, ValuesView)


def _pairs(value: object) -> Iterable | None:
    """The names and values of anything that maps one to the other: a dict, the headers of an
    HTTP library, a named tuple."""
    if isinstance(value, tuple):
        names = getattr(value, "_fields", None)
        return list(zip(names, value)) if isinstance(names, tuple) else None
    cls = type(value)
    if isinstance(value, Mapping) or all(
        callable(getattr(cls, m, None)) for m in ("items", "keys")
    ):
        return value.items()  # ty: ignore[missing-attribute]
    return None


def _items(pairs: Iterable, value: object, one: Callable[[object, object], object]) -> dict:
    """An object's entries, each made by one(name, value), and how many were left out."""
    first = list(islice(pairs, MAX_ITEMS + 1))
    out = {_key(k): one(k, v) for k, v in first[:MAX_ITEMS]}
    if len(first) > MAX_ITEMS:
        # Only a real mapping's length is sure to be the number of its names.
        count = len(value) if isinstance(value, (Mapping, tuple)) else "more"
        out["[cut]"] = f"{MAX_ITEMS} of {count} items"
    return out


def _masked(value: object, many: bool, depth: int) -> object:
    """What may be shown of a value under a secret-looking name: that it is unset, and under a
    plural a count (tokens: 512), alone or by name."""
    if value is None or isinstance(value, bool) or (isinstance(value, str) and not value):
        return value
    if many and isinstance(value, (int, float)):
        return _clean(value)
    pairs = _pairs(value) if many else None
    if pairs is None:
        return MASK
    if depth >= MAX_DEPTH:
        return "[too deep]"
    return _items(pairs, value, lambda k, v: _masked(v, secret_name(_key(k)) != "one", depth + 1))


def _named(name: object, value: object, depth: int) -> object:
    """A field's value, masked when its name looks secret."""
    try:
        kind = secret_name(_key(name))
        return _masked(value, kind == "many", depth) if kind else _clean(value, depth)
    except Exception as e:  # a value that changes while it is read, or whose methods raise
        return f"[{type(value).__name__}: {type(e).__name__} while it was read]"


def _clean(value: object, depth: int = 0) -> object:
    """value as JSON holds it: numbers, booleans and null keep their type, the rest is text."""
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, str):
        # The first test alone settles almost every string, and costs less than the pattern.
        if value[:1] in "{[ \t\r\n\ufeff" and _JSON_TEXT.match(value):
            return _searched(str.__str__(value), body=True)
        return _text(value)
    scalar = getattr(value, "item", None) if type(value).__module__ == "numpy" else None
    if callable(scalar) and getattr(value, "ndim", None) == 0:
        return _clean(scalar(), depth + 1) if depth <= MAX_DEPTH else _text(value)
    if isinstance(value, int):
        number = int(value)
        return number if -(2**63) <= number < 2**64 else _text(number)
    if isinstance(value, float):
        number = float(value)
        return number if number - number == 0 else str(number)  # JSON has no nan or inf
    if isinstance(value, (bytes, bytearray)):
        shown = bytes(value[: MAX_TEXT + 1]).decode("utf-8", "backslashreplace")
        whole = f"{len(value)} bytes" if len(value) > MAX_TEXT else ""
        if _JSON_TEXT.match(shown):
            return _searched(shown, whole, body=True)
        if not whole:
            return _cut(shown)
        return f"{_cut(_head(shown, MAX_TEXT), 2 * MAX_TEXT)}[cut, {MAX_TEXT} of {whole}]"
    pairs = _pairs(value)
    if pairs is not None:
        if depth >= MAX_DEPTH:
            return "[too deep]"
        return _items(pairs, value, lambda k, v: _named(k, v, depth + 1))
    if isinstance(value, _LISTS):
        if isinstance(value, tuple) and _secret_pair(value):
            return _item(value, depth + 1)
        if depth >= MAX_DEPTH:
            return "[too deep]"
        items = [_item(v, depth + 1) for v in islice(value, MAX_ITEMS)]
        if isinstance(value, (set, frozenset)):
            items.sort(key=str)  # a set has no order; the same set reads the same each run
        if len(value) > MAX_ITEMS:
            items.append(f"[cut, {MAX_ITEMS} of {len(value)} items]")
        return items
    if isinstance(value, BaseException):
        return _cut(f"{_kind(type(value))}: {_text(value)}")
    date = getattr(value, "isoformat", None)
    return _text(date()) if callable(date) else _object(value)


def _secret_pair(value: object) -> bool:
    return (
        isinstance(value, (tuple, list))
        and len(value) == 2
        and isinstance(value[0], (str, bytes))
        and secret_name(_key(value[0])) != ""
    )


def _item(value: object, depth: int) -> object:
    """One entry of a list. A pair with a secret's name first, as HTTP libraries keep raw
    headers, is masked like a field."""
    if isinstance(value, (tuple, list)) and _secret_pair(value):
        return [_key(value[0]), _named(value[0], value[1], depth)]
    return _clean(value, depth)


def _kind(cls: type) -> str:
    """The class's name as an exception's type: ValueError, json.decoder.JSONDecodeError."""
    where = cls.__module__
    return cls.__qualname__ if where in ("builtins", "__main__") else f"{where}.{cls.__qualname__}"


# --- one line --------------------------------------------------------------------------------

# What the logging module itself keeps on a record, whatever this Python's version puts there.
_RECORD = set(logging.makeLogRecord({}).__dict__) | {"message", "asctime", "taskName"}
_CORE = ("ts", "level", "target", "event", "message", "service", "version")
_HEX = {
    "trace_id": re.compile(r"(?!0{32})[0-9a-f]{32}"),
    "span_id": re.compile(r"(?!0{16})[0-9a-f]{16}"),
}
_TRACEPARENT = re.compile(r"00-((?!0{32})[0-9a-f]{32})-((?!0{16})[0-9a-f]{16})-[0-9a-f]{2}")


# The fields the schema gives a type. A caller's value that breaks it is written as field.<name>.
_TYPED = {
    "outcome": lambda v: v in ("success", "failure", "cancelled"),
    "duration_ms": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0,
    "exception.type": lambda v: isinstance(v, str) and v != "",
    "exception.message": lambda v: isinstance(v, str),
    "exception.stacktrace": lambda v: isinstance(v, str),
}


def _level(number: int) -> str:
    for least, name in ((50, "CRITICAL"), (40, "ERROR"), (30, "WARN"), (20, "INFO"), (10, "DEBUG")):
        if number >= least:
            return name
    return "TRACE"


def _own(fields: dict, key: str) -> bool:
    """A field of this name fits, so it stands in for the program's own id."""
    value = fields.get(key)
    if key in _HEX:
        return isinstance(value, str) and _HEX[key].fullmatch(value) is not None
    if isinstance(value, int):
        return not isinstance(value, bool)  # a CI run's id is a number
    return isinstance(value, str) and value != ""


def _entry(record: logging.LogRecord, log: Log) -> dict:
    """The line for one record, as an object ready for JSON."""
    fields = {k: v for k, v in record.__dict__.items() if k not in _RECORD and k[:1] != "_"}
    name = fields.pop("event", None)
    if isinstance(fields.get("fields"), dict):
        fields.update(fields.pop("fields"))
        if name is None:
            name = fields.pop("event", None)
    try:
        message = record.getMessage()
    except Exception as e:  # the arguments do not fit the text: the line is kept, and says why
        message = _text(record.msg)
        fields["log_error"] = f"{type(e).__name__}: {e}"
        fields["log_args"] = record.args
    seconds, ms = divmod(int(record.created * 1000), 1000)
    line = {
        "ts": f"{time.strftime('%Y-%m-%dT%H:%M:%S', time.gmtime(seconds))}.{ms:03d}Z",
        "level": _level(record.levelno),
        "target": _text(record.name),
        # null, not a name made from the message: a made-up name would change with the wording,
        # and a filter could not tell it from one somebody chose.
        "event": _text(name) if name not in (None, "") else None,
        "message": _cut(message),
        "service": log.service,
        "version": log.version,
        "run_id": log.run_id,
        **log.trace,
    }
    if _own(fields, "trace_id"):
        line.pop("span_id", None)  # ours is no span of that trace
    for key in ("run_id", "trace_id", "span_id"):  # a line about another run or span names it
        if _own(fields, key) and (key != "span_id" or "trace_id" in line):
            line[key] = _text(fields.pop(key))
    failure = _exception(record)
    for key, value in fields.items():
        shown = _no_tokens(_text(key))  # here, so that two such names do not become one
        if shown in _CORE or shown in _HEX or shown == "run_id" or shown in failure:
            shown = f"field.{shown}"
        value = _named(key, value, 0)
        if shown in _TYPED and not _TYPED[shown](value):
            shown = f"field.{shown}"
        while shown in line:
            shown = f"field.{shown}"
        line[shown] = value
    line.update(failure)
    return line


def _tail(text: str, limit: int) -> str:
    return f"[cut, last {limit} of {len(text)} characters]{text[-limit:]}"


def _exception(record: logging.LogRecord) -> dict:
    found: dict = {}
    info = record.exc_info
    stack = record.exc_text or ""  # what a QueueHandler leaves of an exception
    if isinstance(info, tuple) and info[0] is not None:
        found["exception.type"] = _kind(info[0])
        found["exception.message"] = _text(info[1]) if info[1] is not None else ""
        try:
            stack = "".join(traceback.format_exception(*info))
        except Exception as e:
            stack = f"[the traceback could not be read: {type(e).__name__}]"
    if stack:
        stack = _no_tokens(stack)  # before the cut: the end of a token has no prefix to know it by
        if len(stack) > MAX_STACK:
            stack = _tail(stack, MAX_STACK)
        found["exception.stacktrace"] = _cut(stack, MAX_STACK + 100)
    if record.stack_info:
        found["code.stacktrace"] = _cut(record.stack_info, MAX_STACK)
    return found


def _dump(line: dict) -> bytes:
    # ASCII only: a reader that splits on U+2028 or U+0085, as str.splitlines does, still gets
    # one line.
    text = json.dumps(line, separators=(",", ":"), allow_nan=False)
    return _no_tokens(text).encode("ascii") + b"\n"


def _json(line: dict) -> bytes:
    data = _dump(line)
    if len(data) > MAX_LINE:
        said = f"the line was {len(data)} bytes, over {MAX_LINE}; its own fields were left out"
        keep = {k: line[k] for k in (*_CORE, "run_id", *_HEX, *_TYPED) if k in line}
        data = _dump({**keep, "log_error": said})
        if len(data) > MAX_LINE:  # long texts outside ASCII, at up to 12 bytes a character
            keep = {k: _cut(v, 1000) if isinstance(v, str) else v for k, v in keep.items()}
            stack = line.get("exception.stacktrace")
            if stack:
                keep["exception.stacktrace"] = _tail(_no_tokens(stack), 1000)
            data = _dump({**keep, "log_error": f"{said}, and its texts cut to 1000 characters"})
    return data


_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]")
_CONTROL_IN_STACK = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")


def _escaped(found: re.Match) -> str:
    return found.group().encode("unicode_escape").decode("ascii")


def _plain(line: dict, record: logging.LogRecord) -> str:
    """The same line for a person: local time, level, target, message, key=value. A control
    character is escaped, so no logged text can start a line of its own or drive the terminal."""
    parts = []
    for key, value in line.items():
        if key in _CORE[:3] or key in ("message", "service", "version", "run_id", *_HEX):
            continue
        if key.endswith(".stacktrace") or (key == "event" and value in (None, line["message"])):
            continue
        shown = value if isinstance(value, str) else json.dumps(value)
        if isinstance(value, str) and (not value or re.search(r"[\s\"=]", value)):
            shown = json.dumps(value, ensure_ascii=False)
        parts.append(f" {_CONTROL.sub(_escaped, key)}={_CONTROL.sub(_escaped, shown)}")
    when = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(record.created))
    text = f"{when} {line['level']:<5} {line['target']}: {line['message']}"
    text = _CONTROL.sub(_escaped, text) + "".join(parts)
    for key in ("exception.stacktrace", "code.stacktrace"):
        for row in line.get(key, "").splitlines():
            text += "\n  " + _CONTROL_IN_STACK.sub(_escaped, row)
    return text


# --- where lines go --------------------------------------------------------------------------


def _say(text: str) -> None:
    """Write to sys.stderr as it is now, so a redirect is followed. Raises when it cannot."""
    text = _no_tokens(text)
    stream = sys.stderr
    if stream is None:
        return
    try:
        try:
            stream.write(text)
        except UnicodeEncodeError:  # a redirect to a file in a narrower encoding
            coding = getattr(stream, "encoding", None) or "ascii"
            stream.write(text.encode(coding, "backslashreplace").decode(coding))
        stream.flush()
    except OSError:
        _discard(stream)
        raise


def _discard(stream) -> None:
    """Empty a stream that failed. Text left in its buffer would fail again when Python flushes
    it at exit, and turn the program's exit code into 120."""
    try:
        fd = stream.fileno()
        hole = os.open(os.devnull, os.O_WRONLY)
        try:
            kept = os.dup(fd)
            try:
                os.dup2(hole, fd)
                stream.flush()
            finally:
                os.dup2(kept, fd)
                os.close(kept)
        finally:
            os.close(hole)
    except Exception:
        pass  # no file under it, so nothing for the exit to flush


class _Stderr(logging.Handler):
    def __init__(self, log: Log) -> None:
        super().__init__()
        self.log = log

    def emit(self, record: logging.LogRecord) -> None:
        try:
            _say(_plain(_entry(record, self.log), record) + "\n")
        except Exception as e:
            self.log.problem(e, lost=False)


# Linux file systems on this machine's own disks or memory, where a write under O_APPEND lands whole
# (open(2) says NFS does not do that; the 9p mount of a Windows drive in WSL was measured not to).
_LOCAL = {
    "ext2", "ext3", "ext4", "xfs", "btrfs", "zfs", "f2fs", "bcachefs", "tmpfs", "ramfs",
    "overlay",
}  # fmt: skip


def _needs_lock(path: str) -> bool:
    """Whether two processes appending to path at once can damage each other's lines."""
    if sys.platform == "win32":
        return True
    if not sys.platform.startswith("linux"):
        return False
    try:
        where = os.path.realpath(path)
        best, kind = "", ""
        with open("/proc/self/mountinfo", encoding="utf-8", errors="surrogateescape") as mounts:
            for row in mounts:
                left, _, right = row.partition(" - ")
                point = re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), left.split()[4])
                if (where + "/").startswith(point.rstrip("/") + "/") and len(point) >= len(best):
                    best, kind = point, right.split()[0]
        return kind not in _LOCAL
    except (OSError, IndexError):
        return True


class _Busy(Exception):
    """Another process holds the lock. Not an OSError: Python gives BlockingIOError to several
    error numbers, and only a held lock may read as one."""


class _File(logging.Handler):
    """JSON lines in one file, mode 0600, renamed to FILE.1 .. FILE.keep as it fills."""

    def __init__(self, log: Log, path: str, max_bytes: int, keep: int, lock_writes: bool) -> None:
        super().__init__()
        self.log, self.path = log, os.path.realpath(path)  # a linked log rotates where it lives
        path = self.path
        self.max_bytes, self.keep, self.lock_writes = max(1, max_bytes), max(1, keep), lock_writes
        self.lock_path = os.path.join(os.path.dirname(path), f".{os.path.basename(path)}.lock")
        self._fd: int | None = None
        self._id = (0, 0)
        self._patience = LOCK_WAIT
        self._waiting: deque[bytes] = deque()
        self._writer = 0  # the thread that is writing now
        self._held: int | None = None  # the lock file's descriptor, from opening to unlocking
        self._pid = os.getpid()

    def emit(self, record: logging.LogRecord) -> None:
        if os.getpid() != self._pid:
            self._forked()
        try:
            self._waiting.append(_json(_entry(record, self.log)))
        except Exception as e:
            self.log.problem(e, lost=True)
        # Other threads wait at the handler's lock, so only a signal handler that logs while its
        # own thread is writing gets here with that thread's number: its line goes after this one.
        me = threading.get_ident()
        while self._waiting and self._writer != me:
            self._writer = me
            try:
                while self._waiting:
                    self._put(self._waiting.popleft())
            except Exception as e:
                self.log.problem(e, lost=True)
            finally:
                self._release()  # an interrupt can land between taking the lock and any other try
                self._writer = 0

    def _forked(self) -> None:
        """In a forked child: what the parent's threads were in the middle of is theirs."""
        self._pid, self._writer = os.getpid(), 0
        self._waiting.clear()
        held, self._held = self._held, None
        try:
            # Closed, not unlocked: the lock is the parent's. A child that closed every descriptor
            # may have been given the number again for a file of its own.
            if held is not None and os.path.samestat(os.fstat(held), os.stat(self.lock_path)):
                os.close(held)
        except OSError:
            pass

    def _put(self, data: bytes) -> None:
        if self.lock_writes:
            self._write_locked(data)
        else:
            self._write(self._ready(len(data)), data)

    def close(self) -> None:
        self._drop()
        super().close()

    def _ours(self) -> bool:
        """The descriptor still is the log: a program that closes every descriptor, as a daemon
        does, may have been given its number again for a file of its own."""
        try:
            found = os.fstat(self._fd) if self._fd is not None else None
        except OSError:
            return False
        return found is not None and (found.st_dev, found.st_ino) == self._id

    def _drop(self) -> None:
        fd = self._fd if self._ours() else None
        self._fd = None
        if fd is not None:
            os.close(fd)

    def _open(self) -> os.stat_result:
        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND
        flags |= getattr(os, "O_BINARY", 0)  # Windows: no \r\n
        try:
            self._fd = os.open(self.path, flags, 0o600)
        except FileNotFoundError:
            os.makedirs(os.path.dirname(self.path), mode=0o700, exist_ok=True)
            self._fd = os.open(self.path, flags, 0o600)
        if self._fd <= 2 and sys.platform != "win32":  # the program began with stderr closed:
            low, self._fd = self._fd, fcntl.fcntl(self._fd, fcntl.F_DUPFD_CLOEXEC, 3)
            os.close(low)  # what is written to stderr must not land in the log
        found = os.fstat(self._fd)
        if sys.platform != "win32" and stat.S_ISREG(found.st_mode) and found.st_mode & 0o077:
            try:
                os.fchmod(self._fd, 0o600)  # a file from before this logger
            except OSError:
                pass  # another user's file: it is theirs to close
        self._id = (found.st_dev, found.st_ino)
        return found

    def _full(self, found: os.stat_result, size: int) -> bool:
        return bool(found.st_size) and found.st_size + size > self.max_bytes

    def _ready(self, size: int) -> int:
        """The current file, opened again when another process has renamed it, rotated when full."""
        try:
            found = os.stat(self.path)
        except FileNotFoundError:
            found = None
        if found is None or (found.st_dev, found.st_ino) != self._id or not self._ours():
            self._drop()
            found = self._open()
        if self._full(found, size):
            if self._rotate():
                self._drop()
                self._open()
            elif found.st_size > 10 * self.max_bytes and self._hung():
                held = OSError("another process keeps its lock, or there is none")
                self.log.problem(held, lost=False, what="the log is past ten times its size limit")
        assert self._fd is not None
        return self._fd

    def _rotate(self) -> bool:
        """Rename the full file unless another process is doing so; True when the path may now
        be a new file."""
        try:
            if not self._lock(0):
                return False
        except _Busy:
            return False  # this line goes to the file as it is
        try:
            os.utime(self.lock_path)  # held since now, for _hung
        except OSError:
            pass
        try:
            found = os.stat(self.path)
            if (found.st_dev, found.st_ino) == self._id:  # not renamed since it was found full
                self._shift()
            return True
        except FileNotFoundError:
            return True
        except OSError as e:
            self.log.problem(e, lost=False, what="the full log was not rotated")
            return False
        finally:
            self._release()

    def _hung(self) -> bool:
        """Whether the rotation another process holds the lock for began long ago. One takes
        milliseconds, but over 100 were seen on a busy machine: time enough for the others to write
        the file past ten times a small limit, with nothing wrong (techne#717). A time to come
        counts too: the clock was set back."""
        try:
            return abs(time.time() - os.stat(self.lock_path).st_mtime) > HUNG
        except OSError:
            return True

    def _shift(self) -> None:
        for n in range(self.keep, 0, -1):
            older = f"{self.path}.{n - 1}" if n > 1 else self.path
            try:
                os.replace(older, f"{self.path}.{n}")
            except FileNotFoundError:
                pass

    def _write_locked(self, data: bytes) -> None:
        """Open, rotate, write and close under the lock. The file is not held open between lines,
        since Windows refuses to rename an open one."""
        try:
            locked = self._lock(self._patience)
        except _Busy:
            self._patience = 0.05  # its holder hangs: do not stop the program at every line
            raise
        self._patience = LOCK_WAIT
        try:
            found = self._open()
            if locked and self._full(found, len(data)):
                self._drop()
                try:
                    self._shift()
                except OSError as e:  # a reader holds it open
                    self.log.problem(e, lost=False, what="the full log was not rotated")
                self._open()
            assert self._fd is not None
            self._write(self._fd, data)
        finally:
            self._drop()
            self._release()

    @staticmethod
    def _write(fd: int, data: bytes) -> None:
        written = os.write(fd, data)  # one write: another process's line cannot land inside it
        if written != len(data):  # the disk filled up: end the fragment, so the next line is whole
            os.write(fd, b"\n")
            raise OSError(f"only {written} of {len(data)} bytes fit")

    def _lock(self, wait: float) -> bool:
        """Take the lock, until _release. False when this folder or file system has none to give,
        which is said once; _Busy when another process keeps it."""
        until = time.monotonic() + wait
        try:
            fd = self._held = self._lock_file()
            while True:
                try:
                    if sys.platform == "win32":
                        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                    else:
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    return True
                except OSError as e:
                    if e.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                        raise
                    if time.monotonic() >= until:
                        raise _Busy("another process keeps the log's lock") from None
                time.sleep(0.001 + os.urandom(1)[0] / 128000)  # 1 to 3 ms, so no two keep step
        except OSError as e:
            self._release()
            self.log.problem(e, lost=False, what="the log has no lock, so it is not rotated")
            return False
        except _Busy:
            self._release()
            raise

    def _lock_file(self) -> int:
        flags = os.O_RDWR | os.O_CREAT
        try:
            return os.open(self.lock_path, flags, 0o600)
        except FileNotFoundError:
            os.makedirs(os.path.dirname(self.lock_path), mode=0o700, exist_ok=True)
            return os.open(self.lock_path, flags, 0o600)

    def _release(self) -> None:
        fd = self._held
        if fd is None:
            return
        try:
            if sys.platform == "win32":
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(fd, fcntl.LOCK_UN)  # by hand: a child forked meanwhile shares the lock
        except OSError:
            pass  # it was never locked
        self._held = None
        os.close(fd)


class _Tally(logging.Handler):
    """Counts warnings and errors by event, or by the text before its arguments go in, for the
    goodbye line."""

    def __init__(self) -> None:
        super().__init__(level=logging.WARNING)
        self.warnings = self.errors = 0
        self.about: dict[str, int] = {}

    def emit(self, record: logging.LogRecord) -> None:
        if record.levelno >= logging.ERROR:
            self.errors += 1
        else:
            self.warnings += 1
        name = getattr(record, "event", None)
        what = _no_tokens(_text(record.msg if name is None else name))[:200]
        if what not in self.about and len(self.about) >= 1000:
            what = "[other]"
        self.about[what] = self.about.get(what, 0) + 1


# --- one program -----------------------------------------------------------------------------


class Log:
    """What setup made: where the lines go (path, None without a file) and this start's run_id."""

    def __init__(self, service: str, version: str, run_id: str | None) -> None:
        self.service, self.version = _text(service) or "unknown", _text(version) or "unknown"
        # Twelve hex digits, the first a letter, so no reader takes it for a number.
        self.run_id = (
            _text(run_id) if run_id else "abcdef"[os.urandom(1)[0] % 6] + os.urandom(6).hex()[1:]
        )
        parent = _TRACEPARENT.fullmatch(os.environ.get("TRACEPARENT", ""))
        self.trace = {"trace_id": parent.group(1), "span_id": parent.group(2)} if parent else {}
        self.path: str | None = None
        self.lost = 0
        self.uncaught = False
        self._asked: tuple = ()
        self._file: _File | None = None
        self._tally = _Tally()
        self._told: set[str] = set()
        self._pid = os.getpid()
        self._begun = time.perf_counter()

    def problem(
        self, error: Exception, lost: bool, what: str = "a log line was not written"
    ) -> None:
        """Say on stderr, once per kind of error, what the logger could not do."""
        self.lost += lost
        kind = f"{what}: {type(error).__name__} {getattr(error, 'errno', '')}"
        if kind in self._told:
            return
        self._told.add(kind)
        try:
            _say(f"{self.service}: {what}: {_text(f'{type(error).__name__}: {error}')}\n")
        except Exception:
            pass

    def _direct(self, level: int, name: str, message: str, exc_info=None, **fields: object) -> None:
        """A line about the process itself: to the file only, whatever the level."""
        try:
            record = logging.LogRecord(self.service, level, "", 0, message, None, exc_info)
            record.__dict__.update(event=name, fields=fields)
            if level >= logging.WARNING:
                self._tally.handle(record)
            if self._file is not None:
                self._file.handle(record)
        except Exception as e:
            self.problem(e, lost=True)

    def _watch(self) -> None:
        """Log uncaught errors and the exit. The hooks that were there run after ours, and print
        what they always printed, so ours stays out of stderr."""
        before, thread_before = sys.excepthook, threading.excepthook

        def uncaught(kind, value, tb) -> None:
            try:
                self.uncaught = True
                if issubclass(kind, KeyboardInterrupt):
                    self._direct(
                        logging.WARNING, "process.interrupted", "interrupted", (kind, value, tb)
                    )
                else:
                    self._direct(
                        logging.CRITICAL, "exception", "uncaught exception", (kind, value, tb)
                    )
            finally:
                before(kind, value, tb)

        def thread_failed(args) -> None:
            try:
                if args.exc_type is not SystemExit:  # a thread's quiet way out
                    info = (args.exc_type, args.exc_value, args.exc_traceback)
                    name = args.thread.name if args.thread is not None else None
                    self._direct(
                        logging.ERROR,
                        "exception",
                        "a thread died of an uncaught exception",
                        info,
                        thread=name,
                    )
            finally:
                thread_before(args)

        sys.excepthook, threading.excepthook = uncaught, thread_failed
        atexit.register(self._goodbye)

    def _goodbye(self) -> None:
        if os.getpid() != self._pid:  # a forked child: its parent is still running
            return
        # multiprocessing prints a worker's exception itself, so no hook here ever sees one: its
        # goodbye does not say that there was none.
        process = sys.modules.get("multiprocessing.process")
        worker = process is not None and process.parent_process() is not None
        tally = self._tally
        about = sorted(tally.about.items(), key=lambda kv: (-kv[1], kv[0]))[:10]
        self._direct(
            logging.INFO,
            "process.stop",
            "stopped",
            duration_ms=_ms(self._begun),
            **({} if worker and not self.uncaught else {"uncaught": self.uncaught}),
            warnings=tally.warnings,
            errors=tally.errors,
            **({"warned_about": [{"what": w, "count": n} for w, n in about]} if about else {}),
            **({"lines_lost": self.lost} if self.lost else {}),
        )


def _ms(since: float) -> float:
    return round((time.perf_counter() - since) * 1000, 3)


def log_dir(app: str) -> str:
    """The user's log folder for app on this system."""
    home = os.path.expanduser("~")
    if not os.path.isabs(home):
        raise OSError("this user has no home folder, so name the log file")
    if sys.platform == "win32":
        local = os.environ.get("LOCALAPPDATA") or os.path.join(home, "AppData", "Local")
        return os.path.join(local, app, "Logs")
    if sys.platform == "darwin":
        return os.path.join(home, "Library", "Logs", app)
    state = os.environ.get("XDG_STATE_HOME", "")
    if not os.path.isabs(state):  # the XDG spec: a relative path is ignored
        state = os.path.join(home, ".local", "state")
    return os.path.join(state, app, "log")


_LEVELS = {
    "TRACE": 5, "DEBUG": 10, "INFO": 20, "WARN": 30, "WARNING": 30, "ERROR": 40, "CRITICAL": 50,
}  # fmt: skip


def _number(level: object) -> int | None:
    """A level by its number or its name, as logging itself takes either."""
    if isinstance(level, str):
        return _LEVELS.get(level.strip().upper())
    return int(level) if isinstance(level, int) and not isinstance(level, bool) else None


_current: Log | None = None
_setting_up = threading.Lock()


def setup(
    service: str,
    version: str,
    *,
    file: str | os.PathLike | bool = True,
    level: int | str = logging.INFO,
    stderr: bool | int | str = True,
    max_bytes: int = 1 << 20,
    keep: int = 4,
    run_id: str | None = None,
    lock_writes: bool | None = None,
) -> Log:
    """Send every logger's lines to this program's file and to stderr. Call it once, first thing in
    the entry point; a second call changes nothing and returns the first one's Log. It never raises:
    what it could not set up is said on stderr.

    file: a path, True for log_dir(service)/service.log, or False for none.
    level: the least level kept, unless SERVICE_LOG_LEVEL names another.
    stderr: False for none (a hook, whose stderr is read by someone else), or a level of its own.
    max_bytes, keep: the file is renamed before it passes max_bytes, and keep old ones stay.
    lock_writes: every write takes a lock; None asks the file system whether it needs one.
    run_id: only for a program that is handed the id of the run it belongs to.
    """
    global _current
    asked = (service, version, _text(file), level, stderr, max_bytes, keep, run_id, lock_writes)
    with _setting_up:
        log = _current
        if log is None:
            log = _current = Log(service, version, run_id)
            log._asked = asked
            try:
                _start(log, file, level, stderr, max_bytes, keep, lock_writes)
            except Exception as e:
                log.problem(e, lost=False, what="logging was not set up in full")
        elif log._asked != asked:
            event(
                logging.getLogger(__name__),
                logging.WARNING,
                "log.setup_ignored",
                "logging is already set up; the second setup changed nothing",
                asked_service=service,
                asked_file=_text(file),
                kept_file=log.path,
            )
    return log


def _start(log, file, level, stderr, max_bytes, keep, lock_writes) -> None:
    variable = re.sub(r"\W", "_", log.service).upper() + "_LOG_LEVEL"
    wanted = os.environ.get(variable, "").strip()
    bad = {}
    for said, value in (("setup's stderr", stderr), ("setup's level", level), (variable, wanted)):
        if not isinstance(value, bool) and value != "" and _number(value) is None:
            bad[said] = value
    least = _number(wanted)
    if least is None:
        least = _number(level)
    level = logging.INFO if least is None else least
    root = logging.getLogger()
    root.setLevel(level)
    root.addHandler(log._tally)
    if stderr is not False:
        shown = _Stderr(log)
        shown.setLevel(_number(stderr) or logging.NOTSET)
        root.addHandler(shown)
    if file is not False:
        try:
            if file is True:
                file = os.path.join(log_dir(log.service), f"{log.service}.log")
            log.path = os.path.abspath(os.fspath(file))
            locked = _needs_lock(log.path) if lock_writes is None else lock_writes
            log._file = _File(log, log.path, max_bytes, keep, locked)
            root.addHandler(log._file)
        except Exception as e:
            log.problem(e, lost=False, what="there is no log file")
    log._watch()
    log._direct(
        logging.INFO,
        "process.start",
        "started",
        pid=log._pid,
        python=sys.version.split()[0],
        platform=sys.platform,
        log_level=_level(level),
    )
    for said, value in bad.items():
        event(
            logging.getLogger(__name__),
            logging.WARNING,
            "log.bad_level",
            f"{said} is not a level; the level stays {_level(level)}",
            value=value,
            expected="trace, debug, info, warn, error, critical",
        )


# --- what a program calls --------------------------------------------------------------------


def event(
    logger: logging.Logger | logging.LoggerAdapter,
    level: int | str,
    name: str,
    message: str = "",
    /,
    *,
    exc_info=None,
    **fields: object,
) -> None:
    """Log a named event with fields of any name, `name` and `level` included, which a plain
    call's extra refuses. The name is fixed text (pane.claim_refused); what varies is a field."""
    _emit(logger, level, name, message, fields, exc_info)


def _emit(
    logger: logging.Logger | logging.LoggerAdapter,
    level: int | str,
    name: str,
    message: str,
    fields: dict,
    exc_info=None,
) -> None:
    try:
        number = _number(level)
        level = logging.ERROR if number is None else number  # no level at all: be sure it is seen
        if logger.isEnabledFor(level):
            message = message or _text(name)
            bound: dict = {}
            while isinstance(logger, logging.LoggerAdapter):  # its log() would replace our extra
                message, kept = logger.process(message, {"extra": {}})
                bound = {**(kept.get("extra") or {}), **bound}
                logger = logger.logger
            # What an adapter binds is an attribute too, for another handler's %(request_id)s.
            extra = {k: v for k, v in bound.items() if k not in _RECORD}
            extra.update(event=name, fields={**bound, **fields})
            logger.log(level, message, exc_info=exc_info, extra=extra, stacklevel=3)
    except Exception as e:
        if _current is not None:
            _current.problem(e, lost=True)


class unit:
    """A unit of work that ends in one line: INFO and outcome=success, or ERROR and
    outcome=failure with the exception's type and message. The exception goes on to whoever
    handles it, and is logged with its traceback there. Add to the dict it gives what would explain
    the result; set its outcome to "failure" for one that raised nothing."""

    def __init__(
        self,
        logger: logging.Logger | logging.LoggerAdapter,
        name: str,
        message: str = "",
        /,
        **fields: object,
    ) -> None:
        self._logger, self._name, self._message, self._facts = logger, name, message, fields

    def __enter__(self) -> dict:
        self._begun = time.perf_counter()
        return self._facts

    def __exit__(self, kind, value, tb) -> None:
        try:
            facts = dict(self._facts)
            facts["duration_ms"] = _ms(self._begun)
            code = (
                getattr(value, "code", None)
                if kind is not None and issubclass(kind, SystemExit)
                else None
            )
            if kind is None or (issubclass(kind, SystemExit) and code in (None, 0)):
                outcome = facts.get("outcome", "success")
            elif issubclass(kind, Exception) and kind.__name__ != "CancelledError":
                outcome = "failure"
            else:
                outcome = "failure" if issubclass(kind, SystemExit) else "cancelled"
            if outcome not in ("success", "failure", "cancelled"):
                facts["log_error"] = (
                    f"outcome {_text(outcome)} is not success, failure or cancelled"
                )
                outcome = "failure"
            facts["outcome"] = outcome
            if kind is not None and outcome != "success":
                facts["exception.type"], facts["exception.message"] = _kind(kind), _text(value)
            level = {"success": logging.INFO, "cancelled": logging.WARNING}.get(
                outcome, logging.ERROR
            )
            _emit(self._logger, level, self._name, self._message, facts)
        except Exception as e:
            if _current is not None:
                _current.problem(e, lost=True)
