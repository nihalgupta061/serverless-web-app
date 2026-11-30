"""scripts/local.py does not depend on this computer's AWS settings."""

import importlib.util
import pathlib

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]


@pytest.mark.parametrize(
    "name, value",
    [
        ("AWS_PROFILE", "no-such-profile"),
        ("AWS_DEFAULT_PROFILE", "no-such-profile"),
        ("AWS_ENDPOINT_URL", "http://127.0.0.1:1"),
        ("AWS_ENDPOINT_URL_DYNAMODB", "http://127.0.0.1:1"),
    ],
)
def test_local_server_works_whatever_the_aws_settings(monkeypatch, name, value):
    monkeypatch.setenv(name, value)
    spec = importlib.util.spec_from_file_location("local", ROOT / "scripts" / "local.py")
    local = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(local)
    event = {"requestContext": {"http": {"method": "GET"}, "authorizer": {"jwt": {"claims": {"sub": "alice"}}}}}

    with local.local_server() as server:
        assert server.api_handler(event, None)["statusCode"] == 200
