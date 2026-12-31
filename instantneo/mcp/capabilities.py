"""``MCPCapabilities``: las tools de un servidor MCP como capability."""
import json
import logging
import re
from typing import Any, Callable, Dict, List, Optional, Sequence

from instantneo.skills.agent_capabilities import AgentCapabilities
from instantneo.skills.tool_decorators import tool

from ._http import HttpTransport
from ._stdio import StdioTransport, validate_command
from .client import MCPClient
from .errors import MCPAuthError, MCPConnectionError, MCPError

logger = logging.getLogger(__name__)

# Lo que aceptan los proveedores de LLM como nombre de tool.
_INVALID_NAME_CHARS = re.compile(r"[^a-zA-Z0-9_-]")
_MAX_NAME = 64
_PREFIX = re.compile(r"[a-zA-Z_][a-zA-Z0-9_-]{0,31}")


class MCPCapabilities(AgentCapabilities):
    """Capability cuyas tools viven en un servidor MCP.

    Se crea con ``AgentCapabilities.from_mcp(...)`` y se usa como cualquier
    otra. Además permite cerrar la conexión (``close()`` o ``with``) y
    llamar una tool desde Python con el resultado completo (``call_tool``).
    """

    def __init__(self, client: MCPClient, name: str, description: Optional[str] = None,
                 tools: Optional[Sequence[str]] = None, prefix: Optional[str] = None):
        super().__init__(name=name, description=description)
        self._client = client
        try:
            client.connect()
            definitions = _select(client.list_tools(), tools, name)
        except BaseException:
            client.close()
            raise
        taken: set = set()
        for definition in definitions:
            self.register_tool(_bind(client, definition, name, taken, prefix))

    @property
    def protocol_version(self) -> Optional[str]:
        """Versión del protocolo acordada con el servidor."""
        return self._client.protocol_version

    @property
    def server_info(self) -> Dict[str, Any]:
        """Nombre y versión que declara el servidor. No están verificados."""
        return dict(self._client.server_info)

    @property
    def server_instructions(self) -> Optional[str]:
        """Instrucciones que sugiere el servidor.

        Es texto remoto, así que no se agrega solo al agente. Para usarlo:
        ``caps.set_global_instructions(caps.server_instructions)``.
        """
        return self._client.instructions

    def call_tool(self, tool_name: str, arguments: Optional[Dict[str, Any]] = None,
                  timeout: Optional[float] = None) -> Dict[str, Any]:
        """Llama una tool por su nombre en el servidor y devuelve el resultado
        MCP completo (``content``, ``structuredContent``, ``isError``).

        A diferencia de las tools que usa el agente, los fallos se lanzan
        como ``MCPError``.
        """
        return self._client.call_tool(tool_name, arguments, timeout)

    def close(self) -> None:
        """Cierra la conexión y termina el proceso del servidor, si lo hay."""
        self._client.close()

    def __enter__(self) -> "MCPCapabilities":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    def __repr__(self) -> str:
        return (f"<MCPCapabilities name={self.name!r} server={self._client.label!r} "
                f"tools={len(self.registry)}>")


def connect(url: Optional[str] = None, *, name: str, command: Optional[Sequence[str]] = None,
            token: Optional[str] = None, headers: Optional[Dict[str, str]] = None,
            env: Optional[Dict[str, str]] = None, cwd: Optional[str] = None,
            tools: Optional[Sequence[str]] = None, prefix: Optional[str] = None,
            description: Optional[str] = None, timeout: float = 60) -> MCPCapabilities:
    """Implementación de ``AgentCapabilities.from_mcp``."""
    if (url is None) == (command is None):
        raise ValueError("Indica la url de un servidor remoto o el command de uno local, no ambos.")
    if not isinstance(name, str) or not name:
        raise ValueError("name es obligatorio: identifica al servidor dentro del agente.")
    if isinstance(tools, str):
        raise TypeError("tools debe ser una lista de nombres, por ejemplo: tools=['buscar'].")
    if prefix is not None and not (isinstance(prefix, str) and _PREFIX.fullmatch(prefix)):
        raise ValueError(
            "prefix debe empezar con una letra o '_', tener como máximo 32 caracteres y usar "
            "solo letras sin tilde, números, '_' o '-'. Por ejemplo: prefix='github'.")
    if timeout <= 0:
        raise ValueError("timeout debe ser mayor que cero.")
    if url is not None:
        if env is not None or cwd is not None:
            raise ValueError("env y cwd solo aplican a servidores locales (command).")
        if token is not None and not token.strip():
            raise ValueError("token está vacío. ¿Falta la variable de entorno?")
        transport: Any = HttpTransport(url, token=token, headers=headers)
    else:
        if token is not None or headers is not None:
            raise ValueError(
                "token y headers solo aplican a servidores remotos (url). "
                "A un servidor local las credenciales se le pasan con env={...}.")
        transport = StdioTransport(validate_command(command), env=env, cwd=cwd)
    return MCPCapabilities(MCPClient(transport, timeout), name, description, tools, prefix)


def _select(available: List[Dict[str, Any]], wanted: Optional[Sequence[str]],
            server: str) -> List[Dict[str, Any]]:
    if wanted is None:
        return available
    by_name = {item["name"]: item for item in available}
    missing = [item for item in wanted if item not in by_name]
    if missing:
        raise ValueError(
            f"El servidor MCP '{server}' no tiene estas tools: {', '.join(map(str, missing))}. "
            f"Disponibles: {', '.join(by_name) or 'ninguna'}.")
    return [by_name[item] for item in dict.fromkeys(wanted)]


def _local_name(remote: str, taken: set) -> str:
    """Nombre válido para los proveedores de LLM, único dentro del servidor."""
    base = _INVALID_NAME_CHARS.sub("_", remote)[:_MAX_NAME]
    if not (base[0].isalpha() or base[0] == "_"):
        base = f"_{base}"[:_MAX_NAME]
    candidate, n = base, 2
    while candidate in taken:
        suffix = f"_{n}"
        candidate, n = base[:_MAX_NAME - len(suffix)] + suffix, n + 1
    taken.add(candidate)
    return candidate


def _bind(client: MCPClient, definition: Dict[str, Any], server: str, taken: set,
          prefix: Optional[str] = None) -> Callable:
    """Función Python normal que ejecuta la tool remota."""
    remote = definition["name"]
    local = _local_name(f"{prefix}_{remote}" if prefix else remote, taken)
    description = definition.get("description") or definition.get("title") or remote
    if prefix:
        # Los textos del servidor mencionan el nombre original: así el modelo los relaciona.
        description = f"[Tool '{remote}' from '{server}'] {description}"

    def call(**arguments: Any) -> Any:
        try:
            return to_python(client.call_tool(remote, arguments))
        except MCPAuthError:
            # El agente no puede arreglar credenciales: lo resuelve el programador.
            raise
        except MCPError as e:
            logger.warning("Falló la tool MCP '%s' de '%s': %s", remote, server, e)
            text = str(e)
            if isinstance(e, MCPConnectionError) and e.sent:
                text += (" No se sabe si la acción llegó a ejecutarse; "
                         "verifícalo antes de repetirla.")
            return {"error": text}

    call.__name__ = call.__qualname__ = local
    call.__module__ = f"mcp.{server}"
    return tool(
        description=description,
        input_schema=definition["inputSchema"],
        tags=["mcp"],
        mcp={"server": server, "tool": definition},
    )(call)


def to_python(result: Dict[str, Any]) -> Any:
    """Resultado MCP como un valor simple para el agente.

    - Error de la tool: ``{"error": texto}``.
    - Datos estructurados: tal cual.
    - Solo texto: un string.
    - Mezcla con imágenes, audio o recursos: una lista de bloques. El binario
      no se incluye, porque como texto solo llenaría el contexto del modelo.
    """
    content = [b for b in (result.get("content") or []) if isinstance(b, dict)]
    only_text = all(b.get("type") == "text" for b in content)
    text = "\n\n".join(str(b.get("text", "")) for b in content if b.get("type") == "text")
    if result.get("isError"):
        if not text and "structuredContent" in result:
            text = json.dumps(result["structuredContent"], ensure_ascii=False)
        return {"error": text or "La tool falló sin dar detalles."}
    if only_text:
        return result["structuredContent"] if "structuredContent" in result else text
    blocks = [_block(b) for b in content]
    if "structuredContent" in result:
        return {"data": result["structuredContent"], "content": blocks}
    return blocks


def _block(block: Dict[str, Any]) -> Any:
    kind = block.get("type")
    if kind == "text":
        return block.get("text", "")
    if kind in ("image", "audio"):
        return _binary(kind, block.get("mimeType"), block.get("data"))
    if kind == "resource" and isinstance(block.get("resource"), dict):
        resource = block["resource"]
        if "text" in resource:
            return {"type": "resource", "uri": resource.get("uri"), "text": resource["text"]}
        return {"uri": resource.get("uri"),
                **_binary("resource", resource.get("mimeType"), resource.get("blob"))}
    if kind == "resource_link":
        keys = ("type", "uri", "name", "description", "mimeType")
        return {k: block[k] for k in keys if k in block}
    return {"type": kind, "note": "Tipo de contenido no admitido."}


def _binary(kind: str, mime: Any, data: Any) -> Dict[str, Any]:
    size = len(data) * 3 // 4 if isinstance(data, str) else 0
    return {"type": kind, "mimeType": mime, "bytes": size,
            "note": "Contenido binario no incluido."}
