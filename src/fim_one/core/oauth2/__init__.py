"""One OAuth 2 client for connectors and MCP servers.

:mod:`.config` reads a resource's client configuration, :mod:`.client` speaks
the protocol (authorization code with PKCE, refresh, revocation),
:mod:`.discovery` finds an MCP server's authorization server and registers a
client with it, :mod:`.store` keeps each user's tokens.
"""

from .client import OAuth2Error, TokenSet
from .config import OAuthClientConfig

__all__ = ["OAuth2Error", "OAuthClientConfig", "TokenSet"]
