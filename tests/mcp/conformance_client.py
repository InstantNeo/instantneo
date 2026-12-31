"""Cliente para las pruebas oficiales de conformidad de MCP.

Requiere Node. No corre con pytest; se lanza así, desde la raíz del repo:

    npx @modelcontextprotocol/conformance@0.2.0 client \\
        --command "python tests/mcp/conformance_client.py" \\
        --scenario tools_call --spec-version 2026-07-28

Escenarios que pasan hoy:

- 2025-06-18 y 2025-11-25: ``initialize``, ``tools_call``.
- 2025-11-25: ``sse-retry``.
- 2025-11-25 y 2026-07-28: ``json-schema-2020-12-preservation``.
- 2026-07-28: ``tools_call``, ``request-metadata``, ``http-standard-headers``,
  ``http-custom-headers``, ``http-invalid-tool-headers``, ``json-schema-ref-no-deref``.

No pasan porque falta la función: ``auth/*`` (OAuth), y
``elicitation-sep1034-client-defaults`` y ``sep-2322-client-request-state``
(que el servidor pida datos al usuario).
"""
import json
import os
import sys

from instantneo import AgentCapabilities


def _arguments(schema: dict) -> dict:
    """Argumentos mínimos que cumplen el esquema de una tool."""
    samples = {"string": "test", "number": 1, "integer": 1, "boolean": True,
               "array": [], "object": {}}
    properties = schema.get("properties", {})
    return {name: 5 if name in ("a",) else 3 if name in ("b",) else
            samples.get(properties[name].get("type"), "test") for name in properties}


def main(url: str) -> None:
    context = json.loads(os.environ.get("MCP_CONFORMANCE_CONTEXT") or "{}")
    with AgentCapabilities.from_mcp(url, name="conformance", timeout=25) as caps:
        print("versión:", caps.protocol_version, "tools:", caps.get_tool_names())
        calls = context.get("toolCalls")
        if calls:
            for call in calls:
                print(call["name"], caps.get_tool_by_name(f"conformance_{call['name']}")(**call["arguments"]))
            return
        if "conformance_json_schema_echo" in caps.get_tool_names():
            # El escenario pide devolver el esquema tal como lo recibió el cliente.
            focal = caps.get_tool_by_name("conformance_json_schema_2020_12_tool").tool_metadata
            print(caps.get_tool_by_name("conformance_json_schema_echo")(schema=focal["input_schema"]))
            return
        for name in sorted(caps.get_tool_names()):
            fn = caps.get_tool_by_name(name)
            print(name, fn(**_arguments(fn.tool_metadata["input_schema"])))


if __name__ == "__main__":
    main(sys.argv[1])
