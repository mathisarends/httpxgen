import ast
from collections.abc import Collection, Mapping, Sequence, Set
from dataclasses import dataclass
from typing import Any

from httpxgen.generator.errors import GenerationError
from httpxgen.generator.naming import (
    class_name,
    enum_member,
    field_identifier,
    optional_annotation,
    string_literal,
    used_names,
)
from httpxgen.generator.operations import (
    NO_DEFAULT,
    Operation,
    Parameter,
    Response,
    query_model_name,
    query_parameters,
    stream_result_name,
)
from httpxgen.generator.schema import (
    EXCLUDED_PROPERTIES,
    is_object,
    object_additional_properties,
    ordered_schemas,
    recursive_schema_names,
    schema_type,
    split_all_of,
)
from httpxgen.generator.templates import TemplateName, render_template

_MISSING = object()

_BYTE_VALUE = """
def _decode_byte(value: Any) -> Any:
    if isinstance(value, str):
        return b64decode(value, validate=True)
    return value


def _encode_byte(value: bytes) -> str:
    return b64encode(value).decode("ascii")


ByteValue = Annotated[
    bytes,
    BeforeValidator(_decode_byte),
    PlainSerializer(_encode_byte, return_type=str, when_used="json"),
    Field(json_schema_extra={"format": "byte"}),
]
""".strip()


@dataclass(frozen=True)
class _DiscriminatorEnum:
    name: str
    values: tuple[str, ...]


def render_models(
    schemas: Mapping[str, Any],
    operations: Sequence[Operation] = (),
    *,
    defined: Collection[str] | None = None,
    external: Sequence[tuple[str, Sequence[str]]] = (),
    transport_module: str = "transport",
    errors_module: str = "errors",
    support_types: bool = True,
    response_operations: Sequence[Operation] | None = None,
    reexports: Collection[str] = (),
) -> str:
    """Render the models of `defined`, resolving references against `schemas`."""
    defined = set(schemas) if defined is None else set(defined)
    if response_operations is None:
        response_operations = operations
    query_names = [
        query_model_name(operation)
        for operation in operations
        if query_parameters(operation)
    ]
    component_names = [class_name(name) for name in schemas]
    conflicts = sorted(set(query_names).intersection(component_names))
    if conflicts:
        raise GenerationError(
            "generated query model names conflict with components: "
            + ", ".join(conflicts)
        )
    discriminator_enums_by_field, enums_by_union = _discriminator_enums(schemas)
    recursive = recursive_schema_names(schemas)
    forward_names = {class_name(name) for name in defined}

    def component(name: str) -> str:
        block = _render_component(
            name, schemas[name], discriminator_enums_by_field, schemas, forward_names
        )
        forward_names.discard(class_name(name))
        if name in recursive and block.startswith(f"{class_name(name)} = "):
            cursor = name
            seen = set()
            while cursor not in seen and "$ref" in schemas.get(cursor, {}):
                seen.add(cursor)
                cursor = schemas[cursor]["$ref"].rsplit("/", 1)[-1]
                cursor = cursor.replace("~1", "/").replace("~0", "~")
            if cursor in seen:
                raise GenerationError(
                    f"{name}: recursive reference-only aliases have no finite values"
                )
            if schemas[name].get("oneOf") and not schemas[name].get("discriminator"):
                raise GenerationError(
                    f"{name}: recursive oneOf aliases are unsupported; "
                    "use an object model or anyOf"
                )
            block = f"type {block}"
        return block

    blocks = [
        *(
            _render_discriminator_enum(enum)
            for union, enum in enums_by_union.items()
            if union in defined
        ),
        *(component(name) for name in ordered_schemas(schemas) if name in defined),
        *(
            _render_query_model(operation)
            for operation in operations
            if query_parameters(operation)
        ),
        *(
            _render_response_model(response)
            for operation in response_operations
            for response in operation.responses
            if response.result_annotation is not None
        ),
        *(
            _render_api_error(response)
            for operation in response_operations
            for response in operation.responses
            if response.error_annotation is not None
        ),
    ]
    body = "\n\n\n".join(block for block in blocks if block)
    if not body:
        body = "# This API does not define component schemas."
    operation_annotations = " ".join(
        [
            *(parameter.annotation for op in operations for parameter in op.parameters),
            *(op.body_annotation or "" for op in operations),
            *(response.annotation for op in operations for response in op.responses),
        ]
    )
    if "_one_of(" in body or "_one_of(" in operation_annotations:
        body = f"{_ONE_OF_VALIDATOR}\n\n\n{body}"
    if "ByteValue" in body or "ByteValue" in operation_annotations:
        body = f"{_BYTE_VALUE}\n\n\n{body}"
    imports = _render_model_imports(
        body, external, transport_module, errors_module, support_types, reexports
    )
    return render_template(
        TemplateName.MODELS, imports=imports, body=body, support_types=support_types
    )


def exported_model_names(schemas: Mapping[str, Any]) -> list[str]:
    return [name for name, _ in exported_model_sources(schemas)]


def discriminator_dependencies(schemas: Mapping[str, Any]) -> dict[str, set[str]]:
    fields, unions = _discriminator_enums(schemas)
    enum_sources = {enum.name: union for union, enum in unions.items()}
    dependencies: dict[str, set[str]] = {}
    for (component, _), enum in fields.items():
        dependencies.setdefault(component, set()).add(enum_sources[enum.name])
    return dependencies


def exported_model_sources(schemas: Mapping[str, Any]) -> list[tuple[str, str]]:
    """Pair every exported model name with the schema construct that defines it."""
    discriminators: dict[str, str] = {}
    for union, enum in _discriminator_enums(schemas)[1].items():
        discriminators.setdefault(enum.name, f"discriminator enum of {union}")
    return [
        *discriminators.items(),
        *(
            (class_name(name), f"component schema {name}")
            for name in ordered_schemas(schemas)
        ),
    ]


def _render_query_model(operation: Operation) -> str:
    fields = "\n".join(
        f"    {_render_query_field(parameter)}"
        for parameter in query_parameters(operation)
    )
    return f"class {query_model_name(operation)}(BaseModel):\n{fields}"


def _render_response_model(response: Response) -> str:
    fields = [
        "    __httpxgen_response_body__: ClassVar[bool] = True",
        f"    body: {response.annotation}",
    ]
    fields.extend(
        f"    {header.name}: {header.annotation}"
        if header.required
        else f"    {header.name}: {optional_annotation(header.annotation)} = None"
        for header in response.headers
    )
    block = f"class {response.result_annotation}(BaseModel):\n" + "\n".join(fields)
    if name := stream_result_name(response):
        stream_fields = [fields[0], "    body: BinaryStream", *fields[2:]]
        block += (
            f"\n\n\nclass {name}(BaseModel):\n"
            "    model_config = ConfigDict(arbitrary_types_allowed=True)\n"
            + "\n".join(stream_fields)
        )
    return block


def _render_api_error(response: Response) -> str:
    detail = response.result_annotation or response.annotation
    exact = isinstance(response.status, int)
    status_type = f"Literal[{response.status}]" if exact else "int"
    lines = [f"class {response.error_annotation}(ApiError):"]
    if exact:
        lines.append(f"    status_code: {status_type}")
    lines.extend(
        [
            f"    detail: {detail}",
            "",
            "    def __init__(",
            "        self,",
            f"        status_code: {status_type},",
            "        raw_body: str,",
            f"        detail: {detail},",
            "        response: HttpResponse | None = None,",
            "    ) -> None:",
            "        super().__init__(status_code, raw_body, detail, response)",
            "",
            "    @property",
            f"    def parsed_body(self) -> {detail}:",
            "        return self.detail",
        ]
    )
    return "\n".join(lines)


def _render_query_field(parameter: Parameter) -> str:
    has_default = not parameter.required and parameter.default is not NO_DEFAULT
    default_source = (
        parameter.default_source or repr(parameter.default)
        if has_default
        else None
        if parameter.required
        else "None"
    )
    arguments = [f"{name}={value!r}" for name, value in parameter.constraints]
    if parameter.name != parameter.wire_name:
        arguments.append(f"serialization_alias={string_literal(parameter.wire_name)}")
    if not arguments:
        suffix = "" if default_source is None else f" = {default_source}"
        return f"{parameter.name}: {parameter.annotation}{suffix}"
    if default_source is not None:
        arguments.insert(0, default_source)
    return f"{parameter.name}: {parameter.annotation} = Field({', '.join(arguments)})"


def _render_model_imports(
    body: str,
    external: Sequence[tuple[str, Sequence[str]]] = (),
    transport_module: str = "transport",
    errors_module: str = "errors",
    support_types: bool = True,
    reexports: Collection[str] = (),
) -> str:
    lines: list[str] = []
    if "b64decode(" in body:
        lines.append("from base64 import b64decode, b64encode")
    if "json." in body:
        lines.append("import json")
    if "_Mapping" in body:
        lines.append("from collections.abc import Mapping as _Mapping")
    datetime_names = used_names(body, ("_date", "_datetime"))
    typing_names = used_names(body, ("Annotated", "Any", "ClassVar", "Literal", "Self"))
    pydantic_names = used_names(
        body,
        (
            "BaseModel",
            "BeforeValidator",
            "ConfigDict",
            "Field",
            "PlainSerializer",
            "TypeAdapter",
            "ValidationError",
            "model_validator",
        ),
    )
    if datetime_names:
        names = ", ".join(f"{name[1:]} as {name}" for name in datetime_names)
        lines.append(f"from datetime import {names}")
    if support_types or "StrEnum" in body:
        lines.append("from enum import StrEnum")
    if typing_names:
        lines.extend(_render_import("from typing import", typing_names))
    if "UUID" in body:
        lines.append("from uuid import UUID")
    if pydantic_names:
        if lines:
            lines.append("")
        lines.extend(_render_import("from pydantic import", pydantic_names))
    for module, names in sorted(external):
        used = [
            *used_names(body, tuple(name for name in names if name not in reexports)),
            *(f"{name} as {name}" for name in names if name in reexports),
        ]
        if used:
            lines.extend(["", *_render_import(f"from {module} import", used)])
    transport_names = ["HttpResponse as HttpResponse"] if support_types else []
    if "(ApiError):" in body:
        lines.extend(["", f"from {errors_module} import ApiError"])
        if not support_types:
            transport_names.append("HttpResponse")
    if "BinaryStream" in body:
        transport_names.append("BinaryStream")
    if transport_names:
        if lines:
            lines.append("")
        lines.extend(_render_import(f"from {transport_module} import", transport_names))
    return "\n".join(lines)


def _render_import(prefix: str, names: Sequence[str]) -> list[str]:
    source = f"{prefix} {', '.join(names)}"
    if len(source) <= 88:
        return [source]
    return [f"{prefix} (", *(f"    {name}," for name in names), ")"]


def _discriminator_enums(
    schemas: Mapping[str, Any],
) -> tuple[dict[tuple[str, str], _DiscriminatorEnum], dict[str, _DiscriminatorEnum]]:
    result: dict[tuple[str, str], _DiscriminatorEnum] = {}
    by_union: dict[str, _DiscriminatorEnum] = {}
    for union_name, union_schema in sorted(schemas.items()):
        variants = union_schema.get("oneOf") or union_schema.get("anyOf")
        property_name = union_schema.get("discriminator", {}).get("propertyName")
        if not variants or not property_name:
            continue

        enum = _DiscriminatorEnum(
            name=f"{class_name(union_name)}{class_name(property_name)}",
            values=tuple(
                dict.fromkeys(
                    value
                    for variant in variants
                    for value in _discriminator_values(schemas, variant, property_name)
                )
            ),
        )
        if not enum.values:
            continue
        by_union[union_name] = enum
        for variant in variants:
            reference = variant.get("$ref")
            if not isinstance(reference, str):
                continue
            component_name = reference.rsplit("/", 1)[-1]
            if _discriminator_values(schemas, variant, property_name):
                result.setdefault((component_name, property_name), enum)
    return result, by_union


def _discriminator_values(
    schemas: Mapping[str, Any], variant: Mapping[str, Any], property_name: str
) -> tuple[str, ...]:
    reference = variant.get("$ref")
    if not isinstance(reference, str):
        return ()
    component = schemas.get(reference.rsplit("/", 1)[-1], {})
    _, own_schema = split_all_of(component)
    field_schema = own_schema.get("properties", {}).get(property_name, {})
    values = (
        [field_schema["const"]]
        if "const" in field_schema
        else field_schema.get("enum", [])
    )
    return tuple(value for value in values if isinstance(value, str))


def _render_discriminator_enum(enum: _DiscriminatorEnum) -> str:
    names = [enum_member(value) for value in enum.values]
    if len(names) != len(set(names)):
        raise GenerationError(f"{enum.name}: discriminator values collide in Python")
    members = "\n".join(
        f"    {enum_member(value)} = {string_literal(value)}" for value in enum.values
    )
    return render_template(TemplateName.ENUM, name=enum.name, members=members).rstrip(
        "\n"
    )


def _discriminator_annotation(
    schema: Mapping[str, Any], enum: _DiscriminatorEnum
) -> str:
    values = [schema["const"]] if "const" in schema else schema.get("enum", [])
    member_names = [f"{enum.name}.{enum_member(value)}" for value in values]
    members = ", ".join(member_names)
    if len(member_names) == 1:
        return f"Literal[{members}]"
    if len(f"        {members}") <= 88:
        return f"Literal[\n        {members}\n    ]"
    rendered_members = "\n".join(f"        {member}," for member in member_names)
    return f"Literal[\n{rendered_members}\n    ]"


def _default_source(
    value: Any,
    enum: _DiscriminatorEnum | None,
    schema: Mapping[str, Any],
    schemas: Mapping[str, Any],
) -> str:
    if enum is not None and isinstance(value, str) and value in enum.values:
        return f"{enum.name}.{enum_member(value)}"
    referenced = _referenced_enum_member(value, schema, schemas)
    if referenced is not None:
        return referenced
    if isinstance(value, str):
        return string_literal(value)
    return repr(value)


def _referenced_enum_member(
    value: Any, schema: Mapping[str, Any], schemas: Mapping[str, Any]
) -> str | None:
    """Render `value` as a member of the enum component `schema` references."""
    reference = schema.get("$ref")
    if not isinstance(value, str) or not isinstance(reference, str):
        return None
    name = reference.rsplit("/", 1)[-1].replace("~1", "/").replace("~0", "~")
    target = schemas.get(name)
    if (
        not isinstance(target, Mapping)
        or "const" in target
        or value not in target.get("enum", [])
    ):
        return None
    return f"{class_name(name)}.{enum_member(value)}"


def _render_component(
    name: str,
    schema: Mapping[str, Any],
    discriminator_enums_by_field: Mapping[tuple[str, str], _DiscriminatorEnum],
    schemas: Mapping[str, Any],
    forward_names: Set[str],
) -> str:
    component_class_name = class_name(name)
    if "const" in schema:
        return f"{component_class_name} = {schema_type(schema, schemas)}"
    enum = schema.get("enum")
    if enum is not None and all(isinstance(value, str) for value in enum):
        member_names = [enum_member(value) for value in enum]
        if len(member_names) != len(set(member_names)):
            raise GenerationError(f"{name}: enum values collide as Python names")
        members = "\n".join(
            f"    {enum_member(value)} = {string_literal(value)}" for value in enum
        )
        return render_template(
            TemplateName.ENUM,
            name=component_class_name,
            members=members or "    pass",
        ).rstrip("\n")
    if enum is not None:
        return f"{component_class_name} = {schema_type(schema, schemas)}"

    variants = schema.get("oneOf") or schema.get("anyOf")
    if variants:
        union = " | ".join(schema_type(item, schemas) for item in variants)
        discriminator = schema.get("discriminator", {}).get("propertyName")
        if discriminator:
            discriminator = field_identifier(discriminator)
            rendered = (
                f"{component_class_name} = Annotated[{union}, "
                f"Field(discriminator={string_literal(discriminator)})]"
            )
            if len(rendered) <= 88:
                return rendered
            rendered_union = (
                union
                if len(f"    {union},") <= 88
                else union.replace(" | ", "\n    | ")
            )
            return (
                f"{component_class_name} = Annotated[\n"
                f"    {rendered_union},\n"
                f"    Field(discriminator={string_literal(discriminator)}),\n"
                "]"
            )
        if "oneOf" in schema:
            annotation = schema_type(schema, schemas)
            rendered = f"{component_class_name} = {annotation}"
            if len(rendered) <= 88:
                return rendered
            variant_lines = "\n".join(
                f"        {schema_type(item, schemas)}," for item in variants
            )
            rendered_union = (
                union
                if len(f"    {union},") <= 88
                else union.replace(" | ", "\n    | ")
            )
            return (
                f"{component_class_name} = Annotated[\n"
                f"    {rendered_union},\n"
                "    _one_of(\n"
                f"{variant_lines}\n"
                "    ),\n"
                "]"
            )
        return f"{component_class_name} = {union}"

    bases, own_schema = split_all_of(schema)
    if not is_object(own_schema) and not bases:
        return f"{component_class_name} = {schema_type(own_schema, schemas)}"

    base = ", ".join(bases) if bases else "BaseModel"
    properties = own_schema.get("properties", {})
    excluded = set(own_schema.get(EXCLUDED_PROPERTIES, ()))
    required = set(own_schema.get("required", [])) - excluded
    field_names = [field_identifier(item) for item in properties]
    if len(field_names) != len(set(field_names)):
        raise GenerationError(f"{name}: property names collide in Python")
    fields = [
        _render_field(
            field_name=field_identifier(wire_name),
            wire_name=wire_name,
            required=wire_name in required,
            schema=field_schema,
            discriminator_enum=discriminator_enums_by_field.get((name, wire_name)),
            schemas=schemas,
            forward_names=forward_names,
        )
        for wire_name, field_schema in properties.items()
    ]
    try:
        additional = object_additional_properties(schema, schemas)
    except GenerationError as error:
        raise GenerationError(f"{name}: {error}") from error
    if isinstance(additional, Mapping):
        annotation = _forward_annotation(
            f"dict[str, {schema_type(additional, schemas)}]", forward_names
        )
        fields.append(f"__pydantic_extra__: {annotation} = Field(init=False)")
    if excluded:
        excluded |= {field_identifier(key) for key in excluded}
        fields.append(
            '@model_validator(mode="before")\n'
            "    @classmethod\n"
            f"    def _httpxgen_exclude_{component_class_name}(\n"
            "        cls, value: Any\n"
            "    ) -> Any:\n"
            "        if isinstance(value, _Mapping):\n"
            f"            excluded = {tuple(sorted(excluded))!r}\n"
            "            return {key: item for key, item in value.items() "
            "if key not in excluded}\n"
            "        return value"
        )
    required_keys = sorted(required - properties.keys())
    if required_keys or "minProperties" in own_schema or "maxProperties" in own_schema:
        fields.append(
            _render_object_constraints(component_class_name, own_schema, required_keys)
        )
    return render_template(
        TemplateName.MODEL,
        name=component_class_name,
        base=base,
        extra_mode=("forbid" if additional is False else "allow"),
        fields=fields,
    ).rstrip("\n")


def _render_object_constraints(
    name: str, schema: Mapping[str, Any], required: list[str]
) -> str:
    lines = [
        '@model_validator(mode="after")',
        f"    def _httpxgen_object_{name}(self) -> Self:",
        "        present = set(self.model_extra or {})",
        "        present.update(",
        "            field.alias or key",
        "            for key, field in type(self).model_fields.items()",
        "            if key in self.model_fields_set",
        "        )",
    ]
    if required:
        lines.extend(
            [
                f"        missing = set({required!r}) - present",
                "        if missing:",
                '            raise ValueError("missing required keys: " '
                "+ str(sorted(missing)))",
            ]
        )
    for keyword, comparison, label in (
        ("minProperties", "<", "at least"),
        ("maxProperties", ">", "at most"),
    ):
        if keyword in schema:
            bound = schema[keyword]
            if type(bound) is not int or bound < 0:
                raise GenerationError(
                    f"{name}: {keyword} must be a nonnegative integer"
                )
            lines.extend(
                [
                    f"        if len(present) {comparison} {bound}:",
                    "            raise ValueError("
                    f'"expected {label} {bound} object properties")',
                ]
            )
    return "\n".join([*lines, "        return self"])


def _render_field(
    *,
    field_name: str,
    wire_name: str,
    required: bool,
    schema: Mapping[str, Any],
    discriminator_enum: _DiscriminatorEnum | None = None,
    schemas: Mapping[str, Any] | None = None,
    forward_names: Set[str] = frozenset(),
) -> str:
    annotation = (
        _discriminator_annotation(schema, discriminator_enum)
        if discriminator_enum
        else schema_type(schema, schemas, include_constraints=False)
    )
    annotation = _forward_annotation(annotation, forward_names)
    field_args: list[str] = []
    if field_name != wire_name:
        field_args.append(f"alias={string_literal(wire_name)}")
    constraints = {
        "minimum": "ge",
        "maximum": "le",
        "exclusiveMinimum": "gt",
        "exclusiveMaximum": "lt",
        "multipleOf": "multiple_of",
        "minLength": "min_length",
        "maxLength": "max_length",
        "minItems": "min_length",
        "maxItems": "max_length",
        "pattern": "pattern",
    }
    for openapi_name, pydantic_name in constraints.items():
        if openapi_name in schema and not isinstance(schema[openapi_name], bool):
            field_args.append(f"{pydantic_name}={schema[openapi_name]!r}")

    default = schema.get("default", _MISSING)
    if required:
        default_source = None
        if default is not _MISSING:
            field_args.append(f"json_schema_extra={{'default': {default!r}}}")
    elif default is not _MISSING:
        default_source = _default_source(
            default, discriminator_enum, schema, schemas or {}
        )
    else:
        default_source = "None"
    if not field_args:
        suffix = "" if default_source is None else f" = {default_source}"
        rendered = f"{field_name}: {annotation}{suffix}"
        if len(rendered) + 4 <= 88 or default_source is None:
            return rendered
        if annotation.endswith(" | None"):
            optional_base = annotation.removesuffix(" | None")
            if optional_base.startswith("(") and optional_base.endswith(")"):
                optional_base = optional_base[1:-1]
            return (
                f"{field_name}: (\n"
                f"        {optional_base}\n"
                f"    ) | None = {default_source}"
            )
        return f"{field_name}: {annotation} = (\n        {default_source}\n    )"
    field_arguments = (
        field_args if default_source is None else [default_source, *field_args]
    )
    arguments = ", ".join(field_arguments)
    rendered = f"{field_name}: {annotation} = Field({arguments})"
    if len(rendered) + 4 <= 88:
        return rendered
    return f"{field_name}: {annotation} = Field(\n        {arguments}\n    )"


def _forward_annotation(annotation: str, forward_names: Set[str]) -> str:
    if forward_names and any(
        isinstance(node, ast.Name) and node.id in forward_names
        for node in ast.walk(ast.parse(annotation, mode="eval"))
    ):
        return string_literal(annotation)
    return annotation


_ONE_OF_VALIDATOR = """\
def _json_schema_numbers(value: Any) -> Any:
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, list):
        return [_json_schema_numbers(item) for item in value]
    if isinstance(value, dict):
        return {key: _json_schema_numbers(item) for key, item in value.items()}
    return value


def _one_of(*variants: Any) -> BeforeValidator:
    adapters = [TypeAdapter(variant) for variant in variants]

    def validate(value: Any) -> Any:
        json_value = json.loads(TypeAdapter(Any).dump_json(value, by_alias=True))
        payload = json.dumps(_json_schema_numbers(json_value))
        matches = 0
        for adapter in adapters:
            try:
                adapter.validate_json(payload, strict=True)
            except ValidationError:
                continue
            matches += 1
        if matches != 1:
            raise ValueError(f"expected exactly one oneOf variant, matched {matches}")
        return value

    return BeforeValidator(validate)
""".rstrip()
