import json
import os
import subprocess
import sys

import pytest

import httpxgen
from httpxgen.cli import main


def test_main_generates_a_package(tmp_path, monkeypatch, capsys):
    spec_path = tmp_path / "openapi.json"
    output_path = tmp_path / "generated_client"
    spec_path.write_text(json.dumps({"openapi": "3.1.0", "paths": {}}))
    monkeypatch.setattr(sys, "argv", ["httpxgen", str(spec_path), str(output_path)])

    result = main()

    assert result == 0
    assert "Generated 7 file(s)" in capsys.readouterr().out
    assert (output_path / "client.py").exists()


def test_main_selects_httpx2_client_type(tmp_path, monkeypatch, capsys):
    spec_path = tmp_path / "openapi.json"
    output_path = tmp_path / "generated_client"
    spec_path.write_text(json.dumps({"openapi": "3.1.0", "paths": {}}))
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "httpxgen",
            str(spec_path),
            str(output_path),
            "--http-client",
            "httpx2",
        ],
    )

    assert main() == 0
    assert "Generated 7 file(s)" in capsys.readouterr().out
    assert (
        "from httpx2 import AsyncClient as AsyncHttpClient"
        in (output_path / "transport.py").read_text()
    )


def test_main_reports_invalid_documents(tmp_path, monkeypatch, capsys):
    spec_path = tmp_path / "openapi.json"
    spec_path.write_text(json.dumps({"openapi": "2.0", "paths": {}}))
    monkeypatch.setattr(
        sys,
        "argv",
        ["httpxgen", str(spec_path), str(tmp_path / "generated_client")],
    )

    with pytest.raises(SystemExit) as exit_info:
        main()

    assert exit_info.value.code == 1
    assert "only OpenAPI 3.0, 3.1 and 3.2" in capsys.readouterr().err


def test_main_check_mode_accepts_current_output(tmp_path, monkeypatch, capsys):
    spec_path = tmp_path / "openapi.json"
    output_path = tmp_path / "generated_client"
    spec_path.write_text(json.dumps({"openapi": "3.1.0", "paths": {}}))
    base_arguments = ["httpxgen", str(spec_path), str(output_path)]
    monkeypatch.setattr(sys, "argv", base_arguments)
    main()
    capsys.readouterr()
    monkeypatch.setattr(sys, "argv", [*base_arguments, "--check"])

    result = main()

    assert result == 0
    assert capsys.readouterr().out == "Generated HTTP client is current.\n"


def test_invalid_output_name_reports_package_name_option(tmp_path, monkeypatch, capsys):
    spec_path = tmp_path / "openapi.json"
    spec_path.write_text('{"openapi":"3.1.0","paths":{}}', encoding="utf-8")
    output = tmp_path / "my-api"
    monkeypatch.setattr(
        sys, "argv", ["httpxgen", str(spec_path), str(output), "--check"]
    )

    with pytest.raises(SystemExit) as exit_info:
        main()

    assert exit_info.value.code == 1
    assert "'my-api'" in (error := capsys.readouterr().err)
    assert "--package-name" in error
    assert not output.exists()


def test_utf8_dotted_package_round_trips_with_utf8_mode_disabled(tmp_path):
    spec = tmp_path / "openapi.json"
    spec.write_text(
        '{"openapi":"3.1.0","paths":{},"components":{"schemas":{"Greeting":'
        '{"type":"object","required":["caf\u00e9"],"properties":'
        '{"caf\u00e9":{"const":"\U0001f642"}}}}}}',
        encoding="utf-8",
    )
    package = tmp_path / "outer" / "api"
    python = [sys.executable, "-X", "utf8=0"]
    env = {**os.environ, "LC_ALL": "C", "PYTHONPATH": f"{httpxgen.__path__[0]}/.."}
    command = [
        *python,
        "-m",
        "httpxgen.cli",
        str(spec),
        str(package),
        "--package-name",
        "outer.api",
    ]
    subprocess.run(command, cwd=tmp_path, env=env, check=True, capture_output=True)
    subprocess.run(
        [
            *python,
            "-c",
            "from outer.api import Greeting; "
            "data = {'caf\\xe9': '\\U0001f642'}; "
            "assert Greeting.model_validate(data).model_dump(by_alias=True) == data",
        ],
        cwd=tmp_path,
        env=env,
        check=True,
        capture_output=True,
    )
    regenerated = subprocess.run(
        command, cwd=tmp_path, env=env, check=True, capture_output=True
    )
    assert b"Generated 0 file(s)" in regenerated.stdout
    subprocess.run(
        [*command, "--check"], cwd=tmp_path, env=env, check=True, capture_output=True
    )
