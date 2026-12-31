"""Cliente MCP (Model Context Protocol) de InstantNeo.

La entrada pública es ``AgentCapabilities.from_mcp(...)``. Este paquete
contiene lo que hay detrás:

- ``MCPCapabilities``: la capability que devuelve ``from_mcp``.
- ``MCPClient``: el protocolo (versión, listado y llamada de tools).
- ``MCPError`` y derivados: los errores que puede recibir el programador.

No depende de ningún SDK de MCP: usa ``httpx`` y la librería estándar.
"""

from .capabilities import MCPCapabilities
from .client import MCPClient
from .errors import (
    MCPAuthError,
    MCPConnectionError,
    MCPError,
    MCPProtocolError,
    MCPServerError,
    MCPTimeoutError,
    MCPVersionError,
)

__all__ = [
    "MCPCapabilities",
    "MCPClient",
    "MCPError",
    "MCPAuthError",
    "MCPConnectionError",
    "MCPProtocolError",
    "MCPServerError",
    "MCPTimeoutError",
    "MCPVersionError",
]
