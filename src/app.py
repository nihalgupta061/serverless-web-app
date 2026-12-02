"""Cognito-protected CRUD handler for per-user items."""

from __future__ import annotations

import base64
import binascii
import json
import logging
import os
import re
import time
from datetime import datetime, timezone
from typing import Any
from uuid import uuid4

import boto3
from botocore.exceptions import ClientError

LOGGER = logging.getLogger()
LOGGER.setLevel(logging.INFO)

TABLE_NAME = os.environ["TABLE_NAME"]
TABLE = boto3.resource("dynamodb").Table(TABLE_NAME)
MAX_BODY_BYTES = 16_384
MAX_PAGE_SIZE = 50
MAX_TITLE_LENGTH = 120
MAX_DESCRIPTION_LENGTH = 2_000
ITEM_ID_PATTERN = re.compile(r"^[0-9a-f]{32}$")


class BadRequest(ValueError):
    """Raised when a request does not match the public API contract."""


def _response(status: int, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    return {
        "statusCode": status,
        "headers": {"content-type": "application/json; charset=utf-8", "cache-control": "no-store"},
        "body": "" if status == 204 else json.dumps(payload if payload is not None else {}, separators=(",", ":")),
    }


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _new_item_id() -> str:
    """32 hex characters: creation time in milliseconds, then random.

    The sort key therefore orders a user's items by creation time.
    """
    return f"{time.time_ns() // 1_000_000:012x}{uuid4().hex[12:]}"


def _owner_id(event: dict[str, Any]) -> str:
    """Only accept a subject inserted by API Gateway's validated JWT authorizer."""
    try:
        subject = event["requestContext"]["authorizer"]["jwt"]["claims"]["sub"]
    except (KeyError, TypeError) as exc:
        raise BadRequest("A valid authenticated user is required.") from exc
    if not isinstance(subject, str) or not subject or len(subject) > 128:
        raise BadRequest("A valid authenticated user is required.")
    return subject


def _item_key(owner_id: str, item_id: str) -> dict[str, str]:
    if not ITEM_ID_PATTERN.fullmatch(item_id):
        raise BadRequest("itemId must be a 32-character lowercase hexadecimal identifier.")
    return {"PK": f"USER#{owner_id}", "SK": f"ITEM#{item_id}"}


def _parse_body(event: dict[str, Any]) -> dict[str, Any]:
    body = event.get("body")
    if not isinstance(body, str):
        raise BadRequest("A JSON request body is required.")
    try:
        raw = base64.b64decode(body, validate=True) if event.get("isBase64Encoded") else body.encode("utf-8")
        if len(raw) > MAX_BODY_BYTES:
            raise BadRequest("Request body is too large.")
        value = json.loads(raw)
    except BadRequest:
        raise
    except (ValueError, RecursionError) as exc:
        # ValueError covers bad Unicode, bad base64, bad JSON and Python's limit on
        # very long integers, which is not a JSONDecodeError.
        raise BadRequest("Request body must be valid JSON.") from exc
    if not isinstance(value, dict):
        raise BadRequest("Request body must be a JSON object.")
    return value


def _validated_fields(body: dict[str, Any]) -> tuple[str, str]:
    allowed = {"title", "description"}
    if "title" not in body or set(body) - allowed:
        raise BadRequest("Body must contain 'title' and may contain 'description'.")
    title = body["title"]
    description = body.get("description", "")
    if not isinstance(title, str):
        raise BadRequest("title must be a string.")
    if not isinstance(description, str):
        raise BadRequest("description must be a string.")
    try:
        # JSON can carry unpaired surrogates, which DynamoDB cannot store.
        (title + description).encode("utf-8")
    except UnicodeEncodeError as exc:
        raise BadRequest("title and description must be valid Unicode text.") from exc
    title = title.strip()
    description = description.strip()
    if not title or len(title) > MAX_TITLE_LENGTH:
        raise BadRequest(f"title must contain 1 to {MAX_TITLE_LENGTH} characters.")
    if len(description) > MAX_DESCRIPTION_LENGTH:
        raise BadRequest(f"description must be at most {MAX_DESCRIPTION_LENGTH} characters.")
    return title, description


def _public_item(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": item["itemId"],
        "title": item["title"],
        "description": item["description"],
        "createdAt": item["createdAt"],
        "updatedAt": item["updatedAt"],
    }


def _encode_page_key(key: dict[str, Any]) -> str:
    raw = json.dumps(key, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _decode_page_key(token: str, owner_id: str) -> dict[str, str]:
    try:
        encoded = token.encode("ascii")
        padded = encoded + b"=" * (-len(encoded) % 4)
        decoded = json.loads(base64.urlsafe_b64decode(padded))
    except (UnicodeEncodeError, binascii.Error, json.JSONDecodeError, ValueError) as exc:
        raise BadRequest("nextToken is invalid.") from exc
    if (
        not isinstance(decoded, dict)
        or set(decoded) != {"PK", "SK"}
        or decoded.get("PK") != f"USER#{owner_id}"
        or not isinstance(decoded.get("SK"), str)
        or not decoded["SK"].startswith("ITEM#")
    ):
        raise BadRequest("nextToken is invalid for this user.")
    return {"PK": decoded["PK"], "SK": decoded["SK"]}


def _list_items(event: dict[str, Any], owner_id: str) -> dict[str, Any]:
    query = event.get("queryStringParameters") or {}
    if not isinstance(query, dict):
        raise BadRequest("Query parameters are invalid.")
    unexpected = set(query) - {"nextToken"}
    if unexpected:
        raise BadRequest("Only the nextToken query parameter is supported.")

    args: dict[str, Any] = {
        "KeyConditionExpression": "#pk = :pk AND begins_with(#sk, :prefix)",
        "ExpressionAttributeNames": {"#pk": "PK", "#sk": "SK"},
        "ExpressionAttributeValues": {":pk": f"USER#{owner_id}", ":prefix": "ITEM#"},
        "Limit": MAX_PAGE_SIZE,
        "ScanIndexForward": False,
    }
    token = query.get("nextToken")
    if token:
        if not isinstance(token, str) or len(token) > 1_024:
            raise BadRequest("nextToken is invalid.")
        args["ExclusiveStartKey"] = _decode_page_key(token, owner_id)

    result = TABLE.query(**args)
    payload: dict[str, Any] = {"items": [_public_item(item) for item in result.get("Items", [])]}
    last_key = result.get("LastEvaluatedKey")
    if last_key:
        payload["nextToken"] = _encode_page_key(last_key)
    return payload


def _handle(event: dict[str, Any]) -> dict[str, Any]:
    owner_id = _owner_id(event)
    request = event.get("requestContext", {}).get("http", {})
    method = request.get("method")
    path_parameters = event.get("pathParameters") or {}

    if method == "GET" and not path_parameters.get("itemId"):
        return _response(200, _list_items(event, owner_id))

    if method == "POST" and not path_parameters.get("itemId"):
        title, description = _validated_fields(_parse_body(event))
        now = _now()
        item_id = _new_item_id()
        item = {
            "PK": f"USER#{owner_id}",
            "SK": f"ITEM#{item_id}",
            "itemId": item_id,
            "title": title,
            "description": description,
            "createdAt": now,
            "updatedAt": now,
        }
        TABLE.put_item(Item=item, ConditionExpression="attribute_not_exists(PK) AND attribute_not_exists(SK)")
        return _response(201, {"item": _public_item(item)})

    item_id = path_parameters.get("itemId")
    if not item_id:
        return _response(404, {"message": "Route not found."})
    key = _item_key(owner_id, item_id)

    if method == "GET":
        result = TABLE.get_item(Key=key, ConsistentRead=True)
        item = result.get("Item")
        return _response(200, {"item": _public_item(item)}) if item else _response(404, {"message": "Item not found."})

    if method == "PUT":
        title, description = _validated_fields(_parse_body(event))
        try:
            result = TABLE.update_item(
                Key=key,
                UpdateExpression="SET #title = :title, #description = :description, #updated = :updated",
                ConditionExpression="attribute_exists(PK) AND attribute_exists(SK)",
                ExpressionAttributeNames={"#title": "title", "#description": "description", "#updated": "updatedAt"},
                ExpressionAttributeValues={":title": title, ":description": description, ":updated": _now()},
                ReturnValues="ALL_NEW",
            )
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
                return _response(404, {"message": "Item not found."})
            raise
        return _response(200, {"item": _public_item(result["Attributes"])})

    if method == "DELETE":
        try:
            TABLE.delete_item(Key=key, ConditionExpression="attribute_exists(PK)")
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
                return _response(404, {"message": "Item not found."})
            raise
        return _response(204)

    return _response(405, {"message": "Method not allowed."})


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    try:
        return _handle(event)
    except BadRequest as exc:
        return _response(400, {"message": str(exc)})
    except Exception:
        LOGGER.exception("Unhandled request failure", extra={"requestId": getattr(context, "aws_request_id", None)})
        return _response(500, {"message": "Internal server error."})
