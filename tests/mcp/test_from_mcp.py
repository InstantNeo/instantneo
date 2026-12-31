"""Tests de ``AgentCapabilities.from_mcp`` contra un servidor real en proceso
aparte (stdio) o en un hilo (HTTP)."""
import json
import logging
import subprocess
import sys
import threading
import time
from pathlib import Path
from unittest.mock import patch

import pytest

from instantneo import AgentCapabilities, History, InstantLoop, InstantNeo, tool
from instantneo.mcp import (
    MCPAuthError, MCPCapabilities, MCPConnectionError, MCPServerError, MCPTimeoutError,
    MCPVersionError,
)
from instantneo.mcp import client as client_module
from instantneo.mcp.client import encode_header, find_param_headers

from . import fake_server
from .fake_server import HttpServer

VERSIONS = {"modern": "2026-07-28", "2025-11-25": "2025-11-25",
            "2025-06-18": "2025-06-18", "2025-03-26": "2025-03-26"}
SCRIPT = str(Path(fake_server.__file__))


def command(era, *mode):
    return [sys.executable, SCRIPT, era, *mode]


@pytest.fixture
def http():
    servers = []

    def start(era="modern", **options):
        servers.append(HttpServer(era, **options))
        return servers[-1]
    yield start
    for server in servers:
        server.close()


@pytest.fixture(params=[(kind, era) for kind in ("http", "stdio") for era in VERSIONS],
                ids=lambda p: "-".join(p))
def caps(request, http):
    kind, era = request.param
    origin = {"url": http(era).url} if kind == "http" else {"command": command(era)}
    with AgentCapabilities.from_mcp(name="falso", timeout=10, **origin) as value:
        value.expected_version = VERSIONS[era]
        yield value


# ── Mismo comportamiento en todos los transportes y versiones ────────

def test_se_conecta_y_usa_tools(caps):
    assert isinstance(caps, AgentCapabilities)
    assert caps.protocol_version == caps.expected_version
    assert caps.server_info["name"] == "falso"
    eco = caps.get_tool_by_name("eco")
    assert eco(texto="ñandú \u2028 fin") == "ñandú \u2028 fin"


def test_resultados_para_el_agente(caps):
    def call(name):
        return caps.get_tool_by_name(name)()
    assert call("falla") == {"error": "no existe el pedido"}
    assert "argumento no válido" in call("error_protocolo")["error"]
    assert call("datos") == [1, 2]
    text, image = call("imagen")
    assert text == "listo"
    assert image["bytes"] == 300 and "QUJD" not in json.dumps(image)


def test_call_tool_devuelve_el_resultado_completo(caps):
    assert caps.call_tool("imagen")["content"][1]["data"].startswith("QUJD")
    with pytest.raises(MCPServerError):
        caps.call_tool("error_protocolo")


def test_nombres_y_definiciones(caps):
    names = caps.get_tool_names()
    assert "admin_usuarios_listar" in names          # los puntos no los aceptan los LLM
    assert caps.get_tool_by_name("admin_usuarios_listar")() == "admin.usuarios.listar"
    assert "sin_type" in names and "invalida" not in names


def test_instrucciones_del_servidor_no_se_agregan_solas(caps):
    assert caps.server_instructions == "Úsame con cuidado"
    assert caps.get_global_instructions() == ""


# ── Esquemas ─────────────────────────────────────────────────────────

def test_el_modelo_recibe_el_esquema_completo(http):
    caps = AgentCapabilities.from_mcp(http().url, name="s", tools=["eco", "falla"])
    schemas = {s["function"]["name"]: s["function"] for s in caps.get_schemas()}
    expected = {k: v for k, v in fake_server.SCHEMA.items() if k != "$schema"}
    assert schemas["eco"]["parameters"] == expected
    assert schemas["falla"]["parameters"] == {"type": "object", "properties": {}}
    assert schemas["falla"]["description"] == "falla"
    schemas["eco"]["parameters"]["required"].clear()
    assert caps.get_schemas()[0]["function"]["parameters"]["required"] == ["texto"]
    caps.close()


def test_tools_elige_y_valida(http):
    url = http().url
    caps = AgentCapabilities.from_mcp(url, name="s", tools=["falla", "admin.usuarios.listar"])
    assert set(caps.get_tool_names()) == {"falla", "admin_usuarios_listar"}
    with pytest.raises(ValueError, match="no_esta.*Disponibles: eco"):
        AgentCapabilities.from_mcp(url, name="s", tools=["no_esta"])


# ── Con el agente ────────────────────────────────────────────────────

class ScriptedAdapter:
    """Adaptador que pide las tool calls indicadas, una por turno."""

    def __init__(self, calls):
        self.calls, self.requests = list(calls), []

    def create_chat_completion(self, **kwargs):
        from types import SimpleNamespace as NS
        self.requests.append(kwargs)
        name, args = self.calls.pop(0)
        call = NS(id="c", type="function", function=NS(name=name, arguments=json.dumps(args)))
        message = NS(content=None, tool_calls=[call], reasoning=None)
        return NS(choices=[NS(message=message, finish_reason="tool_calls")], usage=None,
                  id="r", model="m")


def make_agent(tools, calls=()):
    adapter = ScriptedAdapter(calls)
    with patch.object(InstantNeo, "_create_adapter", return_value=adapter):
        return InstantNeo(provider="openai", model="m", api_key="x", role_setup="r",
                          tools=tools), adapter


def test_loop_mezcla_tools_locales_y_remotas(http):
    server = http("2025-11-25")

    @tool(description="Termina")
    def terminar() -> str:
        return "ok"

    remote = AgentCapabilities.from_mcp(server.url, name="s", tools=["eco", "falla"])
    local = AgentCapabilities(name="local", skills=[terminar])
    agent, adapter = make_agent([remote, local], [
        ("eco", {"texto": "hola"}), ("falla", {}), ("terminar", {})])
    loop = InstantLoop(agent=agent, history=History(), name="l", stop_tool="terminar", max_steps=5)
    result = loop.run("prueba")
    assert result.terminated_reason == "stop_signal"
    results = [e.content["result"] for e in loop.history.by_type("tool_call")]
    assert results == ["hola", {"error": "no existe el pedido"}, "ok"]
    sent = {t["function"]["name"] for t in adapter.requests[0]["tools"]}
    assert sent == {"eco", "falla", "terminar"}
    assert sum(m == "POST" and b.get("method") == "initialize"
               for m, _, b in server.requests) == 1
    remote.close()


def test_get_args_no_llama_al_servidor(http):
    server = http()
    caps = AgentCapabilities.from_mcp(server.url, name="s", tools=["eco"])
    agent, _ = make_agent(caps, [("eco", {"texto": "x"})])
    before = len(server.requests)
    agent.run("hola", execution_mode="get_args")
    assert len(server.requests) == before


def test_llamadas_en_paralelo_no_se_mezclan(caps):
    results = {}

    def work(n):
        results[n] = caps.get_tool_by_name("lenta")(segundos=0.2, n=n)
    threads = [threading.Thread(target=work, args=(n,)) for n in range(5)]
    start = time.monotonic()
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert results == {n: f"fin {n}" for n in range(5)}
    assert time.monotonic() - start < 0.9


# ── HTTP ─────────────────────────────────────────────────────────────

def test_headers_de_2026(http):
    server = http(token="secreto")
    with AgentCapabilities.from_mcp(server.url, name="s", token="secreto",
                                    headers={"X-Equipo": "a"}) as caps:
        caps.get_tool_by_name("eco")(texto="ñ")
    _, headers, body = server.requests[-1]
    assert headers["mcp-protocol-version"] == "2026-07-28"
    assert headers["mcp-method"] == "tools/call" and headers["mcp-name"] == "eco"
    assert headers["mcp-param-texto"] == "=?base64?w7E=?="
    assert headers["authorization"] == "Bearer secreto" and headers["x-equipo"] == "a"
    assert "mcp-session-id" not in headers
    assert "secreto" not in json.dumps(body) + repr(caps)


@pytest.mark.parametrize("era", ["modern", "2025-11-25"])
def test_respuestas_sse(http, era):
    server = http(era, sse=True)
    with AgentCapabilities.from_mcp(server.url, name="s") as caps:
        assert caps.get_tool_by_name("eco")(texto="a\u2028b") == "a\u2028b"
    if era != "modern":   # responde el ping del servidor
        assert any(b == {"jsonrpc": "2.0", "id": "srv-1", "result": {}}
                   for _, _, b in server.requests)


def test_retoma_el_stream_sin_repetir_la_llamada(http):
    server = http("2025-11-25", drop_sse=True)
    with AgentCapabilities.from_mcp(server.url, name="s") as caps:
        assert caps.get_tool_by_name("eco")(texto="hola") == "hola"
    calls = [b for _, _, b in server.requests if b and b.get("method") == "tools/call"]
    assert len(calls) == 1


def test_corte_en_2026_avisa_resultado_incierto_y_no_repite(http):
    server = http("modern", drop_sse=True)
    with AgentCapabilities.from_mcp(server.url, name="s") as caps:
        assert "No se sabe si" in caps.get_tool_by_name("eco")(texto="hola")["error"]
    calls = [b for _, _, b in server.requests if b and b.get("method") == "tools/call"]
    assert len(calls) == 1


def test_sesion_expirada_se_renueva_y_al_cerrar_se_termina(http):
    server = http("2025-06-18")
    caps = AgentCapabilities.from_mcp(server.url, name="s")
    server.sessions.clear()
    assert caps.get_tool_by_name("eco")(texto="hola") == "hola"
    assert len(server.sessions) == 1
    caps.close()
    assert not server.sessions


def test_credenciales_rechazadas(http):
    server = http(token="bueno")
    with pytest.raises(MCPAuthError, match="token="):
        AgentCapabilities.from_mcp(server.url, name="s")
    with pytest.raises(MCPAuthError, match="Revisa el token"):
        AgentCapabilities.from_mcp(server.url, name="s", token="malo")
    caps = AgentCapabilities.from_mcp(server.url, name="s", token="bueno")
    server.token = "rotado"
    with pytest.raises(MCPAuthError):   # el agente no puede arreglarlo
        caps.get_tool_by_name("eco")(texto="x")


def test_no_sigue_redirects_a_otro_origen(http):
    other = http()
    server = http(redirect=other.url)
    with pytest.raises(MCPConnectionError, match="otro origen"):
        AgentCapabilities.from_mcp(server.url, name="s", token="t")
    assert other.requests == []


def test_version_2024_da_error_claro(http):
    with pytest.raises(MCPVersionError, match="2024-11-05"):
        AgentCapabilities.from_mcp(http("2024-11-05").url, name="s")
    with pytest.raises(MCPVersionError, match="2024-11-05"):
        AgentCapabilities.from_mcp(command=command("2024-11-05"), name="s")


def test_servidor_apagado_no_filtra_la_url():
    with pytest.raises(MCPConnectionError) as error:
        AgentCapabilities.from_mcp("http://u:clave@127.0.0.1:1/mcp?key=clave", name="s")
    assert "clave" not in str(error.value)


def test_timeout(http):
    caps = AgentCapabilities.from_mcp(http().url, name="s", timeout=5)
    with pytest.raises(MCPTimeoutError):
        caps.call_tool("lenta", {"segundos": 2}, timeout=0.2)


# ── stdio ────────────────────────────────────────────────────────────

def test_servidor_anterior_que_ignora_la_pregunta(monkeypatch):
    monkeypatch.setattr(client_module, "_PROBE_TIMEOUT", 0.3)
    with AgentCapabilities.from_mcp(command=command("2025-11-25", "ignora"), name="s") as caps:
        assert caps.protocol_version == "2025-11-25"


def test_servidor_nuevo_que_tarda_en_iniciar(monkeypatch):
    monkeypatch.setattr(client_module, "_PROBE_TIMEOUT", 0.05)
    with AgentCapabilities.from_mcp(command=command("modern", "lento_al_iniciar"), name="s") as c:
        assert c.protocol_version == "2026-07-28"
        assert c.get_tool_by_name("eco")(texto="a") == "a"


def test_ignora_texto_suelto_en_stdout():
    with AgentCapabilities.from_mcp(command=command("modern", "ruido"), name="s") as caps:
        assert caps.get_tool_by_name("eco")(texto="a") == "a"


def test_si_el_proceso_muere_avisa_y_la_siguiente_llamada_lo_reinicia():
    with AgentCapabilities.from_mcp(command=command("modern"), name="s") as caps:
        error = caps.get_tool_by_name("muere")()["error"]
        assert "código 7" in error and "No se sabe si" in error
        assert caps.get_tool_by_name("eco")(texto="volví") == "volví"


def test_timeout_de_un_proceso_no_rompe_las_demas_llamadas():
    with AgentCapabilities.from_mcp(command=command("modern"), name="s") as caps:
        with pytest.raises(MCPTimeoutError):
            caps.call_tool("lenta", {"segundos": 1}, timeout=0.2)
        assert caps.get_tool_by_name("eco")(texto="a") == "a"


def test_cerrar_termina_el_proceso():
    caps = AgentCapabilities.from_mcp(command=command("modern"), name="s")
    process = caps._client._transport._process
    caps.close()
    caps.close()
    assert process.poll() is not None
    error = caps.get_tool_by_name("eco")(texto="a")["error"]
    assert "ya se cerró" in error and "No se sabe si" not in error


def test_al_terminar_python_no_queda_el_proceso():
    code = (
        "import sys\nfrom instantneo import AgentCapabilities\n"
        f"c = AgentCapabilities.from_mcp(command={command('modern')!r}, name='s')\n"
        "print(c._client._transport._process.pid)\n")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                         timeout=30, cwd=Path(__file__).parents[2])
    assert out.returncode == 0, out.stderr
    assert not Path(f"/proc/{int(out.stdout)}").exists()


def test_el_proceso_no_hereda_credenciales(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "no-debe-pasar")
    with pytest.raises(MCPConnectionError) as error:
        AgentCapabilities.from_mcp(command=command("modern", "entorno"), name="s",
                                   env={"MI_VARIABLE": "si-debe-pasar"})
    message = str(error.value)
    assert "código 3" in message
    assert "[None, 'si-debe-pasar']" in message


def test_comando_inexistente():
    with pytest.raises(MCPConnectionError, match="No se encontró el comando"):
        AgentCapabilities.from_mcp(command=["no-existe-este-comando"], name="s")


# ── Continuaciones de 2026-07-28 ─────────────────────────────────────

def test_continua_con_el_estado_del_servidor(http):
    with AgentCapabilities.from_mcp(http().url, name="s") as caps:
        assert caps.get_tool_by_name("continua")() == "continuó"
        assert "todavía no lo admite" in caps.get_tool_by_name("pide_datos")()["error"]


# ── Argumentos ───────────────────────────────────────────────────────

@pytest.mark.parametrize("arguments, error", [
    ({}, "url"),
    ({"url": "https://x", "command": ["x"]}, "no ambos"),
    ({"url": "ftp://x"}, "https://"),
    ({"url": "https://x", "env": {}}, "env"),
    ({"url": "https://x", "token": ""}, "vacío"),
    ({"url": "https://x", "token": "a", "headers": {"authorization": "b"}}, "no ambos"),
    ({"command": ["x"], "token": "a"}, "env="),
    ({"command": "npx algo"}, "lista"),
    ({"url": "https://x", "tools": "eco"}, "lista"),
    ({"url": "https://x", "prefix": ""}, "prefix"),
    ({"url": "https://x", "prefix": "mi servidor"}, "prefix"),
    ({"url": "http://ejemplo.com", "token": "a"}, "sin cifrar"),
    ({"url": "http://ejemplo.com", "headers": {"authorization": "a"}}, "sin cifrar"),
])
def test_argumentos_incorrectos(arguments, error):
    with pytest.raises((ValueError, TypeError), match=error):
        AgentCapabilities.from_mcp(name="s", **arguments)


def test_avisa_si_los_headers_van_sin_cifrar(caplog):
    from instantneo.mcp._http import HttpTransport
    with caplog.at_level(logging.WARNING):
        HttpTransport("http://localhost/mcp", token="t")
        assert not caplog.records
        HttpTransport("http://ejemplo.com/mcp", headers={"X-Api-Key": "t"})
        assert "sin cifrar" in caplog.text


def test_importar_instantneo_no_carga_el_cliente_mcp():
    out = subprocess.run(
        [sys.executable, "-c", "import sys, instantneo; print('instantneo.mcp' in sys.modules)"],
        capture_output=True, text=True, cwd=Path(__file__).parents[2])
    assert out.stdout.strip() == "False"


# ── x-mcp-header ─────────────────────────────────────────────────────

@pytest.mark.parametrize("value, expected", [
    ("us-west1", "us-west1"), (True, "true"), (42, "42"), (42.0, "42"),
    (" padded ", "=?base64?IHBhZGRlZCA=?="), ("line1\nline2", "=?base64?bGluZTEKbGluZTI=?="),
    ("=?base64?literal?=", "=?base64?PT9iYXNlNjQ/bGl0ZXJhbD89?="), ("a\n", "=?base64?YQo=?="),
])
def test_encode_header(value, expected):
    assert encode_header(value) == expected


def test_find_param_headers():
    leaf = {"type": "string", "x-mcp-header": "Region"}
    nested = {"type": "object", "properties": {"a": {"type": "object", "properties": {"b": leaf}}}}
    assert find_param_headers(nested) == {"Region": ("a", "b")}
    for bad in (
        {"properties": {"a": {"type": "array", "items": leaf}}},
        {"anyOf": [{"properties": {"a": leaf}}]},
        {"properties": {"a": {"type": "number", "x-mcp-header": "N"}}},
        {"properties": {"a": {"type": "string", "x-mcp-header": "con espacio"}}},
        {"properties": {"a": leaf, "b": {"type": "string", "x-mcp-header": "region"}}},
        {"$defs": {"D": leaf}},
    ):
        with pytest.raises(ValueError):
            find_param_headers(bad)


def test_mcp_capabilities_es_publica(http):
    with AgentCapabilities.from_mcp(http().url, name="s") as caps:
        assert isinstance(caps, MCPCapabilities)
