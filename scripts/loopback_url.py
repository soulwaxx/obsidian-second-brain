"""The one validator of the loopback endpoint URL, shared by config validation and the embedding client."""
from __future__ import annotations

import http.client
import ipaddress
import signal
import socket
import threading
import time
import urllib.parse
import urllib.request


def validate_loopback_url(value: str) -> str:
    """Return ``value`` when it is a plain ``http`` URL without credentials, query or fragment, with a valid port,
    whose host is localhost or a loopback address; otherwise raise ``ValueError`` naming the problem."""
    parsed = urllib.parse.urlparse(value)
    if parsed.scheme != "http" or not parsed.hostname or "@" in parsed.netloc or "%" in parsed.netloc or parsed.query or parsed.fragment:
        raise ValueError("URL must be a plain http URL without credentials, query or fragment")
    try:
        parsed.port
    except ValueError as exc:
        raise ValueError("URL has an invalid port") from exc
    try:
        local = parsed.hostname.casefold() == "localhost" or ipaddress.ip_address(parsed.hostname).is_loopback
    except ValueError:
        local = parsed.hostname.casefold() == "localhost"
    if not local:
        raise ValueError("URL host must be localhost or a loopback IP")
    return value


# A timed-out libc resolver cannot be cancelled. Refuse concurrent resolutions
# instead of accumulating stuck daemon threads or queued work.
_resolver_slot = threading.Lock()


def _resolve_localhost(host, port, deadline):
    # Auto-recall already has a main-thread alarm and must not spawn helpers.
    # Python may defer its handler while a native resolver call is in progress.
    if (threading.current_thread() is threading.main_thread() and hasattr(signal, "getitimer")
            and signal.getitimer(signal.ITIMER_REAL)[0] > 0):
        return socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)

    remaining = deadline - time.monotonic()
    if remaining <= 0 or not _resolver_slot.acquire(blocking=False):
        raise TimeoutError("loopback resolution deadline exceeded or resolver busy")
    done = threading.Event()
    result = []

    def resolve():
        try:
            result.append((True, socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)))
        except BaseException as exc:
            result.append((False, exc))
        finally:
            _resolver_slot.release()
            done.set()

    try:
        threading.Thread(target=resolve, daemon=True).start()
    except BaseException:
        _resolver_slot.release()
        raise
    if not done.wait(max(0, deadline - time.monotonic())):
        raise TimeoutError("loopback resolution deadline exceeded")
    if not result[0][0]:
        raise result[0][1]
    return result[0][1]


class _LoopbackConnection(http.client.HTTPConnection):
    def connect(self):
        # Validate the host actually parsed by the HTTP client. Never pass a
        # checked hostname back to create_connection for a second resolution.
        deadline = time.monotonic() + self.timeout
        if self.host.casefold() == "localhost":
            answers = _resolve_localhost(self.host, self.port, deadline)
            addresses = [ipaddress.ip_address(answer[4][0]) for answer in answers]
        else:
            addresses = [ipaddress.ip_address(self.host)]
        if not addresses or not all(address.is_loopback for address in addresses):
            raise OSError("embedding endpoint did not resolve exclusively to loopback")

        for address in addresses:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("loopback connection deadline exceeded")
            family = socket.AF_INET6 if address.version == 6 else socket.AF_INET
            try:
                sock = socket.socket(family, socket.SOCK_STREAM)
                try:
                    sock.settimeout(remaining)
                    sock.connect((str(address), self.port))
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError("loopback connection deadline exceeded")
                    sock.settimeout(remaining)
                except BaseException:
                    sock.close()
                    raise
            except OSError as exc:
                last_error = exc
                continue
            self.sock = sock
            return
        raise last_error


class _LoopbackHandler(urllib.request.HTTPHandler):
    def http_open(self, request):
        return self.do_open(_LoopbackConnection, request)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def open_loopback(url: str, data: bytes | None, timeout: float):
    """Validate without resolving at config time; pin addresses only for an actual request."""
    request = urllib.request.Request(validate_loopback_url(url), data=data,
                                     headers={"Content-Type": "application/json"} if data else {})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _LoopbackHandler, _NoRedirect)
    return opener.open(request, timeout=timeout)
