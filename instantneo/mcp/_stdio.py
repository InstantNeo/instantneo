"""Transporte stdio: el servidor MCP corre como un proceso hijo.

Un mensaje JSON-RPC por línea. Un hilo lee ``stdout`` y reparte cada
respuesta según su ``id``, así que varias llamadas pueden ir en paralelo.
"""
import collections
import json
import logging
import os
import queue
import shutil
import signal
import subprocess
import threading
from typing import Any, Dict, List, Optional, Sequence

from .errors import MCPConnectionError, MCPTimeoutError, NotSentError

logger = logging.getLogger(__name__)

MAX_MESSAGE_BYTES = 64 * 1024 * 1024

# El proceso no hereda todo el entorno: ahí suelen vivir API keys que el
# servidor no necesita. Lo que haga falta se pasa explícito con ``env=``.
_INHERITED_ENV = (
    ("APPDATA", "HOMEDRIVE", "HOMEPATH", "LOCALAPPDATA", "PATH", "PATHEXT",
     "PROCESSOR_ARCHITECTURE", "PROGRAMFILES", "SYSTEMDRIVE", "SYSTEMROOT",
     "TEMP", "TMP", "USERNAME", "USERPROFILE")
    if os.name == "nt" else
    ("HOME", "LANG", "LC_ALL", "LOGNAME", "PATH", "SHELL", "TERM", "TMPDIR", "USER")
) + (
    # Sin esto, npx o uvx no pueden descargar nada detrás de un proxy.
    "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy",
    "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE", "NODE_EXTRA_CA_CERTS",
)

_CLOSED = object()


class StdioTransport:
    kind = "stdio"

    def __init__(self, command: Sequence[str], env: Optional[Dict[str, str]] = None,
                 cwd: Optional[str] = None):
        self._command = [str(part) for part in command]
        self._env = dict(env or {})
        self._cwd = cwd
        self._process: Optional[subprocess.Popen] = None
        self._pending: Dict[Any, "queue.Queue"] = {}
        self._lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._stderr_tail: "collections.deque[str]" = collections.deque(maxlen=20)
        self._stderr_thread: Optional[threading.Thread] = None

    @property
    def label(self) -> str:
        # Solo el ejecutable: los argumentos pueden traer credenciales.
        return os.path.basename(self._command[0])

    # ── Ciclo de vida ────────────────────────────────────────────────

    def start(self) -> None:
        env = {k: os.environ[k] for k in _INHERITED_ENV if k in os.environ}
        env.update(self._env)
        executable = shutil.which(self._command[0], path=env.get("PATH"))
        if executable is None:
            raise MCPConnectionError(
                f"No se encontró el comando '{self._command[0]}' para iniciar el servidor MCP."
            )
        self._stderr_tail.clear()
        try:
            process = subprocess.Popen(
                [executable, *self._command[1:]],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                env=env, cwd=self._cwd,
                # Grupo propio: al cerrar se alcanza también a los nietos
                # (p. ej. el node que lanza npx).
                start_new_session=(os.name != "nt"),
            )
        except OSError as e:
            raise MCPConnectionError(f"No se pudo iniciar el servidor MCP: {e}") from e
        with self._lock:
            self._process = process
            self._pending = pending = {}
        self._stderr_thread = threading.Thread(
            target=_drain_stderr, args=(process, self._stderr_tail), daemon=True)
        self._stderr_thread.start()
        threading.Thread(target=self._read_loop, args=(process, pending), daemon=True).start()

    @property
    def alive(self) -> bool:
        return self._process is not None and self._process.poll() is None

    def close(self) -> None:
        with self._lock:
            process, self._process = self._process, None
        if process is None:
            return
        try:
            process.stdin.close()
        except OSError:
            pass
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            pass
        _kill_group(process, signal.SIGTERM)
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            _kill_group(process, getattr(signal, "SIGKILL", signal.SIGTERM))
            process.wait()

    # ── Mensajes ─────────────────────────────────────────────────────

    def begin(self, message: Dict[str, Any]) -> "queue.Queue":
        """Envía un pedido y devuelve la cola donde caerá su respuesta."""
        inbox: "queue.Queue" = queue.Queue()
        with self._lock:
            if self._process is None or self._process.poll() is not None:
                raise NotSentError(self._exit_message())
            self._pending[message["id"]] = inbox
        try:
            self._write(message)
        except NotSentError:
            self._pending.pop(message["id"], None)
            raise
        return inbox

    def finish(self, request_id: Any, inbox: "queue.Queue", timeout: float) -> Dict[str, Any]:
        """Espera la respuesta de un pedido enviado con ``begin``."""
        try:
            reply = inbox.get(timeout=timeout)
        except queue.Empty:
            raise MCPTimeoutError(
                f"El servidor MCP '{self.label}' no respondió en {timeout:g} s."
            ) from None
        if reply is _CLOSED:
            raise MCPConnectionError(self._exit_message())
        self._pending.pop(request_id, None)
        return reply

    def request(self, message: Dict[str, Any], timeout: float,
                headers: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
        inbox = self.begin(message)
        try:
            return self.finish(message["id"], inbox, timeout)
        except MCPTimeoutError:
            self._pending.pop(message["id"], None)
            self._cancel(message["id"])
            raise

    def notify(self, message: Dict[str, Any], timeout: float,
               headers: Optional[Dict[str, str]] = None) -> None:
        self._write(message)

    def _cancel(self, request_id: Any) -> None:
        try:
            self._write({"jsonrpc": "2.0", "method": "notifications/cancelled",
                         "params": {"requestId": request_id, "reason": "timeout"}})
        except MCPConnectionError:
            pass

    def _write(self, message: Dict[str, Any]) -> None:
        process = self._process
        if process is None:
            raise NotSentError("La conexión con el servidor MCP está cerrada.")
        line = json.dumps(message, ensure_ascii=False).encode("utf-8") + b"\n"
        try:
            with self._write_lock:
                process.stdin.write(line)
                process.stdin.flush()
        except (OSError, ValueError) as e:
            # Sin el salto de línea final el servidor no llega a leer el mensaje.
            raise NotSentError(self._exit_message()) from e

    def _read_loop(self, process: subprocess.Popen, pending: Dict[Any, "queue.Queue"]) -> None:
        try:
            while True:
                line = process.stdout.readline(MAX_MESSAGE_BYTES + 1)
                if not line:
                    break
                if len(line) > MAX_MESSAGE_BYTES:
                    logger.error("Mensaje MCP demasiado grande; se cierra la conexión.")
                    _kill_group(process, signal.SIGTERM)
                    break
                try:
                    data = json.loads(line)
                except ValueError:
                    logger.debug("Línea no JSON en stdout del servidor MCP: %r", line[:200])
                    continue
                for message in (data if isinstance(data, list) else [data]):
                    if isinstance(message, dict):
                        self._dispatch(message, pending)
        except (OSError, ValueError):
            pass
        finally:
            for inbox in list(pending.values()):
                inbox.put(_CLOSED)

    def _dispatch(self, message: Dict[str, Any], pending: Dict[Any, "queue.Queue"]) -> None:
        if "method" in message:
            if message.get("id") is not None:
                try:
                    self._write(answer_server_request(message))
                except MCPConnectionError:
                    pass
            return
        inbox = pending.get(message.get("id"))
        if inbox is not None:
            inbox.put(message)

    def _exit_message(self) -> str:
        process = self._process
        code = process.poll() if process is not None else None
        text = f"El servidor MCP '{self.label}' se cerró"
        if code is not None:
            text += f" (código {code})"
        if self._stderr_thread is not None:
            self._stderr_thread.join(timeout=0.5)
        return f"{text}.{self.stderr_hint()}"

    def stderr_hint(self) -> str:
        """Lo último que escribió el servidor, para que el error diga la causa."""
        tail = "\n".join(list(self._stderr_tail)).strip()
        return f" Últimas líneas de su salida:\n{tail}" if tail else ""


def answer_server_request(message: Dict[str, Any]) -> Dict[str, Any]:
    """Respuesta a un pedido del servidor (solo existen hasta 2025-11-25).

    No declaramos sampling, roots ni elicitation, así que solo ``ping``
    tiene respuesta positiva.
    """
    if message.get("method") == "ping":
        return {"jsonrpc": "2.0", "id": message["id"], "result": {}}
    return {"jsonrpc": "2.0", "id": message["id"],
            "error": {"code": -32601, "message": "Method not found"}}


def _drain_stderr(process: subprocess.Popen, tail: "collections.deque[str]") -> None:
    try:
        for raw in process.stderr:
            line = raw.decode("utf-8", "replace").rstrip()
            tail.append(line[:500])
            logger.debug("stderr del servidor MCP: %s", line)
    except (OSError, ValueError):
        pass


def _kill_group(process: subprocess.Popen, sig: int) -> None:
    try:
        if os.name != "nt":
            os.killpg(process.pid, sig)
        else:
            process.terminate()
    except (ProcessLookupError, PermissionError):
        pass


def validate_command(command: Any) -> List[str]:
    if isinstance(command, (str, bytes)) or not isinstance(command, (list, tuple)) or not command:
        raise TypeError(
            "command debe ser una lista con el ejecutable y sus argumentos, "
            "por ejemplo: command=['npx', '-y', 'paquete']."
        )
    return [str(part) for part in command]
