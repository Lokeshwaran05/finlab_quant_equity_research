"""The market-data socket must not hand the access token to a server it cannot verify."""

from __future__ import annotations

import socket
import ssl
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from twisted.internet import reactor

from finlab_quant.kite_ticker import VerifiedKiteTicker


def self_signed(directory: Path, hostname: str) -> tuple[Path, Path]:
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, hostname)])
    now = datetime.now(UTC)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(hostname)]), critical=False)
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    certificate_path, key_path = directory / "cert.pem", directory / "key.pem"
    certificate_path.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    return certificate_path, key_path


def first_bytes_received(certificate: Path, key: Path) -> bytes:
    """Connect a ticker to a local TLS server and return what the server could read."""
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(certificate, key)
    received: list[bytes] = []

    def serve(listener: socket.socket) -> None:
        connection, _ = listener.accept()
        with connection:
            connection.settimeout(5)
            try:
                with context.wrap_socket(connection, server_side=True) as secure:
                    received.append(secure.recv(4096))
            except OSError:  # the client refused the certificate
                received.append(b"")

    with socket.create_server(("127.0.0.1", 0)) as listener:
        listener.settimeout(5)
        thread = threading.Thread(target=serve, args=(listener,))
        thread.start()
        port = listener.getsockname()[1]
        ticker = VerifiedKiteTicker("KEY", "TOKEN", root=f"wss://localhost:{port}")
        ticker.connect()
        thread.join(timeout=6)
        reactor.callFromThread(ticker.stop_retry)
    assert received, "the ticker never connected"
    return received[0]


@pytest.mark.parametrize(
    ("hostname", "trusted", "connects"),
    [("localhost", True, True), ("localhost", False, False), ("evil.example", True, False)],
    ids=["valid", "untrusted issuer", "wrong host"],
)
def test_token_is_sent_only_to_a_verified_server(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    hostname: str,
    trusted: bool,
    connects: bool,
) -> None:
    certificate, key = self_signed(tmp_path, hostname)
    if trusted:
        monkeypatch.setenv("SSL_CERT_FILE", str(certificate))
    else:
        monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    assert (b"access_token=TOKEN" in first_bytes_received(certificate, key)) is connects


def test_plain_sockets_are_refused() -> None:
    with pytest.raises(ValueError, match="wss"):
        VerifiedKiteTicker("KEY", "TOKEN", root="ws://localhost:1").connect()
