from copy import deepcopy
from typing import Any

from httpxgen.generator.errors import GenerationError
from httpxgen.generator.naming import class_name
from httpxgen.generator.operations import resolve_path_item
from httpxgen.generator.schema import (
    EXCLUDED_PROPERTIES,
    is_object,
    schema_dependencies,
)
from httpxgen.openapi import HttpMethod, OpenAPISpec
from httpxgen.references import (
    REFERENCE_KINDS,
    openapi_nodes,
    reference_values,
    rewrite_references,
)


def normalize_inline_schemas(spec: OpenAPISpec) -> OpenAPISpec:
    spec = spec.model_copy(
        update={
            "paths": {
                path: resolve_path_item(item, spec) for path, item in spec.paths.items()
            }
        }
    )
    document = spec.model_dump(by_alias=True, exclude_none=True)
    _inline_media_type_references(document)
    if spec.openapi.startswith("3.0"):
        _strip_oas30_reference_siblings(document)
        _normalize_oas30_keywords(document)
    components = document.setdefault("components", {})
    schemas: dict[str, dict[str, Any]] = components.setdefault("schemas", {})
    if "ApiError" in schemas and "ApiErrorModel" not in schemas:
        schemas["ApiErrorModel"] = schemas.pop("ApiError")
        document = _rewrite_reference(
            document,
            "#/components/schemas/ApiError",
            "#/components/schemas/ApiErrorModel",
        )
        components = document["components"]
        schemas = components["schemas"]
    _collapse_reference_all_of(document)
    _validate_discriminators(schemas)
    _normalize_discriminators(schemas)

    def unique_name(suggested: str, schema: dict[str, Any]) -> str:
        base = class_name(suggested)
        candidate = base
        index = 2
        while candidate in schemas and schemas[candidate] != schema:
            candidate = f"{base}{index}"
            index += 1
        return candidate

    def process(schema: Any, suggested: str, *, lift_root: bool) -> Any:
        if not isinstance(schema, dict):
            return schema
        schema = deepcopy(schema)
        properties = schema.get("properties")
        if isinstance(properties, dict):
            schema["properties"] = {
                name: process(value, f"{suggested}{class_name(name)}", lift_root=True)
                for name, value in properties.items()
            }
        if isinstance(schema.get("items"), dict):
            schema["items"] = process(
                schema["items"], f"{suggested}Item", lift_root=True
            )
        for keyword in ("oneOf", "anyOf"):
            if isinstance(schema.get(keyword), list):
                schema[keyword] = [
                    process(value, f"{suggested}Variant{index}", lift_root=True)
                    for index, value in enumerate(schema[keyword], 1)
                ]
        if isinstance(schema.get("allOf"), list):
            schema["allOf"] = [
                process(value, f"{suggested}Part{index}", lift_root=False)
                for index, value in enumerate(schema["allOf"], 1)
            ]
        if isinstance(schema.get("additionalProperties"), dict):
            schema["additionalProperties"] = process(
                schema["additionalProperties"],
                f"{suggested}AdditionalProperty",
                lift_root=True,
            )
        needs_model = (
            bool(
                schema.get("allOf")
                or schema.get("properties")
                or schema.get("required")
            )
            or schema.get("additionalProperties") is False
            or "minProperties" in schema
            or "maxProperties" in schema
        )
        if lift_root and needs_model and "$ref" not in schema:
            name = unique_name(suggested, schema)
            schemas[name] = schema
            siblings = {
                key: value
                for key, value in schema.items()
                if key
                in {"nullable", "default", "description", "readOnly", "writeOnly"}
            }
            return {"$ref": f"#/components/schemas/{name}", **siblings}
        return schema

    def process_parameter(parameter: dict[str, Any], suggested: str) -> None:
        if "schema" in parameter:
            parameter["schema"] = process(
                parameter["schema"], suggested, lift_root=True
            )
        for media in parameter.get("content", {}).values():
            if "schema" in media:
                media["schema"] = process(media["schema"], suggested, lift_root=True)

    for name in list(schemas):
        schemas[name] = process(schemas[name], name, lift_root=False)

    for component_name, parameter in components.get("parameters", {}).items():
        if "$ref" not in parameter:
            process_parameter(parameter, f"{component_name}Parameter")
    for component_name, request_body in components.get("requestBodies", {}).items():
        if "$ref" not in request_body:
            for media in request_body.get("content", {}).values():
                if "schema" in media:
                    media["schema"] = process(
                        media["schema"], f"{component_name}Body", lift_root=True
                    )
    for component_name, response in components.get("responses", {}).items():
        if "$ref" not in response:
            for media in response.get("content", {}).values():
                if "schema" in media:
                    media["schema"] = process(
                        media["schema"], f"{component_name}Response", lift_root=True
                    )
            for header_name, header in response.get("headers", {}).items():
                if "$ref" not in header and "schema" in header:
                    header["schema"] = process(
                        header["schema"],
                        f"{component_name}{class_name(header_name)}Header",
                        lift_root=True,
                    )
    for component_name, header in components.get("headers", {}).items():
        if "$ref" not in header and "schema" in header:
            header["schema"] = process(
                header["schema"], f"{component_name}Header", lift_root=True
            )

    for path_item in document.get("paths", {}).values():
        for parameter in path_item.get("parameters", []):
            process_parameter(
                parameter, f"{parameter.get('name', 'Parameter')}Parameter"
            )
        for method in HttpMethod:
            operation = path_item.get(method.value)
            if not operation:
                continue
            operation_name = class_name(operation.get("operationId", method.value))
            for parameter in operation.get("parameters", []):
                parameter_name = class_name(parameter.get("name", "Parameter"))
                process_parameter(
                    parameter, f"{operation_name}{parameter_name}Parameter"
                )
            request_body = operation.get("requestBody", {})
            if "$ref" not in request_body:
                for media in request_body.get("content", {}).values():
                    if "schema" in media:
                        media["schema"] = process(
                            media["schema"], f"{operation_name}Body", lift_root=True
                        )
            for status, response in operation.get("responses", {}).items():
                if "$ref" in response:
                    continue
                for media in response.get("content", {}).values():
                    if "schema" in media:
                        media["schema"] = process(
                            media["schema"],
                            f"{operation_name}Response{status}",
                            lift_root=True,
                        )
                for header_name, header in response.get("headers", {}).items():
                    if "$ref" not in header and "schema" in header:
                        header["schema"] = process(
                            header["schema"],
                            f"{operation_name}Response{status}"
                            f"{class_name(header_name)}Header",
                            lift_root=True,
                        )
    _split_directional_schemas(document)
    try:
        _validate_references(document)
        _validate_all_of_kinds(document, schemas)
        _validate_schema_semantics(schemas)
        _validate_all_of_conflicts(schemas)
        return OpenAPISpec.model_validate(document)
    except Exception as error:
        raise GenerationError(f"failed to normalize inline schemas: {error}") from error


def _inline_media_type_references(document: dict[str, Any]) -> None:
    """Replace OpenAPI 3.2 Media Type references with the component they name."""
    prefix = "#/components/mediaTypes/"
    media_types = document.get("components", {}).get("mediaTypes", {})

    def resolve(media: Any, seen: frozenset[str]) -> Any:
        reference = media.get("$ref") if isinstance(media, dict) else None
        if not isinstance(reference, str):
            return media
        if not reference.startswith(prefix):
            raise GenerationError(f"invalid Media Type reference: {reference}")
        if reference in seen:
            raise GenerationError(f"cyclic Media Type reference: {reference}")
        name = reference.removeprefix(prefix).replace("~1", "/").replace("~0", "~")
        if name not in media_types:
            raise GenerationError(f"unresolved reference: {reference}")
        return resolve(deepcopy(media_types[name]), seen | {reference})

    for node, kind in openapi_nodes(document):
        if kind in {"request_body", "response", "parameter"} and isinstance(
            node.get("content"), dict
        ):
            node["content"] = {
                media_type: resolve(media, frozenset())
                for media_type, media in node["content"].items()
            }


def _rewrite_reference(value: Any, old: str, new: str) -> Any:
    return rewrite_references(
        value, lambda reference: new if reference == old else reference
    )


def _mapping_reference(target: str) -> str:
    """Expand a discriminator mapping value, which may be a bare schema name."""
    return target if target.startswith("#/") else f"#/components/schemas/{target}"


def _validate_discriminators(schemas: dict[str, dict[str, Any]]) -> None:
    prefix = "#/components/schemas/"
    for name, schema in schemas.items():
        discriminator = schema.get("discriminator")
        if not isinstance(discriminator, dict):
            continue
        variants = schema.get("oneOf") or schema.get("anyOf")
        if not variants:
            raise GenerationError(
                f"{name}: discriminator requires oneOf or anyOf; discriminated "
                "allOf inheritance is not supported"
            )
        property_name = discriminator.get("propertyName")
        if not isinstance(property_name, str) or not property_name:
            raise GenerationError(f"{name}: discriminator has no propertyName")
        references = set()
        for variant in variants:
            reference = variant.get("$ref") if isinstance(variant, dict) else None
            if not isinstance(reference, str):
                raise GenerationError(
                    f"{name}: every variant of a discriminated union must be a $ref"
                )
            references.add(reference)
        for value, target in discriminator.get("mapping", {}).items():
            if not isinstance(target, str):
                raise GenerationError(
                    f"{name}: discriminator mapping {value!r} is not a string"
                )
            reference = _mapping_reference(target)
            if reference.removeprefix(prefix) not in schemas:
                raise GenerationError(
                    f"{name}: discriminator mapping {value!r} points at unknown "
                    f"schema {target!r}"
                )
            if reference not in references:
                raise GenerationError(
                    f"{name}: discriminator mapping {value!r} points at {target!r}, "
                    "which is not one of the variants"
                )


def _normalize_discriminators(schemas: dict[str, dict[str, Any]]) -> None:
    prefix = "#/components/schemas/"
    for union in list(schemas.values()):
        variants = union.get("oneOf") or union.get("anyOf")
        discriminator = union.get("discriminator", {})
        property_name = discriminator.get("propertyName")
        if not variants or not property_name:
            continue
        mapping = discriminator.get("mapping", {})
        values_by_reference: dict[str, list[str]] = {}
        for value, reference in mapping.items():
            values_by_reference.setdefault(_mapping_reference(reference), []).append(
                value
            )
        for variant in variants:
            reference = variant.get("$ref") if isinstance(variant, dict) else None
            if not isinstance(reference, str) or not reference.startswith(prefix):
                continue
            component_name = (
                reference.removeprefix(prefix).replace("~1", "/").replace("~0", "~")
            )
            component = schemas.get(component_name)
            if component is None:
                continue
            values = values_by_reference.get(reference, [component_name])
            target = component
            if component.get("allOf"):
                inline_parts = [
                    item for item in component["allOf"] if "$ref" not in item
                ]
                if not inline_parts:
                    inline_parts.append({"type": "object", "properties": {}})
                    component["allOf"].append(inline_parts[0])
                target = inline_parts[-1]
            properties = target.setdefault("properties", {})
            field = properties.setdefault(property_name, {"type": "string"})
            declared_values = (
                [field["const"]]
                if "const" in field
                else field.get("enum")
                if "enum" in field
                else None
            )
            if declared_values is None:
                if len(values) == 1:
                    field["const"] = values[0]
                else:
                    field["enum"] = sorted(values)
            else:
                for value in values:
                    if value not in declared_values:
                        raise GenerationError(
                            f"discriminator value {value!r} conflicts with "
                            f"{component_name}.{property_name}"
                        )
            required = target.setdefault("required", [])
            if property_name not in required:
                required.append(property_name)


def _validate_references(document: dict[str, Any]) -> None:
    components = document.get("components", {})
    for reference in reference_values(document):
        prefix = "#/components/"
        if not reference.startswith(prefix):
            raise GenerationError(
                f"only local component references are supported: {reference}"
            )
        section_and_name = reference.removeprefix(prefix).split("/", 1)
        if len(section_and_name) != 2:
            raise GenerationError(f"invalid component reference: {reference}")
        section, encoded_name = section_and_name
        name = encoded_name.replace("~1", "/").replace("~0", "~")
        if name not in components.get(section, {}):
            raise GenerationError(f"unresolved reference: {reference}")


def _normalize_oas30_keywords(value: Any) -> None:
    for schema, kind in openapi_nodes(value):
        if kind != "schema":
            continue
        if "type" not in schema:
            schema.pop("nullable", None)
        for suffix in ("Minimum", "Maximum"):
            keyword = f"exclusive{suffix}"
            if isinstance(schema.get(keyword), bool):
                exclusive = schema.pop(keyword)
                bound = suffix.lower()
                if exclusive and bound in schema:
                    schema[keyword] = schema.pop(bound)


_REFERENCE_SIBLINGS = frozenset(
    {
        "default",
        "deprecated",
        "description",
        "example",
        "nullable",
        "readOnly",
        "title",
        "writeOnly",
    }
)


def _collapse_reference_all_of(value: Any) -> None:
    for schema, kind in openapi_nodes(value):
        if kind != "schema":
            continue
        all_of = schema.get("allOf")
        siblings = {key: item for key, item in schema.items() if key != "allOf"}
        if (
            isinstance(all_of, list)
            and len(all_of) == 1
            and isinstance(all_of[0], dict)
            and set(all_of[0]) == {"$ref"}
            and set(siblings) <= _REFERENCE_SIBLINGS
        ):
            schema.clear()
            schema.update({"$ref": all_of[0]["$ref"], **siblings})


def _strip_oas30_reference_siblings(value: Any) -> None:
    for node, kind in openapi_nodes(value):
        if kind in REFERENCE_KINDS and "$ref" in node:
            reference = node["$ref"]
            node.clear()
            node["$ref"] = reference


def _validate_schema_semantics(schemas: dict[str, dict[str, Any]]) -> None:
    def resolved(schema: dict[str, Any]) -> dict[str, Any]:
        reference = schema.get("$ref")
        if not isinstance(reference, str):
            return schema
        prefix = "#/components/schemas/"
        name = reference.removeprefix(prefix).replace("~1", "/").replace("~0", "~")
        return {
            **schemas[name],
            **{key: item for key, item in schema.items() if key != "$ref"},
        }

    def visit(schema: Any, location: str, seen: frozenset[str] = frozenset()) -> None:
        if not isinstance(schema, dict):
            return
        reference = schema.get("$ref")
        if isinstance(reference, str):
            name = (
                reference.removeprefix("#/components/schemas/")
                .replace("~1", "/")
                .replace("~0", "~")
            )
            if name in seen:
                return
            seen = seen | {name}
        effective = resolved(schema)
        if "default" in effective:
            _validate_default(effective, location)
        properties = effective.get("properties", {})
        if isinstance(properties, dict):
            for name, child in properties.items():
                visit(child, f"{location}.{name}", seen)
        if isinstance(effective.get("items"), dict):
            visit(effective["items"], f"{location}[]", seen)
        for keyword in ("oneOf", "anyOf", "allOf"):
            for index, child in enumerate(effective.get(keyword, []), 1):
                visit(child, f"{location}.{keyword}[{index}]", seen)

    for name, schema in schemas.items():
        visit(schema, name)


def _validate_default(schema: dict[str, Any], location: str) -> None:
    default = schema["default"]
    raw_type = schema.get("type")
    if default is None and (
        schema.get("nullable") is True
        or raw_type == "null"
        or (isinstance(raw_type, list) and "null" in raw_type)
    ):
        return
    if "const" in schema and default != schema["const"]:
        raise GenerationError(f"{location}: default does not match const")
    if "enum" in schema and default not in schema["enum"]:
        raise GenerationError(f"{location}: default is not an enum value")
    allowed = set(raw_type) if isinstance(raw_type, list) else {raw_type}
    checks = {
        "string": lambda item: isinstance(item, str),
        "integer": lambda item: isinstance(item, int) and not isinstance(item, bool),
        "number": lambda item: (
            isinstance(item, (int, float)) and not isinstance(item, bool)
        ),
        "boolean": lambda item: isinstance(item, bool),
        "array": lambda item: isinstance(item, list),
        "object": lambda item: isinstance(item, dict),
        "null": lambda item: item is None,
    }
    typed = {item for item in allowed if item in checks}
    if typed and not any(checks[item](default) for item in typed):
        raise GenerationError(f"{location}: default does not match schema type")


def _validate_all_of_kinds(
    document: dict[str, Any], schemas: dict[str, dict[str, Any]]
) -> None:
    scalar_keywords = {
        "minimum",
        "maximum",
        "exclusiveMinimum",
        "exclusiveMaximum",
        "multipleOf",
        "minLength",
        "maxLength",
        "pattern",
        "items",
        "minItems",
        "maxItems",
        "oneOf",
        "anyOf",
        "enum",
        "const",
    }

    def object_part(schema: dict[str, Any], seen: frozenset[str]) -> bool:
        if scalar_keywords.intersection(schema) or schema.get("nullable") is True:
            raise GenerationError(
                "allOf supports only object inheritance; "
                "nonobject composition is unsupported"
            )
        raw_type = schema.get("type")
        if raw_type is not None and raw_type != "object":
            raise GenerationError(
                "allOf supports only object inheritance; "
                f"base type {raw_type!r} is unsupported"
            )
        object_shape = is_object(schema)
        if reference := schema.get("$ref"):
            name = reference.rsplit("/", 1)[-1].replace("~1", "/").replace("~0", "~")
            if name in seen:
                raise GenerationError("cyclic allOf inheritance is unsupported")
            object_shape |= object_part(schemas[name], seen | {name})
        for part in schema.get("allOf", []):
            object_shape |= object_part(part, seen)
        return object_shape

    for schema, kind in openapi_nodes(document):
        if (
            kind == "schema"
            and schema.get("allOf")
            and not object_part(schema, frozenset())
        ):
            raise GenerationError(
                "allOf supports only object inheritance; no object base was declared"
            )


def _validate_all_of_conflicts(schemas: dict[str, dict[str, Any]]) -> None:
    prefix = "#/components/schemas/"

    def properties(schema: dict[str, Any], seen: set[str]) -> dict[str, dict[str, Any]]:
        result = dict(schema.get("properties", {}))
        for item in schema.get("allOf", []):
            reference = item.get("$ref")
            if isinstance(reference, str) and reference.startswith(prefix):
                name = (
                    reference.removeprefix(prefix).replace("~1", "/").replace("~0", "~")
                )
                if name not in seen:
                    result.update(properties(schemas[name], {*seen, name}))
            elif isinstance(item, dict):
                result.update(properties(item, seen))
        return result

    for name, schema in schemas.items():
        sources: dict[str, tuple[dict[str, Any], str]] = {}
        parts = [schema, *schema.get("allOf", [])]
        for index, part in enumerate(parts):
            reference = part.get("$ref") if isinstance(part, dict) else None
            if isinstance(reference, str) and reference.startswith(prefix):
                target = (
                    reference.removeprefix(prefix).replace("~1", "/").replace("~0", "~")
                )
                part_properties = properties(schemas[target], {target})
                source = target
            elif isinstance(part, dict):
                part_properties = part.get("properties", {})
                source = f"inline part {index}"
            else:
                continue
            for property_name, property_schema in part_properties.items():
                semantic_schema = _semantic_schema(property_schema)
                previous = sources.get(property_name)
                if previous is not None and previous[0] != semantic_schema:
                    previous_type = _schema_type_signature(previous[0])
                    current_type = _schema_type_signature(semantic_schema)
                    raise GenerationError(
                        f"{name}: allOf property {property_name!r} conflicts between "
                        f"{previous[1]} ({previous_type}) and {source} "
                        f"({current_type})"
                    )
                sources[property_name] = semantic_schema, source


def _semantic_schema(schema: dict[str, Any]) -> dict[str, Any]:
    annotations = {
        "deprecated",
        "description",
        "example",
        "examples",
        "externalDocs",
        "title",
        "xml",
    }
    return {
        key: (
            _semantic_schema(value)
            if isinstance(value, dict)
            else [
                _semantic_schema(item) if isinstance(item, dict) else item
                for item in value
            ]
            if isinstance(value, list)
            else value
        )
        for key, value in schema.items()
        if key not in annotations
    }


def _schema_type_signature(schema: dict[str, Any]) -> str:
    if "$ref" in schema:
        return schema["$ref"]
    if "type" in schema:
        raw = schema["type"]
        return repr(sorted(raw) if isinstance(raw, list) else raw)
    if "oneOf" in schema:
        return "oneOf"
    if "anyOf" in schema:
        return "anyOf"
    return "unknown"


def _split_directional_schemas(document: dict[str, Any]) -> None:
    components = document.get("components", {})
    schemas: dict[str, dict[str, Any]] = components.get("schemas", {})
    originals = deepcopy(schemas)
    prefix = "#/components/schemas/"
    variants: dict[tuple[str, str], str] = {}
    excluded_keywords = {"request": "readOnly", "response": "writeOnly"}
    affected: dict[str, set[str]] = {mode: set() for mode in excluded_keywords}
    dependents: dict[str, set[str]] = {}
    for name, schema in originals.items():
        for dependency in schema_dependencies(schema):
            dependents.setdefault(dependency, set()).add(name)
        for node, kind in openapi_nodes(schema, "schema"):
            if kind == "schema":
                for mode, keyword in excluded_keywords.items():
                    if node.get(keyword) is True:
                        affected[mode].add(name)
    for names in affected.values():
        pending = list(names)
        while pending:
            for name in dependents.get(pending.pop(), ()):
                if name not in names:
                    names.add(name)
                    pending.append(name)

    def reference_name(reference: str) -> str | None:
        if not reference.startswith(prefix):
            return None
        return reference.removeprefix(prefix).replace("~1", "/").replace("~0", "~")

    def variant_name(name: str, mode: str) -> str:
        key = name, mode
        if key in variants:
            return variants[key]
        candidate = f"{name}{'Request' if mode == 'request' else 'Response'}"
        if candidate in schemas:
            raise GenerationError(f"directional schema name collision: {candidate}")
        variants[key] = candidate
        schemas[candidate] = transform(originals[name], mode)
        return candidate

    def directional_reference(reference: str, mode: str) -> str:
        target = reference_name(reference)
        if target is None or target not in affected[mode]:
            return reference
        encoded = variant_name(target, mode).replace("~", "~0").replace("/", "~1")
        return f"{prefix}{encoded}"

    def excluded_property(schema: Any, keyword: str) -> bool:
        seen: set[str] = set()
        while isinstance(schema, dict):
            if schema.get(keyword) is True:
                return True
            reference = schema.get("$ref")
            if not isinstance(reference, str) or reference in seen:
                break
            seen.add(reference)
            schema = originals.get(reference_name(reference))
        return False

    def transform(value: Any, mode: str) -> Any:
        result = deepcopy(value)
        keyword = excluded_keywords[mode]
        for node, kind in openapi_nodes(result, "schema"):
            if kind == "discriminator" and isinstance(
                mapping := node.get("mapping"), dict
            ):
                for key, reference in mapping.items():
                    if isinstance(reference, str):
                        normalized = _mapping_reference(reference)
                        rewritten = directional_reference(normalized, mode)
                        if rewritten != normalized:
                            mapping[key] = rewritten
            if kind != "schema":
                continue
            if isinstance(reference := node.get("$ref"), str):
                node["$ref"] = directional_reference(reference, mode)
            if isinstance(properties := node.get("properties"), dict):
                excluded = [
                    name
                    for name, schema in properties.items()
                    if excluded_property(schema, keyword)
                ]
                if excluded:
                    node[EXCLUDED_PROPERTIES] = excluded
                    for name in excluded:
                        del properties[name]
                    if isinstance(required := node.get("required"), list):
                        node["required"] = [
                            name for name in required if name not in excluded
                        ]
        return result

    def transform_content(container: dict[str, Any], mode: str) -> None:
        for media in container.get("content", {}).values():
            if "schema" in media:
                media["schema"] = transform(media["schema"], mode)

    for request_body in components.get("requestBodies", {}).values():
        if "$ref" not in request_body:
            transform_content(request_body, "request")
    for response in components.get("responses", {}).values():
        if "$ref" not in response:
            transform_content(response, "response")
    for path_item in document.get("paths", {}).values():
        for method in HttpMethod:
            operation = path_item.get(method.value)
            if not operation:
                continue
            request_body = operation.get("requestBody", {})
            if "$ref" not in request_body:
                transform_content(request_body, "request")
            for response in operation.get("responses", {}).values():
                if "$ref" not in response:
                    transform_content(response, "response")
