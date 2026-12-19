"""The connections signed in now, by the sign-in they used: *Remove*, and *Save sign-in* when it
changes one, close them (:mod:`evidence_credentials`), so nothing goes on under a former sign-in.

A pool (SFTP, FTPS, the database) says so once, when it is made (:func:`opened`); it is held
weakly. The web server keeps no session: each call carries the token looked up for it.
"""

from __future__ import annotations

import threading
import weakref
from typing import Any

_pools: weakref.WeakKeyDictionary[Any, str] = weakref.WeakKeyDictionary()
_lock = threading.Lock()


def opened(key: str, pool: Any) -> None:
    """*pool* signs in with the credential filed under *key*."""
    with _lock:
        _pools[pool] = key


def close(key: str) -> None:
    """Close every pool signed in with *key* (off the GUI thread): its parked connections now, one
    at work when its operation ends. The next operation signs in again, with what is saved then."""
    with _lock:
        found = [pool for pool, held in _pools.items() if held == key]
    for pool in found:
        pool.close()
