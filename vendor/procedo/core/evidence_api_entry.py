"""What a config entry says of the web server: its endpoint, the key its sign-in is filed under,
the connection it asks for and the parameters a project's origin record keeps (the class methods
of :class:`evidence_store_api.ApiStore` a caller asks without opening a store).

The endpoint's identity is one spelling of one server (A.2, A.4 row 5; :mod:`web_address`): it
routes durable outbox entries, so it must never move. Qt-free.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any
from urllib.parse import urlsplit

from .evidence_remote_cache import flag
from .evidence_store import EvidenceError, contradiction
from .sign_in_protection import Protection
from .web_address import normalize_base, proxy_problem

#: The scheme of a plain HTTP server's :attr:`ApiEndpoint.credential_key`.
PLAIN_KEY = "http+plain"


@dataclass(frozen=True)
class ApiEndpoint:
    """Where the web server is: its base address and the transport's settings, no credential.
    It has no folder: the server addresses a project by its id."""

    base_url: str
    tls: bool = True
    insecure: bool = False
    ca_bundle: str = ""
    timeout_s: float = 30.0
    proxy: str = ""  # "" = the system proxy, "direct" = bypass, else a proxy URL

    @property
    def base(self) -> str:
        return normalize_base(self.base_url)

    @property
    def identity(self) -> str:
        """The stable, printable key that routes the outbox entries and keys the caches: the
        normalized address and its path prefix — NEVER the token (A.2). The scheme is the
        backend name, so toggling ``insecure`` cannot re-spell it and orphan a pending upload."""
        parts = urlsplit(self.base)
        return f"http://{parts.netloc}/{parts.path.strip('/')}"

    @property
    def protection(self) -> Protection:
        return Protection(self.insecure, self.ca_bundle.strip(), self.proxy.strip())

    @property
    def credential_key(self) -> str:
        """The key this server's token is filed under: the :attr:`identity`, and one of its own
        for plain HTTP, so a token saved for one of http and https never goes to the other."""
        plain = urlsplit(self.base).scheme == "http"
        return f"{PLAIN_KEY}{self.identity[len('http') :]}" if plain else self.identity

    def over(self, saved: Protection) -> ApiEndpoint:
        """This server over the connection its token was *saved* for (http or https: the key's)."""
        plain = urlsplit(self.base).scheme == "http"
        return replace(
            self, tls=not plain, insecure=plain, ca_bundle=saved.ca_bundle, proxy=saved.proxy
        )

    def check_flags(self) -> None:
        """Of the endpoint a call goes out over, before it does: ``insecure`` means plain HTTP and
        nothing else, the two flags contradict each other in BOTH directions, and a proxy holding
        a user or a password is refused, never repeated."""
        scheme = urlsplit(self.base).scheme
        if problem := proxy_problem(self.proxy):
            raise contradiction(problem)
        if self.tls and self.insecure:
            raise contradiction(
                "TLS and plain HTTP are both on, which cannot both be true: turn TLS "
                "off to accept sending the token and all evidence in clear, or clear "
                "plain HTTP to keep the connection encrypted"
            )
        if not self.tls and not self.insecure:
            raise contradiction(
                "TLS is off but plain HTTP is not asked for: plain HTTP sends the token "
                "and all evidence in clear, and must be chosen explicitly"
            )
        if self.insecure != (scheme == "http"):
            raise contradiction(
                f"the address is {scheme}:// but plain HTTP is "
                f"{'not ' if self.insecure else ''}asked for"
            )


def endpoint_of(params: dict[str, Any]) -> ApiEndpoint:
    """An endpoint from a config entry's declared params (never the credential, never Accept
    any certificate: this PC's, asked by the wire before each call, :mod:`server_certificate`)."""
    base_url = str(params.get("base_url") or "").strip()
    if not base_url:
        raise EvidenceError("invalid", "the web server needs an address")
    try:
        timeout = float(str(params.get("timeout") or 30).strip())
    except (TypeError, ValueError):
        raise EvidenceError("invalid", f"not a timeout: {params.get('timeout')!r}") from None
    return ApiEndpoint(
        base_url=base_url,
        tls=flag(params, "tls", True),
        insecure=flag(params, "insecure", False),
        ca_bundle=str(params.get("ca_bundle") or ""),
        timeout_s=timeout,
        proxy=str(params.get("proxy") or ""),
    )


class ApiEntry:
    """An entry of ``backend: http``, read."""

    ID = "http"

    @classmethod
    def endpoint_identity(cls, spec: dict[str, Any]) -> str:
        try:
            return endpoint_of(spec.get("params") or {}).identity
        except EvidenceError:
            return ""

    @classmethod
    def credential_key(cls, spec: dict[str, Any]) -> str:
        try:
            return endpoint_of(spec.get("params") or {}).credential_key
        except EvidenceError:
            return ""

    @classmethod
    def credential_params(cls, key: str) -> dict[str, str]:
        """The inverse of :meth:`credential_key`: what the credentials editor fills its fields
        with when the user picks a saved sign-in (``{}`` for a key that is not one of this
        backend's)."""
        try:
            parts = urlsplit(key)
        except ValueError:
            return {}
        if parts.scheme not in (cls.ID, PLAIN_KEY) or not parts.netloc:
            return {}
        prefix = parts.path.strip("/")
        place = f"{parts.netloc}/" + (f"{prefix}/" if prefix else "")
        if parts.scheme == PLAIN_KEY:
            return {"base_url": f"http://{place}", "tls": "off", "insecure": "on"}
        return {"base_url": f"https://{place}"}

    @classmethod
    def protection_of(cls, spec: dict[str, Any]) -> Protection:
        return endpoint_of(spec.get("params") or {}).protection

    @classmethod
    def sync_params(cls, spec: dict[str, Any]) -> dict[str, Any]:
        """This entry's server as the parameters a project's origin record reconnects with
        (:func:`project_transport.source_for`); never a credential, never Accept any
        certificate (this PC's, read when it connects)."""
        endpoint = endpoint_of(spec.get("params") or {})
        return {
            "base_url": endpoint.base_url,
            "tls": endpoint.tls,
            "insecure": endpoint.insecure,
            "ca_bundle": endpoint.ca_bundle,
            "timeout_s": endpoint.timeout_s,
            "proxy": endpoint.proxy,
        }
