"""Errores del cliente MCP."""
from typing import Any, Optional


class MCPError(Exception):
    """Base de todos los errores del cliente MCP."""


class MCPConnectionError(MCPError):
    """No se pudo hablar con el servidor, o la conexión se cortó.

    ``sent`` es False cuando es seguro que el pedido no llegó al servidor.
    """

    sent = True


class MCPTimeoutError(MCPConnectionError):
    """El servidor no respondió dentro del tiempo límite."""


class MCPAuthError(MCPError):
    """El servidor rechazó las credenciales (HTTP 401 o 403)."""


class MCPVersionError(MCPError):
    """El servidor y el cliente no comparten ninguna versión del protocolo."""


class MCPProtocolError(MCPError):
    """El servidor respondió algo que no cumple el protocolo."""


class MCPServerError(MCPError):
    """El servidor respondió con un error JSON-RPC."""

    def __init__(self, code: Any, message: str, data: Optional[Any] = None):
        super().__init__(f"{message} (código {code})")
        self.code = code
        self.message = message
        self.data = data


class HTTPStatusError(MCPConnectionError):
    """Interno: respuesta HTTP de error sin un error JSON-RPC en el cuerpo."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


class SessionExpiredError(MCPConnectionError):
    """Interno: el servidor ya no reconoce la sesión y no procesó el pedido."""


class NotSentError(MCPConnectionError):
    """Interno: el pedido no llegó a salir; reintentarlo no repite nada."""

    sent = False
