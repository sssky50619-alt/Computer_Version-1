"""Interrupt established urllib connections while preserving its proxy and TLS handling."""

from contextvars import ContextVar
from http.client import HTTPConnection, HTTPSConnection
import socket
from threading import Lock, Thread
from time import sleep
from urllib.request import HTTPHandler, HTTPSHandler

from . import deadline


class ProviderRequestCancelled(Exception):
    """The originating dialogue turn was cancelled."""


_request = ContextVar("provider_http_request")
_lock = Lock()
_active = set()
_watching = False


def _interrupt(sock):
    # HTTPResponse owns a socket.makefile(). On Windows close() alone defers
    # closesocket until that file releases it, leaving recv/select blocked.
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass
    try:
        fd = sock.detach()
        if fd >= 0:
            socket.close(fd)
    except OSError:
        pass


def _watch():
    global _watching
    while True:
        with _lock:
            if not _active:
                _watching = False
                return
            leases = tuple(_active)
        for lease in leases:
            if lease.stopped():
                with _lock:
                    sock, lease.sock = lease.sock, None
                if sock is not None:
                    _interrupt(sock)
        sleep(.025)


class RequestLease:
    def __init__(self, expires):
        self.expires = expires
        self.cancelled = deadline.provider_cancelled.get()
        self.sock = None

    def stopped(self):
        try:
            return deadline.remaining(self.expires) <= 0 or self.cancelled and self.cancelled()
        except Exception:
            # A failing injected callback must not strand other requests. Its
            # exception will be reported to its owning caller at the checkpoint.
            return True

    def checkpoint(self):
        if self.cancelled and self.cancelled():
            raise ProviderRequestCancelled()
        if deadline.remaining(self.expires) <= 0:
            raise TimeoutError("回复模型读取超时。")

    def track(self, sock):
        global _watching
        with _lock:
            self.sock = sock
            _active.add(self)
            if not _watching:
                Thread(target=_watch, name="dialogue-http-watch", daemon=True).start()
                _watching = True
        self.checkpoint()

    def __enter__(self):
        self.checkpoint()
        self.token = _request.set(self)
        return self

    def __exit__(self, *_):
        with _lock:
            _active.discard(self)
            self.sock = None
        _request.reset(self.token)


class _TrackTCP:
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # CPython 3.11 HTTPConnection calls this factory before a proxy tunnel
        # or TLS handshake. Leave DNS, source address and address selection to it.
        create_connection = self._create_connection

        def connect(*args, **kwargs):
            sock = create_connection(*args, **kwargs)
            try:
                _request.get().track(sock)
                return sock
            except BaseException:
                sock.close()
                raise

        self._create_connection = connect


class _HTTPConnection(_TrackTCP, HTTPConnection):
    pass


class _HTTPSConnection(_TrackTCP, HTTPSConnection):
    def connect(self):
        HTTPConnection.connect(self)
        # SSLContext transfers the TCP descriptor. Register its new owner
        # before doing the blocking handshake; keep verification and SNI.
        self.sock = self._context.wrap_socket(self.sock, server_hostname=self._tunnel_host or self.host,
                                              do_handshake_on_connect=False)
        _request.get().track(self.sock)
        self.sock.do_handshake()


class WatchedHTTPHandler(HTTPHandler):
    def http_open(self, req):
        return self.do_open(_HTTPConnection, req)


class WatchedHTTPSHandler(HTTPSHandler):
    def do_open(self, http_class, req, **kwargs):
        # Inherit HTTPSHandler.https_open so every TLS argument selected by
        # this Python version (including check_hostname in 3.11) is forwarded.
        return super().do_open(_HTTPSConnection, req, **kwargs)
