"""Signing in to the Tickertape MCP server with OAuth, asking for market data only.

The user signs in once in their own browser (``finlab-quant tickertape-login``). The SDK uses
PKCE and a loopback redirect on 127.0.0.1, and keeps the tokens in an SQLite file that only its
owner can read (on Windows, the folder's permissions apply). Tokens are never printed or logged.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from functools import partial
from urllib.parse import urlsplit

import httpx2
from mcp.client.oauth import (
    FileOAuthStore,
    OAuthApp,
    ServerSettings,
    UserAuth,
    authorize_in_browser,
)

from finlab_quant.config import Settings

from .models import ScanError

SCOPE = "market_data"
CLIENT_NAME = "finlab-quant daily scan"
REDIRECT_URI = "http://127.0.0.1:0/{issuer_hash}/callback"  # port 0: any free one
_USER = "local"


def sign_in_url(url: str) -> str:
    """The address the sign-in belongs to. Tickertape serves its tools at ``/mcp`` but grants
    access only for the bare origin (its ``oauth-protected-resource`` names the origin)."""
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}"


def has_stored_sign_in(settings: Settings) -> bool:
    return (settings.tickertape_store / "oauth.sqlite3").is_file()


def _auth(
    settings: Settings,
    url: str,
    open_url: Callable[[str], Awaitable[object]] | None = None,
    http_client_factory: Callable[[], httpx2.AsyncClient] | None = None,
    *,
    interactive: bool = False,
) -> UserAuth:
    """Without ``interactive`` it never opens a browser: a scan must not wait for a person."""
    url = sign_in_url(url)
    app = OAuthApp(
        CLIENT_NAME,
        store=FileOAuthStore(settings.tickertape_store, encryption_key=None),
        redirect_uri=REDIRECT_URI,
        authorization_handler=(
            partial(authorize_in_browser, open_url=open_url) if interactive else None
        ),
        server_settings={url: ServerSettings(scopes=[SCOPE])},
        http_client_factory=http_client_factory,
    )
    return app.auth(url, user_id=_USER)


async def stored_auth(settings: Settings, url: str) -> UserAuth | None:
    """The saved sign-in, refreshed by the SDK as needed, or None if the user has to sign in."""
    if not has_stored_sign_in(settings):  # asking the store would create the file
        return None
    auth = _auth(settings, url)
    return auth if (await auth.status()).state == "authorized" else None


async def sign_in(
    settings: Settings,
    url: str,
    *,
    open_url: Callable[[str], Awaitable[object]] | None = None,
    http_client_factory: Callable[[], httpx2.AsyncClient] | None = None,
) -> None:
    """Open the browser once for the user to sign in. A grant wider than asked for is dropped."""
    auth = _auth(settings, url, open_url, http_client_factory, interactive=True)
    await auth.authorize()
    status = await auth.status()
    if set(status.scopes) - {SCOPE}:
        await auth.delete_tokens()
        raise ScanError(
            f"Tickertape granted more than the {SCOPE} permission, so the sign-in was not kept"
        )
    if status.state != "authorized":
        raise ScanError("Tickertape did not complete the sign-in")
