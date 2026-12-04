"""Request-local deadlines shared by deterministic, OCR and AI readers."""
from contextlib import contextmanager
from contextvars import ContextVar
import time

_deadline = ContextVar("scan_deadline", default=None)


class ScanDeadline(TimeoutError):
    pass


def remaining(default: float = 120.0) -> float:
    deadline = _deadline.get()
    return default if deadline is None else max(0.0, deadline - time.monotonic())


def check() -> None:
    if remaining() <= 0:
        raise ScanDeadline("scan budget exhausted")


@contextmanager
def request_budget(seconds: float = 120.0, deadline: float | None = None):
    token = _deadline.set(deadline if deadline is not None else time.monotonic() + seconds)
    try:
        yield
    finally:
        _deadline.reset(token)
