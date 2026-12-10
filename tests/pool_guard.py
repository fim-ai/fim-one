"""Finds a task that checks out a second pooled connection while it holds one.

A handler that keeps a session's connection and opens another session
before giving it back needs two connections to finish. As many such
requests as the pool has connections, arriving together, each hold one and
wait for a second that none of them can return: the pool is stuck until its
timeout, for every request of the instance. One request at a time never
shows it, so the tests that send one request at a time are watched instead.

:func:`watch` listens to every pool's checkout and checkin and records each
checkout made by a task that already holds a connection of the same pool,
when both were asked for by application code (a file under ``src/fim_one``):
a test that keeps a session of its own open around a call is not the
application's doing. It sees one task only; a handler that holds a
connection while it awaits another task's checkout is not seen.

The ``nested_checkouts`` fixture (``tests/conftest.py``) fails its test on
what was recorded. ``FIM_POOL_GUARD=report`` watches every test and lists
the sites at the end of the run without failing any, for an audit.
"""

from __future__ import annotations

import asyncio
import sys
import weakref
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from types import FrameType
from typing import Any

from greenlet import getcurrent
from sqlalchemy import event
from sqlalchemy.pool import Pool

__all__ = ["KNOWN", "Nested", "Watch", "watch"]

# Second checkouts whose fix is on a branch that has not landed here: the
# "record last use" write of API-key and organization-token authentication.
# The fixture does not fail on them; the report lists them like any other.
# Delete an entry when its fix lands.
KNOWN: tuple[tuple[str, str], ...] = (
    ("fim_one/web/auth.py", "_authenticate_api_key"),
    ("fim_one/web/org_tokens.py", "_record_use"),
)

_SRC = str(Path(__file__).resolve().parent.parent / "src" / "fim_one")
# Frames of the session plumbing itself: the caller is whoever asked it.
_PLUMBING = (str(Path(_SRC) / "db" / "engine.py"),)


def _library(filename: str) -> bool:
    """A frame that is neither the application's nor a test's: skipped over."""
    return (
        not filename.startswith("/")  # generated code (``<string>``)
        or "site-packages" in filename
        or "/lib/python" in filename
        or filename == __file__
        or filename in _PLUMBING
    )


def _application_site(root: str = _SRC) -> str | None:
    """``file:line function`` of the application frame that asked for the connection.

    A pool event fires inside SQLAlchemy's greenlet, whose own stack ends
    at the greenlet's entry; the frames that awaited it hang off the parent
    greenlet. ``None`` when the nearest frame outside the libraries is not
    the application's (a test, a fixture). *root* is where the application's
    files are.
    """
    stacks: list[FrameType | None] = [sys._getframe(1)]
    parent = getcurrent().parent
    while parent is not None:
        stacks.append(parent.gr_frame)
        parent = parent.parent
    for frame in stacks:
        while frame is not None:
            name = frame.f_code.co_filename
            if not _library(name):
                if name.startswith(root):
                    relative = name[len(str(Path(root).parent)) + 1 :]
                    return f"{relative}:{frame.f_lineno} {frame.f_code.co_name}"
                return None
            frame = frame.f_back
    return None


@dataclass(frozen=True)
class Nested:
    """One checkout made while the same task held a connection of the same pool."""

    held: str
    asked: str

    def __str__(self) -> str:
        return f"{self.asked}  (while holding the connection of {self.held})"

    @property
    def known(self) -> bool:
        """Listed in :data:`KNOWN`."""
        place, _, function = self.asked.rpartition(" ")
        return (place.rsplit(":", 1)[0], function) in KNOWN


@dataclass
class Watch:
    """What a watch has recorded."""

    found: list[Nested] = field(default_factory=list)
    root: str = _SRC
    # connection record -> (task, pool, application site or None)
    _held: dict[int, tuple[weakref.ref[asyncio.Task[Any]], int, str | None]] = field(
        default_factory=dict
    )

    def unknown(self) -> list[Nested]:
        """What was found, less the entries of :data:`KNOWN`."""
        return [nested for nested in self.found if not nested.known]

    def describe(self) -> str:
        sites = Counter(self.unknown())
        return "\n".join(f"  {count}x {site}" for site, count in sites.most_common())

    # -- pool events ---------------------------------------------------------

    def _checkout(self, _dbapi: Any, record: Any, proxy: Any) -> None:
        try:
            task = asyncio.current_task()
        except RuntimeError:
            return
        if task is None:
            return
        pool = id(proxy._pool)
        asked = _application_site(self.root)
        if asked is not None:
            for holder, held_pool, held_site in self._held.values():
                if held_pool == pool and held_site is not None and holder() is task:
                    self.found.append(Nested(held=held_site, asked=asked))
                    break
        self._held[id(record)] = (weakref.ref(task), pool, asked)

    def _checkin(self, _dbapi: Any, record: Any) -> None:
        self._held.pop(id(record), None)


@contextmanager
def watch(root: str = _SRC) -> Iterator[Watch]:
    """Record nested checkouts on every pool while the block runs."""
    seen = Watch(root=root)
    event.listen(Pool, "checkout", seen._checkout)
    event.listen(Pool, "checkin", seen._checkin)
    try:
        yield seen
    finally:
        event.remove(Pool, "checkout", seen._checkout)
        event.remove(Pool, "checkin", seen._checkin)
