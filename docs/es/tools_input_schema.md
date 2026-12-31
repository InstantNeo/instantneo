# Esquema completo de los argumentos: `input_schema`

`@tool` obtiene los argumentos de una función a partir de su firma, sus anotaciones de tipo y su docstring. Eso basta para argumentos simples. No basta cuando un argumento tiene estructura interna: de `items: list`, el modelo recibe solo que es una lista, sin saber qué debe contener.

`input_schema` permite declarar los argumentos con un [JSON Schema](https://json-schema.org) completo. InstantNeo lo envía al modelo sin reconstruirlo, con sus tipos anidados, referencias internas (`$defs`) y restricciones.

## Uso

```python
from instantneo import InstantNeo, tool

esquema = {
    "type": "object",
    "properties": {
        "items": {
            "type": "array",
            "description": "Productos del pedido",
            "items": {
                "type": "object",
                "properties": {
                    "sku": {"type": "string", "description": "Código del producto"},
                    "cantidad": {"type": "integer", "minimum": 1},
                },
                "required": ["sku", "cantidad"],
            },
        },
    },
    "required": ["items"],
}

@tool(description="Crea un pedido", input_schema=esquema)
def crear_pedido(items):
    return {"productos": len(items)}

agente = InstantNeo(..., tools=[crear_pedido])
```

La función recibe los argumentos por nombre, como cualquier otra tool. En este ejemplo, `items` es una lista de diccionarios.

## Cuándo conviene usarlo

| Situación | Recomendación |
| --- | --- |
| Argumentos simples: texto, números, booleanos | `@tool` con anotaciones y docstring |
| Listas de objetos, objetos anidados, valores mínimos o máximos, patrones | `input_schema` |
| Ya se dispone de un JSON Schema de los argumentos | `input_schema` |

## De dónde proviene cada dato

Cuando se declara `input_schema`, el esquema es la única fuente sobre los argumentos. No se combina con otras.

| Dato | Origen |
| --- | --- |
| Nombres, tipos, descripciones, obligatoriedad y límites de los argumentos | El esquema |
| Nombre de la tool | La función |
| Descripción de la tool | `description=` o, si falta, el docstring |
| Etiquetas y versión | El decorador |

Las descripciones de los argumentos escritas en el docstring no se envían al modelo. Deben incluirse en el esquema, en el campo `description` de cada propiedad. Si una anotación de tipo difiere del esquema, prevalece el esquema.

## Errores al declarar la tool

Una contradicción produce un `ValueError` al declarar la tool, antes de que un agente la utilice. El mensaje indica la tool y el argumento.

| Causa | Solución |
| --- | --- |
| Se declaró también `parameters` o `required` | Conservar solo `input_schema` |
| El esquema define un argumento que la función no recibe | Agregarlo a la función, o aceptar `**kwargs` |
| La función exige un argumento que el esquema no define o deja como opcional | Agregarlo a `required`, o darle un valor por defecto en la función |
| El esquema no es de tipo `object`, o `properties` o `required` tienen un formato incorrecto | Corregir el esquema |

Por ejemplo:

```python
@tool(description="Crea un pedido", input_schema=esquema)
def crear_pedido(items, cliente):
    ...

# ValueError: Tool 'crear_pedido': la función exige argumentos que 'input_schema'
# no declara como obligatorios: cliente. Agrégalos a 'required' o dales un valor
# por defecto en la función.
```

Si la raíz del esquema usa composición (`$ref`, `allOf`, `anyOf`, `oneOf` o `if`), los argumentos obligatorios pueden estar definidos fuera de `required`. En ese caso no se comprueba la tercera causa de la tabla.

## Modificar el esquema de una tool registrada

`update_tool_metadata` acepta un `input_schema` nuevo y actualiza con él los argumentos. La clave de cada tool se obtiene con `get_all_tools_metadata()`:

```python
capability.update_tool_metadata(clave, {"input_schema": esquema_nuevo})
```

Modificar `parameters` o `required` por separado produce un `ValueError`, porque el modelo seguiría recibiendo el esquema anterior.

## Límites

- **InstantNeo no valida los argumentos que envía el modelo.** El esquema orienta al modelo, pero no garantiza que lo cumpla. La función debe comprobar los datos de los que dependa.
- **InstantNeo comprueba solo la estructura básica del esquema.** No verifica que cada palabra clave de JSON Schema esté bien escrita.
- **No todos los proveedores admiten JSON Schema completo.** Si un proveedor rechaza el esquema, se recibe su error. InstantNeo no elimina restricciones para evitarlo.
- **Los valores `default` del esquema no se aplican.** Informan al modelo. El valor por defecto efectivo es el de la función.
