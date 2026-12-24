"""Keep store logins and API keys out of the log.

A store's driver repeats the address it could not use, whole or in part, and the log keeps what it
said. Checking addresses first would miss shapes, so what this process was given as a secret is
taken out of every line instead.
"""

from __future__ import annotations

import copy
import logging
import re
import traceback
from typing import TYPE_CHECKING
from urllib.parse import unquote

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

HIDDEN = "[hidden]"
_KEY_NAME = re.compile(r"(KEY|TOKEN|SECRET|PASSWORD|PASSWD)$", re.IGNORECASE)
_PAIR = re.compile(r"(?i)(?:password|passwd|pwd)\s*=\s*('[^']*'|[^\s&']+)")
_MIN = 3  # a shorter piece is in ordinary words
_MIN_KEY = 16  # a variable's whole value: a demo password is a plain word


def _pieces(value: str) -> set[str]:
    """What must not be logged of one setting: the address and its password, when it has one."""
    scheme, _, rest = value.rpartition("://")
    found: set[str] = set()
    if "@" in rest:
        user, colon, password = rest.rsplit("@", 1)[0].partition(":")
        if password or (scheme and not colon):  # an e-mail address alone is no login
            # A password equal to its user name is a demo's, and a word of half the lines.
            found |= {value, rest} | ({password} if password != user else set())
    host, colon, port = re.split(r"[/?#]", rest, maxsplit=1)[0].partition(":")
    if scheme and colon and host and not re.fullmatch(r"\d*", port) and "[" not in host:
        found |= {value, rest, port}  # a login whose host is missing or not where it belongs
    if pairs := _PAIR.findall(value):
        found |= {value, rest, *(p.strip("'") for p in pairs)}
    return found


def secrets_in(env: Mapping[str, str], argv: Iterable[str]) -> list[str]:
    """Every text to hide, the longest first, so that an address goes before its password."""
    found: set[str] = set()
    for name, value in env.items():
        if _KEY_NAME.search(name) and len(value.strip()) >= _MIN_KEY:
            found |= {value, value.strip()}
        elif "://" in value or "@" in value or "=" in value:
            found |= _pieces(value) | _pieces(unquote(value))
    for value in argv:
        found |= _pieces(value) | _pieces(unquote(value))
    found |= {repr(x)[1:-1] for x in found}  # as an error's text quotes it
    return sorted((x for x in found if len(x) >= _MIN), key=lambda x: (-len(x), x))


class HideSecrets(logging.Filter):
    """Replace each of ``secrets`` in a line's message, fields and traceback. The record another
    handler sees is left as it was."""

    def __init__(self, secrets: list[str]) -> None:
        super().__init__()
        self._found = re.compile("|".join(map(re.escape, secrets))) if secrets else None

    def _hide(self, value: object) -> object:
        if isinstance(value, str) and self._found:
            return self._found.sub(HIDDEN, value)
        if isinstance(value, dict):
            return {k: self._hide(v) for k, v in value.items()}
        if isinstance(value, list | tuple):
            return [self._hide(v) for v in value]
        return value

    def filter(self, record: logging.LogRecord) -> bool | logging.LogRecord:
        if self._found is None:
            return True
        line = copy.copy(record)
        try:
            line.msg, line.args = self._hide(record.getMessage()), None
        except (TypeError, ValueError):  # arguments that do not fit: the logger says so
            line.args = tuple(map(self._hide, map(str, record.args or ())))
        if isinstance(fields := getattr(record, "fields", None), dict):
            line.fields = self._hide(fields)
        info = record.exc_info
        if isinstance(info, tuple) and info[0] is not None:
            stack = "".join(traceback.format_exception(*info))
            if self._found.search(stack):
                # The logger reads the exception itself, so it gets its text instead.
                line.exc_info, line.exc_text = None, str(self._hide(stack))
                line.fields = {
                    **getattr(line, "fields", {}),
                    "exception.type": f"{info[0].__module__}.{info[0].__qualname__}",
                    "exception.message": self._hide(str(info[1])),
                }
        return line
