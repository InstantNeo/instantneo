"""Protocolo MCP: versión, listado y llamada de tools.

Hay dos generaciones del protocolo y el cliente habla las dos:

- **2026-07-28:** sin sesión. Cada pedido lleva su versión en ``_meta``.
- **2025-03-26, 2025-06-18 y 2025-11-25:** un ``initialize`` abre la sesión.

La generación se detecta una sola vez, al conectar, preguntando primero
``server/discover`` como indica la especificación.
"""
import itertools
import logging
import re
import threading
import time
import weakref
from typing import Any, Dict, List, Optional, Tuple, Union

from ._http import HttpTransport
from ._stdio import StdioTransport
from .errors import (
    HTTPStatusError,
    MCPConnectionError,
    MCPError,
    MCPProtocolError,
    MCPServerError,
    MCPTimeoutError,
    MCPVersionError,
    NotSentError,
    SessionExpiredError,
)

logger = logging.getLogger(__name__)

MODERN_VERSION = "2026-07-28"
LEGACY_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26")

_UNSUPPORTED_VERSION = -32022
_HEADER_MISMATCH = -32020
_MODERN_ERRORS = {_HEADER_MISMATCH, -32021, _UNSUPPORTED_VERSION}
_META = "io.modelcontextprotocol/"
_PROBE_TIMEOUT = 5.0
_MAX_PAGES = 100
_MAX_ROUNDS = 10


class MCPClient:
    """Conexión con un servidor MCP. Se puede usar desde varios hilos."""

    def __init__(self, transport: Union[HttpTransport, StdioTransport], timeout: float = 60):
        self._transport = transport
        self._timeout = float(timeout)
        self._ids = itertools.count(1)
        self._connect_lock = threading.RLock()
        self._closed = False
        self._modern = False
        self._param_headers: Dict[str, Dict[str, Tuple[str, ...]]] = {}
        self.protocol_version: Optional[str] = None
        self.server_info: Dict[str, Any] = {}
        self.capabilities: Dict[str, Any] = {}
        self.instructions: Optional[str] = None
        # Cierra el proceso o la conexión si nadie llama a close().
        self._finalizer = weakref.finalize(self, transport.close)

    @property
    def label(self) -> str:
        return self._transport.label

    # ── Conexión ─────────────────────────────────────────────────────

    def connect(self) -> None:
        """Abre la conexión y acuerda la versión. Repetirlo no hace nada."""
        with self._connect_lock:
            if self._closed:
                raise MCPConnectionError(f"La conexión con '{self.label}' ya se cerró.")
            if self.protocol_version is not None and self._transport.alive:
                return
            self.protocol_version = None
            # Un proceso que murió se vuelve a iniciar limpio.
            self._transport.close()
            self._transport.start()
            try:
                if self._transport.kind == "stdio":
                    self._negotiate_stdio()
                else:
                    self._negotiate_http()
            except BaseException:
                self._transport.close()
                raise

    def close(self) -> None:
        """Cierra la conexión y termina el proceso, si lo hay."""
        with self._connect_lock:
            self._closed = True
            self._finalizer()

    def _negotiate_http(self) -> None:
        self._transport.resumable = False
        message = self._modern_message("server/discover", {})
        try:
            reply = self._transport.request(
                message, self._timeout, self._modern_headers("server/discover", {}))
        except (HTTPStatusError, MCPProtocolError):
            reply = None
        if reply is not None and self._accept_modern(reply):
            return
        self._transport.resumable = True
        try:
            reply = self._transport.request(self._initialize_message(), self._timeout)
        except HTTPStatusError as e:
            if e.status in (400, 404, 405) and self._transport.is_old_sse_server():
                raise MCPVersionError(
                    f"El servidor MCP {self.label} usa el transporte HTTP+SSE de la versión "
                    "2024-11-05, que InstantNeo no admite. Se admite desde 2025-03-26."
                ) from e
            raise
        self._accept_legacy(reply)

    def _negotiate_stdio(self) -> None:
        deadline = time.monotonic() + self._timeout
        transport = self._transport
        probe = self._modern_message("server/discover", {})
        probe_inbox = transport.begin(probe)
        try:
            reply = transport.finish(probe["id"], probe_inbox, min(_PROBE_TIMEOUT, self._timeout))
            probe_inbox = None
            if self._accept_modern(reply):
                return
        except MCPTimeoutError:
            pass  # servidor anterior que ignora la pregunta, o uno que tarda en arrancar

        init = self._initialize_message()
        init_inbox = transport.begin(init)
        while True:
            left = max(0.05, deadline - time.monotonic())
            try:
                reply = transport.finish(init["id"], init_inbox, min(left, 0.25))
                break
            except MCPTimeoutError:
                if probe_inbox is not None and not probe_inbox.empty():
                    late, probe_inbox = transport.finish(probe["id"], probe_inbox, 0.05), None
                    if self._accept_modern(late):
                        return
                if time.monotonic() >= deadline:
                    raise MCPTimeoutError(
                        f"El servidor MCP '{self.label}' no respondió en {self._timeout:g} s."
                        + transport.stderr_hint()) from None
        if "error" in reply and probe_inbox is not None and not probe_inbox.empty():
            if self._accept_modern(transport.finish(probe["id"], probe_inbox, 0.05)):
                return
        self._accept_legacy(reply)

    def _accept_modern(self, reply: Dict[str, Any], retry: bool = True) -> bool:
        """Interpreta la respuesta a ``server/discover``.

        Devuelve False si el servidor es de la generación con ``initialize``.
        """
        error = reply.get("error")
        if isinstance(error, dict):
            code = error.get("code")
            if code not in _MODERN_ERRORS:
                return False
            if code != _UNSUPPORTED_VERSION:
                raise _server_error(error)
            data = error.get("data")
            supported = data.get("supported") if isinstance(data, dict) else None
        else:
            result = reply.get("result")
            supported = result.get("supportedVersions") if isinstance(result, dict) else None
            if not isinstance(supported, list):
                return False
            if MODERN_VERSION in supported:
                self._modern = True
                self.protocol_version = MODERN_VERSION
                self.capabilities = _as_dict(result.get("capabilities"))
                self.server_info = _as_dict(
                    _as_dict(result.get("_meta")).get(_META + "serverInfo"))
                self.instructions = result.get("instructions")
                return True
        supported = supported if isinstance(supported, list) else []
        if MODERN_VERSION in supported and retry:
            # Rechazó la versión, pero la incluye entre las que admite.
            again = self._transport.request(
                self._modern_message("server/discover", {}), self._timeout,
                self._modern_headers("server/discover", {}))
            return self._accept_modern(again, retry=False)
        if any(version in LEGACY_VERSIONS for version in supported):
            return False
        raise self._version_error(", ".join(map(str, supported)) or "desconocidas")

    def _accept_legacy(self, reply: Dict[str, Any]) -> None:
        result = _result_of(reply)
        version = result.get("protocolVersion")
        if version not in LEGACY_VERSIONS:
            raise self._version_error(str(version))
        self._modern = False
        self.capabilities = _as_dict(result.get("capabilities"))
        self.server_info = _as_dict(result.get("serverInfo"))
        self.instructions = result.get("instructions")
        self._transport.notify(
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            self._timeout, {"MCP-Protocol-Version": version})
        self.protocol_version = version

    def _version_error(self, theirs: str) -> MCPVersionError:
        ours = ", ".join((MODERN_VERSION, *LEGACY_VERSIONS))
        return MCPVersionError(
            f"El servidor MCP '{self.label}' usa la versión {theirs} del protocolo. "
            f"InstantNeo admite: {ours}.")

    # ── Pedidos ──────────────────────────────────────────────────────

    def request(self, method: str, params: Optional[Dict[str, Any]] = None,
                timeout: Optional[float] = None) -> Dict[str, Any]:
        """Envía un pedido y devuelve su ``result``.

        Solo se reintenta cuando es seguro que el servidor no lo procesó:
        no llegó a salir, o la sesión había expirado.
        """
        params = params or {}
        for attempt in (1, 2):
            try:
                self.connect()
            except MCPConnectionError as e:
                e.sent = False
                raise
            version = self.protocol_version
            if self._modern:
                message = self._modern_message(method, params)
                headers = self._modern_headers(method, params)
            else:
                message = {"jsonrpc": "2.0", "id": next(self._ids),
                           "method": method, "params": params}
                headers = {"MCP-Protocol-Version": version}
            try:
                return _result_of(self._transport.request(
                    message, timeout or self._timeout, headers))
            except (NotSentError, SessionExpiredError) as e:
                if attempt == 2 or self._closed:
                    raise
                self._reset(e)
        raise AssertionError("inalcanzable")

    def _reset(self, reason: MCPError) -> None:
        logger.info("Reconectando con el servidor MCP '%s': %s", self.label, reason)
        with self._connect_lock:
            if isinstance(reason, SessionExpiredError):
                self._transport.session_id = None
                self.protocol_version = None

    def _modern_message(self, method: str, params: Dict[str, Any]) -> Dict[str, Any]:
        meta = {
            **_as_dict(params.get("_meta")),
            _META + "protocolVersion": MODERN_VERSION,
            _META + "clientInfo": _client_info(),
            _META + "clientCapabilities": {},
        }
        return {"jsonrpc": "2.0", "id": next(self._ids), "method": method,
                "params": {**params, "_meta": meta}}

    def _modern_headers(self, method: str, params: Dict[str, Any]) -> Dict[str, str]:
        if self._transport.kind != "http":
            return {}
        headers = {"MCP-Protocol-Version": MODERN_VERSION, "Mcp-Method": method}
        name = params.get("uri") if method == "resources/read" else params.get("name")
        if method in ("tools/call", "prompts/get", "resources/read") and name is not None:
            headers["Mcp-Name"] = encode_header(name)
        if method == "tools/call":
            for header, path in self._param_headers.get(name, {}).items():
                value: Any = params.get("arguments") or {}
                for key in path:
                    value = value.get(key) if isinstance(value, dict) else None
                if value is not None:
                    headers[f"Mcp-Param-{header}"] = encode_header(value)
        return headers

    def _initialize_message(self) -> Dict[str, Any]:
        return {"jsonrpc": "2.0", "id": next(self._ids), "method": "initialize", "params": {
            "protocolVersion": LEGACY_VERSIONS[0],
            "capabilities": {},
            "clientInfo": _client_info(),
        }}

    # ── Tools ────────────────────────────────────────────────────────

    def list_tools(self) -> List[Dict[str, Any]]:
        """Todas las tools del servidor, tal como las describe."""
        self.connect()
        if "tools" not in self.capabilities:
            return []
        tools: List[Dict[str, Any]] = []
        cursor, seen = None, set()
        for _ in range(_MAX_PAGES):
            result = self.request("tools/list", {} if cursor is None else {"cursor": cursor})
            page = result.get("tools")
            if not isinstance(page, list):
                raise MCPProtocolError(f"'{self.label}' devolvió una lista de tools no válida.")
            tools.extend(page)
            cursor = result.get("nextCursor")
            if cursor is None:
                return self._usable_tools(tools)
            if cursor in seen:
                break
            seen.add(cursor)
        raise MCPProtocolError(f"'{self.label}' devuelve una lista de tools que no termina.")

    def _usable_tools(self, tools: List[Any]) -> List[Dict[str, Any]]:
        """Descarta las definiciones no válidas sin perder las demás."""
        usable, param_headers = {}, {}
        for item in tools:
            name = item.get("name") if isinstance(item, dict) else None
            schema = item.get("inputSchema") if isinstance(item, dict) else None
            problem = None
            if not isinstance(name, str) or not name:
                problem = "no tiene nombre"
            elif name in usable:
                problem = "el nombre está repetido"
            elif not isinstance(schema, dict) or schema.get("type", "object") != "object":
                problem = "su inputSchema no es un objeto"
            elif self._modern and self._transport.kind == "http":
                try:
                    param_headers[name] = find_param_headers(schema)
                except ValueError as e:
                    problem = str(e)
            if problem:
                logger.warning("Se omite la tool %r del servidor MCP '%s': %s.",
                               name, self.label, problem)
            else:
                # Hay servidores publicados que omiten el type obligatorio.
                usable[name] = {**item, "inputSchema": {"type": "object", **schema}}
        self._param_headers = param_headers
        return list(usable.values())

    def call_tool(self, name: str, arguments: Optional[Dict[str, Any]] = None,
                  timeout: Optional[float] = None) -> Dict[str, Any]:
        """Llama una tool y devuelve el resultado completo del protocolo."""
        params: Dict[str, Any] = {"name": name, "arguments": arguments or {}}
        refreshed = False
        for _ in range(_MAX_ROUNDS):
            try:
                result = self.request("tools/call", params, timeout)
            except MCPServerError as e:
                # El servidor rechazó los headers antes de ejecutar: puede que
                # el esquema haya cambiado. Se vuelve a leer y se envía una vez más.
                if e.code != _HEADER_MISMATCH or refreshed or not self._modern:
                    raise
                refreshed = True
                self.list_tools()
                continue
            kind = result.get("resultType", "complete")
            if kind == "complete":
                return result
            if kind != "input_required":
                raise MCPProtocolError(f"'{self.label}' devolvió un resultado de tipo {kind!r}.")
            if result.get("inputRequests") or not isinstance(result.get("requestState"), str):
                raise MCPProtocolError(
                    f"La tool '{name}' de '{self.label}' pide datos adicionales al usuario, "
                    "y InstantNeo todavía no lo admite.")
            # Sin preguntas: el servidor solo pide continuar con su estado.
            params = {**params, "requestState": result["requestState"]}
        raise MCPProtocolError(f"La tool '{name}' de '{self.label}' no termina de completarse.")


# ── Headers de parámetros (x-mcp-header, 2026-07-28) ─────────────────

_TOKEN = re.compile(r"[!#$%&'*+\-.^_`|~0-9A-Za-z]+\Z")
_PLAIN = re.compile(r"[\x21-\x7e](?:[\x20-\x7e\t]*[\x21-\x7e])?\Z")


def encode_header(value: Any) -> str:
    """Valor seguro para un header, según la especificación."""
    import base64
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    text = str(value)
    is_sentinel = text.startswith("=?base64?") and text.endswith("?=")
    if (text == "" or _PLAIN.match(text)) and not is_sentinel:
        return text
    return "=?base64?" + base64.b64encode(text.encode("utf-8")).decode("ascii") + "?="


def find_param_headers(schema: Dict[str, Any]) -> Dict[str, Tuple[str, ...]]:
    """``{header: ruta}`` de los parámetros anotados con ``x-mcp-header``.

    Lanza ValueError si alguna anotación no es válida.
    """
    found: Dict[str, Tuple[str, ...]] = {}

    def walk(node: Any, path: Tuple[str, ...], reachable: bool) -> None:
        if isinstance(node, list):
            for item in node:
                walk(item, path, False)
            return
        if not isinstance(node, dict):
            return
        if "x-mcp-header" in node:
            header = node["x-mcp-header"]
            if not reachable or not path:
                raise ValueError("x-mcp-header está en un lugar no permitido")
            if not isinstance(header, str) or not _TOKEN.match(header):
                raise ValueError(f"x-mcp-header no válido: {header!r}")
            if node.get("type") not in ("string", "integer", "boolean"):
                raise ValueError(f"x-mcp-header {header!r} en un parámetro que no es primitivo")
            if header.lower() in (h.lower() for h in found):
                raise ValueError(f"x-mcp-header repetido: {header!r}")
            found[header] = path
        for key, value in node.items():
            if key == "properties" and isinstance(value, dict):
                for name, child in value.items():
                    walk(child, (*path, name), reachable)
            elif key in ("$defs", "definitions", "patternProperties", "dependentSchemas") \
                    and isinstance(value, dict):
                for child in value.values():
                    walk(child, path, False)
            elif key not in ("default", "const", "enum", "examples", "x-mcp-header"):
                walk(value, path, False)

    walk(schema, (), True)
    return found


# ── Utilidades ───────────────────────────────────────────────────────

def _client_info() -> Dict[str, str]:
    from instantneo import __version__
    return {"name": "instantneo", "version": __version__}


def _as_dict(value: Any) -> Dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _server_error(error: Dict[str, Any]) -> MCPServerError:
    return MCPServerError(error.get("code"), str(error.get("message") or "Error del servidor MCP"),
                          error.get("data"))


def _result_of(reply: Dict[str, Any]) -> Dict[str, Any]:
    if isinstance(reply.get("error"), dict):
        raise _server_error(reply["error"])
    if not isinstance(reply.get("result"), dict):
        raise MCPProtocolError("El servidor MCP respondió sin resultado.")
    return reply["result"]
