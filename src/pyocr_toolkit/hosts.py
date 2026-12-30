"""Which names the app answers to: the defence against DNS rebinding.

There is no login, so the browser's same-origin rule is what keeps other websites from reading
your documents. A site can get around it: ``evil.example`` first points at its own server, then
at 127.0.0.1. The page it loaded now talks to this app, and to the browser that is still
"the same site". The request gives itself away though, because its ``Host`` header says
``evil.example``. So only known names get an answer.

IP addresses are always fine: the trick needs a name whose address can change.
"""

from __future__ import annotations

import ipaddress


def _name(host: str) -> str:
    """``Host`` header or a setting's entry -> bare lower-case name: ``[::1]:8000`` -> ``::1``."""
    host = host.strip().lower().rpartition("://")[2].partition("/")[0]
    if host.startswith("["):
        return host[1:].partition("]")[0]
    if host.count(":") == 1:  # more colons: an IPv6 address without brackets
        host = host.partition(":")[0]
    return host.rstrip(".")


def host_allowed(header: str | None, allowed: str) -> bool:
    """``allowed`` is the ``ALLOWED_HOSTS`` setting: names, ``*.domain`` patterns or ``*``, comma-separated."""
    host = _name(header or "")
    if not host or host == "localhost" or host.endswith(".localhost"):  # browsers always send a Host
        return True
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        pass
    for entry in (_name(x) for x in allowed.split(",") if x.strip()):
        if entry in ("*", host) or (entry.startswith("*.") and host.endswith(entry[1:])):
            return True
    return False
