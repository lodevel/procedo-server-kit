"""Evidence-store credentials — on THIS machine, never in a project's config.

A project's ``config/config.json`` travels to shares and into ``.tpkg`` exports, so
no backend declares a credential parameter and nothing of the sort is ever written
into an entry. The secret lives in the machine scope
(``%APPDATA%/Procedo/app_settings.json``) instead, keyed per SERVER by the key the
backend computes (:func:`evidence_store.credential_key`: its address, never a folder
on it — :attr:`evidence_ftps_conn.FtpsEndpoint.credential_key` is host and port), so
every project and every evidence folder on one server share one sign-in::

    "evidence_credentials": {
        "ftps://bench-ftp:21": {"user": "bench", "secret": "dpapi:<base64>"},
        "sftp://bench-sftp:22": {"user": "lab", "secret": "dpapi:<passphrase>",
                                 "key_file": "dpapi:<the key file's path>"}
    }

An SFTP server is signed in to with a password or a private key file, chosen per PC
(owner, 2026-11-06): the key file's path is kept beside the secret, encrypted like it, and
the secret is then the key's passphrase. :func:`lookup` answers an
:class:`evidence_store.SignIn` that also carries the key file and the server's host key this
PC confirmed (:mod:`evidence_known_hosts`), so an SSH connection gets everything it needs
from the one lookup every backend is already handed.

The key is the backend's verbatim: a key spelled anywhere else would file a secret no
store looks up.

**Storage.** On Windows the secret is encrypted with DPAPI (``CryptProtectData``
through ``ctypes``, user scope, ``CRYPTPROTECT_UI_FORBIDDEN`` so it can never block
on a prompt), passing **the endpoint identity as the optional entropy**: a blob
copied under another endpoint's entry does not decrypt, so moving a secret between
endpoints by hand fails loudly instead of silently authenticating somewhere else.
Anywhere else there is no OS key store to use, and the secret is stored in clear
behind a visible warning (:data:`PLAINTEXT_WARNING`) rather than behind an
encryption this app would have to keep the key for — which would not be encryption.
The scheme rides in the stored value (``dpapi:`` / ``plaintext:``), so a plaintext
blob is never mistaken for an encrypted one.

**No environment fallback**: the Settings field is the single source, and an empty
field means no credential (the store then logs in with an empty password and the
server's refusal surfaces as ``auth``). A stored secret this machine or user cannot
decrypt is an ``auth`` error naming what to do, never a silent empty password.

Qt-free, stdlib only, imports no backend.
"""

from __future__ import annotations

import base64
import binascii
import logging
import os
import threading
from collections.abc import Callable
from dataclasses import asdict
from functools import partial
from pathlib import Path, PureWindowsPath
from typing import Any

from . import app_settings, evidence_known_hosts, evidence_signed_in, workers
from .evidence_store import VERIFIED, EvidenceError, SignIn
from .sign_in_protection import Protection

log = logging.getLogger(__name__)

SECTION = "evidence_credentials"
#: An SSH server's entry may also name the private key file this PC signs in with
#: (encrypted like the secret, which is then its passphrase).
KEY_FILE = "key_file"
#: The connection an entry was saved for, when it is not the verified, encrypted one.
PROTECTION = "protection"
DPAPI = "dpapi"
PLAINTEXT = "plaintext"
PLAINTEXT_WARNING = (
    "stored in clear in this machine's app_settings.json — Windows DPAPI is not "
    "available here and this app will not pretend to encrypt it; the file is kept "
    "readable by this account alone (0600), without which every other account on "
    "the machine could read the password"
)
_CRYPTPROTECT_UI_FORBIDDEN = 0x1


def dpapi_available() -> bool:
    """Whether a saved secret is encrypted (Windows) or kept in clear."""
    return os.name == "nt"


# ---------------------------------------------------------------------------
# DPAPI through ctypes (Windows only; no new dependency)
# ---------------------------------------------------------------------------


def _crypt(name: str, data: bytes, entropy: bytes) -> bytes:
    """``CryptProtectData`` / ``CryptUnprotectData`` with ``entropy`` bound in.

    The buffers are held in locals for the whole call: a ``DATA_BLOB`` points into
    one, and letting it go out of scope would leave the pointer dangling.
    """
    import ctypes
    from ctypes import wintypes

    class _Blob(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    data_buf = ctypes.create_string_buffer(data, len(data))
    entropy_buf = ctypes.create_string_buffer(entropy, len(entropy))
    given = _Blob(len(data), ctypes.cast(data_buf, ctypes.POINTER(ctypes.c_char)))
    salt = _Blob(len(entropy), ctypes.cast(entropy_buf, ctypes.POINTER(ctypes.c_char)))
    out = _Blob()
    ok = getattr(ctypes.windll.crypt32, name)(
        ctypes.byref(given),
        None,  # description: never a place for anything about the secret
        ctypes.byref(salt),
        None,
        None,
        _CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(out),
    )
    if not ok:
        raise OSError(ctypes.GetLastError(), f"{name} failed")  # type: ignore[attr-defined]
    try:
        return ctypes.string_at(out.pbData, out.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(out.pbData)


def encode_secret(secret: str, identity: str) -> str:
    """The value stored for ``identity`` — ``""`` for no credential at all."""
    if not secret:
        return ""
    raw = secret.encode("utf-8")
    if dpapi_available():
        sealed = _crypt("CryptProtectData", raw, identity.encode("utf-8"))
        return f"{DPAPI}:{base64.b64encode(sealed).decode('ascii')}"
    log.warning("Evidence credential for %s is %s", identity, PLAINTEXT_WARNING)
    return f"{PLAINTEXT}:{base64.b64encode(raw).decode('ascii')}"


def decode_secret(stored: str, identity: str) -> str:
    """The secret back, or ``EvidenceError("auth")`` when this machine cannot read it
    (a blob copied under another endpoint's entry, another Windows user's blob, a
    truncated settings file). Never a silently empty password."""
    if not stored:
        return ""
    scheme, _sep, payload = str(stored).partition(":")
    if scheme == DPAPI and not dpapi_available():
        # A settings file carried between machines, or a roaming profile: the blob is
        # real but only Windows can open it. Without this the ``ctypes.windll`` lookup
        # raises ``AttributeError`` straight out of the module, which is neither an
        # ``OSError`` nor the typed error the docstring promises.
        raise EvidenceError(
            "auth",
            f"the stored credential for {identity} was encrypted with Windows DPAPI "
            "and cannot be read on this system — enter it again in Settings",
        )
    try:
        raw = base64.b64decode(payload, validate=True)
        if scheme == PLAINTEXT:
            return raw.decode("utf-8")
        if scheme == DPAPI:
            return _crypt("CryptUnprotectData", raw, identity.encode("utf-8")).decode("utf-8")
    except (OSError, ValueError, binascii.Error, AttributeError) as exc:
        raise EvidenceError(
            "auth",
            f"the stored credential for {identity} cannot be read on this machine "
            f"({exc}) — enter it again in Settings",
        ) from exc
    raise EvidenceError(
        "auth",
        f"the stored credential for {identity} is in an unknown format {scheme!r} — "
        "enter it again in Settings",
    )


# ---------------------------------------------------------------------------
# The machine-scope store
# ---------------------------------------------------------------------------


def _entries(data: dict[str, Any] | None = None) -> dict[str, Any]:
    return app_settings.typed(SECTION, dict, {}, data)


def _entry(identity: str) -> dict[str, Any]:
    found = _entries().get(identity)
    return found if isinstance(found, dict) else {}


def endpoints() -> list[str]:
    """Every endpoint this machine holds a credential for, sorted."""
    return sorted(_entries())


def user_for(identity: str) -> str:
    return str(_entry(identity).get("user") or "")


def has_credential(identity: str) -> bool:
    return bool(_entry(identity))


def has_secret(identity: str) -> bool:
    """A password is stored (as opposed to a user with an empty one)."""
    return bool(_entry(identity).get("secret"))


def key_file_for(identity: str) -> str:
    """The private key file this PC signs in to the server *identity* with, ``""`` when it
    signs in with a password (an SFTP server, slice 6b: chosen per PC, never in a project)."""
    return _key_file_in(_entry(identity), identity)


def key_in_project(identity: str) -> str:
    """What to tell the user whose key file for *identity* lies in a project (``""``: it does
    not). Off the GUI thread: it looks for the project around the file."""
    held = key_file_for(identity)
    for folder in Path(held).parents if held else ():
        if (folder / "config" / "config.json").is_file():
            return (
                f"This key file is inside the project {folder.name}: it is never copied, exported "
                "or synced with it. Better keep it outside, in your own .ssh folder."
            )
    return ""


def _key_file_in(entry: dict[str, Any], identity: str) -> str:
    return decode_secret(str(entry.get(KEY_FILE) or ""), identity)


def _belongs(entry: dict[str, Any], identity: str, user: str, key_file: str | None) -> bool:
    """Whether the secret stored in *entry* is the one for *user* signing in with *key_file*
    (``""``: with the password; ``None``: a server that takes no key file). The one rule, of
    Save and of Test sign-in."""
    if str(entry.get("user") or "") != user:
        return False
    return key_file is None or _signs_in_with(entry, identity, key_file)


def _signs_in_with(entry: dict[str, Any], identity: str, key_file: str) -> bool:
    """Whether the stored *entry* is for *key_file* (``""``: for the password), however its path
    is written."""
    try:
        held = _key_file_in(entry, identity)
    except EvidenceError:  # a key file this PC cannot read is not the one picked now
        return False
    if not held or not key_file:
        return held == key_file
    return _spelled(held) == _spelled(key_file)


def _spelled(path: str) -> str:
    return os.path.normcase(os.path.normpath(path))


def effective_user(identity: str, typed: str) -> str:
    """The user a settings page means: the one *typed*, else the one saved for *identity*."""
    return typed.strip() or user_for(identity)


def entered(
    identity: str, user: str, typed: str, shown: Protection, *, key_file: str | None = None
) -> SignIn:
    """What *Test sign-in* of a settings page signs in with: what is typed there, else what is
    stored for the same user and the same way of signing in (:func:`_belongs`), over the
    connection that page shows (*shown*), as *Save sign-in* would keep it. A sign-in this PC
    cannot read is ``auth`` (:func:`decode_secret`), never an empty password."""
    entry = _entry(identity)
    user, secret = effective_user(identity, user), typed
    if not typed:
        if not key_file:
            _key_file_in(entry, identity)  # raises: no key file was picked instead of it
        if _belongs(entry, identity, user, key_file):
            secret = decode_secret(str(entry.get("secret") or ""), identity)
    return SignIn(
        user,
        secret,
        key_file=key_file or "",
        host_key=evidence_known_hosts.pinned(identity),
        saved_for=shown,
    )


def _saved_for(entry: dict[str, Any]) -> Protection:
    """The connection *entry* was saved for; one that says nothing, the verified one."""
    kept = entry.get(PROTECTION)
    kept = kept if isinstance(kept, dict) else {}
    return Protection(
        plain=kept.get("plain") is True,
        ca_bundle=str(kept.get("ca_bundle") or ""),
        proxy=str(kept.get("proxy") or ""),
    )


def saved_for(identity: str) -> Protection:
    """The connection this endpoint's sign-in was saved for (``evidence_store.signed``)."""
    return _saved_for(_entry(identity))


_SHOWN = threading.local()


def as_shown(identity: str, shown: Protection, fn: Callable[..., Any]) -> Callable[..., Any]:
    """*fn*, run with the sign-in of *identity* going out over *shown* on that thread alone: the
    connection Settings ▸ Server shows, tried by its Check access before anything is saved."""

    def run(*args: Any, **kwargs: Any) -> Any:
        _SHOWN.over = (identity, shown)
        try:
            return fn(*args, **kwargs)
        finally:
            del _SHOWN.over

    return run


#: What was saved for each server when this process first connected to it, until it changes: a
#: new password, key or connection, or none any more.
_used: dict[str, dict[str, Any]] = {}


def _changed(identity: str) -> bool:
    """Whether what was used to connect to *identity* is no longer what is saved (said once)."""
    if _used.get(identity, entry := _entry(identity)) == entry:
        return False
    _used.pop(identity, None)
    return True


def _follow_the_other_app() -> None:
    """On the settings-watch thread, when the settings file changed from outside: what is signed in
    with a sign-in the other app changed or removed is closed, as :func:`save` and :func:`remove`
    do here."""
    for identity in filter(_changed, list(_used)):
        workers.submit(partial(evidence_signed_in.close, identity), name="former-sign-in")


app_settings.on_outside_change(_follow_the_other_app)


def lookup(identity: str) -> SignIn:
    """The ``Credentials`` callable ``open_store`` forwards to a backend:
    ``(user, password)`` for this endpoint, ``("", "")`` when none is stored — with the
    connection it was saved for and, for an SSH server, the key file it signs in with and the
    host key this PC confirmed for it (:class:`evidence_store.SignIn`)."""
    entry = _entry(identity)
    _used.setdefault(identity, entry)
    tried, shown = getattr(_SHOWN, "over", ("", VERIFIED))
    return SignIn(
        str(entry.get("user") or ""),
        decode_secret(str(entry.get("secret") or ""), identity),
        key_file=_key_file_in(entry, identity),
        host_key=evidence_known_hosts.pinned(identity),
        saved_for=shown if tried == identity else _saved_for(entry),
    )


def save(
    identity: str,
    user: str,
    secret: str | None,
    *,
    key_file: str | None = None,
    shown: Protection = VERIFIED,
) -> None:
    """Store (or replace) this endpoint's credential. The secret is encoded here and
    never logged.

    ``secret=None`` keeps whatever is stored (the editor never reads a password back
    into its field, so an untouched field must not wipe one); ``""`` stores "no
    password" — the store then signs in with an empty one and the server's refusal
    surfaces as ``auth``, which is the honest outcome of an empty field. An empty *user* is the
    stored one, as *Test sign-in* takes it (:func:`entered`).

    ``key_file`` (an SSH server): the private key file to sign in with, encrypted like the
    secret, which is then the key's passphrase; ``""`` signs in with the password again and
    ``None`` keeps what is stored. A stored secret is only kept for the user and the way of
    signing in it was saved for (:func:`_belongs`).

    ``shown``: the connection the page saving it shows, remembered with it: the secret goes out
    over that one (``evidence_store.signed``). What is open with the former sign-in is closed,
    here and in the other running app; an operation at work finishes.
    """
    if not identity:
        raise EvidenceError("invalid", "a credential needs the endpoint it belongs to")
    blob = None if secret is None else encode_secret(secret, identity)
    key_blob = None if key_file is None else encode_secret(key_file.strip(), identity)
    wanted = effective_user(identity, user)

    def mutate(data: dict[str, Any]) -> Any:
        entries = dict(_entries(data))
        held = entries.get(identity) if isinstance(entries.get(identity), dict) else {}
        kept = str(held.get("secret") or "")
        if not _belongs(held, identity, wanted, key_file if key_file is None else key_file.strip()):
            kept = ""
        entry = {"user": wanted, "secret": kept if blob is None else blob}
        kept_key = str(held.get(KEY_FILE) or "") if key_blob is None else key_blob
        if kept_key:
            entry[KEY_FILE] = kept_key
        if shown != VERIFIED:
            entry[PROTECTION] = asdict(shown)
        entries[identity] = entry
        data[SECTION] = entries

    # Merge-safe (another window's settings are re-read first) and RAISING: a
    # credential that reports success having stored nothing is the one outcome this
    # refuses — the user would then meet an ``auth`` failure with no idea why.
    try:
        app_settings.update_app_settings(mutate)
    except OSError as exc:
        raise EvidenceError(
            "denied", f"the credential for {identity} could not be stored: {exc}"
        ) from exc
    stored = _entry(identity)  # read back: the write is only real if it is there
    if (
        stored.get("user") != wanted
        or (blob is not None and stored.get("secret") != blob)
        or (key_blob is not None and str(stored.get(KEY_FILE) or "") != key_blob)
    ):
        raise EvidenceError(
            "denied",
            f"the credential for {identity} was not stored — check that "
            f"{app_settings.get_app_settings_file()} is writable",
        )
    if _changed(identity):
        evidence_signed_in.close(identity)  # the next operation signs in with what was saved
    log.info("Evidence credential saved for %s (user %r)", identity, wanted)


def remove(identity: str) -> bool:
    """Forget this endpoint's credential, and close what is signed in with it, here and in the other
    running app (:func:`_follow_the_other_app`). True when one was there."""

    def mutate(data: dict[str, Any]) -> Any:
        entries = dict(_entries(data))
        if entries.pop(identity, None) is None:
            return False
        data[SECTION] = entries

    if not app_settings.update_app_settings(mutate):  # merge-safe, like save
        return False
    _used.pop(identity, None)
    evidence_signed_in.close(identity)  # nothing goes on under it
    log.info("Evidence credential removed for %s", identity)
    return True


def describe(
    key: str, where: str, secret: str = "password", *, shown: Protection | None = None
) -> str:
    """One line for the GUI: which sign-in the server at *key* will use, and how it is
    held — the server named *where* (its address, never the key), its secret called
    *secret* (``token`` for the web server). Never the secret, and never its length. *shown*:
    the connection the settings page shows, said when the sign-in was saved for another."""
    held = _held(key, where, secret)
    if shown is None or not _entry(key) or saved_for(key) == shown:
        return held
    return f"{held} It uses the connection settings it was saved with, not those shown: {USE_SHOWN}"


USE_SHOWN = "click Save sign-in to use these."


def _held(key: str, where: str, secret: str) -> str:
    if not key:
        return "No server yet."
    entry = _entry(key)
    if not entry:
        return f"No sign-in saved for {where}."
    user = str(entry.get("user") or "")
    who = f"Saved for {user} at {where}" if user else f"Saved for {where}"
    sealed = str(entry.get("secret") or "").startswith(f"{DPAPI}:")
    how = (
        "encrypted with Windows DPAPI"
        if sealed
        else "stored in clear (copied from another PC): type it again and Save sign-in"
        if dpapi_available()
        else PLAINTEXT_WARNING
    )
    if entry.get(KEY_FILE):  # named by its file name, never its path's folders or contents
        try:
            name = PureWindowsPath(key_file_for(key)).name
        except EvidenceError:
            name = "(cannot be read on this PC)"
        held = f"passphrase {how}" if entry.get("secret") else "no passphrase"
        return f"{who} — key file {name}, {held}."
    if not entry.get("secret"):
        return f"{who} — no {secret}."
    return f"{who} — {secret} {how}."
