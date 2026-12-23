"""``@tool(input_schema=...)``: el JSON Schema llega completo al modelo."""
import pytest

from instantneo import AgentCapabilities, tool
from instantneo.fetchers.gemini import _parameters_field

SCHEMA = {
    "type": "object",
    "properties": {"items": {"type": "array", "items": {"$ref": "#/$defs/Item"}}},
    "required": ["items"],
    "additionalProperties": False,
    "$defs": {"Item": {"type": "object", "properties": {"sku": {"type": "string"}}}},
}


def test_llega_completo_y_no_comparte_estado():
    @tool(description="Crea", input_schema=SCHEMA)
    def crear(items):
        return items

    caps = AgentCapabilities(skills=[crear])
    parameters = caps.get_schemas()[0]["function"]["parameters"]
    assert parameters == SCHEMA
    parameters["required"].clear()
    assert caps.get_schemas()[0]["function"]["parameters"] == SCHEMA
    assert crear(items=[1]) == [1]


def test_rechaza_un_esquema_que_no_es_objeto():
    with pytest.raises(ValueError):
        tool(input_schema={"type": "string"})


def test_gemini_usa_el_campo_que_admite_cada_esquema():
    simple = {"type": "object", "properties": {"type": {"type": "string", "enum": ["a"]}},
              "required": []}
    assert _parameters_field(simple) == "parameters"
    assert _parameters_field(SCHEMA) == "parametersJsonSchema"
    nullable = {"type": "object", "properties": {"a": {"type": ["string", "null"]}}}
    assert _parameters_field(nullable) == "parametersJsonSchema"
