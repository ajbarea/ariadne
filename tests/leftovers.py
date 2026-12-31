"""A test run leaves nothing in the temporary folder. conftest.py loads this plugin.

- What a test, or a program it starts, puts in the temporary folder ($TMPDIR) lands inside a folder
  of this run's own, and a passed test that leaves something there fails. Not seen: a program that
  is started without TMPDIR or that writes to /tmp by name, and a test marked xfail.
- The run's folder is removed at its end, also when the run is stopped (Ctrl-C, SIGTERM, SIGHUP).
  Only a run with a failed test keeps it, until this checkout's next failed run ends.
- A run holds a lock on its folder as long as it lives. The folder of a run that was killed has
  none, and this checkout's next run removes it. No run looks outside its checkout's own folder;
  pytest's numbered folders are shared by all of a user's repos.

tmp_path_retention_policy in pyproject.toml removes a passed test's own folder at once:
https://docs.pytest.org/en/stable/how-to/tmp_path.html
"""

from __future__ import annotations

import atexit
import contextlib
import fcntl
import functools
import hashlib
import os
import pathlib
import re
import secrets
import shutil
import signal
import stat
import tempfile
import threading
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from collections.abc import Generator

ROOT = pathlib.Path(__file__).resolve().parents[1]
FAILED = pytest.StashKey[bool]()
TEMP = pytest.StashKey[pathlib.Path]()  # this process's temporary folder, inside the run's
SEEN = pytest.StashKey[tuple[set[str], int]]()
SHARED = pytest.StashKey[set[str]]()  # made by a fixture that more than one test uses
MARK = "failed"  # in the folder of a run that ended with a failed test
STOPS = signal.SIGTERM, signal.SIGHUP
# Not a test's fault: the lock of a project's environment, which uv keeps for the next uv, and
# Chromium's shared memory, a file it unlinks at once unless it is killed right then.
NOT_OURS = re.compile(r"uv-[0-9a-f]{16}\.lock|\.org\.chromium\.Chromium\.\w{6}")


def factory_of(config: pytest.Config) -> pytest.TempPathFactory:
    """What the tmp_path_factory fixture gives, for a hook, which can use no fixture. pytest has no
    public name for it; pytest-xdist reads this one too."""
    factory = vars(config)["_tmp_path_factory"]
    assert isinstance(factory, pytest.TempPathFactory)
    return factory


# --- the run's folder --------------------------------------------------------------------


def lock(folder: pathlib.Path, wait: bool = False) -> int | None:
    """A descriptor that holds FOLDER's lock until it is closed or this process ends, or None when
    another one has it or the folder is gone."""
    try:
        held = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        return None
    try:
        fcntl.flock(held, fcntl.LOCK_EX if wait else fcntl.LOCK_EX | fcntl.LOCK_NB)
        if os.path.samestat(os.fstat(held), os.lstat(folder)):  # not removed while we waited
            return held
    except OSError:
        pass
    os.close(held)
    return None


def own_root() -> pathlib.Path:
    """This checkout's folder for its runs. The names are short, since a Unix socket's path has
    room for about 100 characters."""
    top = os.environ.get("PYTEST_DEBUG_TEMPROOT") or tempfile.gettempdir()
    name = hashlib.sha256(f"{os.getuid()} {ROOT}".encode()).hexdigest()[:8]
    return pathlib.Path(top, f"pytest-{name}")


def unlock(held: int) -> None:
    fcntl.flock(held, fcntl.LOCK_UN)  # closing alone leaves it with a fork that lives on
    os.close(held)


@contextlib.contextmanager
def alone(root: pathlib.Path) -> Generator[None]:
    """Hold ROOT, made if need be, so that no other run starts or judges the folders meanwhile."""
    for _ in range(100):  # a run that ends removes the empty root
        with contextlib.suppress(FileExistsError):
            root.mkdir(mode=0o700)
        with contextlib.suppress(FileNotFoundError):
            found = root.lstat()
            if not stat.S_ISDIR(found.st_mode) or found.st_uid != os.getuid():
                pytest.exit(f"{root} is not a folder of yours: move it away", returncode=4)
        if (held := lock(root, wait=True)) is not None:
            break
    else:
        pytest.exit(f"{root} cannot be locked: is it readable, and on a local disk?", returncode=4)
    try:
        yield
    finally:
        unlock(held)


def remove(folder: pathlib.Path) -> None:
    shutil.rmtree(folder, ignore_errors=True)
    if folder.exists():  # a test took away the right to change a folder of its own
        for parent, names, _ in os.walk(folder):
            for path in (pathlib.Path(parent, name) for name in names):
                if not path.is_symlink():
                    with contextlib.suppress(OSError):
                        path.chmod(0o700)
        shutil.rmtree(folder, ignore_errors=True)


@pytest.hookimpl(tryfirst=True)  # before pytest reads the option
def pytest_configure(config: pytest.Config) -> None:
    if config.option.basetemp:  # the user's, or a pytest-xdist worker's
        return
    root = own_root()
    with alone(root):
        # Hexadecimal, so that chance puts no word (git, gh) in the path that a test looks for.
        run = root / secrets.token_hex(4)
        run.mkdir(mode=0o700)
        held = lock(run)
    assert held is not None
    config.option.basetemp = str(run / "r")
    # At exit, since a program's last log line can make a folder again. Python runs these last to
    # first, so whatever the tests register comes before this.
    atexit.register(finish, config, run, held, os.getpid())


def finish(config: pytest.Config, run: pathlib.Path, held: int, pid: int) -> None:
    if os.getpid() != pid:  # a fork of the run, which goes on
        return
    # The run is over, and this is what a stop would do. A program started later gets them back.
    before = {name: signal.signal(name, signal.SIG_IGN) for name in (*STOPS, signal.SIGINT)}
    try:
        end(run, held, config.stash.get(FAILED, False))
    finally:
        for name, handler in before.items():
            signal.signal(name, handler)


def end(run: pathlib.Path, held: int, failed: bool) -> None:
    over = []
    if failed:
        (run / MARK).touch()
    else:
        remove(run)
    with alone(run.parent):
        unlock(held)
        for path in run.parent.iterdir():
            # A lock that can be had tells that the run is over: it was killed, or it failed.
            if path != run and (had := lock(path)) is not None:
                if failed or not (path / MARK).exists():
                    over.append((path, had))
                else:  # now, or a failed run that ends meanwhile takes it for a running one
                    unlock(had)
    for path, had in over:
        remove(path)
        unlock(had)
    with alone(run.parent), contextlib.suppress(OSError):  # not empty
        run.parent.rmdir()


def pytest_sessionfinish(session: pytest.Session) -> None:
    session.config.stash[FAILED] = bool(session.testsfailed)


# --- stopping ----------------------------------------------------------------------------


def stop(session: pytest.Session, signum: int, frame: object) -> None:
    """End the run as Ctrl-C does, so that it still cleans up. A second signal (uv passes on the
    one its whole group got) must not cut that short. A test can catch the KeyboardInterrupt; the
    run then ends after that test."""
    for name in STOPS:
        signal.signal(name, lambda *_: None)
    session.shouldstop = signal.Signals(signum).name
    raise KeyboardInterrupt


# --- the check ---------------------------------------------------------------------------


def temporary(config: pytest.Config) -> set[str]:
    return {p.name for p in config.stash[TEMP].iterdir() if not NOT_OURS.fullmatch(p.name)}


def pytest_sessionstart(session: pytest.Session) -> None:
    for name in STOPS if threading.current_thread() is threading.main_thread() else ():
        if signal.getsignal(name) is signal.SIG_DFL:  # nohup's stays
            signal.signal(name, functools.partial(stop, session))
    folder = factory_of(session.config).getbasetemp() / "t"
    folder.mkdir()
    session.config.stash[TEMP], session.config.stash[SHARED] = folder, set()
    os.environ["TMPDIR"] = tempfile.tempdir = str(folder)


@pytest.hookimpl(wrapper=True)
def pytest_fixture_setup(fixturedef: pytest.FixtureDef[object], request: pytest.FixtureRequest):
    if fixturedef.scope == "function":
        return (yield)
    before = temporary(request.config)
    try:
        return (yield)
    finally:
        request.config.stash[SHARED] |= temporary(request.config) - before


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_setup(item: pytest.Item):
    item.stash[SEEN] = temporary(item.config), item.session.testsfailed
    return (yield)


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_teardown(item: pytest.Item, nextitem: pytest.Item | None):
    result = yield
    before, failed = item.stash[SEEN]
    now, shared = temporary(item.config), item.config.stash[SHARED]
    left = now - before - shared
    if nextitem is None:  # every fixture is over
        left |= now & shared
    if left and item.session.testsfailed == failed:
        pytest.fail(
            "the test, or a fixture, perhaps one that other tests share, left"
            f" {', '.join(sorted(left))} in the temporary folder:"
            " remove it where it is made, or make it in tmp_path",
            pytrace=False,
        )
    return result
