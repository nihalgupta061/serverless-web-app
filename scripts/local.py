"""Run the web app on this computer. No AWS account is used.

The frontend in web/ and the Lambda handler in src/ run unchanged. This script
stands in for everything around them:

* Cognito    -> a sign-in page where you pick a demo user (PKCE is checked)
* API Gateway -> bearer-token check, then an HTTP API (payload 2.0) event
* DynamoDB   -> moto, held in memory and lost when the script stops

    pip install -r requirements-dev.txt
    python scripts/local.py
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import html
import importlib.util
import json
import os
import pathlib
import re
import secrets
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qsl, urlencode, urlsplit

import boto3
from moto import mock_aws

ROOT = pathlib.Path(__file__).resolve().parents[1]
TABLE_NAME = "local-items"
USERS = ("alice", "bob")
STATIC = {
    "/": ("index.html", "text/html"),
    "/app.js": ("app.js", "text/javascript"),
    "/styles.css": ("styles.css", "text/css"),
}
CONFIG_JS = """window.APP_CONFIG = {
  apiBaseUrl: window.location.origin + "/api",
  cognitoDomain: window.location.origin,
  clientId: "local-demo",
};
"""
API_PATH = re.compile(r"^/api/items(?:/(?P<item_id>[^/]+))?$")


def _load_handler():
    spec = importlib.util.spec_from_file_location("local_app", ROOT / "src" / "app.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.handler


class LocalServer(ThreadingHTTPServer):
    def __init__(self, port: int, handler):
        super().__init__(("127.0.0.1", port), RequestHandler)
        self.api_handler = handler
        self.codes: dict[str, tuple[str, str]] = {}  # code -> (user, PKCE challenge)
        self.tokens: dict[str, str] = {}  # access token -> user
        self.lock = threading.Lock()
        self.hosts = {f"localhost:{self.server_port}", f"127.0.0.1:{self.server_port}"}


class RequestHandler(BaseHTTPRequestHandler):
    server: LocalServer
    timeout = 30

    def log_message(self, format_string, *args):
        pass

    def _send(self, status, body=b"", content_type="application/json", headers=None):
        self.send_response(status)
        self.send_header("Content-Type", f"{content_type}; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, status, payload):
        self._send(status, json.dumps(payload).encode())

    def _redirect(self, location):
        self._send(302, headers={"Location": location})

    def _body(self) -> str:
        length = min(int(self.headers.get("Content-Length") or 0), 1_000_000)
        return self.rfile.read(length).decode("utf-8", errors="replace")

    def _route(self):
        # Refuse other host names so that another website cannot reach this server.
        host = self.headers.get("Host", "")
        if host not in self.server.hosts:
            return self._json(403, {"message": "Open this app on localhost."})
        url = urlsplit(self.path)
        query = dict(parse_qsl(url.query))
        api = API_PATH.match(url.path)
        if api:
            return self._api(api.group("item_id"), query)
        if self.command == "GET" and url.path in STATIC:
            name, content_type = STATIC[url.path]
            return self._send(200, (ROOT / "web" / name).read_bytes(), content_type)
        if self.command == "GET" and url.path == "/config.js":
            return self._send(200, CONFIG_JS.encode(), "text/javascript")
        if self.command == "GET" and url.path == "/oauth2/authorize":
            return self._authorize(query)
        if self.command == "GET" and url.path == "/oauth2/approve":
            return self._approve(query, f"http://{host}/")
        if self.command == "POST" and url.path == "/oauth2/token":
            return self._token(dict(parse_qsl(self._body())))
        if self.command == "GET" and url.path == "/logout":
            return self._redirect("/")
        return self._json(404, {"message": "Not Found"})

    do_GET = do_POST = do_PUT = do_DELETE = _route

    def _authorize(self, query):
        hidden = "".join(
            f'<input type="hidden" name="{name}" value="{html.escape(query.get(name, ""))}">'
            for name in ("redirect_uri", "state", "code_challenge")
        )
        buttons = "".join(
            f'<button class="button button-primary" name="user" value="{user}">Sign in as {user}</button> '
            for user in USERS
        )
        page = (
            '<!doctype html><meta charset="utf-8"><title>Local sign-in</title>'
            '<link rel="stylesheet" href="/styles.css"><main class="shell"><section class="signed-out panel">'
            "<h2>Local sign-in</h2><p>This stands in for Cognito on your computer. Pick a demo user.</p>"
            f'<form action="/oauth2/approve">{hidden}{buttons}</form></section></main>'
        )
        self._send(200, page.encode(), "text/html")

    def _approve(self, query, own_origin):
        if query.get("user") not in USERS or query.get("redirect_uri") != own_origin:
            return self._json(400, {"error": "invalid_request"})
        code = secrets.token_urlsafe(24)
        self.server.codes[code] = (query["user"], query.get("code_challenge", ""))
        self._redirect(own_origin + "?" + urlencode({"code": code, "state": query.get("state", "")}))

    def _token(self, form):
        user, challenge = self.server.codes.pop(form.get("code", ""), (None, None))
        digest = hashlib.sha256(form.get("code_verifier", "").encode()).digest()
        if user is None or base64.urlsafe_b64encode(digest).decode().rstrip("=") != challenge:
            return self._json(400, {"error": "invalid_grant"})
        token = secrets.token_urlsafe(32)
        self.server.tokens[token] = user
        self._json(200, {"access_token": token, "token_type": "Bearer"})

    def _api(self, item_id, query):
        body = self._body()
        scheme, _, token = self.headers.get("Authorization", "").partition(" ")
        user = self.server.tokens.get(token) if scheme == "Bearer" else None
        if user is None:
            return self._json(401, {"message": "Unauthorized"})
        event = {
            "requestContext": {"http": {"method": self.command}, "authorizer": {"jwt": {"claims": {"sub": user}}}},
            "pathParameters": {"itemId": item_id} if item_id else None,
            "queryStringParameters": query or None,
            "body": body or None,
            "isBase64Encoded": False,
        }
        with self.server.lock:
            result = self.server.api_handler(event, None)
        self._send(result["statusCode"], result["body"].encode(), headers={})


@contextmanager
def local_server(port: int = 0):
    """Yield a server backed by an empty in-memory table."""
    # Dummy credentials and no config files: nothing here can reach AWS, and a
    # stale profile or custom endpoint on this computer is ignored.
    overrides = {
        "AWS_CONFIG_FILE": os.devnull,
        "AWS_SHARED_CREDENTIALS_FILE": os.devnull,
        "AWS_ACCESS_KEY_ID": "local",
        "AWS_SECRET_ACCESS_KEY": "local",
        "AWS_SESSION_TOKEN": "local",
        "AWS_DEFAULT_REGION": "us-east-1",
        "TABLE_NAME": TABLE_NAME,
    }
    saved = dict(os.environ)
    for name in [name for name in os.environ if name.startswith("AWS_")]:
        del os.environ[name]
    os.environ.update(overrides)
    try:
        with mock_aws():
            boto3.client("dynamodb").create_table(
                TableName=TABLE_NAME,
                BillingMode="PAY_PER_REQUEST",
                AttributeDefinitions=[{"AttributeName": key, "AttributeType": "S"} for key in ("PK", "SK")],
                KeySchema=[{"AttributeName": "PK", "KeyType": "HASH"}, {"AttributeName": "SK", "KeyType": "RANGE"}],
            )
            server = LocalServer(port, _load_handler())
            try:
                yield server
            finally:
                server.server_close()
    finally:
        os.environ.clear()
        os.environ.update(saved)


def main():
    parser = argparse.ArgumentParser(description="Run the web app locally without AWS.")
    parser.add_argument("--port", type=int, default=8080)
    arguments = parser.parse_args()
    with local_server(arguments.port) as server:
        print(f"Open http://localhost:{server.server_port}  (Ctrl+C to stop)", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
