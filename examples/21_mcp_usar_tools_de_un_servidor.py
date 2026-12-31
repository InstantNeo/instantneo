"""
Ejemplo 21 — Usar las tools de un servidor MCP
==============================================

Caso funcional
--------------
Un asistente responde preguntas sobre los documentos de una carpeta. En
lugar de escribir las tools para leer archivos, usamos un servidor MCP que
ya las tiene. MCP (Model Context Protocol) es un estándar para publicar
tools que cualquier agente puede usar: https://modelcontextprotocol.io

Qué muestra este ejemplo
------------------------
1. `AgentCapabilities.from_mcp(...)` conecta con el servidor y devuelve una
   capability. Desde ahí se usa como cualquier otra.
2. Cómo elegir solo algunas tools: aquí, las de lectura. Se indican por su
   nombre original; el agente las recibe con el prefijo `archivos_`.
3. Cómo llamar una tool desde Python, sin agente.
4. Cómo combinarla con tools propias en un `InstantLoop`.

Servidores con una dirección
----------------------------
Si el servidor ya está en ejecución, remoto o local, se pasa su dirección en
lugar del comando:

    github = AgentCapabilities.from_mcp(
        "https://api.githubcopilot.com/mcp/",
        name="github",
        token=os.environ["GITHUB_TOKEN"],
    )

Documentación completa: docs/es/mcp_tools.md

Seguridad
---------
Un servidor MCP ejecuta acciones de verdad. Usa servidores en los que
confíes y pasa solo las tools que el agente necesita. Un servidor local no
recibe tus variables de entorno: lo que necesite se pasa con `env={...}`.

Cómo correr
-----------
Requiere Node (el servidor de archivos se descarga con npx).

    python3 examples/21_mcp_usar_tools_de_un_servidor.py
"""
import os
import sys
import tempfile
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

try:
    from dotenv import load_dotenv
    load_dotenv(_REPO_ROOT / ".env", override=True)
except ImportError:
    pass

from instantneo import AgentCapabilities, History, InstantLoop, InstantNeo, tool

PROVIDER = "openai"
MODEL = "gpt-4.1-mini"
API_KEY = os.environ.get("OPEN_AI_API_KEY")


@tool(
    description="Entrega la respuesta final al usuario.",
    parameters={"respuesta": {"type": "string", "description": "Respuesta completa."}},
)
def responder(respuesta: str) -> str:
    return respuesta


def main() -> None:
    carpeta = Path(tempfile.mkdtemp()).resolve()
    (carpeta / "devoluciones.md").write_text(
        "# Devoluciones\n\nSe aceptan hasta 45 días después de la compra, con boleta.\n",
        encoding="utf-8",
    )

    # ── 1) Conectar ─────────────────────────────────────────────────
    # `with` cierra el proceso del servidor al terminar. Sin `with`, se
    # cierra con `archivos.close()` o cuando termina el programa.
    with AgentCapabilities.from_mcp(
        command=["npx", "-y", "@modelcontextprotocol/server-filesystem", str(carpeta)],
        name="archivos",
        tools=["list_directory", "read_text_file"],   # solo lectura
    ) as archivos:
        print("Versión del protocolo:", archivos.protocol_version)
        print("Tools:", archivos.get_tool_names())

        # ── 2) Desde Python, sin agente ─────────────────────────────
        listar = archivos.get_tool_by_name("archivos_list_directory")
        print("Contenido:", listar(path=str(carpeta)))

        # Un fallo de la tool llega como resultado, no como excepción:
        # así el agente puede leerlo y corregirse.
        leer = archivos.get_tool_by_name("archivos_read_text_file")
        print("Archivo inexistente:", leer(path=str(carpeta / "no_existe.md")))

        if not API_KEY:
            print("\nFalta OPEN_AI_API_KEY: se omite la parte con el agente.")
            return

        # ── 3) Con un agente, junto a una tool propia ───────────────
        propias = AgentCapabilities(name="propias", skills=[responder])
        agente = InstantNeo(
            provider=PROVIDER, model=MODEL, api_key=API_KEY,
            role_setup=(
                f"Respondes preguntas usando los documentos de {carpeta}. "
                "Lee los que necesites y termina llamando a `responder`."
            ),
            tools=[archivos, propias],
            max_tokens=400,
        )
        loop = InstantLoop(agent=agente, history=History(), name="docs",
                           stop_tool="responder", max_steps=6)
        loop.run("¿Cuántos días tengo para devolver un producto?")
        for llamada in loop.history.by_type("tool_call"):
            print(f"{llamada.content['name']} → {llamada.content['result']}")


if __name__ == "__main__":
    main()
