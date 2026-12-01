import os
import subprocess
import sys

import pytest

from httpxgen import OpenAPISpec, write_client


@pytest.mark.parametrize("backend", ["httpx", "httpx2"])
@pytest.mark.parametrize("concrete", [False, True])
def test_generated_protocols_accept_httpx_without_casts(tmp_path, backend, concrete):
    pytest.importorskip("mypy")
    pytest.importorskip(backend)
    spec = OpenAPISpec.model_validate(
        {
            "openapi": "3.1.0",
            "info": {"title": "Typing", "version": "1"},
            "paths": {
                "/value": {
                    "post": {
                        "operationId": "sendValue",
                        "requestBody": {
                            "required": True,
                            "content": {
                                "application/json": {
                                    "schema": {"type": "string", "format": "byte"}
                                }
                            },
                        },
                        "parameters": [
                            {
                                "name": "q",
                                "in": "query",
                                "content": {
                                    "application/json": {
                                        "schema": {"type": "string", "format": "byte"}
                                    }
                                },
                            },
                            {
                                "name": "reserved",
                                "in": "query",
                                "allowReserved": True,
                                "schema": {"type": "string"},
                            },
                        ],
                        "responses": {"204": {}},
                    }
                },
                "/download": {
                    "get": {
                        "operationId": "download",
                        "responses": {
                            "200": {
                                "content": {"application/octet-stream": {}},
                                "headers": {
                                    "X-Count": {"schema": {"type": "integer"}},
                                    "X-Counts": {
                                        "schema": {
                                            "$ref": "#/components/schemas/Counts"
                                        }
                                    },
                                },
                            },
                            "204": {
                                "headers": {"X-Count": {"schema": {"type": "integer"}}},
                            },
                            "404": {
                                "headers": {"X-Count": {"schema": {"type": "integer"}}},
                                "content": {
                                    "application/json": {
                                        "schema": {
                                            "$ref": "#/components/schemas/Fault",
                                        }
                                    }
                                },
                            },
                        },
                    },
                },
            },
            "components": {
                "schemas": {
                    "Counts": {
                        "type": "array",
                        "minItems": 2,
                        "items": {"type": "integer"},
                    },
                    "Fault": {
                        "type": "object",
                        "required": ["message"],
                        "properties": {"message": {"type": "string"}},
                    },
                }
            },
        }
    )
    write_client(
        spec=spec,
        package_dir=tmp_path / "typed_api",
        package_name="typed_api",
        http_client=backend if concrete else "protocol",
    )
    consumer = tmp_path / "check.py"
    consumer.write_text(
        "from typing import Literal, assert_type\n"
        f"import {backend} as httpx\n"
        "from typed_api import TypedApiClient, AsyncHttpClient\n"
        "from typed_api.models import HttpMethods, HttpResponse\n"
        "from typed_api import (\n"
        "    DownloadError404, DownloadResult200, DownloadResult200Stream,\n"
        "    DownloadResult204, DownloadResult404, Fault,\n"
        ")\n"
        "transport: AsyncHttpClient = httpx.AsyncClient()\n"
        "response: HttpResponse = httpx.Response(200)\n"
        "method: str = HttpMethods.GET\n"
        'client = TypedApiClient(httpx.AsyncClient(), "https://example.test")\n'
        "async def check_responses() -> None:\n"
        "    result = await client.download()\n"
        "    assert_type(result, DownloadResult200 | DownloadResult204)\n"
        "    async with client.stream_download() as streamed:\n"
        "        assert_type(streamed, DownloadResult200Stream | DownloadResult204)\n"
        "    try:\n"
        "        await client.download()\n"
        "    except DownloadError404 as error:\n"
        "        assert_type(error.status_code, Literal[404])\n"
        "        assert_type(error.detail, DownloadResult404)\n"
        "        assert_type(error.parsed_body.body, Fault)\n"
        "        assert_type(error.detail.body.message, str)\n"
    )
    result = subprocess.run(
        [sys.executable, "-m", "mypy", "--no-incremental", str(consumer)],
        cwd=tmp_path,
        env={**os.environ, "MYPYPATH": str(tmp_path)},
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr
