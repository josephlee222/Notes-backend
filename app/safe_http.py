"""Requests this server makes to addresses other people chose: custom modules' webhooks, and the page an AI app names
as its identity (app/oauth.py). check_public() is for the addresses devices register for push (app/push.py).

The host is looked up once, every address it has must be a public one, and the connection goes to that very address,
so a name can't point somewhere public for the check and at an internal service for the request. Redirects are not
followed, and each request ends at its deadline whatever the other side does.
"""
import http.client
import ipaddress
import socket
import ssl
import threading
import time
from collections import namedtuple
from urllib.parse import urlsplit

Answer = namedtuple("Answer", "status ms body")
_Target = namedtuple("_Target", "tls host port path")
_NAT64 = ipaddress.ip_network("64:ff9b::/96")
# At most this many get() requests at a time in each process: anyone can cause them, without an account.
_gets = threading.BoundedSemaphore(2)


class Refused(Exception):
    """The request wasn't made or got no answer; the message says why, in words an admin can act on."""


class NotFound(Refused):
    """The host's name couldn't be looked up."""


class Busy(Refused):
    """Too many get() requests are under way; the same one may work in a few seconds."""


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
        raise NotFound(f"{host} wasn't found") from None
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
        self._line = None  # the socket, for cut(): http.client forgets it while an answer of unknown length is read
        if tls:
            self.default_port = 443

    def connect(self):
        self._line = self.sock = socket.create_connection((self._ip, self.port), self.timeout)
        if self._tls:
            # Kept before the handshake, so cut() can end that too.
            self._line = self.sock = ssl.create_default_context().wrap_socket(
                self.sock, server_hostname=self.host, do_handshake_on_connect=False)
            self.sock.do_handshake()

    def cut(self):
        """End the connection from another thread: whatever waits on it stops at once."""
        try:
            socket.socket.shutdown(self._line, socket.SHUT_RDWR)
        except (OSError, TypeError):  # not connected (yet)
            pass


def _target(url, allow_private):
    try:
        p = urlsplit(url)
        port = p.port
    except ValueError:
        raise Refused("That isn't a web address") from None
    if p.scheme != "https" and not (allow_private and p.scheme == "http"):
        raise Refused("Only https addresses are allowed")
    if not p.hostname:
        raise Refused("That isn't a web address")
    tls = p.scheme == "https"
    return _Target(tls, p.hostname, port or (443 if tls else 80), (p.path or "/") + (f"?{p.query}" if p.query else ""))


def _send(method, url, body, headers, timeout, max_bytes, allow_private, done=lambda: None):
    """One request, over within `timeout` seconds. Up to max_bytes of the answer's body are read (0: it is over with the
    status line and headers, however long the body goes on). It runs in a thread of its own, because a name lookup has no time
    limit and a server that sends one byte at a time never runs into a read timeout: at the deadline the connection
    is cut and the caller moves on. done() is called when that thread has really ended."""
    began = time.monotonic()
    out = {}

    def left():
        seconds = began + timeout - time.monotonic()
        if seconds <= 0:
            raise TimeoutError
        return seconds

    def work():
        conn = None
        try:
            ip = resolve(to.host, to.port, allow_private)
            conn = out["conn"] = _Pinned(to.host, to.port, ip, to.tls, left())
            conn.connect()
            left()  # connected at the very last moment: cut() may have come too early to end it
            conn.request(method, to.path, body=body, headers=headers)
            resp = conn.getresponse()
            data = resp.read(max_bytes) if max_bytes else b""
            out["answer"] = Answer(resp.status, round((time.monotonic() - began) * 1000), data)
        except Exception as e:  # noqa: BLE001  (told apart below, in the caller's thread)
            out["error"] = e
        finally:
            if conn is not None:
                conn.close()
            done()

    try:
        to = _target(url, allow_private)
        worker = threading.Thread(target=work, name="safe-http", daemon=True)
        worker.start()
    except BaseException:
        done()
        raise
    worker.join(timeout)
    if "answer" in out:
        return out["answer"]
    error = out.get("error")
    if isinstance(error, Refused):
        raise error
    if isinstance(error, ssl.SSLCertVerificationError):
        raise Refused(f"{to.host} has no valid certificate") from None
    if error is None or isinstance(error, TimeoutError):
        if "conn" in out:
            out["conn"].cut()
        raise Refused(f"{to.host} didn't answer within {timeout:g} seconds") from None
    raise Refused(f"Couldn't connect to {to.host}") from None


def post(url, body, headers, timeout=10, allow_private=False):
    """POST bytes to an https URL. Returns Answer(status, ms, b""), whatever the status; the answer's body isn't read.
    Raises Refused."""
    return _send("POST", url, body, headers, timeout, 0, allow_private)


def get(url, headers, timeout=5, max_bytes=64 * 1024, allow_private=False):
    """GET a small document from an https URL. Returns Answer(status, ms, body), whatever the status; raises Refused,
    also for a body over max_bytes, or Busy when others are being fetched."""
    if not _gets.acquire(blocking=False):
        raise Busy("Too many of these requests at once. Try again in a few seconds")
    answer = _send("GET", url, None, headers, timeout, max_bytes + 1, allow_private, done=_gets.release)
    if len(answer.body) > max_bytes:
        raise Refused("The answer is too large")
    return answer


def check_public(url):
    """Refused when url isn't https or leads to a machine that isn't on the public internet. A name that can't be looked
    up right now passes, so a short trouble with DNS doesn't turn anyone away."""
    to = _target(url, False)
    try:
        resolve(to.host, to.port)
    except NotFound:
        pass
