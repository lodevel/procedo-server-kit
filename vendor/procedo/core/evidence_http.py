"""The HTTPS transport to the web server: one call on the wire.

What every call of the JSON API (:mod:`evidence_api_http`) rides on, for the evidence, the
projects and the library alike:

* **The signature is the proof.** Every answer must carry ``X-Bench-Store: v1``; without it a
  captive portal, a misrouted proxy or a web page answered, so the failure is ``unreachable``
  and never "the file is not there".
* **A status is an answer, not a failure** (``web_api_spec.md`` §5.1). :data:`STATUS_KIND`
  maps it to the app's kind, an echoed ``kind`` the app knows wins, and the kind picks the
  exception: the ``OSError`` shapes where one exists, and :class:`evidence_store.EvidenceError`
  for ``invalid`` / ``corrupt`` / ``internal``, which have none.
* **TLS is verified** unless this PC accepts any certificate from that server (which opener a
  call takes, and a refusal in words: :mod:`server_certificate`); plain HTTP is chosen
  explicitly (``insecure``), and the two flags contradicting each other is refused first
  (the endpoint, :mod:`evidence_api_entry`).
* **No credential leaves in a URL, a log line or an error** (§6), and no redirect is followed.

``urllib`` from the stdlib, so no new dependency, its connections kept open and reused
(:mod:`http_keepalive`). Qt-free.
"""

from __future__ import annotations

import json
import ssl
import threading
import urllib.error
import urllib.request
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from functools import partial
from typing import Any
from urllib.parse import urljoin

from . import http_keepalive, log_redact, server_log
from .evidence_api_entry import ApiEndpoint
from .evidence_store import Absent, AuthRequired, EvidenceError, StorageFailure, signed
from .evidence_tree import OperationScope, ScopeLocal, enter_scope
from .server_certificate import Openers, got_through, refused
from .web_address import API_PREFIX, address_only

BLOCK = 1 << 16  # transfer block: the unit at which a transfer notices a cancel
SIGNATURE = "x-bench-store"  # header name, lower-cased as the answers are read
SIGNATURE_VALUE = "v1"

#: The kinds a server may ECHO. ``foreign`` and ``cancelled`` are deliberately not
#: here: the app concludes those itself (§5), and a server that could echo ``foreign``
#: would be able to shut a project's evidence doors from the outside.
ECHOED_KINDS = frozenset(
    {"invalid", "not_found", "auth", "denied", "unreachable", "timeout", "corrupt", "internal"}
)

#: §5.1, status → the app's kind. The reasoning that is not obvious: 409 is
#: ``invalid`` so one protected path quarantines one queue entry instead of stalling
#: every other bench's uploads behind it; 429 and 503 are ``unreachable`` so the app
#: backs off instead of hammering file by file; 507 is ``denied`` because the server
#: is up and an offline banner would send the operator to the network, not the disk.
STATUS_KIND: dict[int, str] = {
    400: "invalid",
    401: "auth",
    403: "denied",
    404: "not_found",
    405: "invalid",
    408: "timeout",
    409: "invalid",
    410: "not_found",
    411: "invalid",
    412: "invalid",
    413: "invalid",
    414: "invalid",
    416: "corrupt",
    422: "corrupt",
    429: "unreachable",
    500: "internal",
    501: "invalid",
    502: "unreachable",
    503: "unreachable",
    504: "timeout",
    507: "denied",
}


class NotOurServer(ConnectionError):
    """Something answered, and it does not speak this API — no ``X-Bench-Store``.

    A ``ConnectionError``, so every caller classifies it as ``unreachable`` exactly
    as a refused connection; its own type only so *Check access* can say "that
    address answers, but it is not a test-bench server" instead of "cannot reach it",
    which would send the user to the network over a proxy or a portal in the way.
    """


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Every redirect is an answer, never a second request."""

    def redirect_request(self, *_args: Any, **_kw: Any) -> None:
        return None


def _as_error(kind: str, message: str) -> BaseException:
    """The kind as the exception the contract requires: ``evidence_store_fs.os_error``
    reads these ``OSError`` shapes back into the same kinds, so a failure keeps its
    meaning all the way to the user, and the three kinds with no ``OSError`` shape are
    raised as the typed error directly, as the FTPS tree does for ``corrupt``."""
    if kind == "auth":
        return AuthRequired(message)
    if kind == "not_found":
        return Absent(message)
    if kind == "denied":
        return PermissionError(message)
    if kind == "unreachable":
        return ConnectionError(message)
    if kind == "timeout":
        return TimeoutError(message)
    return EvidenceError(kind, message)


#: credential key -> (user, token), the same injected shape the FTPS tree takes; the
#: user rides back with the secret rather than being declared in a project's config.
Credentials = Callable[[str], tuple[str, str]]


@dataclass
class _Answer:
    status: int
    headers: dict[str, str]
    body: bytes
    #: The call's token taken out of a text of the server's, for a person or the log.
    hide: Callable[[str], str] = str


# ---------------------------------------------------------------------------
# The wire
# ---------------------------------------------------------------------------


class _Wire:
    """The opener, the credential, the URLs, one request and the §5 translation. Nothing
    here knows what a call means: :class:`evidence_api_http.ApiWire` does."""

    def __init__(self, endpoint: ApiEndpoint, credentials: Credentials | None = None) -> None:
        self.endpoint = endpoint
        self.base = endpoint.base  # raises on a bad address before anything is tried
        self.identity = endpoint.identity
        self.credentials = credentials
        self.requests = 0  # what a cost pin counts
        self._info: dict[str, Any] | None = None
        self._local = ScopeLocal()
        #: Which opener a call takes: this PC's choice for this server, asked before each one.
        self.openers = Openers(self.endpoint, self._opener)

    @property
    def scope(self) -> OperationScope | None:
        """The open operation's scope, or ``None`` outside one."""
        return self._local.scope

    @contextmanager
    def operation(self, cancel: threading.Event | None = None) -> Iterator[OperationScope]:
        """The scope for ONE store operation: one cancel flag. Re-entrant, so a store
        method may enter it without knowing whether its caller already did."""
        with enter_scope(self._local, OperationScope(cancel=cancel)) as scope:
            yield scope

    # -- transport ------------------------------------------------------------------

    @staticmethod
    def _opener(context: ssl.SSLContext, pool: Any, proxy: str) -> urllib.request.OpenerDirector:
        """One opener: *context* (the TLS :class:`server_certificate.Openers` chose), the
        connections kept in *pool*, and the proxy from the settings, never from the environment."""
        if proxy.lower() == "direct":
            handler: urllib.request.BaseHandler = urllib.request.ProxyHandler({})
        elif proxy:
            handler = urllib.request.ProxyHandler({"http": proxy, "https": proxy})
        else:
            handler = urllib.request.ProxyHandler()  # the system's, PAC/WPAD included
        return urllib.request.build_opener(
            http_keepalive.KeepAliveHTTPSHandler(pool, context),
            http_keepalive.KeepAliveHTTPHandler(pool),
            handler,
            _NoRedirect(),
        )

    def _signed(self, given: str | None) -> tuple[str, ApiEndpoint]:
        """The token a call carries (*given*: a manager's, for that call alone; else the one the
        injected lookup has for this server) and the endpoint it goes out over: the saved
        sign-in's connection. A manager's token without one is refused: nothing says how it may
        travel."""
        _user, saved, endpoint = signed(self.credentials, self.endpoint)
        if not saved:
            elsewhere = _elsewhere(self.base) if self.credentials is not None else ""
            if given or elsewhere:
                raise StorageFailure(
                    "auth",
                    "no_sign_in",
                    f"No sign-in is saved on this PC for {self.base}.{elsewhere or _ADD_SIGN_IN}",
                )
        endpoint.check_flags()
        return saved if given is None else given, endpoint

    def request(
        self,
        method: str,
        url: str,
        *,
        body: bytes | None = None,
        headers: dict[str, str] | None = None,
        allow: tuple[int, ...] = (),
        token: str | None = None,
        what: str = "",
        sink: Callable[[bytes], object] | None = None,
    ) -> _Answer:
        """One call. Answers in ``allow`` come back instead of raising, because a
        status the caller asked for is an answer (§5.2). *sink* takes a successful
        answer's body block by block as it arrives (the answer's ``body`` is then empty):
        what came before a broken connection is kept, and a download resumes from it."""
        self.check_cancel(what or url)
        sending = dict(headers or {})
        bearer, endpoint = self._signed(token)
        if bearer:
            sending["Authorization"] = f"Bearer {bearer}"
        if body is not None:
            sending["Content-Length"] = str(len(body))
        hide = partial(log_redact.hide, secret=bearer)  # wherever this server repeats the token
        request = urllib.request.Request(url, data=body, headers=sending, method=method)
        self.requests += 1
        opener = self.openers.opener(endpoint)
        with server_log.http(method, url, self.base) as call:  # never a header, never a body
            try:
                with opener.open(request, timeout=self.endpoint.timeout_s) as response:
                    head = (response.status, _headers(response.headers, hide))
                    answer = _Answer(*head, self._read(response, sink), hide)
            except urllib.error.HTTPError as exc:
                answer = _Answer(exc.code, _headers(exc.headers, hide), exc.read(), hide)
            except EvidenceError:
                raise
            except Exception as exc:  # every transport failure leaves as an OSError
                raise _transport_error(exc, what or url, self, endpoint, hide) from None
            call.answered(answer.status, answer.headers)
        got_through(self.identity)
        if answer.status in _REDIRECTS:
            raise _redirected(self.base, url, answer.headers.get("location", ""), hide)
        self._verify_signature(answer, what or url)
        if answer.status >= 400 and answer.status not in allow:
            raise _refusal(answer, what or url)
        return answer

    def _read(self, response: Any, sink: Callable[[bytes], object] | None = None) -> bytes:
        """The body, block by block, honouring the scope's cancel between blocks; into
        *sink* when there is one."""
        out = bytearray()
        while True:
            self.check_cancel("download")
            block = response.read(BLOCK)
            if not block:
                return bytes(out)
            if sink is not None:
                sink(block)
            else:
                out += block

    def _verify_signature(self, answer: _Answer, what: str) -> None:
        """``X-Bench-Store: v1`` on EVERY answer, or nothing of ours was reached: the
        app treats a 404 as proof a file is not there, and a captive portal, a
        misrouted proxy and an expired gateway all answer 404 too."""
        if answer.headers.get(SIGNATURE, "").strip() != SIGNATURE_VALUE:
            raise NotOurServer(f"that address answers, but it is not a test-bench server ({what})")

    # -- urls -----------------------------------------------------------------------

    def api(self, tail: str) -> str:
        return f"{self.base}{API_PREFIX}/{tail}"

    # -- scope ----------------------------------------------------------------------

    def check_cancel(self, what: str) -> None:
        scope = self.scope
        if scope is not None and scope.cancelled():
            raise EvidenceError("cancelled", f"cancelled: {what}")

    # -- discovery ------------------------------------------------------------------

    def info(self) -> dict[str, Any]:
        """``/info`` (§3.1), read once per wire: what this server will and will not do."""
        if self._info is None:
            answer = self.request("GET", self.api("info"), what="/info")
            self._info = shown_info(_json_object(answer.body), answer.hide)
        return self._info

    def read_info(self) -> dict[str, Any] | None:
        """``/info`` as this wire read it; ``None`` before it was."""
        return self._info


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _headers(sent: Any, hide: Callable[[str], str]) -> dict[str, str]:
    """An answer's headers, lower-cased; the one shown and logged without the token."""
    found = {str(k).lower(): str(v) for k, v in sent.items()}
    if "x-request-id" in found:
        found["x-request-id"] = hide(found["x-request-id"])
    return found


def shown_info(info: dict[str, Any], hide: Callable[[str], str]) -> dict[str, Any]:
    """``/info`` with the token out of what is only shown of it: the user's name and the API
    versions. The roles decide what may be done: they are hidden where they are shown."""
    user = info.get("user")
    if isinstance(user, dict) and "name" in user:
        user["name"] = hide(str(user["name"]))
    if isinstance(info.get("api_versions"), list):
        spoken = API_PREFIX.rpartition("/v")[2]  # compared before anything is hidden
        info["api_versions"] = [
            v if str(v) == spoken else hide(str(v)) for v in info["api_versions"]
        ]
    return info


def error_details(body: bytes) -> dict[str, Any]:
    """The ``details`` of a §5 envelope — what the unauthenticated ``/info`` answers
    with, and the whole public surface of a server (§3.1)."""
    found = _json_object(body).get("error")
    found = found.get("details") if isinstance(found, dict) else None
    return found if isinstance(found, dict) else {}


def _json_object(body: bytes) -> dict[str, Any]:
    try:
        found = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return {}
    return found if isinstance(found, dict) else {}


def envelope(body: bytes, hide: Callable[[str], str] = str) -> tuple[str, str, str, str]:
    """``(code, kind, message, path)`` of a §5 error body; empty strings when it is
    not one. The server's own sentence is what the user is shown (and logged), as the app
    keeps a text from outside (``log_redact.foreign``: cut short, any secret hidden), the
    token taken out first (*hide*). ``code`` and ``kind`` are as sent: they decide."""
    found = _json_object(body).get("error")
    if not isinstance(found, dict):
        return "", "", "", ""
    return (
        str(found.get("code") or ""),
        str(found.get("kind") or ""),
        log_redact.foreign(hide(str(found.get("message") or ""))),
        hide(str(found.get("path") or "")),
    )


_REDIRECTS = frozenset({301, 302, 303, 307, 308})


def _redirected(
    base: str, url: str, location: str, hide: Callable[[str], str] = str
) -> StorageFailure:
    """The redirect a call to *url* got, in words. It is not followed: the token is for the
    address typed. The address to enter instead is named when it is sure: the same call, under
    another base. ``unreachable``, so uploads wait: a network's sign-in page answers so too,
    until somebody signs in there."""
    try:
        named = hide(address_only(urljoin(url, location))) if location else ""
    except ValueError:
        named = ""
    call = url.partition("?")[0][len(base) :]
    if named.endswith(f"/{call}"):
        fix = f"If that is your server, enter {named[: -len(call)]} in Settings ▸ Server."
    else:
        fix = "Ask the server's administrator for the address to enter in Settings ▸ Server."
    to = log_redact.foreign(named) if named else "another address"
    return StorageFailure(
        "unreachable",
        "redirected",
        f"{base} sends this PC on to {to}. Nothing was sent there: a sign-in goes only to the "
        f"address it was saved for. {fix}",
    )


_ADD_SIGN_IN = " Add its token in Settings ▸ Server."


def _elsewhere(base: str) -> str:
    """Where this PC's server of that host is, when a project names its former http address."""
    from . import server_settings  # above this module

    return server_settings.other_address_note(base)


def _refusal(answer: _Answer, what: str) -> BaseException:
    """A non-2xx answer as the failure the contract requires (§5.1).

    An echoed ``kind`` the app knows wins, so a server may invent any ``code`` and
    still produce the right behaviour; otherwise the status decides.
    ``store_entry_missing`` is the one code that overrides its status: a base path
    that is not there is a configuration mistake, not "no evidence here".
    """
    code, echoed, message, path = envelope(answer.body, answer.hide)
    default = (
        "denied" if code == "store_entry_missing" else STATUS_KIND.get(answer.status, "denied")
    )
    kind = echoed if echoed in ECHOED_KINDS else default
    said = message or f"the server answered {answer.status}"
    where = path or what
    return _as_error(kind, f"{said} ({where})" if where else said)


#: What OpenSSL says of an answer that is no TLS: the server speaks plain HTTP there.
_NOT_TLS = frozenset({"WRONG_VERSION_NUMBER", "RECORD_LAYER_FAILURE", "HTTP_REQUEST"})


def _transport_error(
    exc: BaseException, what: str, wire: _Wire, endpoint: ApiEndpoint, hide: Callable[[str], str]
) -> BaseException:
    """A failure that never became an answer. A rejected certificate is ``denied``,
    never ``unreachable``: the host answered and TRUST failed, and reporting it as a
    network problem hides a wrong hostname or an expired certificate behind an
    offline banner. It is said in words, Python's text logged (:mod:`server_certificate`)."""
    where = f" ({what})" if what else ""
    reason = getattr(exc, "reason", exc)
    if isinstance(reason, ssl.SSLCertVerificationError):
        return refused(reason, wire.identity, endpoint, where, wire.scope)
    if isinstance(reason, ssl.SSLError) and reason.reason in _NOT_TLS:
        return StorageFailure(
            "unreachable",
            "tls_off",
            f"{wire.base} does not answer with an encrypted connection (TLS), so nothing was "
            "sent. If this server speaks plain HTTP, enter its http:// address in Settings ▸ "
            "Server, choose plain HTTP and click Save sign-in.",
            str(reason),
        )
    if isinstance(reason, ssl.SSLError):
        return ConnectionError(f"TLS failed: {reason}{where}")
    if isinstance(reason, TimeoutError):
        return TimeoutError(f"{reason}{where}")
    if isinstance(exc, TimeoutError):
        return TimeoutError(f"{exc}{where}")
    return ConnectionError(f"{hide(str(reason))}{where}")
