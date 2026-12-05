"""MCP Client / Auth: OAuth2.1+PKCE browser login against the Silpo MCP
server, local file token storage, refresh-on-expiry, and a single
`call(tool, args)` wrapper used by every other module for all silpo_* tool
calls.

Live schema note: the MCP server's tools/list response (order objects,
delivery-address objects) is not publicly documented and requires an
authenticated call. See ../../docs/mcp_schema.md for what has and hasn't
been verified against the live server.
"""

import base64
import hashlib
import json
import os
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer

SERVER_URL = "https://mcp.silpo.ua/mcp"
AUTHORIZE_URL = "https://mcp.silpo.ua/authorize"
TOKEN_URL = "https://mcp.silpo.ua/token"
REGISTER_URL = "https://mcp.silpo.ua/register"
REDIRECT_PORT = 8765
# "localhost", not the 127.0.0.1 literal -- a real working Claude Code ->
# mcp.silpo.ua authorize request (HAR-captured 2026-08-04) used
# "localhost", ours used the raw IP; that request never hit the Cloudflare
# block this one did, so this may be a distinguishing factor worth testing.
REDIRECT_URI = f"http://localhost:{REDIRECT_PORT}/callback"

class MCPError(Exception):
    pass


class AuthError(Exception):
    pass


class TokenStore:
    """Persist OAuth tokens in a private local JSON file."""

    def __init__(self, file_path: str | None = None):
        self.file_path = file_path or os.path.join(os.path.expanduser("~"), ".silpo-agent", "token.json")

    def load(self) -> dict | None:
        file_token = self._load_file()
        return file_token if isinstance(file_token, dict) and file_token.get("access_token") else None

    def save(self, token: dict) -> None:
        self._save_file(json.dumps(token))

    def clear(self) -> None:
        try:
            os.remove(self.file_path)
        except FileNotFoundError:
            pass

    def _load_file(self) -> dict | None:
        try:
            with open(self.file_path, encoding="utf-8") as fh:
                return json.load(fh)
        except (OSError, ValueError):
            return None

    def _save_file(self, payload: str) -> None:
        os.makedirs(os.path.dirname(os.path.abspath(self.file_path)), exist_ok=True)
        fd = os.open(self.file_path, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
        except BaseException:
            try:
                os.close(fd)
            except OSError:
                pass
            raise


def _post_json(url: str, payload: dict, headers: dict | None = None) -> dict:
    body = json.dumps(payload).encode()
    req = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={"Content-Type": "application/json", **(headers or {})},
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        raise AuthError(f"{url} returned {exc.code}: {exc.read().decode(errors='replace')}") from exc


def _post_form(url: str, fields: dict) -> dict:
    body = urllib.parse.urlencode(fields).encode()
    req = urllib.request.Request(
        url, data=body, method="POST", headers={"Content-Type": "application/x-www-form-urlencoded"}
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        raise AuthError(f"{url} returned {exc.code}: {exc.read().decode(errors='replace')}") from exc


def _token_from_response(resp: dict, client_id: str | None = None) -> dict:
    if "access_token" not in resp:
        raise AuthError(f"token endpoint response missing access_token: {resp}")
    return {
        "access_token": resp["access_token"],
        "refresh_token": resp.get("refresh_token"),
        "expires_at": time.time() + float(resp.get("expires_in", 3600)),
        "client_id": client_id,
    }


def _register_client(redirect_uri: str = REDIRECT_URI) -> str:
    resp = _post_json(
        REGISTER_URL,
        {
            "redirect_uris": [redirect_uri],
            "token_endpoint_auth_method": "none",
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "client_name": "silpo-agent-cli",
        },
    )
    if "client_id" not in resp:
        raise AuthError(f"dynamic client registration response missing client_id: {resp}")
    return resp["client_id"]


def _callback_page(valid: bool) -> bytes:
    title = "Майже готово" if valid else "Не вдалося увійти"
    badge = "ПІДТВЕРДЖЕННЯ ОТРИМАНО" if valid else "ВХІД НЕ ЗАВЕРШЕНО"
    symbol = "✓" if valid else "!"
    message = (
        "Сільпо підтвердило запит на вхід. Поверніться до термінала — там з’явиться остаточний результат."
        if valid else
        "Не вдалося підтвердити вхід. Поверніться до термінала, перевірте повідомлення та спробуйте ще раз."
    )
    return f"""<!doctype html>
<html lang="uk"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="referrer" content="no-referrer">
<title>{title} — Silpo Agent</title>
<style>
* {{ box-sizing: border-box; }}
body {{ margin: 0; min-height: 100vh; display: grid; place-items: center; padding: 24px;
  background: #eef4f1; color: #173a30; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; }}
main {{ width: min(100%, 560px); background: #fff; border: 1px solid #d5e3da;
  border-radius: 24px; padding: clamp(28px, 7vw, 52px); box-shadow: 0 16px 55px #224b3512; }}
.brand {{ font-size: 14px; font-weight: 750; letter-spacing: .03em; color: #326f4e; }}
.mark {{ display: grid; place-items: center; width: 64px; height: 64px; margin: 46px 0 28px;
  border-radius: 20px; background: {"#dff4e7" if valid else "#fff0e6"};
  color: {"#227548" if valid else "#a14720"}; font-size: 34px; font-weight: 700; }}
.label {{ color: #547266; font-size: 11px; font-weight: 750; letter-spacing: .12em; }}
h1 {{ margin: 10px 0 14px; font-size: clamp(32px, 7vw, 42px); line-height: 1.1; letter-spacing: -.035em; }}
p {{ margin: 0; color: #50675d; font-size: 17px; line-height: 1.6; }}
.next {{ margin-top: 32px; padding-top: 22px; border-top: 1px solid #e2ece5; font-size: 14px; }}
.next strong {{ display: block; margin-bottom: 4px; color: #173a30; }}
</style></head><body><main>
<div class="brand">● &nbsp; SILPO AGENT</div>
<div class="mark" aria-hidden="true">{symbol}</div>
<div class="label">{badge}</div><h1>{title}</h1><p>{message}</p>
<p class="next"><strong>Що далі?</strong>Цю вкладку можна закрити та повернутися до термінала.</p>
</main></body></html>""".encode("utf-8")


class _CallbackHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        params = urllib.parse.parse_qs(parsed.query)
        if parsed.path != "/callback" or not ("code" in params or "error" in params):
            self.send_error(404)
            return
        self.server.auth_code = params.get("code", [None])[0]
        self.server.auth_error = params.get("error", [None])[0]
        self.server.auth_state = params.get("state", [None])[0]
        valid = self.server.auth_state == self.server.expected_state and not self.server.auth_error and self.server.auth_code
        self.send_response(200 if valid else 400)
        body = _callback_page(bool(valid))
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; frame-ancestors 'none'")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
        self.server.callback_received = True

    def log_message(self, *args):
        pass


class _CallbackServer(HTTPServer):
    # A previous login run's socket can linger in TIME_WAIT after an
    # abrupt exit -- rebinding must not fail on that alone.
    allow_reuse_address = True


def _bind_callback_server() -> tuple[HTTPServer, str]:
    """Bind the loopback OAuth callback listener, preferring REDIRECT_PORT
    but falling back to an ephemeral free port when something else already
    listens there. Live case (2026-10-09): an unrelated long-running node
    process permanently LISTENs on :8765, so a fixed-port-only bind turns
    every fresh login into `OSError: Address already in use`. The bound
    URI is registered with the server before the browser opens, so the
    fallback stays a legitimate registered redirect."""
    try:
        return _CallbackServer(("127.0.0.1", REDIRECT_PORT), _CallbackHandler), REDIRECT_URI
    except OSError:
        httpd = _CallbackServer(("127.0.0.1", 0), _CallbackHandler)
        return httpd, f"http://localhost:{httpd.server_address[1]}/callback"


def _wait_for_redirect(httpd: HTTPServer, expected_state: str) -> str:
    httpd.auth_code = None
    httpd.auth_error = None
    httpd.auth_state = None
    httpd.expected_state = expected_state
    httpd.callback_received = False
    deadline = time.monotonic() + 180
    try:
        while not httpd.callback_received:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise AuthError("Timed out waiting for the browser login. Run 'silpo-agent login' again.")
            httpd.timeout = remaining
            httpd.handle_request()
    finally:
        httpd.server_close()
    if httpd.auth_error or not httpd.auth_code:
        raise AuthError(f"OAuth authorize redirect returned an error: {httpd.auth_error}")
    if httpd.auth_state != expected_state:
        raise AuthError("OAuth authorize redirect returned a mismatched state (possible CSRF)")
    return httpd.auth_code


def pkce_browser_login() -> dict:
    """Full OAuth2.1+PKCE flow: dynamic client registration, browser
    authorize, local redirect capture, code-for-token exchange.

    Includes `resource` (RFC 8707) and `state` on the authorize request --
    a live comparison against a real, working Claude Code -> mcp.silpo.ua
    OAuth request (2026-08-04) showed both present; this implementation was
    missing them, which may be why mcp.silpo.ua/authorize hard-blocked this
    flow with a Cloudflare 403 (see mcp_auth_cloudflare_block memory note).
    """
    client_id = None
    httpd, redirect_uri = _bind_callback_server()
    try:
        client_id = _register_client(redirect_uri)
        verifier = secrets.token_urlsafe(64)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        state = secrets.token_urlsafe(32)

        authorize_url = AUTHORIZE_URL + "?" + urllib.parse.urlencode(
            {
                "response_type": "code",
                "client_id": client_id,
                "redirect_uri": redirect_uri,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "state": state,
                "resource": SERVER_URL,
            }
        )
        webbrowser.open(authorize_url)
        print(f"Opened browser for Silpo login (callback on {redirect_uri}) -- complete it there, then return here.")
        code = _wait_for_redirect(httpd, state)
    except Exception:
        httpd.server_close()
        raise

    resp = _post_form(
        TOKEN_URL,
        {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect_uri,
            "client_id": client_id,
            "code_verifier": verifier,
        },
    )
    return _token_from_response(resp, client_id)


def refresh_token_http(refresh_token: str, client_id: str | None = None) -> dict:
    # Live failure (2026-10-09): the token endpoint answers refreshes
    # without a client_id with 401 invalid_client ("Client ID is required"),
    # so the dynamically registered id must ride along on every token call,
    # not just the authorize request.
    fields = {"grant_type": "refresh_token", "refresh_token": refresh_token}
    if client_id:
        fields["client_id"] = client_id
    resp = _post_form(TOKEN_URL, fields)
    return _token_from_response(resp, client_id)


def call_tool_http(server_url: str, tool: str, args: dict, access_token: str) -> dict:
    payload = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": args}}
    resp = _post_json(server_url, payload, headers={"Authorization": f"Bearer {access_token}"})
    if "error" in resp:
        raise MCPError(resp["error"])
    result = resp.get("result", resp)
    return _unwrap_tool_result(tool, result)


def _unwrap_tool_result(tool: str, result: dict) -> dict:
    """MCP tools/call responses wrap a tool's actual JSON output as a string
    inside result["content"][0]["text"] -- this parses that envelope so
    every other module can keep working with plain dicts. Non-tool-call
    results (e.g. tools/list) have no "content" list and pass through as-is.
    """
    content = result.get("content") if isinstance(result, dict) else None
    if not content:
        return result
    if result.get("isError"):
        raise MCPError(f"{tool} returned an error: {content}")
    text = content[0].get("text") if content and isinstance(content[0], dict) else None
    if text is None:
        return result
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return result


class MCPClient:
    """Single entrypoint for all silpo_* tool calls: `client.call(tool, args)`.
    Handles token load/refresh/first-login transparently.
    """

    def __init__(
        self,
        server_url: str = SERVER_URL,
        token_store: TokenStore | None = None,
        call_tool_http=call_tool_http,
        login=pkce_browser_login,
        refresh=refresh_token_http,
        now=time.time,
    ):
        self.server_url = server_url
        self.token_store = token_store or TokenStore()
        self.call_tool_http = call_tool_http
        self.login = login
        self.refresh = refresh
        self.now = now
        self._cached_token: dict | None = None

    def call(self, tool: str, args: dict | None = None) -> dict:
        access_token = self._ensure_token()
        return self.call_tool_http(self.server_url, tool, args or {}, access_token)

    def authenticate(self) -> None:
        """Explicitly sign in again instead of trusting a cached token."""
        token = self.login()
        self.token_store.save(token)
        self._cached_token = token

    def logout(self) -> None:
        """Remove the local login and discard the in-memory token."""
        self.token_store.clear()
        self._cached_token = None

    def _ensure_token(self) -> str:
        # Reuse the token across tool calls during the same command.
        if (
            self._cached_token is not None
            and self._cached_token.get("access_token")
            and self._cached_token.get("expires_at", 0) > self.now()
        ):
            return self._cached_token["access_token"]
        token = self.token_store.load()
        if token is not None and token.get("access_token") and token.get("expires_at", 0) > self.now():
            self._cached_token = token
            return token["access_token"]
        if token is not None and token.get("refresh_token"):
            try:
                token = self.refresh(token["refresh_token"], token.get("client_id"))
                self.token_store.save(token)
                self._cached_token = token
                return token["access_token"]
            except AuthError:
                pass
        # No usable token (first run, missing refresh token, or the
        # refresh itself was rejected -- e.g. a stored token from before
        # client_id was persisted, or a revoked grant): full browser login
        # instead of surfacing the endpoint's 401 as a traceback.
        token = self.login()
        self.token_store.save(token)
        self._cached_token = token
        return token["access_token"]
