"""Transporte Streamable HTTP: cada mensaje es un POST al servidor.

La respuesta llega como un objeto JSON o como un stream SSE.
"""
import json
import logging
import time
from typing import Any, Dict, Iterator, Optional, Tuple
from urllib.parse import urljoin, urlsplit

import httpx

from ._stdio import MAX_MESSAGE_BYTES, answer_server_request
from .errors import (
    HTTPStatusError,
    MCPAuthError,
    MCPConnectionError,
    MCPProtocolError,
    MCPTimeoutError,
    NotSentError,
    SessionExpiredError,
)

logger = logging.getLogger(__name__)

_LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}
_MAX_REDIRECTS = 3


class HttpTransport:
    kind = "http"

    def __init__(self, url: str, token: Optional[str] = None,
                 headers: Optional[Dict[str, str]] = None):
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise ValueError("La URL del servidor MCP debe empezar con https:// o http://.")
        self._url = url
        self._headers = dict(headers or {})
        if token is not None:
            if any(k.lower() == "authorization" for k in self._headers):
                raise ValueError("Usa token o el header Authorization, no ambos.")
            self._headers["Authorization"] = f"Bearer {token}"
        if parts.scheme == "http" and parts.hostname not in _LOCAL_HOSTS:
            if any(k.lower() == "authorization" for k in self._headers):
                raise ValueError(
                    f"El token para {self.label} viajaría sin cifrar. Usa una dirección https://.")
            if self._headers:
                logger.warning("Los headers para el servidor MCP %s viajan sin cifrar; "
                               "si llevan credenciales, usa https.", self.label)
        self._client: Optional[httpx.Client] = None
        # Los fija el cliente al negociar una versión con sesión (≤ 2025-11-25).
        self.session_id: Optional[str] = None
        self.resumable = False

    @property
    def label(self) -> str:
        # Sin ruta, query ni usuario: pueden traer credenciales.
        parts = urlsplit(self._url)
        return parts.hostname + (f":{parts.port}" if parts.port else "")

    # ── Ciclo de vida ────────────────────────────────────────────────

    def start(self) -> None:
        if self._client is None:
            # Sin redirects automáticos: el token no debe salir del origen dado.
            self._client = httpx.Client(follow_redirects=False)

    @property
    def alive(self) -> bool:
        return self._client is not None

    def close(self) -> None:
        client, self._client = self._client, None
        if client is None:
            return
        if self.session_id is not None:
            try:
                client.delete(self._url, headers=self._build_headers({}), timeout=5)
            except httpx.HTTPError:
                pass
            self.session_id = None
        client.close()

    # ── Mensajes ─────────────────────────────────────────────────────

    def request(self, message: Dict[str, Any], timeout: float,
                headers: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
        deadline = time.monotonic() + timeout
        sent_session = self.session_id
        reply, resume = self._exchange("POST", message, headers or {}, deadline, message["id"])
        while reply is None and self.resumable and resume.last_event_id is not None:
            # El servidor cerró la conexión, no el pedido: se retoma el stream
            # con GET. Esto no vuelve a ejecutar nada.
            wait = max(resume.retry_ms, 100) / 1000
            time.sleep(min(wait, max(0.0, deadline - time.monotonic())))
            extra = {k: v for k, v in (headers or {}).items() if k.lower() == "mcp-protocol-version"}
            extra["Last-Event-ID"] = resume.last_event_id
            reply, resume = self._exchange("GET", None, extra, deadline, message["id"], resume)
        if reply is None:
            raise MCPConnectionError(
                f"El servidor MCP {self.label} cerró la conexión sin responder.")
        if message.get("method") == "initialize" and sent_session is None:
            self.session_id = resume.session_id
        return reply

    def notify(self, message: Dict[str, Any], timeout: float,
               headers: Optional[Dict[str, str]] = None) -> None:
        self._exchange("POST", message, headers or {}, time.monotonic() + timeout, None)

    def is_old_sse_server(self, timeout: float = 5) -> bool:
        """True si la URL responde como el transporte HTTP+SSE de 2024-11-05."""
        deadline = time.monotonic() + timeout
        try:
            with self._client.stream(
                "GET", self._url, headers=self._build_headers({}, accept="text/event-stream"),
                timeout=timeout,
            ) as response:
                if response.status_code != 200 or not _is_sse(response):
                    return False
                for event in _iter_sse(response, deadline):
                    return event.name == "endpoint"
        except (httpx.HTTPError, httpx.InvalidURL, MCPConnectionError, MCPProtocolError):
            pass
        return False

    def _build_headers(self, extra: Dict[str, str],
                       accept: str = "application/json, text/event-stream") -> Dict[str, str]:
        headers = {"Accept": accept, **self._headers, **extra}
        if self.session_id is not None:
            headers["Mcp-Session-Id"] = self.session_id
        return headers

    def _exchange(self, method: str, message: Optional[Dict[str, Any]], extra: Dict[str, str],
                  deadline: float, request_id: Any,
                  resume: Optional["_Resume"] = None) -> Tuple[Optional[Dict[str, Any]], "_Resume"]:
        client = self._client
        if client is None:
            raise NotSentError("La conexión con el servidor MCP está cerrada.")
        resume = resume or _Resume()
        accept = "text/event-stream" if method == "GET" else "application/json, text/event-stream"
        headers = self._build_headers(extra, accept)
        body = None
        if message is not None:
            body = json.dumps(message, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        url = self._url
        try:
            for _ in range(_MAX_REDIRECTS + 1):
                with client.stream(method, url, headers=headers, content=body,
                                   timeout=_remaining(deadline, self.label)) as response:
                    if response.status_code in (307, 308):
                        url = self._same_origin(url, response.headers.get("location"))
                        continue
                    self._url = url
                    resume.session_id = response.headers.get("mcp-session-id") or resume.session_id
                    return self._read(response, deadline, request_id, resume), resume
            raise MCPConnectionError(f"El servidor MCP {self.label} redirige demasiadas veces.")
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout) as e:
            raise NotSentError(f"No se pudo conectar con el servidor MCP {self.label}: {e}") from e
        except httpx.TimeoutException as e:
            raise MCPTimeoutError(
                f"El servidor MCP {self.label} no respondió dentro del tiempo límite.") from e
        except httpx.HTTPError as e:
            if resume.last_event_id is not None and self.resumable:
                return None, resume
            raise MCPConnectionError(
                f"Se cortó la conexión con el servidor MCP {self.label}: {type(e).__name__}") from e

    def _same_origin(self, url: str, location: Optional[str]) -> str:
        target = urljoin(url, location or "")
        if urlsplit(target)[:2] != urlsplit(url)[:2]:
            raise MCPConnectionError(
                f"El servidor MCP {self.label} redirige a otro origen "
                f"({urlsplit(target).scheme}://{urlsplit(target).netloc.rpartition('@')[2]}). "
                "Si es correcto, usa esa URL directamente.")
        return target

    def _read(self, response: httpx.Response, deadline: float, request_id: Any,
              resume: "_Resume") -> Optional[Dict[str, Any]]:
        status = response.status_code
        if status in (401, 403):
            detail = ("Revisa el token." if "Authorization" in self._headers
                      else "Este servidor pide credenciales: pásalas con token=.")
            raise MCPAuthError(
                f"El servidor MCP {self.label} rechazó el acceso (HTTP {status}). {detail}")
        if status >= 400:
            # 4xx/5xx puede traer un error JSON-RPC en el cuerpo.
            error = _json_error(_read_body(response, deadline))
            if status == 404 and self.session_id is not None:
                raise SessionExpiredError(f"La sesión con {self.label} expiró.")
            if error is not None and request_id is not None:
                return error
            raise HTTPStatusError(status, f"El servidor MCP {self.label} respondió HTTP {status}.")
        if 300 <= status < 400:
            raise HTTPStatusError(status, f"El servidor MCP {self.label} respondió HTTP {status}.")
        if request_id is None or status == 202:
            return None
        if _is_sse(response):
            for event in _iter_sse(response, deadline):
                if event.id is not None:
                    resume.last_event_id = event.id
                if event.retry is not None:
                    resume.retry_ms = event.retry
                if not event.data.strip():
                    continue
                reply = self._pick(_parse(event.data, self.label), request_id)
                if reply is not None:
                    return reply
            return None
        body = _read_body(response, deadline)
        reply = self._pick(_parse(body, self.label), request_id)
        if reply is None:
            raise MCPProtocolError(
                f"El servidor MCP {self.label} respondió sin el id del pedido.")
        return reply

    def _pick(self, data: Any, request_id: Any) -> Optional[Dict[str, Any]]:
        found = None
        for message in (data if isinstance(data, list) else [data]):
            if not isinstance(message, dict):
                raise MCPProtocolError(f"Mensaje no válido del servidor MCP {self.label}.")
            if "method" in message:
                if message.get("id") is not None and self.resumable:
                    self._answer(message)
            elif message.get("id") == request_id:
                found = message
        return found

    def _answer(self, message: Dict[str, Any]) -> None:
        try:
            self._client.post(self._url, json=answer_server_request(message),
                              headers=self._build_headers({}), timeout=10)
        except httpx.HTTPError as e:
            logger.debug("No se pudo responder al servidor MCP: %s", e)


class _Resume:
    """Lo necesario para retomar un stream SSE interrumpido."""

    def __init__(self) -> None:
        self.last_event_id: Optional[str] = None
        self.retry_ms = 1000
        self.session_id: Optional[str] = None


class _Event:
    __slots__ = ("name", "data", "id", "retry")

    def __init__(self) -> None:
        self.name = "message"
        self.data = ""
        self.id: Optional[str] = None
        self.retry: Optional[int] = None


def _is_sse(response: httpx.Response) -> bool:
    return response.headers.get("content-type", "").lower().startswith("text/event-stream")


def _remaining(deadline: float, label: str) -> float:
    left = deadline - time.monotonic()
    if left <= 0:
        raise MCPTimeoutError(f"El servidor MCP {label} no respondió dentro del tiempo límite.")
    return left


def _limited_bytes(response: httpx.Response, deadline: float) -> Iterator[bytes]:
    total = 0
    for chunk in response.iter_bytes():
        total += len(chunk)
        if total > MAX_MESSAGE_BYTES:
            raise MCPProtocolError("La respuesta del servidor MCP es demasiado grande.")
        yield chunk
        _remaining(deadline, response.url.host)


def _read_body(response: httpx.Response, deadline: float) -> bytes:
    return b"".join(_limited_bytes(response, deadline))


def _iter_sse(response: httpx.Response, deadline: float) -> Iterator[_Event]:
    """Eventos SSE. Corta líneas en bytes: ``httpx.iter_lines`` también corta
    en U+2028 y similares, que son válidos dentro de un string JSON."""
    buffer = b""
    event, data, touched = _Event(), [], False
    for chunk in _limited_bytes(response, deadline):
        buffer += chunk
        # Un \r final puede ser la mitad de un \r\n: espera al próximo chunk.
        held = b"\r" if buffer.endswith(b"\r") else b""
        usable = buffer[:len(buffer) - len(held)].replace(b"\r\n", b"\n").replace(b"\r", b"\n")
        *lines, rest = usable.split(b"\n")
        buffer = rest + held
        for raw in lines:
            line = raw.decode("utf-8", "replace")
            if not line:
                if touched:
                    event.data = "\n".join(data)
                    yield event
                event, data, touched = _Event(), [], False
                continue
            field, _, value = line.partition(":")
            value = value[1:] if value.startswith(" ") else value
            if field == "data":
                data.append(value)
            elif field == "event":
                event.name = value
            elif field == "id":
                event.id = value
            elif field == "retry" and value.isdigit():
                event.retry = int(value)
            else:
                continue  # comentario o campo desconocido
            touched = True


def _parse(body: Any, label: str) -> Any:
    try:
        return json.loads(body)
    except ValueError:
        raise MCPProtocolError(
            f"El servidor {label} no respondió JSON. ¿La URL es la de un servidor MCP?") from None


def _json_error(body: bytes) -> Optional[Dict[str, Any]]:
    try:
        data = json.loads(body)
    except ValueError:
        return None
    if isinstance(data, dict) and isinstance(data.get("error"), dict) and "code" in data["error"]:
        return data
    return None
