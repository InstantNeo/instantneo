"""Tests de una capability MCP combinada con otras: nombres, prefijo y conexión."""
import gc

import pytest

from instantneo import AgentCapabilities, InstantLoop, InstantNeo, History, tool
from instantneo.skills.capabilities_operations import CapabilitiesOperations

from .test_from_mcp import command, http  # noqa: F401  (fixture)


def servidor(name="github", **options):
    options.setdefault("tools", ["eco"])
    return AgentCapabilities.from_mcp(command=command("modern"), name=name, **options)


def agente(tools):
    return InstantNeo(provider="openai", api_key="x", model="gpt-4.1-mini",
                      role_setup="Pruebas", tools=tools)


def propia(name="propia"):
    def funcion(texto: str) -> str:
        return f"propia: {texto}"
    funcion.__name__ = name
    caps = AgentCapabilities()
    caps.register_tool(tool(description="Tool propia")(funcion))
    return caps


def descripciones(caps):
    return {s["function"]["name"]: s["function"]["description"] for s in caps.get_schemas()}


# ── Prefijo ──────────────────────────────────────────────────────────

def test_prefijo_cambia_solo_el_nombre(http):  # noqa: F811
    server = http()
    with AgentCapabilities.from_mcp(server.url, name="gh", prefix=True,
                                    tools=["eco", "admin.usuarios.listar"]) as caps:
        assert descripciones(caps) == {
            "gh_eco": "Devuelve el texto",
            "gh_admin_usuarios_listar": "admin.usuarios.listar",
        }
        assert caps.get_tool_by_name("gh_eco")(texto="hola") == "hola"
        assert caps.get_tool_by_name("gh_eco").tool_metadata["mcp"]["tool"]["name"] == "eco"
    sent = [b["params"]["name"] for _, _, b in server.requests
            if b and b.get("method") == "tools/call"]
    assert sent == ["eco"]                      # el servidor recibe el nombre original


def test_sin_prefijo_la_tool_no_cambia():
    with servidor() as caps:
        assert descripciones(caps) == {"eco": "Devuelve el texto"}


def test_el_nombre_de_la_capability_se_adapta_y_tiene_un_maximo():
    with servidor("Mi tienda", prefix=True) as caps:
        assert caps.get_tool_names() == ["Mi_tienda_eco"]
    with pytest.raises(ValueError, match="32"):
        servidor("x" * 33, prefix=True)


def test_prefijo_con_el_mismo_name_sigue_siendo_un_conflicto():
    with servidor("s", prefix=True) as a, servidor("s", prefix=True) as b:
        with pytest.raises(ValueError, match="name diferente"):
            agente([a, b])


def test_nombre_con_prefijo_respeta_el_maximo():
    from instantneo.mcp.capabilities import _local_name
    assert len(_local_name("p" * 32 + "_" + "x" * 128, set())) == 64


# ── Nombres repetidos ────────────────────────────────────────────────

def test_dos_servidores_con_la_misma_tool_producen_un_error():
    with servidor("github") as a, servidor("drive") as b:
        with pytest.raises(ValueError, match=r"'eco'.*'github'.*'drive'.*prefix="):
            agente([a, b])


def test_tampoco_se_acepta_si_los_servidores_se_llaman_igual():
    with servidor("s") as a, servidor("s") as b:
        with pytest.raises(ValueError, match="repetida"):
            agente([a, b])


@pytest.mark.parametrize("mcp_primero", [True, False])
def test_una_tool_propia_con_el_mismo_nombre_produce_un_error(mcp_primero):
    with servidor() as remota:
        orden = [remota, propia("eco")]
        with pytest.raises(ValueError, match="una tool propia"):
            agente(orden if mcp_primero else orden[::-1])


def test_registrar_en_el_agente_una_tool_repetida_produce_un_error():
    with servidor() as remota:
        neo = agente(remota)
        with pytest.raises(ValueError, match="repetida"):
            neo.register_tool(propia("eco").get_tool_by_name("eco"))
        assert remota.get_tool_by_name("eco")(texto="a") == "a"


def test_el_prefijo_resuelve_el_conflicto():
    with servidor("github", prefix=True) as a, servidor("drive", prefix=True) as b:
        neo = agente([a, b, propia("eco")])
        assert set(neo.capabilities.get_tool_names()) == {"github_eco", "drive_eco", "eco"}
        assert neo.capabilities.get_tool_by_name("eco")(texto="a") == "propia: a"
        assert neo.capabilities.get_tool_by_name("drive_eco")(texto="a") == "a"


def test_combinar_dos_veces_la_misma_capability_no_es_un_conflicto():
    with servidor() as caps:
        unida = CapabilitiesOperations.union(caps, caps)
        assert unida.get_tool_names() == ["eco"]


def test_las_tools_propias_repetidas_se_comportan_como_antes():
    a, b = propia("igual"), propia("igual")
    b.get_tool_by_name("igual").__module__ = "otro"
    assert "igual" in agente([a, b]).capabilities.get_duplicate_tools()


# ── Unión y conexión ─────────────────────────────────────────────────

def test_union_conserva_tools_e_instrucciones():
    otras = propia()
    otras.set_global_instructions("Responde breve")
    with servidor() as remota:
        neo = agente([remota, otras])
        assert set(neo.capabilities.get_tool_names()) == {"eco", "propia"}
        assert neo.capabilities.get_global_instructions() == "Responde breve"
        loop = InstantLoop(agent=neo, history=History(), name="l", stop_tool="propia")
        assert loop is not None


def test_la_conexion_dura_lo_que_dura_el_agente():
    remota = servidor()
    proceso = remota._client._transport._process
    neo = agente([remota, propia()])
    del remota
    gc.collect()
    assert neo.capabilities.get_tool_by_name("eco")(texto="sigo") == "sigo"
    del neo
    gc.collect()
    assert proceso.wait(timeout=5) is not None


def test_dos_agentes_comparten_la_conexion():
    remota = servidor()
    uno, dos = agente([remota, propia()]), agente([remota])
    assert uno.capabilities.get_tool_by_name("eco")(texto="1") == "1"
    remota.close()
    for neo in (uno, dos):
        assert "ya se cerró" in neo.capabilities.get_tool_by_name("eco")(texto="x")["error"]


def test_un_servidor_http_que_vuelve_se_usa_de_nuevo(http):  # noqa: F811
    from http.server import ThreadingHTTPServer
    import threading
    server = http()
    port, handler = server.httpd.server_port, server.httpd.RequestHandlerClass
    with AgentCapabilities.from_mcp(server.url, name="s") as caps:
        eco = caps.get_tool_by_name("eco")
        server.close()
        assert "No se pudo conectar" in eco(texto="a")["error"]
        nuevo = ThreadingHTTPServer(("127.0.0.1", port), handler)
        threading.Thread(target=nuevo.serve_forever, args=(0.02,), daemon=True).start()
        try:
            assert eco(texto="b") == "b"
        finally:
            nuevo.shutdown()
            nuevo.server_close()
