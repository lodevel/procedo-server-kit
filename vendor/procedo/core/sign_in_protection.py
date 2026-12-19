"""The connection a sign-in was saved for, on this PC's Settings pages.

A saved secret decides how it travels: when this PC has one for a server, encryption, CA bundle
and proxy are those it was saved with, and what a project, or a files place read from a database,
says of them is ignored (``evidence_store.signed``). So nothing that travels can weaken it.

Not here: *Accept any certificate*, this PC's own choice for a server, which no project carries
(``server_certificate``), and an SSH server's confirmed key (``evidence_known_hosts``).
Qt-free, no I/O.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Protection:
    """One connection's: ``Protection()`` is encrypted, the server's certificate checked against
    those this PC trusts, through the system's proxy."""

    plain: bool = False  # everything in clear
    ca_bundle: str = ""  # the file the certificate is checked against INSTEAD of this PC's
    proxy: str = ""  # a web server's: "direct" for none, else the proxy's address
