"""Requests this server makes to addresses other people chose (custom modules' webhooks).

The host is looked up once, every address it has must be a public one, and the connection goes to that very address,
so a name can't point somewhere public for the check and at an internal service for the request. Redirects are not
followed.
"""
import http.client
import ipaddress
import socket
import ssl
import time
from collections import namedtuple
from urllib.parse import urlsplit

Answer = namedtuple("Answer", "status ms")
_NAT64 = ipaddress.ip_network("64:ff9b::/96")


class Refused(Exception):
    """The request wasn't made or got no answer; the message says why, in words an admin can act on."""


def _public(ip):
    ip = getattr(ip, "ipv4_mapped", None) or ip
    if ip.version == 6 and ip in _NAT64:
        return False
    return ip.is_global and not ip.is_multicast


def resolve(host, port, allow_private=False):
    """The address to connect to, or Refused."""
    try:
        found = [info[4][0] for info in socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)]
    except (OSError, UnicodeError):
        raise Refused(f"{host} wasn't found") from None
    ips = [ipaddress.ip_address(a.split("%", 1)[0]) for a in found]
    if not ips or not (allow_private or all(_public(ip) for ip in ips)):
        raise Refused(f"{host} isn't a public address")
    # IPv4 first: many servers have no IPv6 route.
    return str(min(ips, key=lambda ip: ip.version))


class _Pinned(http.client.HTTPConnection):
    """A connection to `ip` that speaks for `host` (certificate and Host header)."""

    def __init__(self, host, port, ip, tls, timeout):
        super().__init__(host, port, timeout=timeout)
        self._ip, self._tls = ip, tls
        if tls:
            self.default_port = 443

    def connect(self):
        self.sock = socket.create_connection((self._ip, self.port), self.timeout)
        if self._tls:
            self.sock = ssl.create_default_context().wrap_socket(self.sock, server_hostname=self.host)


def post(url, body, headers, timeout=10, allow_private=False):
    """POST bytes to an https URL. Returns Answer(status, ms), whatever the status; raises Refused."""
    p = urlsplit(url)
    if p.scheme != "https" and not (allow_private and p.scheme == "http"):
        raise Refused("Only https addresses are allowed")
    tls = p.scheme == "https"
    port = p.port or (443 if tls else 80)
    began = time.monotonic()
    conn = _Pinned(p.hostname, port, resolve(p.hostname, port, allow_private), tls, timeout)
    try:
        conn.request("POST", (p.path or "/") + (f"?{p.query}" if p.query else ""), body=body, headers=headers)
        resp = conn.getresponse()
        resp.read(2048)
        return Answer(resp.status, round((time.monotonic() - began) * 1000))
    except ssl.SSLCertVerificationError:
        raise Refused(f"{p.hostname} has no valid certificate") from None
    except TimeoutError:
        raise Refused(f"{p.hostname} didn't answer within {timeout:g} seconds") from None
    except (OSError, http.client.HTTPException):
        raise Refused(f"Couldn't connect to {p.hostname}") from None
    finally:
        conn.close()
