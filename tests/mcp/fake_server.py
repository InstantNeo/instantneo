"""Servidor MCP mínimo para los tests, solo con la librería estándar.

Habla las dos generaciones del protocolo según ``era``:
``modern`` (2026-07-28), una versión de 2025 o ``2024-11-05``.
Como script funciona por stdio: ``python fake_server.py <era> [modo]``.
"""
import json
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

SCHEMA = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "type": "object",
    "properties": {
        "texto": {"type": "string", "minLength": 1, "x-mcp-header": "Texto"},
        "etiquetas": {"type": "array", "items": {"type": "string"}},
        "filtro": {"$ref": "#/$defs/Filtro"},
    },
    "required": ["texto"],
    "additionalProperties": False,
    "$defs": {"Filtro": {"type": "object", "properties": {"max": {"type": "integer"}}}},
}
ANY = {"type": "object"}
TOOLS = [
    {"name": "eco", "description": "Devuelve el texto", "inputSchema": SCHEMA},
    {"name": "falla", "inputSchema": ANY},
    {"name": "error_protocolo", "inputSchema": ANY},
    {"name": "imagen", "inputSchema": ANY},
    {"name": "datos", "inputSchema": ANY},
    {"name": "lenta", "inputSchema": ANY},
    {"name": "muere", "inputSchema": ANY},
    {"name": "pide_datos", "inputSchema": ANY},
    {"name": "continua", "inputSchema": ANY},
    {"name": "admin.usuarios.listar", "inputSchema": ANY},
    {"name": "sin_type", "inputSchema": {}},
    {"name": "invalida", "inputSchema": {"type": "string"}},
]


class Core:
    """Lógica del protocolo, igual para stdio y HTTP."""

    def __init__(self, era):
        self.era = era
        self.modern = era == "modern"
        self.log = []

    def handle(self, message):
        self.log.append(message)
        method, params = message.get("method"), message.get("params") or {}
        if "id" not in message or method is None:
            return None
        try:
            return {"jsonrpc": "2.0", "id": message["id"], "result": self.result(method, params)}
        except LookupError as e:
            code, text = e.args
            return {"jsonrpc": "2.0", "id": message["id"], "error": {"code": code, "message": text}}

    def result(self, method, params):
        if self.modern:
            assert params["_meta"]["io.modelcontextprotocol/protocolVersion"] == "2026-07-28"
            if method == "server/discover":
                return {"resultType": "complete", "supportedVersions": ["2026-07-28"],
                        "capabilities": {"tools": {}}, "instructions": "Úsame con cuidado",
                        "_meta": {"io.modelcontextprotocol/serverInfo": {"name": "falso"}}}
        elif method == "initialize":
            return {"protocolVersion": self.era, "capabilities": {"tools": {}},
                    "serverInfo": {"name": "falso"}, "instructions": "Úsame con cuidado"}
        if method == "tools/list":
            if params.get("cursor") is None:
                return {"tools": TOOLS[:5], "nextCursor": "p2"}
            return {"tools": TOOLS[5:]}
        if method == "tools/call":
            return self.call(params["name"], params.get("arguments") or {}, params)
        raise LookupError(-32601, "Method not found")

    def call(self, name, args, params):
        def text(value):
            return {"content": [{"type": "text", "text": value}]}
        if name == "eco":
            return text(args["texto"])
        if name == "falla":
            return {**text("no existe el pedido"), "isError": True}
        if name == "error_protocolo":
            raise LookupError(-32602, "argumento no válido")
        if name == "imagen":
            return {"content": [{"type": "text", "text": "listo"},
                                {"type": "image", "mimeType": "image/png", "data": "QUJD" * 100}]}
        if name == "datos":
            return {**text("[1, 2]"), "structuredContent": [1, 2]}
        if name == "lenta":
            time.sleep(args.get("segundos", 5))
            return text(f"fin {args.get('n')}")
        if name == "muere":
            os._exit(7)
        if name == "pide_datos":
            return {"resultType": "input_required", "inputRequests": {"x": {}}}
        if name == "continua":
            if params.get("requestState") == "abc":
                return text("continuó")
            return {"resultType": "input_required", "requestState": "abc"}
        return text(name)


# ── HTTP ─────────────────────────────────────────────────────────────

class HttpServer:
    def __init__(self, era, *, token=None, sse=False, drop_sse=False, redirect=None):
        self.core = Core(era)
        self.requests = []      # (método HTTP, headers, mensaje)
        self.sessions = set()
        self.token, self.sse, self.drop_sse, self.redirect = token, sse, drop_sse, redirect
        self.waiting = {}
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def reply(self, status, body=b"", kind="application/json", **headers):
                self.send_response(status)
                self.send_header("Content-Type", kind)
                self.send_header("Content-Length", str(len(body)))
                for key, value in headers.items():
                    self.send_header(key.replace("_", "-"), value)
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                headers = {k.lower(): v for k, v in self.headers.items()}
                outer.requests.append(("POST", headers, body))
                outer.post(self, headers, body)

            def do_GET(self):
                headers = {k.lower(): v for k, v in self.headers.items()}
                outer.requests.append(("GET", headers, None))
                if outer.core.era == "2024-11-05":
                    self.reply(200, b"event: endpoint\ndata: /messages\n\n", "text/event-stream")
                elif headers.get("last-event-id") in outer.waiting:
                    self.reply(200, sse_event(outer.waiting.pop(headers["last-event-id"])),
                               "text/event-stream")
                else:
                    self.reply(405)

            def do_DELETE(self):
                headers = {k.lower(): v for k, v in self.headers.items()}
                outer.requests.append(("DELETE", headers, None))
                outer.sessions.discard(headers.get("mcp-session-id"))
                self.reply(200)

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.httpd.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.httpd.server_port}/mcp"
        threading.Thread(target=self.httpd.serve_forever, args=(0.02,), daemon=True).start()

    def post(self, handler, headers, body):
        core = self.core
        if self.redirect:
            return handler.reply(307, Location=self.redirect)
        if self.token and headers.get("authorization") != f"Bearer {self.token}":
            return handler.reply(401)
        if core.era == "2024-11-05":
            return handler.reply(405)
        extra = {}
        if not core.modern:
            if body.get("method") == "initialize":
                session = f"s{len(self.requests)}"
                self.sessions.add(session)
                extra["Mcp_Session_Id"] = session
            elif "mcp-session-id" not in headers:
                return handler.reply(400, b"falta la sesion")
            elif headers["mcp-session-id"] not in self.sessions:
                return handler.reply(404)
        reply = core.handle(body)
        if reply is None:
            return handler.reply(202, **extra)
        if self.drop_sse and body.get("method") == "tools/call":
            self.waiting["ev1"] = reply
            return handler.reply(200, b"id: ev1\nretry: 100\ndata:\n\n", "text/event-stream")
        if self.sse:
            ping = {"jsonrpc": "2.0", "id": "srv-1", "method": "ping"}
            note = {"jsonrpc": "2.0", "method": "notifications/progress", "params": {}}
            events = [note, reply] if core.modern else [note, ping, reply]
            return handler.reply(200, b": hola\r\n\r\n" + b"".join(map(sse_event, events)),
                                 "text/event-stream", **extra)
        handler.reply(200, json.dumps(reply).encode(), **extra)

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


def sse_event(message):
    data = json.dumps(message, ensure_ascii=False).encode()
    return b"event: message\r\ndata: " + data + b"\r\n\r\n"


# ── stdio ────────────────────────────────────────────────────────────

def main(era, mode=""):
    core, lock = Core(era), threading.Lock()

    def answer(message):
        reply = core.handle(message)
        if reply is not None:
            with lock:
                sys.stdout.write(json.dumps(reply) + "\n")
                sys.stdout.flush()

    if mode == "lento_al_iniciar":
        time.sleep(0.6)
    if mode == "ruido":
        print("esto no es JSON", flush=True)
    if mode == "entorno":
        print([os.environ.get(k) for k in ("OPENAI_API_KEY", "MI_VARIABLE")],
              file=sys.stderr, flush=True)
        sys.exit(3)
    for line in sys.stdin:
        message = json.loads(line)
        if mode == "ignora" and message.get("method") == "server/discover":
            continue
        threading.Thread(target=answer, args=(message,), daemon=True).start()


if __name__ == "__main__":
    main(*sys.argv[1:])
