"""Explicit listener and external request-header policy; no DNS lookups."""

from __future__ import annotations

import hmac
import ipaddress
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from urllib.parse import urlsplit

from .request_validation import RequestError


def check_singletons(values: Callable[[str], Sequence[str]], *additional: str) -> None:
    for name in ("Host", "Origin", "Authorization", *additional):
        if len(values(name)) > 1:
            raise RequestError(
                400, "bad_headers", "Duplicate request headers are refused."
            )


def local_hosts(port: int) -> frozenset[str]:
    """The Host headers a server on 127.0.0.1:``port`` answers."""
    return frozenset({f"127.0.0.1:{port}", f"localhost:{port}"})


def check_headers(
    header: Callable[[str], str | None],
    hosts: frozenset[str],
    token: str | None,
    discovery: str,
    origins: frozenset[str] | None = None,
) -> None:
    """Apply the shared Host, Origin and (if required) bearer-token policy."""
    if (header("Host") or "") not in hosts:
        raise RequestError(403, "bad_host", "Unexpected Host header.")
    origin = header("Origin")
    accepted_origins = (
        origins
        if origins is not None
        else frozenset(f"http://{host}" for host in hosts)
    )
    if origin and origin not in accepted_origins:
        raise RequestError(403, "bad_origin", "Cross-origin requests are refused.")
    if token is None:
        return
    scheme, _, sent = (header("Authorization") or "").partition(" ")
    if scheme.lower() != "bearer" or not hmac.compare_digest(
        sent.strip().encode(), token.encode()
    ):
        raise RequestError(
            401,
            "unauthorized",
            "Send 'Authorization: Bearer <token>'; `wgsextract serve` "
            f"printed the token and saved it in its {discovery}.",
        )


@dataclass(frozen=True)
class Listener:
    address: str
    port: int

    @property
    def loopback(self) -> bool:
        return ipaddress.ip_address(self.address).is_loopback

    @property
    def authority(self) -> str:
        host = f"[{self.address}]" if ":" in self.address else self.address
        return f"{host}:{self.port}"


def parse_listener(value: str, port: int) -> Listener:
    """Accept numeric IPs only: resolving a hostname must not broaden a bind."""
    try:
        if value.startswith("["):
            end = value.index("]")
            address = value[1:end]
            suffix = value[end + 1 :]
            if suffix:
                if not suffix.startswith(":"):
                    raise ValueError
                port = int(suffix[1:])
        elif value.count(":") == 1:
            address, number = value.split(":")
            port = int(number)
        else:
            address = value
        address = str(ipaddress.ip_address(address))
        if not 0 <= port <= 65535:
            raise ValueError
        return Listener(address, port)
    except ValueError:
        raise ValueError(
            "Listen must be a numeric IP address[:port] (IPv6: [address]:port)."
        ) from None


def advertised_listener_url(
    public_url: str | None, *, loopback: bool, allowed_hosts: frozenset[str]
) -> str | None:
    if public_url is None:
        if not loopback:
            raise ValueError(
                "Non-loopback listening requires a connectable server.public_url."
            )
        return None
    if loopback:
        raise ValueError("server.public_url is only for non-loopback listeners.")
    origin = exact_headers((public_url,), origins=True)
    advertised = urlsplit(next(iter(origin)))
    hostname = advertised.hostname or ""
    try:
        address = ipaddress.ip_address(hostname)
    except ValueError:
        address = None
    if address is not None and address.is_unspecified:
        raise ValueError("server.public_url cannot advertise a wildcard address.")
    host = (
        str(address) if address is not None else hostname.encode("idna").decode("ascii")
    )
    authority = f"[{host}]" if ":" in host else host
    if advertised.port is not None and advertised.port != (
        443 if advertised.scheme == "https" else 80
    ):
        authority += f":{advertised.port}"
    if authority not in allowed_hosts:
        raise ValueError("server.public_url authority must be in server.allowed_hosts.")
    return f"{advertised.scheme}://{authority}"


def exact_headers(
    values: str | tuple[str, ...] | None, *, origins: bool
) -> frozenset[str]:
    entries = (values,) if isinstance(values, str) else (values or ())
    for entry in entries:
        url = entry if origins else f"http://{entry}"
        try:
            parsed = urlsplit(url)
            bracket_tail = parsed.netloc.partition("]")[2]
            valid = (
                bool(parsed.hostname)
                and parsed.scheme in ("http", "https")
                and f"{parsed.scheme}://{parsed.netloc}" == url
                and not parsed.netloc.endswith(":")
                and (not bracket_tail or bracket_tail.startswith(":"))
                and not any(
                    c.isspace() or ord(c) <= 32 or ord(c) == 127 or c in "*\\,@"
                    for c in entry
                )
            )
            if parsed.port is not None and not 1 <= parsed.port <= 65535:
                valid = False
        except ValueError:
            valid = False
        if not valid:
            raise ValueError(
                "Allowed hosts/origins must be exact authorities/origins, without wildcards."
            )
    return frozenset(entries)
