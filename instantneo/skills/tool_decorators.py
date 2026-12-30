import copy
import functools
import contextvars
import inspect
from typing import List, Dict, Any, Union, Optional, get_type_hints
import docstring_parser

# Con estas claves en la raíz, el esquema puede definir argumentos fuera de
# ``properties`` y ``required``.
_COMPOSITION_KEYS = {"$ref", "$dynamicRef", "allOf", "anyOf", "oneOf", "if"}


def _metadata_from_input_schema(name: str, func: Any, schema: Any) -> Dict[str, Any]:
    """
    Metadata de los argumentos cuando el JSON Schema es su única fuente.

    De la función solo se consulta la firma, para comprobar que pueda recibir lo que
    el esquema describe. Lanza ``ValueError`` si no es así o si el esquema es inválido.
    """
    if not isinstance(schema, dict) or schema.get("type") != "object":
        raise ValueError(f"Tool '{name}': 'input_schema' debe ser un JSON Schema de tipo 'object'.")
    properties = schema.get("properties", {})
    required = schema.get("required", [])
    if not isinstance(properties, dict):
        raise ValueError(f"Tool '{name}': 'properties' debe ser un diccionario en 'input_schema'.")
    if not isinstance(required, list) or not all(isinstance(item, str) for item in required):
        raise ValueError(f"Tool '{name}': 'required' debe ser una lista de nombres en 'input_schema'.")

    accepted, demanded, accepts_any = set(), [], False
    for position, param in enumerate(inspect.signature(func).parameters.values()):
        if param.kind is param.VAR_KEYWORD:
            accepts_any = True
        elif param.kind is param.VAR_POSITIONAL or (position == 0 and param.name in ("self", "cls")):
            continue
        else:
            if param.kind is not param.POSITIONAL_ONLY:
                accepted.add(param.name)
            if param.default is param.empty:
                demanded.append(param.name)

    unknown = [arg for arg in dict.fromkeys([*properties, *required]) if arg not in accepted]
    if unknown and not accepts_any:
        raise ValueError(
            f"Tool '{name}': 'input_schema' define argumentos que la función no recibe: "
            f"{', '.join(unknown)}.")
    missing = [arg for arg in demanded if arg not in required]
    if missing and not _COMPOSITION_KEYS.intersection(schema):
        raise ValueError(
            f"Tool '{name}': la función exige argumentos que 'input_schema' no declara como "
            f"obligatorios: {', '.join(missing)}. Agrégalos a 'required' o dales un valor por "
            f"defecto en la función.")

    return {
        'parameters': {
            arg: {"description": "", "type": "any", **(prop if isinstance(prop, dict) else {})}
            for arg, prop in copy.deepcopy(properties).items()
        },
        'required': list(required),
        'input_schema': copy.deepcopy(schema),
    }


def tool(
    description: Optional[str] = None,
    parameters: Optional[Dict[str, Dict[str, Any]]] = None,
    tags: Optional[List[str]] = None,
    version: Optional[str] = "1.0",
    input_schema: Optional[Dict[str, Any]] = None,
    **additional_metadata
):
    """
    Decorator that adds metadata to the function and captures information about the last call.

    Automatically extracts parameter types and function documentation (description and
    parameters) in Google, NumPy, or reStructuredText format if not specified in the decorator's
    metadata. Values provided manually take precedence.

    ``input_schema`` accepts a complete JSON Schema (``{"type": "object", ...}``) for the
    arguments. It is sent to the model as is, so nested types, ``$defs`` and restrictions
    are kept. It is then the only source for the arguments: nothing is taken from the type
    hints or the docstring, ``parameters`` and ``required`` cannot be given, and a function
    that cannot receive those arguments raises ``ValueError``. The docstring is still used
    for the description of the tool when ``description`` is missing.
    """
    tags = tags or []  # Asigna lista vacía si no se proporcionan tags

    def decorator(func):
        # Obtener el docstring de la función
        func_doc = inspect.getdoc(func) or ""
        parsed_doc = None
        if func_doc:
            try:
                parsed_doc = docstring_parser.parse(func_doc)
            except Exception:
                parsed_doc = None

        # Determinar la descripción final:
        # - Si se proporciona en el decorador, se usa esa.
        # - Si no, se usa la short_description del docstring (si existe).
        # - Si tampoco, se usa el docstring completo o un fallback.
        if description is not None:
            description_final = description
        elif parsed_doc and parsed_doc.short_description:
            description_final = parsed_doc.short_description
        else:
            description_final = func_doc or "No description"

        if input_schema is not None:
            tool_name = additional_metadata.get('name', func.__name__)
            repeated = [key for key, given in (
                ('parameters', parameters is not None),
                ('required', 'required' in additional_metadata),
            ) if given]
            if repeated:
                raise ValueError(
                    f"Tool '{tool_name}': 'input_schema' ya describe los argumentos; "
                    f"no declares también {' ni '.join(repr(key) for key in repeated)}.")
            arguments = _metadata_from_input_schema(tool_name, func, input_schema)
        else:
            # Obtener las anotaciones de los parámetros (excluyendo 'return')
            annotations = get_type_hints(func)
            annotations.pop('return', None)

            # Extraer la firma de la función para determinar los parámetros requeridos
            signature = inspect.signature(func)

            required_params = [
                param_name for param_name, param in signature.parameters.items()
                if param.default == inspect.Parameter.empty  # Sin valor por defecto
            ]

            # Construir la metadata de los parámetros:
            # Si se proporciona metadata explícita, se utiliza; sino, se genera a partir de hints y docstring.
            parameters_final = {}
            for name in signature.parameters:
                if parameters and name in parameters:
                    param_metadata = parameters[name]
                    # Si no es un diccionario, lo convertimos a uno usando el valor como descripción
                    if not isinstance(param_metadata, dict):
                        param_metadata = {"description": str(param_metadata)}
                    else:
                        param_metadata = param_metadata.copy()
                    if "type" not in param_metadata:
                        param_type = annotations.get(name, "")
                        param_metadata["type"] = param_type.__name__ if isinstance(param_type, type) else str(param_type)
                    parameters_final[name] = param_metadata
                else:
                    # Generar metadata básica
                    param_type = annotations.get(name, "")
                    param_type_str = param_type.__name__ if isinstance(param_type, type) else str(param_type)
                    param_description = ""
                    if parsed_doc:
                        for p in parsed_doc.params:
                            if p.arg_name == name:
                                param_description = p.description or ""
                                break
                    parameters_final[name] = {
                        "type": param_type_str,
                        "description": param_description
                    }
            arguments = {'parameters': parameters_final, 'required': required_params}

        # Combinar toda la metadata extraída y la proporcionada manualmente
        metadata = {
            'name': func.__name__,
            'description': description_final,
            **arguments,
            'tags': tags,
            'version': version,
        }
        metadata.update(additional_metadata)

        # Context variable para almacenar la información de la última llamada a la función
        last_call_var = contextvars.ContextVar(f"last_call_{func.__name__}_{id(func)}", default=None)

        # Definir el wrapper, diferenciando funciones asíncronas y sincrónicas
        if inspect.iscoroutinefunction(func):
            @functools.wraps(func)
            async def async_wrapper(*args, **kwargs):
                last_call_var.set({
                    'args': args,
                    'kwargs': kwargs,
                    'result': None,
                    'exception': None
                })
                try:
                    result = await func(*args, **kwargs)
                    info = last_call_var.get()
                    info['result'] = result
                    return result
                except Exception as e:
                    info = last_call_var.get()
                    info['exception'] = e
                    raise
            wrapper = async_wrapper
        else:
            @functools.wraps(func)
            def sync_wrapper(*args, **kwargs):
                last_call_var.set({
                    'args': args,
                    'kwargs': kwargs,
                    'result': None,
                    'exception': None
                })
                try:
                    result = func(*args, **kwargs)
                    info = last_call_var.get()
                    info['result'] = result
                    return result
                except Exception as e:
                    info = last_call_var.get()
                    info['exception'] = e
                    raise
            wrapper = sync_wrapper

        # Métodos auxiliares para acceder a la información de la última llamada
        wrapper.get_last_call = lambda: last_call_var.get()
        wrapper.get_last_result = lambda: last_call_var.get().get('result') if last_call_var.get() else None
        wrapper.get_last_params = lambda: {'args': last_call_var.get().get('args'),
                                            'kwargs': last_call_var.get().get('kwargs')} if last_call_var.get() else None

        # Asignar la metadata procesada a la función (dual name for backward compat)
        wrapper.tool_metadata = metadata
        wrapper.skill_metadata = metadata  # Backward compat alias (same dict object)

        return wrapper
    return decorator

# Backward compatibility alias
skill = tool
