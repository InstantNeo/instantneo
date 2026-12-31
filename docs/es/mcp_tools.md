# Tools de un servidor MCP: `from_mcp`

[MCP](https://modelcontextprotocol.io) (Model Context Protocol) es un estándar para publicar tools que cualquier agente puede usar. Un **servidor MCP** es un programa que ofrece esas tools: por ejemplo, para leer archivos o consultar GitHub.

`AgentCapabilities.from_mcp` se conecta a un servidor y devuelve una capability con sus tools. Desde ese momento se usa como cualquier otra capability, en un `InstantNeo` o en un `InstantLoop`. El modelo recibe tools comunes y no necesita saber que provienen de MCP.

> **El nombre de la capability forma parte del nombre de sus tools.** Con `name="github"`, la tool `buscar` del servidor se llama `github_buscar` en el agente. Ocurre siempre y se explica en [Nombres de las tools](#nombres-de-las-tools).

## Elegir el caso

| Caso | Quién inicia el servidor | Qué se indica |
| --- | --- | --- |
| 1. Servidor local por stdio | InstantNeo | `command=[...]` |
| 2. Servidor local por HTTP | Tú, antes de conectarte | `"http://localhost:..."` |
| 3. Servidor remoto por HTTP | Quien lo administra | `"https://..."` y, si lo requiere, `token=` |

La documentación de cada servidor indica cuál de estas formas admite.

## Caso 1. Servidor local por stdio

**Cuándo usarlo.** El servidor es un programa que se ejecuta en la misma máquina y solo lo usará tu programa. InstantNeo lo inicia y se comunica con él por su entrada y salida estándar (stdio).

Este ejemplo usa el servidor oficial de archivos. Requiere Node: `npx` descarga y ejecuta el paquete, y `./docs` es la única carpeta a la que tendrá acceso.

```python
import os
from instantneo import AgentCapabilities, InstantNeo

archivos = AgentCapabilities.from_mcp(
    command=["npx", "-y", "@modelcontextprotocol/server-filesystem", "./docs"],
    name="archivos",
    tools=["read_text_file", "list_directory"],  # opcional: solo estas
)
# El agente recibe archivos_read_text_file y archivos_list_directory

agente = InstantNeo(
    provider="openai",
    api_key=os.environ["OPENAI_API_KEY"],
    model="gpt-4.1-mini",
    role_setup=(
        "Respondes preguntas sobre los documentos disponibles. "
        "La carpeta principal es '.'; revisa su contenido antes de leer."
    ),
    tools=archivos,
)
```

El comando se escribe como una lista: el ejecutable y cada argumento por separado.

**Variables de entorno.** El servidor no recibe las variables de tu programa, salvo las básicas, como `PATH` y `HOME`, y las de proxy. Así no accede a tus claves por accidente. Las que necesite se declaran con `env=`:

```python
AgentCapabilities.from_mcp(
    command=["mi-servidor"], name="ventas", env={"VENTAS_API_KEY": clave})
```

**Errores frecuentes**

| Mensaje o situación | Causa y solución |
| --- | --- |
| `No se encontró el comando` | El ejecutable no está instalado o no está en el `PATH`. Instálalo o indica su ruta completa |
| El proceso termina al iniciar | Falta un argumento o una variable. El error incluye lo que escribió el servidor; revisa `env=` |
| Se agota el tiempo en el primer uso | `npx` está descargando el paquete. Aumenta `timeout=` |

**Cierre.** Al cerrar la conexión, InstantNeo también detiene el servidor.

## Caso 2. Servidor local por HTTP

**Cuándo usarlo.** El servidor ya se ejecuta en tu máquina, por ejemplo mientras lo desarrollas, o lo comparten varios programas.

Primero se inicia el servidor, en otra terminal. Este ejemplo usa el SDK oficial de Python (`pip install "mcp>=2"`):

```python
# servidor.py
from mcp.server.mcpserver import MCPServer

servidor = MCPServer("tienda")

@servidor.tool()
def consultar_stock(producto: str) -> int:
    """Devuelve las unidades disponibles de un producto."""
    return {"teclado": 12}.get(producto, 0)

servidor.run(transport="streamable-http", port=8000)
```

Después, tu programa se conecta a su dirección:

```python
from instantneo import AgentCapabilities

tienda = AgentCapabilities.from_mcp("http://localhost:8000/mcp", name="tienda")
print(tienda.get_tool_names())  # ['tienda_consultar_stock']

consultar = tienda.get_tool_by_name("tienda_consultar_stock")
print(consultar(producto="teclado"))  # {'result': 12}
```

**Errores frecuentes**

| Mensaje o situación | Causa y solución |
| --- | --- |
| `No se pudo conectar` | El servidor no está en ejecución o usa otro puerto. Inícialo antes de llamar a `from_mcp` |
| Error 404 | Falta la ruta. Suele ser `/mcp`, pero cada servidor define la suya |

**Cierre.** Solo se cierra la conexión. El servidor continúa en ejecución hasta que tú lo detengas.

## Caso 3. Servidor remoto por HTTP

**Cuándo usarlo.** El servidor lo administra un tercero o tu equipo, en otra máquina.

```python
import os
from instantneo import AgentCapabilities

github = AgentCapabilities.from_mcp(
    "https://api.githubcopilot.com/mcp/",
    name="github",
    token=os.environ["GITHUB_TOKEN"],
)
```

Si el servidor es público, se omite `token=`. Si usa otro tipo de credencial, se indica con `headers={"X-Api-Key": clave}`.

**Errores frecuentes**

| Mensaje o situación | Causa y solución |
| --- | --- |
| `MCPAuthError` | El servidor rechazó el token. Revisa que esté vigente y tenga los permisos necesarios |
| `El token ... viajaría sin cifrar` | La dirección usa `http://`. Con un token se exige `https://`, salvo en la misma máquina |
| `El token está vacío` | La variable de entorno existe, pero no tiene valor |

Todavía no se admite el inicio de sesión con OAuth. Se necesita un token ya emitido.

**Cierre.** Solo se cierra la conexión.

## Usar la capability

```python
agente = InstantNeo(..., tools=[github, archivos, propias])
loop = InstantLoop(agent=agente, history=History(), name="soporte", stop_tool="responder")
```

Todas las tools están disponibles desde el primer turno. También se pueden usar desde Python, sin un agente:

| Para | Se usa |
| --- | --- |
| Ver los nombres de las tools | `github.get_tool_names()` |
| Ver lo que recibirá el modelo | `github.get_schemas()` |
| Llamar una tool y obtener lo mismo que el agente | `github.get_tool_by_name("github_buscar")(argumento=valor)` |
| Llamar una tool y obtener la respuesta MCP completa | `github.call_tool("buscar", {"argumento": valor})` |

La lista de tools se obtiene al conectarse. Si el servidor la modifica después, se necesita crear otra capability.

## Nombres de las tools

Los nombres son únicos dentro de un servidor, pero dos servidores pueden ofrecer una tool con el mismo nombre, como `buscar`. Para distinguirlas, InstantNeo antepone el nombre de la capability al de cada tool:

```python
github = AgentCapabilities.from_mcp(URL_GITHUB, name="github", token=TOKEN)
drive = AgentCapabilities.from_mcp(URL_DRIVE, name="drive", token=OTRO_TOKEN)
# El agente recibe github_buscar y drive_buscar
```

El prefijo se aplica siempre, aunque haya un solo servidor. Así, el nombre de una tool no cambia cuando se agrega otro.

### Qué nombre se usa en cada lugar

| Lugar | Nombre | Ejemplo |
| --- | --- | --- |
| `role_setup`, instrucciones y lo que recibe el modelo | Con prefijo | `github_buscar` |
| `agente.run(..., tools=[...])` | Con prefijo | `github_buscar` |
| `get_tool_names()`, `get_tool_by_name()` e historial de un loop | Con prefijo | `github_buscar` |
| `tools=` de `from_mcp` | Original | `buscar` |
| `call_tool()` | Original | `buscar` |
| Textos escritos por el servidor | Original | `buscar` |

`from_mcp` y `call_tool` se dirigen al servidor, que solo conoce el nombre original.

### Qué se modifica

Solo el nombre. La descripción y el esquema llegan al modelo como los define el servidor. Pueden mencionar el nombre original de otra tool, como «usa `buscar` primero». El nombre original se conserva al final del nuevo, por lo que el modelo suele poder relacionarlos. Si no es suficiente, se puede aclarar en `role_setup`: «Las tools de GitHub empiezan con `github_`».

### Instrucciones del servidor

Un servidor puede ofrecer instrucciones generales sobre cómo usar sus tools. InstantNeo no las agrega al agente: son textos externos que influyen en su comportamiento, y conviene que los revises antes. Se consultan en `github.server_instructions`, que es `None` si el servidor no las ofrece.

Suelen mencionar los nombres originales. Si decides usarlas, indica a qué tools se refieren, antes de crear el agente:

```python
if github.server_instructions:
    github.set_global_instructions(
        "Instrucciones para las tools que empiezan con github_. "
        "El texto las menciona sin ese prefijo.\n\n"
        + github.server_instructions)
```

Esta aclaración es necesaria sobre todo con varias capabilities: InstantNeo reúne sus instrucciones globales en un solo texto y no indica de cuál proviene cada una.

Las instrucciones globales de tus propias capabilities no cambian, porque sus tools no llevan prefijo. Si mencionan una tool MCP, deben usar el nombre con prefijo.

### Elegir el `name`

- Conviene un nombre corto y descriptivo: `github`, `ventas`. Admite hasta 32 caracteres.
- Cada servidor debe tener uno diferente.
- Cambiarlo también cambia el nombre de las tools. Se debe actualizar todo texto o código que las mencione.

Los proveedores de modelos solo aceptan letras sin tilde, números, `_` y `-`, con un máximo de 64 caracteres. InstantNeo reemplaza los demás por `_`: con `name="Mi tienda"`, la tool `admin.listar` pasa a ser `Mi_tienda_admin_listar`.

### Nombres repetidos

Si una tool MCP comparte nombre con otra, de un servidor o propia, crear el agente produce un `ValueError`. El error evita que una acción se ejecute en el servidor equivocado. Ocurre cuando dos servidores tienen el mismo `name` y una tool en común, o cuando una tool propia ya se llama `github_buscar`. Se resuelve con un `name` diferente.

## Resultados y errores

| Qué ocurre | Qué recibe el agente |
| --- | --- |
| La tool devuelve texto | El texto |
| La tool devuelve datos estructurados | Los datos, como objetos de Python |
| La tool devuelve imágenes, audio u otros binarios | Un aviso con el tipo y el tamaño, sin el contenido. Tu código lo obtiene con `call_tool` |
| La tool falla o el servidor no responde | `{"error": "..."}`. El agente puede corregir la llamada y continuar |
| El servidor rechaza las credenciales | Nada: se lanza `MCPAuthError`, porque el agente no puede resolverlo |

InstantNeo no repite una llamada que pudo haberse ejecutado. Si la conexión se interrumpe después de enviarla, el error indica que no se sabe si la acción se completó.

Los errores de conexión están en `instantneo.mcp`. Todos derivan de `MCPError`:

```python
from instantneo.mcp import MCPError

try:
    tienda = AgentCapabilities.from_mcp("http://localhost:8000/mcp", name="tienda")
except MCPError as error:
    print("No se pudo usar el servidor:", error)
```

## Apertura y cierre de la conexión

InstantNeo abre, reutiliza y cierra la conexión. En un programa que se ejecuta y termina, no se necesita hacer nada.

| Situación | Caso 1: `command` | Casos 2 y 3: dirección |
| --- | --- | --- |
| Se ejecuta `from_mcp` | Inicia el servidor y se conecta | Se conecta |
| Termina el programa | Cierra la conexión y detiene el servidor | Cierra la conexión |
| Ya no se usan la capability ni sus agentes | Igual que al terminar, cuando Python libera los objetos | Igual que al terminar, cuando Python libera los objetos |
| `close()` o fin del bloque `with` | Igual que al terminar, de inmediato | Igual que al terminar, de inmediato |
| El servidor se detiene por un fallo | La llamada devuelve un error. La siguiente lo inicia otra vez | Las llamadas devuelven un error hasta que vuelva a estar disponible |

Conviene cerrarla de forma explícita en un programa que permanece en ejecución y crea capabilities con frecuencia, como una aplicación web:

```python
with AgentCapabilities.from_mcp(command=[...], name="archivos") as archivos:
    agente = InstantNeo(..., tools=archivos)
    respuesta = agente.run("...")
```

Si varios agentes usan la misma capability, comparten la conexión. Al cerrarla, sus tools devuelven un error en todos ellos. Para reconectarse se crea otra con `from_mcp`.

## Seguridad

- Un servidor MCP ejecuta acciones reales. Conéctate solo a servidores en los que confíes y limita las tools con `tools=`.
- Los textos de un servidor llegan al modelo: descripciones, resultados y errores. Un servidor malicioso podría usarlos para influir en el agente.
- Las instrucciones que sugiere el servidor no se agregan al agente. Revísalas antes de incluirlas, como se explica en [Instrucciones del servidor](#instrucciones-del-servidor).

## Referencia de argumentos

| Argumento | Descripción | Casos |
| --- | --- | --- |
| `url` | Dirección del servidor. Es el primer argumento | 2 y 3 |
| `command` | Ejecutable y argumentos, como lista | 1 |
| `name` | Nombre de la capability y prefijo de sus tools. Obligatorio | Todos |
| `tools` | Nombres originales de las tools a incluir. Por defecto, todas | Todos |
| `description` | Descripción de la capability | Todos |
| `timeout` | Segundos máximos de espera por respuesta. Por defecto, 60 | Todos |
| `token` | Token de acceso (Bearer) | 2 y 3 |
| `headers` | Headers HTTP adicionales | 2 y 3 |
| `env` | Variables de entorno para el servidor | 1 |
| `cwd` | Carpeta de trabajo del servidor | 1 |

## Versiones y límites

La versión del protocolo se detecta automáticamente. Se admiten 2026-07-28, 2025-11-25, 2025-06-18 y 2025-03-26. Un servidor que solo ofrece la 2024-11-05, o el transporte HTTP+SSE de esa versión, produce un error que lo indica.

Todavía no se admite:

- el inicio de sesión con OAuth;
- los recursos y los prompts de un servidor;
- las tools que solicitan datos al usuario durante la llamada: devuelven un error;
- el uso de un servidor desde un shelf.
