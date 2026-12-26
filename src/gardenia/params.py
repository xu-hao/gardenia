"""Generic typed plugin parameters: ``gardenia.plugin.toml`` schemas and their values.

A plugin declares ``[params.<key>]`` tables and a repository sets ``[params.<plugin>]`` values.
``gardenia`` validates types and substitutes ``{{<key>}}`` placeholders without knowing what
any parameter means to the plugin.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import re
import tomllib
from types import MappingProxyType
from typing import Any, Mapping

from gardenia.models import ENTRY_NAME_RE, PLUGIN_MANIFEST_FILENAME, GardeniaError, is_finite_number
from gardenia.snippets import BUILTIN_PLUGIN_MANIFESTS

PARAM_TYPES = ("bool", "int", "float", "str", "list[str]")
CHOICE_TYPES = ("str", "int")
# Keys exclude "." so that ``--param <plugin>.<key>`` stays unambiguous for dotted plugin names.
PARAM_KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")

_MANIFEST_KEYS = frozenset({"params"})
_SPEC_KEYS = frozenset({"type", "required", "default", "choices"})
_PLACEHOLDER_RE = re.compile(r"\{\{([A-Za-z0-9][A-Za-z0-9_-]*)\}\}")


@dataclass(frozen=True)
class ParamSpec:
    """One declared parameter. TOML has no null, so ``default is None`` means "no default"."""

    type: str
    required: bool = False
    default: Any = None
    choices: tuple[Any, ...] | None = None


ParamSchema = Mapping[str, ParamSpec]


def _is_value_of_type(type_name: str, value: Any) -> bool:
    if type_name == "bool":
        return isinstance(value, bool)
    if type_name == "int":
        return isinstance(value, int) and not isinstance(value, bool)
    if type_name == "float":
        return is_finite_number(value)
    if type_name == "str":
        return isinstance(value, str)
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


def _is_supported_value(value: Any) -> bool:
    return any(_is_value_of_type(type_name, value) for type_name in PARAM_TYPES)


def _parse_param_spec(raw: Any, label: str) -> ParamSpec:
    if not isinstance(raw, dict):
        raise GardeniaError(f"{label} must be a table.")
    unknown = sorted(set(raw) - _SPEC_KEYS)
    if unknown:
        raise GardeniaError(
            f"{label} has unknown key(s): {', '.join(unknown)}. Allowed keys: {', '.join(sorted(_SPEC_KEYS))}."
        )
    type_name = raw.get("type")
    if type_name not in PARAM_TYPES:
        raise GardeniaError(f"{label} needs a 'type' of: {', '.join(PARAM_TYPES)}.")
    required = raw.get("required", False)
    if not isinstance(required, bool):
        raise GardeniaError(f"{label} 'required' must be a bool.")

    choices: tuple[Any, ...] | None = None
    if "choices" in raw:
        if type_name not in CHOICE_TYPES:
            raise GardeniaError(f"{label} 'choices' is only supported for types: {', '.join(CHOICE_TYPES)}.")
        values = raw["choices"]
        if (
            not isinstance(values, list)
            or not values
            or not all(_is_value_of_type(type_name, item) for item in values)
        ):
            raise GardeniaError(f"{label} 'choices' must be a non-empty list of {type_name} values.")
        choices = tuple(values)

    default = None
    if "default" in raw:
        if required:
            raise GardeniaError(f"{label} must not set 'default' when 'required' is true.")
        default = raw["default"]
        if not _is_value_of_type(type_name, default):
            raise GardeniaError(f"{label} 'default' must be of type {type_name}.")
        if choices is not None and default not in choices:
            raise GardeniaError(f"{label} 'default' must be one of its 'choices'.")

    return ParamSpec(type=type_name, required=required, default=default, choices=choices)


def parse_plugin_manifest(text: str, source: str) -> dict[str, ParamSpec]:
    """Parse ``gardenia.plugin.toml`` text into a schema (empty when it declares no params)."""

    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise GardeniaError(f"Invalid {source}: {exc}") from exc
    unknown = sorted(set(data) - _MANIFEST_KEYS)
    if unknown:
        raise GardeniaError(f"Invalid {source}: unknown key(s): {', '.join(unknown)}. Allowed keys: params.")
    tables = data.get("params", {})
    if not isinstance(tables, dict):
        raise GardeniaError(f"Invalid {source}: 'params' must be a table.")
    schema: dict[str, ParamSpec] = {}
    for key, raw in tables.items():
        if not PARAM_KEY_RE.fullmatch(key):
            raise GardeniaError(f"Invalid {source}: parameter name {key!r} may only use letters, digits, '_', and '-'.")
        schema[key] = _parse_param_spec(raw, f"Invalid {source}: [params.{key}]")
    return schema


def builtin_param_schema(plugin: str) -> dict[str, ParamSpec]:
    """Return the schema shipped inside ``gardenia`` (empty when the plugin declares no params)."""

    text = BUILTIN_PLUGIN_MANIFESTS.get(plugin)
    if text is None:
        return {}
    return parse_plugin_manifest(text, f"built-in {PLUGIN_MANIFEST_FILENAME} for '{plugin}'")


GARDENIA_PARAM_SCHEMA: ParamSchema = MappingProxyType(builtin_param_schema("gardenia"))


def check_param_names_and_values(params: Any, *, source: str = "Repo profile") -> None:
    """Validate the schema-independent shape of ``[params.<plugin>]`` tables."""

    if not isinstance(params, Mapping):
        raise GardeniaError(f"{source} 'params' must be a table of [params.<plugin>] tables.")
    for plugin, table in params.items():
        if not isinstance(plugin, str) or not ENTRY_NAME_RE.fullmatch(plugin):
            raise GardeniaError(f"{source} [params] has an invalid plugin name: {plugin!r}.")
        if not isinstance(table, Mapping):
            raise GardeniaError(f"{source} [params.{plugin}] must be a table.")
        for key, value in table.items():
            if not isinstance(key, str) or not PARAM_KEY_RE.fullmatch(key):
                raise GardeniaError(
                    f"{source} [params.{plugin}] has an invalid parameter name {key!r}: "
                    "use letters, digits, '_', and '-'."
                )
            if not _is_supported_value(value):
                raise GardeniaError(
                    f"{source} [params.{plugin}] '{key}' must be a bool, int, finite float, str, or list of str."
                )


def unknown_param_error(plugin: str, key: str, schema: ParamSchema) -> str:
    declared = ", ".join(sorted(schema)) or "none"
    return f"Unknown parameter '{plugin}.{key}' (declared parameters for '{plugin}': {declared})."


def param_errors(plugin: str, values: Mapping[str, Any], schema: ParamSchema) -> list[str]:
    """Return every way ``values`` violates ``schema``."""

    errors: list[str] = []
    for key, value in values.items():
        spec = schema.get(key)
        if spec is None:
            errors.append(unknown_param_error(plugin, key, schema))
        elif not _is_value_of_type(spec.type, value):
            errors.append(f"Parameter '{plugin}.{key}' must be of type {spec.type}, got {value!r}.")
        elif spec.choices is not None and value not in spec.choices:
            allowed = ", ".join(repr(choice) for choice in spec.choices)
            errors.append(f"Parameter '{plugin}.{key}' must be one of: {allowed}; got {value!r}.")
    errors.extend(
        f"Missing required parameter '{plugin}.{key}'."
        for key, spec in schema.items()
        if spec.required and key not in values
    )
    return errors


def resolve_params(schema: ParamSchema, values: Mapping[str, Any]) -> dict[str, Any]:
    """Overlay validated explicit ``values`` on the schema's defaults."""

    resolved = {key: spec.default for key, spec in schema.items() if spec.default is not None}
    resolved.update(values)
    return {
        key: float(value) if key in schema and schema[key].type == "float" else value
        for key, value in resolved.items()
    }


def format_param_value(value: Any) -> str:
    """Render one resolved value as ``AGENTS.snippet.md`` placeholder text."""

    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, list):
        return ", ".join(value)
    return str(value)


def substitute_placeholders(body: str, schema: ParamSchema, values: Mapping[str, Any]) -> str:
    """Replace ``{{<key>}}`` for declared keys in one pass; all other text stays verbatim.

    A declared key without a value or default becomes the empty string.
    """

    resolved = resolve_params(schema, values)

    def _replace(match: re.Match[str]) -> str:
        key = match.group(1)
        if key not in schema:
            return match.group(0)
        return format_param_value(resolved[key]) if key in resolved else ""

    return _PLACEHOLDER_RE.sub(_replace, body)


def split_param_arg(raw: str) -> tuple[str, str, str]:
    """Split ``<plugin>.<key>=<value>``; the value may itself contain ``=`` or ``.``."""

    target, separator, value = raw.partition("=")
    plugin, dot, key = target.rpartition(".")
    if not separator or not dot or not ENTRY_NAME_RE.fullmatch(plugin) or not PARAM_KEY_RE.fullmatch(key):
        raise GardeniaError(f"Invalid --param {raw!r}: expected <plugin>.<key>=<value>.")
    return plugin, key, value


_NOT_A_LITERAL = object()


def _toml_literal(text: str) -> Any:
    try:
        data = tomllib.loads(f"value = {text}")
    except tomllib.TOMLDecodeError:
        return _NOT_A_LITERAL
    # A newline in ``text`` could smuggle in further assignments.
    return data["value"] if set(data) == {"value"} else _NOT_A_LITERAL


def parse_param_value(text: str, spec: ParamSpec | None, label: str) -> Any:
    """Parse one ``--param`` value according to its declared type.

    ``str`` parameters take the text verbatim; every other declared type needs a TOML (or
    equivalent JSON) literal. Without a schema (``spec is None``), a supported literal is
    used and anything else stays a string.
    """

    if spec is not None and spec.type == "str":
        return text
    value = _toml_literal(text)
    if spec is None:
        return value if _is_supported_value(value) else text
    if not _is_value_of_type(spec.type, value):
        raise GardeniaError(f"Parameter '{label}' must be of type {spec.type} (as a TOML literal), got {text!r}.")
    return value


def toml_string(value: str) -> str:
    """Serialize a TOML basic string (JSON escaping, minus what TOML rejects)."""

    return json.dumps(value, ensure_ascii=False).replace("\x7f", "\\u007F")


def toml_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str):
        return toml_string(value)
    if isinstance(value, list):
        return f"[{', '.join(toml_string(item) for item in value)}]"
    return repr(value)


def render_params_toml(params: Mapping[str, Mapping[str, Any]]) -> list[str]:
    """Serialize ``[params.<plugin>]`` tables; they must follow every top-level key."""

    lines: list[str] = []
    for plugin in sorted(params):
        name = toml_string(plugin) if "." in plugin else plugin
        lines.extend(["", f"[params.{name}]"])
        lines.extend(f"{key} = {toml_value(value)}" for key, value in sorted(params[plugin].items()))
    return lines
