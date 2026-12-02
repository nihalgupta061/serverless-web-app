"""Behaviour of the API handler against moto's in-memory DynamoDB."""

import importlib.util
import json
import pathlib
import time

import boto3
import pytest
from moto import mock_aws

ROOT = pathlib.Path(__file__).resolve().parents[1]


@pytest.fixture
def call(monkeypatch):
    """Return a function that sends one API request as a signed-in user."""
    environment = {
        "AWS_DEFAULT_REGION": "us-east-1",
        "AWS_ACCESS_KEY_ID": "testing",
        "AWS_SECRET_ACCESS_KEY": "testing",
        "TABLE_NAME": "items",
    }
    for key, value in environment.items():
        monkeypatch.setenv(key, value)
    with mock_aws():
        boto3.client("dynamodb").create_table(
            TableName="items",
            BillingMode="PAY_PER_REQUEST",
            AttributeDefinitions=[{"AttributeName": name, "AttributeType": "S"} for name in ("PK", "SK")],
            KeySchema=[{"AttributeName": "PK", "KeyType": "HASH"}, {"AttributeName": "SK", "KeyType": "RANGE"}],
        )
        spec = importlib.util.spec_from_file_location("app", ROOT / "src" / "app.py")
        app = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(app)

        def _call(method, user="alice", item=None, body=None, query=None):
            event = {
                "requestContext": {"http": {"method": method}, "authorizer": {"jwt": {"claims": {"sub": user}}}},
                "pathParameters": {"itemId": item} if item else None,
                "body": body,
                "queryStringParameters": query,
            }
            response = app.handler(event, None)
            return response["statusCode"], json.loads(response["body"] or "null")

        yield _call


def create(call, title, user="alice"):
    status, payload = call("POST", user, body=json.dumps({"title": title}))
    assert status == 201
    return payload["item"]["id"]


def test_owner_can_create_read_update_and_delete(call):
    item = create(call, "first")

    assert call("GET", item=item)[1]["item"]["title"] == "first"
    assert call("PUT", item=item, body='{"title": "second"}')[1]["item"]["title"] == "second"
    assert call("DELETE", item=item)[0] == 204
    assert call("GET", item=item)[0] == 404


@pytest.mark.parametrize("method, body", [("GET", None), ("PUT", '{"title": "stolen"}'), ("DELETE", None)])
def test_another_user_cannot_reach_the_item(call, method, body):
    item = create(call, "private")

    assert call(method, "mallory", item=item, body=body)[0] == 404
    assert call("GET", item=item)[1]["item"]["title"] == "private"
    assert call("GET", "mallory")[1]["items"] == []


def test_another_users_page_token_is_rejected(call):
    for number in range(51):
        create(call, f"note {number}")
    token = call("GET")[1]["nextToken"]

    assert call("GET", "mallory", query={"nextToken": token})[0] == 400


def test_items_are_listed_newest_first_across_pages(call):
    titles = [f"note {number}" for number in range(55)]
    for title in titles:
        create(call, title)
        time.sleep(0.002)  # Creation order is tracked to the millisecond.

    first = call("GET")[1]
    second = call("GET", query={"nextToken": first["nextToken"]})[1]

    assert [item["title"] for item in first["items"] + second["items"]] == titles[::-1]


@pytest.mark.parametrize(
    "body",
    [
        "{",
        "[]",
        "[" * 16_000,
        '{"title": "\\ud800"}',
        '{"title": "ok", "description": "\\udfff"}',
        '{"title": "ok", "owner": "mallory"}',
        '{"title": ' + "1" * 5_000 + "}",
    ],
    ids=[
        "truncated",
        "not-an-object",
        "deeply-nested",
        "surrogate-title",
        "surrogate-description",
        "unknown-field",
        "huge-integer",
    ],
)
def test_bad_bodies_are_client_errors(call, body):
    assert call("POST", body=body)[0] == 400


def test_a_huge_integer_in_an_update_is_a_client_error(call):
    item = create(call, "keep")

    assert call("PUT", item=item, body='{"title": "ok", "count": ' + "1" * 5_000 + "}")[0] == 400
    assert call("GET", item=item)[1]["item"]["title"] == "keep"


def test_an_oversized_body_is_reported_as_too_large(call):
    status, payload = call("POST", body='{"title": "' + "a" * 20_000 + '"}')

    assert status == 400
    assert "too large" in payload["message"]
