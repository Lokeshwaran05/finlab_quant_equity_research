"""``KiteTicker`` with TLS certificate checks.

``kiteconnect`` 5.2.2 opens its WebSocket with Twisted's ``ClientContextFactory``, which accepts
any certificate. The connection URL carries the access token and the ticks trigger orders, so
an impostor server could steal the session or feed false prices.
"""

from __future__ import annotations

import os
import re
import threading
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import certifi
from autobahn.twisted.websocket import connectWS
from kiteconnect import KiteTicker
from twisted.internet import reactor as _reactor
from twisted.internet import ssl

reactor: Any = _reactor  # twisted's stubs do not describe the installed reactor
_PEM = re.compile(rb"-----BEGIN CERTIFICATE-----.+?-----END CERTIFICATE-----", re.DOTALL)


def _verified_context(hostname: str) -> Any:
    bundle = Path(os.environ.get("SSL_CERT_FILE") or certifi.where()).read_bytes()
    roots = [ssl.Certificate.loadPEM(pem) for pem in _PEM.findall(bundle)]
    trust: Any = ssl.trustRootFromCertificates  # untyped in twisted
    return ssl.optionsForClientTLS(hostname, trustRoot=trust(roots))


class VerifiedKiteTicker(KiteTicker):  # type: ignore[misc]
    def connect(self, threaded: bool = True) -> None:
        """Same as upstream's threaded connect, except that the certificate must be valid."""
        address = urlsplit(self.socket_url)
        if address.scheme != "wss" or not address.hostname or not threaded:
            raise ValueError("needs a wss:// address and threaded mode")
        self._create_connection(
            self.socket_url,
            useragent=self._user_agent(),
            proxy=None,
            headers={"X-Kite-Version": "3"},
        )
        connectWS(
            self.factory,
            contextFactory=_verified_context(address.hostname),
            timeout=self.connect_timeout,
        )
        if not reactor.running:
            self.websocket_thread = threading.Thread(
                target=reactor.run, kwargs={"installSignalHandlers": False}, daemon=True
            )
            self.websocket_thread.start()
