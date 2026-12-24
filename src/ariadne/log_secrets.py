"""Keep store logins and API keys out of the log.

A store's driver repeats the address it could not use, whole or in pieces cut wherever its parser
stopped, and the log keeps what it said. So every part of a login this process was given is taken
out of each line by itself, whatever the address around it looks like.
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
UNCHECKED = "[a line that could not be checked for secrets; its text is left out]"
_PASSWORD_NAME = re.compile(r"(SECRET|PASSWORD|PASSWD)$", re.IGNORECASE)
_KEY_NAME = re.compile(r"(KEY|TOKEN)$", re.IGNORECASE)
_ADDRESS_NAME = re.compile(r"(DSN|URI|URL)$", re.IGNORECASE)
# password=VALUE, to the next name= or the end: an unquoted value may hold a space by mistake.
_PAIR = re.compile(r"(?i)(?:password|passwd|pwd|pass)\s*[=:]\s*(.+?)(?=[\s&]+\w+=|$)")
_BARE = re.compile(r"[^\s/@]+:[^\s/]+@[^\s/@]+(/\S*)?")  # user:password@host, with no scheme
_CUTS = re.compile(r"[@:/?#&=\s]+")  # where a parser may stop inside a login
_MIN = 3  # a shorter piece is in ordinary words
_MIN_KEY = 16  # a shorter *_KEY or *_TOKEN is often a plain word: SORT_KEY=name
_PLAIN = {"ariadne", "neo4j", "postgres", "password"}  # demo passwords, and words of every line


def _pieces(value: str, address: bool) -> set[str]:
    """What must not be logged of one setting: with a login in it, the address and each part of the
    login but the user name. ``address`` says the setting's name promises one."""
    scheme, _, rest = value.rpartition("://")
    address = address or bool(scheme)
    login, at, _ = rest.rpartition("@")
    if at and not address and not _BARE.fullmatch(value):
        login = ""  # an e-mail address, or a path such as /opt/python@3.14/bin
    if scheme.endswith(("http", "https")) and "/" in login:
        login = ""  # a web page's path; a database password may hold a raw slash
    if not at and address:  # no host, or none a login can be told from
        name, _, port = re.split(r"[/?#]", rest, maxsplit=1)[0].partition(":")
        numeric = re.fullmatch(r"\d*", port) and int(port or 0) < 65536
        login = rest if name and not numeric and "[" not in name else ""
    parts = [x for x in _CUTS.split(login) if x]
    # The first is the user name, if the address is whole enough to have one there.
    secret = set(parts[1:]) - {parts[0]} if scheme and parts else set(parts)
    if (after := login.partition(":")[2]) not in parts[:1]:
        secret.add(after)
    for given in _PAIR.findall(value):
        secret |= {given, given.strip("'"), *_CUTS.split(given.strip("'"))}
    secret.discard("")
    return {x for x in secret if x not in _PLAIN} | ({value, rest} if login or secret else set())


def secrets_in(env: Mapping[str, str], argv: Iterable[str]) -> list[str]:
    """Every text to hide, the longest first, so that an address goes before its password."""
    found: set[str] = set()
    for name, value in env.items():
        bare = value.strip()
        key = _KEY_NAME.search(name) and len(bare) >= _MIN_KEY and value[:1] not in "/~"
        if key or (_PASSWORD_NAME.search(name) and bare not in _PLAIN):
            found |= {value, bare}
        address = _ADDRESS_NAME.search(name) is not None
        if address or "://" in value or "@" in value or "=" in value:
            found |= _pieces(value, address) | _pieces(unquote(value), address)
    before = ""
    for value in argv:
        found |= _pieces(value, before == "--dsn") | _pieces(unquote(value), before == "--dsn")
        before = value
    found |= {repr(x)[1:-1] for x in found}  # as an error's text quotes it
    return sorted((x for x in found if len(x) >= _MIN), key=lambda x: (-len(x), x))


class HideSecrets(logging.Filter):
    """Replace each of ``secrets`` in a line's message, fields and traceback. It never raises: a
    line it cannot read keeps its name and level and loses its text."""

    def __init__(self, secrets: list[str]) -> None:
        super().__init__()
        self._found = re.compile("|".join(map(re.escape, secrets))) if secrets else None

    def _hide(self, value: object) -> object:
        if isinstance(value, str) and self._found:
            return self._found.sub(HIDDEN, value)
        if isinstance(value, dict):
            return {self._hide(k): self._hide(v) for k, v in value.items()}
        if isinstance(value, list | tuple | set | frozenset):
            return [self._hide(v) for v in value]
        if value is None or isinstance(value, bool | int | float):
            return value
        return self._hide(str(value))

    def filter(self, record: logging.LogRecord) -> bool | logging.LogRecord:
        if self._found is None:
            return True
        line = copy.copy(record)
        try:
            self._clean(record, line)
        except Exception as error:
            line.msg, line.args, line.exc_info = UNCHECKED, None, None
            line.exc_text = line.stack_info = None
            line.fields = {"log_error": type(error).__name__}
        return line

    def _clean(self, record: logging.LogRecord, line: logging.LogRecord) -> None:
        line.msg, line.args = self._hide(record.getMessage()), None
        if isinstance(fields := getattr(record, "fields", None), dict):
            line.fields = self._hide(fields)
        info = record.exc_info
        if isinstance(info, tuple) and info[0] is not None:
            stack = "".join(traceback.format_exception(*info))
            if self._found and self._found.search(stack):
                # The logger reads the exception itself, so it gets its text instead.
                line.exc_info, line.exc_text = None, str(self._hide(stack))
                kind = f"{info[0].__module__}.{info[0].__qualname__}".removeprefix("builtins.")
                line.fields = {
                    **getattr(line, "fields", {}),
                    "exception.type": kind,
                    "exception.message": self._hide(str(info[1])),
                }
