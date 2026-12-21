"""The calls a JSON API client makes, each with the store action it is made for: what the
conformance suites hold to their action maps (projects, the library, the evidence).
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Iterable
from typing import Any


def recording(source: Any, calls: list[tuple[str, str]], protocol: Iterable[str]) -> Any:
    """*source* noting, for each call its session's wire makes (a JSON call, a large file's
    upload or download), the action of *protocol* it is made for (the outermost)."""
    acting = threading.local()

    def noting(action: str, method: Callable[..., Any]) -> Callable[..., Any]:
        def call(*args: Any, **kwargs: Any) -> Any:
            outer = getattr(acting, "name", None)
            acting.name = outer or action
            try:
                return method(*args, **kwargs)
            finally:
                acting.name = outer

        return call

    for action in protocol:
        setattr(source, action, noting(action, getattr(source, action)))
    wire = source.session.wire
    for name in ("call", "upload", "download"):
        sent = getattr(wire, name)

        def through(op: str, *args: Any, _sent: Any = sent, **kwargs: Any) -> Any:
            calls.append((getattr(acting, "name", None) or "", op))
            return _sent(op, *args, **kwargs)

        setattr(wire, name, through)
    return source
