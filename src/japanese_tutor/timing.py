"""Opt-in command-local timing. No prompts, responses, IDs or database writes."""

import json
import sys
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from datetime import datetime
from time import perf_counter_ns

OPERATIONS = (
    "open",
    "watch",
    "lesson",
    "start",
    "lookup",
    "resume",
    "present",
    "assess",
    "submit",
    "review",
    "hint",
    "close",
)


class _Clock:
    def __init__(self, operation: str):
        self.started_at = datetime.now().astimezone().isoformat(timespec="milliseconds")
        self.start = self.last = perf_counter_ns()
        self.phase = "setup"
        self.elapsed = {}
        self.fields = {
            "operation": operation if operation in OPERATIONS else "unknown",
            "status": "error",
        }

    def switch(self, phase: str):
        now = perf_counter_ns()
        self.elapsed[self.phase] = self.elapsed.get(self.phase, 0) + now - self.last
        self.last = now
        self.phase = phase

    def report(self) -> dict:
        self.switch("done")
        return {
            **self.fields,
            "started_at": self.started_at,
            "total_ms": round((self.last - self.start) / 1e6, 3),
            **{f"{name}_ms": round(ns / 1e6, 3) for name, ns in self.elapsed.items()},
        }


_current: ContextVar[_Clock | None] = ContextVar("tutor_timing", default=None)


def phase(name: str):
    """End the preceding phase, including time spent exiting transaction contexts."""
    if clock := _current.get():
        clock.switch(name)


def feedback_flushed():
    if clock := _current.get():
        clock.switch("dispatch")
        clock.fields["feedback_at_ms"] = round((clock.last - clock.start) / 1e6, 3)


@contextmanager
def measure(operation: str, enabled: bool):
    if not enabled:
        yield
        return
    clock = _Clock(operation)
    token = _current.set(clock)
    try:
        yield
        clock.fields["status"] = "ok"
    finally:
        _current.reset(token)
        # A closed diagnostic pipe must never invalidate a successful commit.
        with suppress(OSError, ValueError):
            print(
                json.dumps({"jt_timing": clock.report()}, separators=(",", ":")),
                file=sys.stderr,
                flush=True,
            )
