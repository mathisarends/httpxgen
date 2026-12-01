import asyncio
import importlib
import sys
from typing import Any, cast

import httpx
import pytest

from httpxgen import OpenAPISpec, write_client
from httpxgen.generator import GenerationError, generate_client, generate_workspace


def test_generate_client_produces_a_complete_package(generatable_spec):
    files = generate_client(generatable_spec, "payments")

    assert set(files) == {
        "client.py",
        "serialization.py",
        "models.py",
        "errors.py",
        "transport.py",
        "__init__.py",
        "py.typed",
    }
    assert files["client.py"].startswith("# ")
    assert "class PaymentsClient" in files["client.py"]
    assert "class PaymentMethodType(StrEnum)" in files["models.py"]
    assert "class HttpMethods(StrEnum):" in files["models.py"]
    assert (
        "from payments.transport import HttpResponse as HttpResponse"
        in files["models.py"]
    )
    assert "class HttpResponse(Protocol):" in files["transport.py"]
    assert "method=HttpMethods.POST" in files["client.py"]
    assert files["py.typed"] == ""


@pytest.mark.parametrize("http_client", ["protocol", "httpx", "httpx2"])
@pytest.mark.parametrize("workspace", [False, True])
def test_generated_modules_do_not_use_future_annotations(
    generatable_spec, http_client, workspace
):
    files = (
        generate_workspace(
            generatable_spec, ["payments", "invoices"], "api", http_client=http_client
        )
        if workspace
        else generate_client(generatable_spec, "api", http_client=http_client)
    )

    assert all("from __future__" not in source for source in files.values())


def test_generate_client_keeps_shared_runtime_out_of_the_client_module(
    generatable_spec,
):
    files = generate_client(generatable_spec, "payments")

    assert "class PaymentsClient:" in files["client.py"]
    assert "def serialize_path" not in files["client.py"]
    assert "def apply_security" not in files["client.py"]
    assert "def serialize_path" in files["serialization.py"]
    assert "def apply_security" in files["serialization.py"]
    assert (
        '"bearerAuth": SecurityScheme("bearer", "header", "Authorization"'
        in (files["serialization.py"])
    )


@pytest.mark.parametrize("http_client", ["httpx", "httpx2"])
def test_generate_client_can_bind_a_concrete_http_client(generatable_spec, http_client):
    files = generate_client(
        generatable_spec,
        "payments",
        http_client=http_client,
    )

    assert (
        f"from {http_client} import AsyncClient as AsyncHttpClient"
        in files["transport.py"]
    )
    assert "class AsyncHttpClient(Protocol):" not in files["transport.py"]


def test_generate_client_defaults_to_transport_protocol(generatable_spec):
    transport = generate_client(generatable_spec, "payments")["transport.py"]

    assert "class AsyncHttpClient(Protocol):" in transport
    assert "from httpx import AsyncClient" not in transport
    assert "from httpx2 import AsyncClient" not in transport


def test_generate_workspace_binds_http_client_in_shared_transport(generatable_spec):
    files = generate_workspace(
        generatable_spec,
        ["payments", "invoices"],
        "api",
        http_client="httpx2",
    )

    assert (
        "from httpx2 import AsyncClient as AsyncHttpClient"
        in files["shared/transport.py"]
    )


def test_generate_client_rejects_unknown_http_client(generatable_spec):
    with pytest.raises(GenerationError, match="unsupported HTTP client"):
        generate_client(
            generatable_spec,
            "payments",
            http_client=cast(Any, "requests"),
        )


def test_generate_client_rejects_non_json_request_bodies():
    spec = OpenAPISpec.model_validate(
        {
            "openapi": "3.1.0",
            "paths": {
                "/avatars": {
                    "put": {
                        "operationId": "uploadAvatar",
                        "requestBody": {
                            "required": True,
                            "content": {"image/png": {"schema": {"type": "string"}}},
                        },
                        "responses": {"204": {}},
                    }
                }
            },
        }
    )

    with pytest.raises(GenerationError, match="unsupported request body media type"):
        generate_client(spec, "avatars")


def test_generate_client_renames_an_api_error_schema(reference_spec):
    files = generate_client(reference_spec, "payments")

    assert "class ApiErrorModel(BaseModel):" in files["models.py"]
    assert "ApiErrorModel.model_validate" in files["client.py"]


def test_generate_client_supports_recursive_and_mapped_discriminator_models(tmp_path):
    spec = OpenAPISpec.model_validate(
        {
            "openapi": "3.1.0",
            "paths": {},
            "components": {
                "schemas": {
                    "Node": {
                        "type": "object",
                        "properties": {
                            "children": {
                                "type": "array",
                                "items": {"$ref": "#/components/schemas/Node"},
                            }
                        },
                    },
                    "Cat": {
                        "type": "object",
                        "properties": {"name": {"type": "string"}},
                    },
                    "Pet": {
                        "oneOf": [{"$ref": "#/components/schemas/Cat"}],
                        "discriminator": {
                            "propertyName": "kind",
                            "mapping": {"feline": "#/components/schemas/Cat"},
                        },
                    },
                }
            },
        }
    )

    write_client(
        spec=spec, package_dir=tmp_path / "recursive", package_name="recursive"
    )
    source = (tmp_path / "recursive" / "models.py").read_text()

    assert 'children: "list[Node]" = None' in source
    assert "kind: Literal[PetKind.FELINE]" in source
    sys.path.insert(0, str(tmp_path))
    try:
        package = importlib.import_module("recursive")
        node = package.Node.model_validate({"children": [{"children": []}]})
        assert node.children[0].children == []
        cat = package.Cat.model_validate({"kind": "feline", "name": "Minka"})
        assert cat.kind == "feline"
    finally:
        sys.path.remove(str(tmp_path))
        for module_name in [
            name
            for name in sys.modules
            if name == "recursive" or name.startswith("recursive.")
        ]:
            del sys.modules[module_name]


def test_generated_one_of_requires_exactly_one_matching_variant(tmp_path):
    spec = OpenAPISpec.model_validate(
        {
            "openapi": "3.1.0",
            "paths": {},
            "components": {
                "schemas": {
                    "ByName": {
                        "type": "object",
                        "required": ["name"],
                        "properties": {"name": {"type": "string"}},
                    },
                    "ById": {
                        "type": "object",
                        "required": ["id"],
                        "properties": {"id": {"type": "integer"}},
                    },
                    "Lookup": {
                        "oneOf": [
                            {"$ref": "#/components/schemas/ByName"},
                            {"$ref": "#/components/schemas/ById"},
                        ]
                    },
                }
            },
        }
    )

    write_client(spec=spec, package_dir=tmp_path / "lookup", package_name="lookup")

    sys.path.insert(0, str(tmp_path))
    try:
        package = importlib.import_module("lookup")
        from pydantic import TypeAdapter, ValidationError

        adapter = TypeAdapter(package.Lookup)
        assert adapter.validate_python({"name": "Ada"}).name == "Ada"
        with pytest.raises(ValidationError, match="matched 2"):
            adapter.validate_python({"name": "Ada", "id": 1})
        with pytest.raises(ValidationError, match="matched 0"):
            adapter.validate_python({"active": True})
    finally:
        sys.path.remove(str(tmp_path))
        for module_name in [
            name
            for name in sys.modules
            if name == "lookup" or name.startswith("lookup.")
        ]:
            del sys.modules[module_name]


def test_generate_client_rejects_an_unresolved_schema_reference():
    spec = OpenAPISpec.model_validate(
        {
            "openapi": "3.1.0",
            "paths": {},
            "components": {"schemas": {"A": {"$ref": "#/components/schemas/Missing"}}},
        }
    )

    with pytest.raises(GenerationError, match="unresolved reference"):
        generate_client(spec, "broken")


def test_generate_client_rejects_generated_namespace_collisions():
    spec = OpenAPISpec.model_validate(
        {
            "openapi": "3.1.0",
            "paths": {
                "/items": {
                    "get": {
                        "operationId": "listItems",
                        "parameters": [
                            {
                                "name": "limit",
                                "in": "query",
                                "schema": {"type": "integer"},
                            }
                        ],
                        "responses": {"204": {}},
                    }
                }
            },
            "components": {"schemas": {"ListItemsParams": {"type": "object"}}},
        }
    )

    with pytest.raises(GenerationError, match="ListItemsParams"):
        generate_client(spec, "collision")


def test_generate_client_rejects_operation_names_reserved_by_the_client():
    spec = OpenAPISpec.model_validate(
        {
            "openapi": "3.1.0",
            "paths": {
                "/close": {"post": {"operationId": "aclose", "responses": {"204": {}}}}
            },
        }
    )

    with pytest.raises(GenerationError, match="client methods"):
        generate_client(spec, "collision")


def test_generate_workspace_shares_support_modules_between_tag_packages(
    generatable_spec,
):
    files = generate_workspace(generatable_spec, ["payments", "invoices"], "api")

    assert set(files) == {
        "__init__.py",
        "py.typed",
        "shared/__init__.py",
        "shared/errors.py",
        "shared/transport.py",
        "shared/serialization.py",
        "shared/models.py",
        "payments/__init__.py",
        "payments/client.py",
        "payments/models.py",
        "invoices/__init__.py",
        "invoices/client.py",
        "invoices/models.py",
    }
    assert "class ApiError(ClientError):" in files["shared/errors.py"]
    assert "class HttpMethods(StrEnum):" in files["shared/models.py"]
    assert (
        "from api.shared.transport import HttpResponse as HttpResponse"
        in files["shared/models.py"]
    )
    assert "class HttpResponse(Protocol):" in files["shared/transport.py"]
    for tag in ("payments", "invoices"):
        assert "class HttpMethods" not in files[f"{tag}/models.py"]
        assert "class HttpResponse" not in files[f"{tag}/models.py"]
    assert 'POST = "POST"' in files["shared/models.py"]
    assert "def apply_security(" in files["shared/serialization.py"]
    assert "class Money(BaseModel):" in files["shared/models.py"]
    assert "class Charge(BaseEntity, AuditInfo):" in files["payments/models.py"]
    assert "class Invoice(BaseEntity):" in files["invoices/models.py"]
    assert "class Charge" not in files["invoices/models.py"]
    assert "    InvoiceLineItem," not in files["invoices/client.py"]
    assert (
        "from api.shared.models import ApiErrorModel, Money"
        not in files["payments/client.py"]
    )
    for tag in ("payments", "invoices"):
        client = files[f"{tag}/client.py"]
        assert "    ApiError," in client
        assert "HttpMethods" in client
        assert "from api.shared.models import" in client
        assert "method=HttpMethods." in client
        assert 'method="' not in client
        assert f"from api.{tag}.models import" in client
        assert "class ApiError(Exception):" not in client
        assert "def apply_security(" not in client
    assert "from .invoices import InvoicesClient" in files["__init__.py"]
    assert "from .payments import PaymentsClient" in files["__init__.py"]
    assert "from .shared import (ApiError, AsyncHttpClient" in files["__init__.py"]


def _two_tag_spec(first_operation_id: str, second_operation_id: str) -> OpenAPISpec:
    def operation(operation_id: str, tag: str) -> dict:
        return {
            "operationId": operation_id,
            "tags": [tag],
            "responses": {
                "200": {
                    "description": "ok",
                    "headers": {"X-Request-Id": {"schema": {"type": "string"}}},
                    "content": {"application/json": {"schema": {"type": "string"}}},
                }
            },
        }

    return OpenAPISpec.model_validate(
        {
            "openapi": "3.1.0",
            "paths": {
                "/a": {"get": operation(first_operation_id, "alpha")},
                "/b": {"get": operation(second_operation_id, "beta")},
            },
        }
    )


def test_generate_workspace_rejects_response_models_colliding_across_tags():
    spec = _two_tag_spec("getThing", "get_thing")

    with pytest.raises(GenerationError) as error:
        generate_workspace(spec, ["alpha", "beta"], "api")

    assert "GetThingResult200" in str(error.value)
    assert "collide across the workspace" in str(error.value)


def test_generate_workspace_allows_distinct_response_models_per_tag():
    spec = _two_tag_spec("getThing", "getOther")

    files = generate_workspace(spec, ["alpha", "beta"], "api")

    assert "class GetThingResult200(BaseModel):" in files["alpha/models.py"]
    assert "class GetOtherResult200(BaseModel):" in files["beta/models.py"]


@pytest.mark.parametrize(
    "tags",
    [
        ("a-b", "a_b"),
        ("a_b", "a-b"),
        ("shared", "extra"),
        ("extra", "shared"),
        ("a-b", "a--b"),
    ],
)
def test_workspace_rejects_tag_layout_collisions_before_writing(tmp_path, tags):
    raw = _two_tag_spec("first", "second").model_dump(by_alias=True, exclude_none=True)
    raw["paths"]["/a"]["get"]["tags"] = [tags[0]]
    raw["paths"]["/b"]["get"]["tags"] = [tags[1]]
    package_dir = tmp_path / "api"
    with pytest.raises(
        GenerationError, match=r"tags?.*workspace path|tags.*client class"
    ) as error:
        write_client(
            spec=OpenAPISpec.model_validate(raw), package_dir=package_dir, tags=tags
        )
    assert tags[0] in str(error.value) or tags[1] == "shared"
    assert tags[1] in str(error.value) or tags[0] == "shared"
    assert not package_dir.exists()


@pytest.mark.parametrize("binary", [False, True])
def test_generate_workspace_allows_one_operation_shared_by_several_tags(
    tmp_path, monkeypatch, binary
):
    media_type, schema = (
        ("application/octet-stream", {"type": "string", "format": "binary"})
        if binary
        else ("application/json", {"type": "string"})
    )
    spec = OpenAPISpec.model_validate(
        {
            "openapi": "3.1.0",
            "paths": {
                "/a": {
                    "get": {
                        "operationId": "getThing",
                        "tags": ["alpha", "beta"],
                        "responses": {
                            "200": {
                                "description": "ok",
                                "headers": {
                                    "X-Request-Id": {"schema": {"type": "integer"}}
                                },
                                "content": {media_type: {"schema": schema}},
                            },
                            "400": {
                                "content": {
                                    "application/json": {"schema": {"type": "integer"}}
                                }
                            },
                        },
                    }
                }
            },
        }
    )

    tags = ["alpha", "beta"]
    files = generate_workspace(spec, tags, "shared_results_api")
    assert "class GetThingResult200(BaseModel):" in files["shared/models.py"]
    for tag in tags:
        assert "class GetThingResult200(BaseModel):" not in files[f"{tag}/models.py"]

    package_name = "shared_results_api"
    write_client(spec=spec, package_dir=tmp_path / package_name, tags=tags)
    monkeypatch.syspath_prepend(str(tmp_path))
    package = importlib.import_module(package_name)

    def respond(request):
        assert request.url.path == "/a"
        if request.headers.get("X-Return-Error"):
            return httpx.Response(400, json=42)
        headers = {"Content-Type": media_type, "X-Request-Id": "42"}
        if binary:
            return httpx.Response(200, headers=headers, content=b"wire")
        return httpx.Response(200, headers=headers, json="wire")

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
            for tag in tags:
                tag_package = importlib.import_module(f"{package_name}.{tag}")
                client_type = getattr(tag_package, f"{tag.title()}Client")
                client = client_type(http, "https://example.test")
                result = await client.get_thing()
                assert type(result) is package.GetThingResult200
                assert tag_package.GetThingResult200 is package.GetThingResult200
                assert result.body == (b"wire" if binary else "wire")
                assert result.x_request_id == 42
                failing = client_type(
                    http, "https://example.test", headers={"X-Return-Error": "1"}
                )
                with pytest.raises(package.GetThingError400) as error:
                    await failing.get_thing()
                assert error.value.parsed_body == error.value.detail == 42
                assert tag_package.GetThingError400 is package.GetThingError400
                if binary:
                    async with client.stream_get_thing() as streamed:
                        assert type(streamed) is package.GetThingResult200Stream
                        assert tag_package.GetThingResult200Stream is type(streamed)
                        assert streamed.x_request_id == 42
                        assert (
                            b"".join(
                                [chunk async for chunk in streamed.body.iter_bytes()]
                            )
                            == b"wire"
                        )

    try:
        asyncio.run(run())
    finally:
        for module in list(sys.modules):
            if module == package_name or module.startswith(f"{package_name}."):
                del sys.modules[module]
