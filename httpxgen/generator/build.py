from collections import Counter
from collections.abc import Sequence
from typing import Literal

from httpxgen.generator.client import Layout, render_client, render_serialization
from httpxgen.generator.errors import GenerationError
from httpxgen.generator.models import (
    discriminator_dependencies,
    exported_model_names,
    render_models,
)
from httpxgen.generator.naming import class_name, identifier
from httpxgen.generator.normalize import normalize_inline_schemas
from httpxgen.generator.operations import (
    read_operations,
    read_security_schemes,
    response_type_names,
)
from httpxgen.generator.package import (
    render_client_package_init,
    render_package_init,
    render_workspace_init,
    validate_import_name,
    validate_package_names,
    validate_workspace_names,
)
from httpxgen.generator.schema import schema_dependencies
from httpxgen.generator.templates import (
    GENERATED_HEADER,
    TemplateName,
    render_template,
)
from httpxgen.openapi import OpenAPISpec
from httpxgen.selection import (
    filter_operations_by_tags,
    paths_with_tags,
    referenced_schema_names,
)

_SHARED = "shared"
type HttpClientBackend = Literal["protocol", "httpx", "httpx2"]
HTTP_CLIENT_BACKENDS = ("protocol", "httpx", "httpx2")


def generate_client(
    spec: OpenAPISpec,
    package_name: str,
    *,
    client_name: str | None = None,
    http_client: HttpClientBackend = "protocol",
) -> dict[str, str]:
    """Render a single client package as {relative path: file content}."""
    validate_import_name(package_name)
    _validate_http_client(http_client)
    spec = normalize_inline_schemas(spec)
    schemas = spec.components.schemas
    operations = read_operations(spec)
    client_name = client_name or f"{class_name(package_name.rsplit('.', 1)[-1])}Client"
    validate_package_names(schemas, operations, client_name)
    layout = Layout(
        errors=f"{package_name}.errors",
        serialization=f"{package_name}.serialization",
        models=f"{package_name}.models",
        transport=f"{package_name}.transport",
    )
    return _finish(
        {
            "client.py": render_client(operations, schemas, client_name, layout),
            "models.py": render_models(
                schemas,
                operations,
                transport_module=layout.transport,
                errors_module=layout.errors,
            ),
            "errors.py": render_template(
                TemplateName.ERRORS, transport_module=layout.transport
            ),
            "transport.py": render_template(
                TemplateName.TRANSPORT,
                http_client=http_client,
                errors_module=layout.errors,
            ),
            "serialization.py": render_serialization(read_security_schemes(spec)),
            "__init__.py": render_package_init(schemas, client_name, operations),
        }
    )


def generate_workspace(
    spec: OpenAPISpec,
    tags: Sequence[str],
    package_name: str,
    *,
    schema_tags: Sequence[str] = (),
    http_client: HttpClientBackend = "protocol",
) -> dict[str, str]:
    """Render one client package per tag around a shared support package."""
    validate_import_name(package_name)
    _validate_http_client(http_client)
    tags = tuple(dict.fromkeys(tags))
    tag_packages = _tag_packages(tags)
    spec = normalize_inline_schemas(
        filter_operations_by_tags(spec, tags, schema_tags=schema_tags)
    )
    schemas = spec.components.schemas
    operations_by_tag = {
        tag: read_operations(
            spec.model_copy(update={"paths": paths_with_tags(spec, [tag])})
        )
        for tag in tags
    }
    validate_workspace_names(
        schemas,
        operations_by_tag,
        [client_name for _, client_name in tag_packages.values()],
    )
    for tag, (_, client_name) in tag_packages.items():
        validate_package_names(schemas, operations_by_tag[tag], client_name)

    operations = {
        (operation.method, operation.path): operation
        for tagged in operations_by_tag.values()
        for operation in tagged
    }
    route_counts = Counter(
        (operation.method, operation.path)
        for tagged in operations_by_tag.values()
        for operation in tagged
    )
    shared_responses = tuple(
        operation for route, operation in operations.items() if route_counts[route] > 1
    )
    shared_response_names = {
        name
        for operation in shared_responses
        for name in response_type_names(operation)
    }
    owners = _schema_owners(spec, tags)
    shared_schemas = {
        name: schema for name, schema in schemas.items() if owners[name] is None
    }
    shared_names = (
        frozenset(exported_model_names(shared_schemas)) | shared_response_names
    )
    shared_module = f"{package_name}.{_SHARED}"

    files = {
        f"{_SHARED}/errors.py": render_template(
            TemplateName.ERRORS, transport_module=f"{shared_module}.transport"
        ),
        f"{_SHARED}/transport.py": render_template(
            TemplateName.TRANSPORT,
            http_client=http_client,
            errors_module=f"{shared_module}.errors",
        ),
        f"{_SHARED}/serialization.py": render_serialization(
            read_security_schemes(spec)
        ),
        f"{_SHARED}/models.py": render_models(
            schemas,
            defined=shared_schemas,
            response_operations=shared_responses,
            transport_module=f"{shared_module}.transport",
            errors_module=f"{shared_module}.errors",
        ),
        f"{_SHARED}/__init__.py": render_template(TemplateName.SHARED_INIT),
    }
    clients: list[tuple[str, str]] = []
    exports: dict[str, list[str]] = {}
    for tag, (module, client_name) in tag_packages.items():
        operations = operations_by_tag[tag]
        defined = {name for name, owner in owners.items() if owner == tag}
        layout = Layout(
            errors=shared_module,
            serialization=shared_module,
            models=f"{package_name}.{module}.models",
            transport=shared_module,
            shared_models=f"{shared_module}.models",
            shared_names=shared_names,
        )
        models = sorted(
            [
                *exported_model_names({name: schemas[name] for name in defined}),
                *(
                    name
                    for operation in operations
                    for name in response_type_names(operation)
                ),
            ]
        )
        files[f"{module}/client.py"] = render_client(
            operations, schemas, client_name, layout
        )
        files[f"{module}/models.py"] = render_models(
            schemas,
            operations,
            defined=defined,
            external=[(f"{shared_module}.models", sorted(shared_names))],
            transport_module=layout.transport,
            errors_module=f"{shared_module}.errors",
            support_types=False,
            response_operations=[
                operation
                for operation in operations
                if route_counts[operation.method, operation.path] == 1
            ],
            reexports=shared_response_names.intersection(models),
        )
        files[f"{module}/__init__.py"] = render_client_package_init(client_name, models)
        clients.append((module, client_name))
        exports[module] = [name for name in models if name not in shared_response_names]
    files["__init__.py"] = render_workspace_init(clients, exports, sorted(shared_names))
    return _finish(files)


def _tag_packages(tags: Sequence[str]) -> dict[str, tuple[str, str]]:
    packages: dict[str, tuple[str, str]] = {}
    by_module: dict[str, str] = {}
    by_class: dict[str, str] = {}
    for tag in tags:
        module = identifier(tag)
        name = f"{class_name(module)}Client"
        if not module.isidentifier() or module in {_SHARED, "__init__", "__pycache__"}:
            raise GenerationError(f"tag {tag!r} cannot use workspace path {module!r}")
        if module in by_module:
            raise GenerationError(
                f"tags {by_module[module]!r} and {tag!r} "
                f"share workspace path {module!r}"
            )
        if name in by_class:
            raise GenerationError(
                f"tags {by_class[name]!r} and {tag!r} share client class {name!r}"
            )
        by_module[module] = by_class[name] = tag
        packages[tag] = (module, name)
    return packages


def _schema_owners(spec: OpenAPISpec, tags: Sequence[str]) -> dict[str, str | None]:
    """Map every schema to the single tag using it, or None when it is shared."""
    reachable = {
        tag: referenced_schema_names(spec, paths_with_tags(spec, [tag])) for tag in tags
    }
    counts = Counter(name for names in reachable.values() for name in names)
    owners = {
        name: next(
            (tag for tag in tags if counts[name] == 1 and name in reachable[tag]),
            None,
        )
        for name in spec.components.schemas
    }
    generated = discriminator_dependencies(spec.components.schemas)
    changed = True
    while changed:
        changed = False
        for name, schema in spec.components.schemas.items():
            dependencies = schema_dependencies(schema) | generated.get(name, set())
            for dependency in dependencies:
                if (
                    dependency in owners
                    and owners[dependency] is not None
                    and owners[dependency] != owners[name]
                ):
                    owners[dependency] = None
                    changed = True
    return owners


def _finish(files: dict[str, str]) -> dict[str, str]:
    return {
        relative: f"{GENERATED_HEADER}\n\n{content.rstrip()}\n"
        for relative, content in files.items()
    } | {"py.typed": ""}


def _validate_http_client(http_client: str) -> None:
    if http_client not in HTTP_CLIENT_BACKENDS:
        choices = ", ".join(HTTP_CLIENT_BACKENDS)
        raise GenerationError(
            f"unsupported HTTP client {http_client!r}; choose one of: {choices}"
        )
