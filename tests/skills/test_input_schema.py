"""``@tool(input_schema=...)``: el JSON Schema llega completo al modelo."""
import pytest

from instantneo import AgentCapabilities, tool
from instantneo.fetchers.gemini import _parameters_field
from instantneo.utils.tool_utils import format_tool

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
    with pytest.raises(ValueError, match="'crear'.*tipo 'object'"):
        @tool(input_schema={"type": "string"})
        def crear():
            return None


def test_gemini_usa_el_campo_que_admite_cada_esquema():
    simple = {"type": "object", "properties": {"type": {"type": "string", "enum": ["a"]}},
              "required": []}
    assert _parameters_field(simple) == "parameters"
    assert _parameters_field(SCHEMA) == "parametersJsonSchema"
    nullable = {"type": "object", "properties": {"a": {"type": ["string", "null"]}}}
    assert _parameters_field(nullable) == "parametersJsonSchema"


# ── El esquema es la única fuente de los argumentos ──────────────────────

SKU = {"type": "object", "properties": {"sku": {"type": "string"}}, "required": ["sku"]}


def _sent(func):
    return format_tool(func.tool_metadata)["function"]


def test_no_toma_nada_de_los_hints_ni_del_docstring():
    @tool(input_schema=SKU)
    def crear(sku: int):
        """Crea un pedido.

        Args:
            sku (int): Código según el docstring.
        """

    assert _sent(crear) == {"name": "crear", "description": "Crea un pedido.", "parameters": SKU}
    assert crear.tool_metadata["parameters"] == {"sku": {"type": "string", "description": ""}}
    assert crear.tool_metadata["required"] == ["sku"]


def test_no_resuelve_las_anotaciones():
    @tool(input_schema=SKU)
    def crear(sku: "TipoQueNoExiste"):  # noqa: F821
        return sku

    assert crear(sku="A") == "A"


@pytest.mark.parametrize("extra, field", [
    ({"parameters": {"sku": "Código"}}, "parameters"),
    ({"parameters": {}}, "parameters"),
    ({"required": ["sku"]}, "required"),
])
def test_rechaza_describir_los_argumentos_dos_veces(extra, field):
    with pytest.raises(ValueError, match=f"'crear'.*'{field}'"):
        @tool(input_schema=SKU, **extra)
        def crear(sku):
            return sku


def test_rechaza_un_argumento_que_la_funcion_no_recibe():
    with pytest.raises(ValueError, match="'crear'.*no recibe: sku"):
        @tool(input_schema=SKU)
        def crear(codigo=None):
            return codigo


def test_kwargs_recibe_cualquier_argumento():
    @tool(input_schema=SKU)
    def crear(**argumentos):
        return argumentos

    assert crear(sku="A") == {"sku": "A"}


@pytest.mark.parametrize("schema", [
    SKU,  # no define 'cantidad'
    {**SKU, "properties": {"sku": {}, "cantidad": {}}},  # la deja como opcional
])
def test_rechaza_una_funcion_que_exige_mas_que_el_esquema(schema):
    with pytest.raises(ValueError, match="'crear'.*obligatorios: cantidad"):
        @tool(input_schema=schema)
        def crear(sku, cantidad):
            return sku

    @tool(input_schema=schema)
    def con_valor_por_defecto(sku, cantidad=1):
        return cantidad

    assert con_valor_por_defecto(sku="A") == 1


def test_admite_argumentos_definidos_por_composicion():
    schema = {"type": "object", "allOf": [{"$ref": "#/$defs/P"}], "$defs": {"P": SKU}}

    @tool(input_schema=schema)
    def crear(sku):
        return sku

    assert _sent(crear)["parameters"] == {**schema, "properties": {}}


def test_metodo_de_una_instancia():
    class Tienda:
        @tool(input_schema=SKU)
        def crear(self, sku):
            return sku

    caps = AgentCapabilities()
    caps.register_tool(Tienda().crear)
    assert caps.get_schemas()[0]["function"]["parameters"] == SKU


@pytest.mark.parametrize("schema", [
    {}, {"type": "object", "properties": []}, {"type": "object", "required": "sku"},
])
def test_rechaza_un_esquema_mal_formado(schema):
    with pytest.raises(ValueError, match="input_schema"):
        @tool(input_schema=schema)
        def crear(**argumentos):
            return argumentos


# ── update_tool_metadata ─────────────────────────────────────────────────

@pytest.fixture
def registrada():
    @tool(input_schema=SKU)
    def crear(sku, cantidad=1):
        return sku

    caps = AgentCapabilities()
    caps.register_tool(crear)
    return caps, next(iter(caps.get_all_tools_metadata())), crear


@pytest.mark.parametrize("cambio", [
    {"parameters": {"otro": {"type": "str", "description": ""}}}, {"required": []},
])
def test_actualizar_los_argumentos_sin_el_esquema_falla(registrada, cambio):
    caps, key, crear = registrada
    antes = dict(crear.tool_metadata)
    with pytest.raises(ValueError, match="actualiza 'input_schema'"):
        caps.update_tool_metadata(key, {"description": "Otra", **cambio})
    assert crear.tool_metadata == antes


def test_actualizar_el_esquema_actualiza_los_argumentos(registrada):
    caps, key, crear = registrada
    nuevo = {**SKU, "properties": {"sku": {"type": "string"}, "cantidad": {"type": "integer"}}}
    assert caps.update_tool_metadata(key, {"input_schema": nuevo})
    assert _sent(crear)["parameters"] == nuevo
    assert list(crear.tool_metadata["parameters"]) == ["sku", "cantidad"]
    with pytest.raises(ValueError, match="no recibe: color"):
        caps.update_tool_metadata(key, {"input_schema": {"type": "object", "properties": {"color": {}}}})


def test_actualizar_otros_campos_funciona(registrada):
    caps, key, crear = registrada
    assert caps.update_tool_metadata(key, {"description": "Otra"})
    assert caps.update_tool_metadata(key, {**crear.tool_metadata, "tags": ["ventas"]})
    assert _sent(crear) == {"name": "crear", "description": "Otra", "parameters": SKU}
    assert crear.tool_metadata["tags"] == ["ventas"]
