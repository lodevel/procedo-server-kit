"""The address of a web server, and of the proxy to it: one spelling, and no secret in it.

An address is shown, logged and kept in a project's settings, so one that carries a user, a
password or a token is refused, never repeated (:func:`normalize_base`, :func:`proxy_problem`);
what was kept before is shown and exported without it (:func:`address_only`). Qt-free, no I/O.
"""

from __future__ import annotations

import re
from urllib.parse import urlsplit

from .evidence_store import EvidenceError

API_PREFIX = "api/v1"
_DEFAULT_PORTS = {"http": 80, "https": 443}
#: What an address carries a user, a password or a token with: never part of a server's base
#: address, nor of a proxy's.
_EXTRA = re.compile(r"[@?#]")
#: The settings of a web server's entry that are addresses.
ADDRESSES = ("base_url", "proxy")


def address_only(address: str) -> str:
    """*address* (a server's base or a proxy's) without what :func:`normalize_base` refuses in
    it; ``""`` when the address itself cannot be told from the rest."""
    if not _EXTRA.search(address):
        return address
    try:
        parts = urlsplit(address if "://" in address else f"https://{address}")
        host, port = parts.hostname, parts.port
    except ValueError:
        return ""
    if not host or "@" in parts.path + parts.query + parts.fragment:  # a '/' in the password
        return ""
    host = f"[{host}]" if ":" in host else host
    return f"{parts.scheme}://{host}{'' if port is None else f':{port}'}{parts.path}"


def normalize_base(base_url: str) -> str:
    """One spelling of one server address: ``https://serve.com/testprocedure/``.

    Case, a default port, repeated and missing trailing slashes and an IPv6 literal
    all collapse here, so three spellings are one identity and one credential.
    User information, a query and a fragment are refused FIRST, the address not repeated: a
    token pasted there would otherwise reach a message, a log line, a saved entry. A base
    that already ends in ``/api/v1`` is refused with that sentence rather than silently
    joined (§3.0).
    """
    raw = (base_url or "").strip()
    if not raw:
        raise EvidenceError("invalid", "the web backend needs a server address")
    if _EXTRA.search(raw):
        raise EvidenceError(
            "invalid",
            "the server address holds more than an address (an '@', a '?' or a '#'): type it "
            "without a user, a password or a token. The sign-in has its own fields",
        )
    if "://" not in raw:
        raw = "https://" + raw
    try:
        parts = urlsplit(raw)
        host, port = parts.hostname, parts.port
    except ValueError:
        raise EvidenceError("invalid", f"{base_url!r} does not name a host and port") from None
    scheme = parts.scheme.lower()
    if scheme not in _DEFAULT_PORTS:
        raise EvidenceError("invalid", f"{base_url!r} is not an http:// or https:// address")
    if not host:
        raise EvidenceError("invalid", f"{base_url!r} does not name a host")
    host = f"[{host}]" if ":" in host else host
    netloc = host if port in (None, _DEFAULT_PORTS[scheme]) else f"{host}:{port}"
    prefix = "/".join(p for p in parts.path.split("/") if p)
    if prefix.lower().endswith(f"{API_PREFIX}"):
        raise EvidenceError(
            "invalid",
            f"the server address is the base, without /{API_PREFIX} — the app appends it: "
            f"{base_url!r}",
        )
    return f"{scheme}://{netloc}/" + (f"{prefix}/" if prefix else "")


def made_safer(old: str, new: str) -> bool:
    """Whether *new* is the https address of the server *old* names over http: the same host and
    path. The ports are not compared: a server listens to the two on different ones."""
    try:
        was, now = urlsplit(normalize_base(old)), urlsplit(normalize_base(new))
    except EvidenceError:
        return False
    return (was.scheme, now.scheme) == ("http", "https") and (was.hostname, was.path) == (
        now.hostname,
        now.path,
    )


def proxy_problem(proxy: str) -> str:
    """Why the address of a *proxy* cannot be used (``""``: it can), never repeating it."""
    if not _EXTRA.search(proxy):
        return ""
    return (
        "the proxy address holds more than an address (an '@', a '?' or a '#'): type it without "
        "a user or a password, which would be kept and shown in clear"
    )
