# /// script
# requires-python = ">=3.10"
# dependencies = [
#     "tableauserverclient>=0.40",
#     "python-dotenv>=1.0",
#     "requests>=2.31",
# ]
# ///
"""Authentication helper for tableau-datasource-steward skills.

Loads .env from the current working directory or its nearest ancestor
(the caller's project, not the plugin directory) and yields a signed-in
tableauserverclient Server instance as a context manager.

Two sign-in modes, chosen by STEWARD_AUTH (`oauth` | `pat`):

- oauth (default): OAuth 2.0 Authorization Code + PKCE browser flow against
  /oauth2/v1/auth|token, token injected into TSC. Works on Tableau Cloud but is
  not one of the documented REST API sign-in methods. The session is cached
  per user (see _cache_path).
- pat: Personal Access Token via TSC.PersonalAccessTokenAuth and the public
  server.auth.sign_in (documented REST API sign-in). Nothing is cached; the
  session is signed out when the context exits.

PAT mode is explicit-only: unset STEWARD_AUTH means oauth even when
STEWARD_PAT_NAME / STEWARD_PAT_VALUE exist. The variable names differ from the
Tableau MCP server's PAT_NAME / PAT_VALUE on purpose: python-dotenv does not
override variables already in the process environment, so shared names would let
steward silently sign in with the MCP server's token. A PAT signing in again
invalidates its earlier session, so the two would sign each other out. Use a PAT
for steward that is different from the MCP server's. PAT mode requires an
https:// SERVER so the long-lived secret is never sent in clear text. JWT sign-in
(Connected App / UAT) is not implemented.

Required .env variables: SERVER, SITE_NAME
Optional .env variables: OAUTH_CALLBACK_PORT (default 8765), STEWARD_AUTH,
                         STEWARD_PAT_NAME, STEWARD_PAT_VALUE

Usage:

    from tableau_auth import signed_in_server
    with signed_in_server() as server:
        for flow in TSC.Pager(server.flows):
            ...
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import http.server
import json
import os
import secrets
import socketserver
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
import uuid
import webbrowser
from pathlib import Path

try:
    import tableauserverclient as TSC
except ImportError:
    sys.exit("ERROR: tableauserverclient is required. Install with: pip install -r requirements.txt")

try:
    from dotenv import dotenv_values, load_dotenv
except ImportError:
    sys.exit("ERROR: python-dotenv is required. Install with: pip install -r requirements.txt")


CLIENT_TYPE = "tableau-datasource-steward"
USER_AGENT = "tableau-datasource-steward/0.1 (python)"
DEFAULT_CALLBACK_PORT = 8765
OAUTH_TIMEOUT_SECONDS = 300


def find_env_file(start: Path | None = None) -> Path | None:
    """Look for .env in start (or cwd) and ancestors (up to 6 levels)."""
    cur = (start or Path.cwd()).resolve()
    for _ in range(6):
        candidate = cur / ".env"
        if candidate.exists():
            return candidate
        if cur.parent == cur:
            break
        cur = cur.parent
    return None


_env_loaded = False


def _load_env() -> None:
    """Load the nearest .env once. Existing environment variables take precedence.

    A variable that exists but is empty counts as unset: a shell that exports
    STEWARD_AUTH= (or SERVER=) must not silently cancel the value in .env.
    """
    global _env_loaded
    if _env_loaded:
        return
    _env_loaded = True
    env_path = find_env_file()
    if env_path:
        for key in dotenv_values(env_path):
            if os.environ.get(key) == "":
                del os.environ[key]
        load_dotenv(env_path)
        print(f"[auth] Loaded .env from: {env_path}", file=sys.stderr)
    else:
        print("[auth] WARNING: No .env file found. Relying on environment only.", file=sys.stderr)


# ----- Auth mode selection -----
AUTH_MODES = ("oauth", "pat")
# Deliberately not the Tableau MCP server's PAT_NAME / PAT_VALUE (see the module docstring).
PAT_NAME_VAR = "STEWARD_PAT_NAME"
PAT_VALUE_VAR = "STEWARD_PAT_VALUE"


def auth_mode() -> str:
    """Return 'oauth' or 'pat'.

    'pat' only when STEWARD_AUTH=pat. Unset means 'oauth' even if PAT variables
    exist, so a PAT never takes over sign-in by accident (see the module docstring).
    """
    _load_env()
    requested = (os.environ.get("STEWARD_AUTH") or "").strip().lower()
    if not requested:
        return "oauth"
    if requested not in AUTH_MODES:
        sys.exit(f"ERROR: STEWARD_AUTH must be one of {AUTH_MODES}, got {requested!r}")
    return requested


def _pat_credentials() -> tuple[str, str]:
    """Return (token name, token secret). Exits naming only the missing variables."""
    _load_env()
    name = os.environ.get(PAT_NAME_VAR) or ""
    value = os.environ.get(PAT_VALUE_VAR) or ""
    missing = [var for var, val in ((PAT_NAME_VAR, name), (PAT_VALUE_VAR, value)) if not val]
    if missing:
        sys.exit(f"ERROR: STEWARD_AUTH=pat requires env vars: {', '.join(missing)}")
    return name, value


def _require_https(server_url: str) -> None:
    """PAT mode only: refuse a SERVER that is not https:// before any network call.

    tableauserverclient prepends http:// to a scheme-less address, which would send
    the long-lived PAT secret in clear text. The message names only the scheme.

    The test is a case-sensitive prefix match on purpose: tableauserverclient decides
    with the same test, so "HTTPS://host" would also get http:// prepended.
    """
    if not server_url.startswith("https://"):
        scheme = urllib.parse.urlsplit(server_url).scheme if "://" in server_url else ""
        shown = f"{scheme}://" if scheme else "no scheme"
        raise SystemExit(
            f"[auth] ERROR: STEWARD_AUTH=pat requires SERVER to start with https:// (got {shown})"
        )


def _redact(text: str, secrets_: list[str]) -> str:
    """Mask secret values in text that is about to be printed."""
    for s in secrets_:
        if s:
            text = text.replace(s, "***")
    return text


def load_credentials() -> dict:
    _load_env()

    server_url = (os.environ.get("SERVER") or "").rstrip("/")
    if not server_url:
        sys.exit("ERROR: Missing required env var: SERVER")

    return {
        "server_url": server_url,
        "site_name":  os.environ.get("SITE_NAME", ""),
        "port":       int(os.environ.get("OAUTH_CALLBACK_PORT", DEFAULT_CALLBACK_PORT)),
    }


# ----- PKCE -----
def _pkce_pair() -> tuple[str, str]:
    verifier = base64.urlsafe_b64encode(secrets.token_bytes(64)).rstrip(b"=").decode()
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
        .rstrip(b"=")
        .decode()
    )
    return verifier, challenge


# ----- Local callback listener -----
class _CallbackResult:
    def __init__(self):
        self.code: str | None = None
        self.error: str | None = None
        self.event = threading.Event()


def _make_callback_handler(expected_state: str, result: _CallbackResult):
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path != "/Callback":
                self.send_response(404)
                self.end_headers()
                return
            query = urllib.parse.parse_qs(parsed.query)
            received_state = (query.get("state") or [None])[0]
            if received_state != expected_state:
                result.error = f"state mismatch: expected {expected_state!r}, got {received_state!r}"
            else:
                result.code = (query.get("code") or [None])[0]
                if "error" in query:
                    result.error = (query.get("error") or [None])[0]
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(
                b"<html><body><h2>OAuth callback received.</h2>"
                b"<p>You can close this tab and return to your terminal.</p></body></html>"
            )
            result.event.set()

        def log_message(self, *_args, **_kwargs):
            return

    return Handler


# ----- raw HTTP helpers (stdlib only) -----
def _http_post_form(url: str, body: dict[str, str], timeout: int = 30) -> dict:
    data = urllib.parse.urlencode(body).encode()
    req = urllib.request.Request(
        url=url,
        data=data,
        method="POST",
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "User-Agent": USER_AGENT,
            "Accept": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        body_text = e.read().decode(errors="replace")
        raise SystemExit(f"[auth] ERROR: POST {url} -> HTTP {e.code}\nbody: {body_text}")


def _http_get_json(url: str, headers: dict[str, str], timeout: int = 30) -> dict:
    req = urllib.request.Request(url=url, method="GET", headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        body_text = e.read().decode(errors="replace")
        raise SystemExit(f"[auth] ERROR: GET {url} -> HTTP {e.code}\nbody: {body_text}")


def _probe_session(server_url: str, api_version: str, access_token: str) -> dict | None:
    """Best-effort liveness check. Returns sessions/current JSON on 200, None otherwise."""
    req = urllib.request.Request(
        url=f"{server_url}/api/{api_version}/sessions/current",
        method="GET",
        headers={
            "Accept": "application/json",
            "X-Tableau-Auth": access_token,
            "User-Agent": USER_AGENT,
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return json.loads(resp.read().decode())
    except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError):
        return None


# Sign-out is best effort: never let an unresponsive server hang logout or process exit.
SIGN_OUT_TIMEOUT_SECONDS = 10


def _new_server(server_url: str, timeout: int | None = None) -> "TSC.Server":
    """TSC.Server pinned to the highest REST API version the server supports.

    Calls use_server_version() explicitly: from tableauserverclient 0.41 the
    constructor flag no longer resolves the version up front, so `server.version`
    would stay at the 2.4 default and every REST call built from it would 404.
    The call fetches /api/<x>/serverinfo unauthenticated. `timeout` (seconds)
    applies to that call and to every later request made through this server.
    """
    server = TSC.Server(server_url)
    if timeout:
        server.add_http_options({"timeout": timeout})
    server.use_server_version()
    return server


# ----- Session cache (per-user, outside any repository) -----
CACHE_DIR_NAME = "tableau-datasource-steward"


def _cache_path() -> Path:
    """Per-user cache file. Kept outside the plugin dir so plugin updates do not drop it,
    and outside the caller's repository so the raw access_token is never committed.

    Override the directory with STEWARD_AUTH_CACHE_DIR.
    """
    override = os.environ.get("STEWARD_AUTH_CACHE_DIR")
    if override:
        base = Path(override).expanduser()
    elif os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local") / CACHE_DIR_NAME
    else:
        base = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / CACHE_DIR_NAME
    return base / "session.json"


def _load_cached_session(server_url: str, site_name: str, api_version: str) -> dict | None:
    """Return {access_token, user_id} if cache matches (server, site) and token is still alive."""
    path = _cache_path()
    if not path.exists():
        return None
    try:
        cache = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as e:
        print(f"[auth] cache unreadable, ignoring: {e}", file=sys.stderr)
        return None
    if cache.get("server_url") != server_url or cache.get("site_name") != site_name:
        return None
    access_token = cache.get("access_token")
    if not access_token:
        return None
    session = _probe_session(server_url, api_version, access_token)
    if session is None:
        print("[auth] cached token rejected by server, will re-auth", file=sys.stderr)
        try:
            path.unlink()
        except OSError:
            pass
        return None
    user_id = session["session"]["user"]["id"]
    print(f"[auth] reused cached session (user_id={user_id})", file=sys.stderr)
    return {"access_token": access_token, "user_id": user_id}


def _save_session(server_url: str, site_name: str, access_token: str) -> None:
    path = _cache_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    payload = {
        "server_url": server_url,
        "site_name": site_name,
        "access_token": access_token,
    }
    # Create with 0o600 up front so the token is never readable by others, even briefly.
    # Remove any leftover tmp first: the mode argument only applies when the file is created.
    tmp.unlink(missing_ok=True)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(json.dumps(payload, indent=2))
    os.replace(tmp, path)
    print(f"[auth] cached session at {path}", file=sys.stderr)


# ----- OAuth authorization_code (PKCE) flow -----
def _run_oauth_flow(server_url: str, site_name: str, port: int) -> str:
    """Drive PKCE browser sign-in. Returns access_token (3-part `id1|id2|site-luid`)."""
    redirect_uri = f"http://127.0.0.1:{port}/Callback"
    verifier, challenge = _pkce_pair()
    state = secrets.token_urlsafe(32)
    client_id = str(uuid.uuid4())
    device_id = str(uuid.uuid4())

    result = _CallbackResult()
    handler_cls = _make_callback_handler(state, result)
    httpd = socketserver.TCPServer(("127.0.0.1", port), handler_cls)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    print(f"[auth] callback listener: http://127.0.0.1:{port}/Callback", file=sys.stderr)

    auth_params = {
        "client_id": client_id,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "response_type": "code",
        "redirect_uri": redirect_uri,
        "state": state,
        "device_id": device_id,
        "device_name": "tableau-datasource-steward (python)",
        "target_site": site_name,
        "client_type": CLIENT_TYPE,
    }
    auth_url = f"{server_url}/oauth2/v1/auth?" + urllib.parse.urlencode(auth_params)
    print("[auth] opening browser for sign-in...", file=sys.stderr)
    webbrowser.open(auth_url)

    print(f"[auth] waiting for callback (up to {OAUTH_TIMEOUT_SECONDS}s)...", file=sys.stderr)
    received = result.event.wait(timeout=OAUTH_TIMEOUT_SECONDS)
    httpd.shutdown()
    httpd.server_close()
    if not received:
        raise SystemExit("[auth] ERROR: timeout waiting for OAuth callback")
    if result.error or not result.code:
        raise SystemExit(f"[auth] ERROR: callback error: {result.error!r}")

    token = _http_post_form(
        f"{server_url}/oauth2/v1/token",
        {
            "grant_type": "authorization_code",
            "code": result.code,
            "code_verifier": verifier,
            "redirect_uri": redirect_uri,
            "client_id": client_id,
        },
    )
    access_token = token["access_token"]
    print(f"[auth] access_token acquired (expires_in={token.get('expires_in')})", file=sys.stderr)
    return access_token


def _derive_site_luid(access_token: str) -> str:
    parts = access_token.split("|")
    if len(parts) != 3:
        raise SystemExit(
            f"[auth] ERROR: unexpected access_token shape (expected 3 parts, got {len(parts)})"
        )
    return parts[2]


def _fetch_user_id(server_url: str, api_version: str, access_token: str) -> str:
    session = _http_get_json(
        f"{server_url}/api/{api_version}/sessions/current",
        headers={
            "Accept": "application/json",
            "X-Tableau-Auth": access_token,
            "User-Agent": USER_AGENT,
        },
    )
    return session["session"]["user"]["id"]


@contextlib.contextmanager
def signed_in_server(interactive: bool = True):
    """Yield a signed-in TSC.Server (`.version`, `.site_id`, `.auth_token` usable).

    The mode comes from auth_mode(): see the module docstring.
    interactive=False never opens a browser: in OAuth mode without a live cached
    session it raises SystemExit instead (for optional, report-only lookups that
    must not wait for a person). PAT mode signs in the same way either way.
    """
    if auth_mode() == "pat":
        with _pat_signed_in_server() as server:
            yield server
    else:
        with _oauth_signed_in_server(interactive) as server:
            yield server


def _pat_sign_in(server_url: str, site_name: str) -> "TSC.Server":
    """Sign in with the PAT from the environment. Never caches the secret or the session token.

    Tableau invalidates the earlier session when the same PAT signs in again, so
    concurrent runs sharing one PAT sign each other out, and so do steward and a
    Tableau MCP server using the same PAT. Give each concurrent runner (and the MCP
    server) its own PAT.
    """
    _require_https(server_url)
    name, value = _pat_credentials()
    server = _new_server(server_url)
    auth = TSC.PersonalAccessTokenAuth(name, value, site_id=site_name)
    try:
        server.auth.sign_in(auth)
    except Exception as e:  # TSC raises several types; report without echoing the secret
        raise SystemExit(
            f"[auth] ERROR: PAT sign-in failed ({type(e).__name__}): {_redact(str(e), [value])}"
        ) from None
    return server


def _pat_sign_out(server: "TSC.Server") -> None:
    token = server.auth_token
    try:
        server.add_http_options({"timeout": SIGN_OUT_TIMEOUT_SECONDS})
        server.auth.sign_out()
        print("[auth] signed out (pat)", file=sys.stderr)
    except Exception as e:
        print(
            f"[auth] sign_out best-effort failed ({type(e).__name__}): "
            f"{_redact(str(e), [token or ''])}",
            file=sys.stderr,
        )


@contextlib.contextmanager
def _pat_signed_in_server():
    """PAT mode: sign in on entry, sign out on exit. Nothing is written to the cache."""
    creds = load_credentials()
    site_name = creds["site_name"]
    server = _pat_sign_in(creds["server_url"], site_name)
    print(
        f"[auth] signed in (pat): site_name={site_name!r} site_luid={server.site_id} "
        f"user_id={server.user_id}",
        file=sys.stderr,
    )
    try:
        yield server
    finally:
        _pat_sign_out(server)


@contextlib.contextmanager
def _oauth_signed_in_server(interactive: bool = True):
    """OAuth mode: yield a TSC.Server bound to a Tableau Cloud access_token.

    Reuses a cached token from the per-user cache (see _cache_path) when one is alive;
    otherwise runs OAuth (PKCE) browser sign-in and caches the result. Does NOT
    sign out on exit — run this script with `logout` to invalidate.
    """
    creds = load_credentials()
    server_url = creds["server_url"]
    site_name = creds["site_name"]
    port = creds["port"]

    server = _new_server(server_url)
    api_version = server.version

    cached = _load_cached_session(server_url, site_name, api_version)
    if cached:
        access_token = cached["access_token"]
        user_id = cached["user_id"]
        site_luid = _derive_site_luid(access_token)
    elif not interactive:
        raise SystemExit("[auth] no live cached session; browser sign-in skipped (interactive=False)")
    else:
        access_token = _run_oauth_flow(server_url, site_name, port)
        site_luid = _derive_site_luid(access_token)
        user_id = _fetch_user_id(server_url, api_version, access_token)
        _save_session(server_url, site_name, access_token)

    server._set_auth(site_luid, user_id, access_token, site_url=site_name)
    print(
        f"[auth] signed in: site_name={site_name!r} site_luid={site_luid} user_id={user_id}",
        file=sys.stderr,
    )

    yield server


# ----- CLI: logout / status -----
def _cli_logout() -> int:
    """Remove any OAuth session cache regardless of mode, then report the PAT mode note."""
    _remove_oauth_cache()  # before auth_mode(): an invalid STEWARD_AUTH must not keep the cache
    if auth_mode() == "pat":
        print("[auth] mode: pat (nothing cached; each run signs out on exit)")
    return 0


def _remove_oauth_cache() -> None:
    """Sign the cached OAuth session out (best effort) and delete the cache file."""
    path = _cache_path()
    if not path.exists():
        print("[auth] no cached session to remove")
        return
    try:
        cache = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        cache = None
    if cache:
        server_url = cache.get("server_url")
        access_token = cache.get("access_token")
        if server_url and access_token:
            try:
                tmp_server = _new_server(server_url, timeout=SIGN_OUT_TIMEOUT_SECONDS)
                api_version = tmp_server.version
                req = urllib.request.Request(
                    url=f"{server_url}/api/{api_version}/auth/signout",
                    method="POST",
                    headers={
                        "X-Tableau-Auth": access_token,
                        "User-Agent": USER_AGENT,
                    },
                )
                with urllib.request.urlopen(req, timeout=SIGN_OUT_TIMEOUT_SECONDS):
                    pass
                print("[auth] server-side sign_out OK")
            except Exception as e:
                print(f"[auth] server-side sign_out best-effort failed: {e}")
    path.unlink()
    print(f"[auth] deleted cache: {path}")


def _cli_status_pat() -> int:
    """Verify the PAT by signing in and out. Prints no secret values."""
    _pat_credentials()  # fail early, naming only the missing variables
    creds = load_credentials()
    print(f"server_url: {creds['server_url']}")
    print(f"site_name: {creds['site_name']!r}")
    server = _pat_sign_in(creds["server_url"], creds["site_name"])
    user_id = server.user_id
    _pat_sign_out(server)
    print(f"status: pat sign-in OK (user_id={user_id})")
    return 0


def _cli_status() -> int:
    mode = auth_mode()
    print(f"mode: {mode}")
    if mode == "pat":
        return _cli_status_pat()
    path = _cache_path()
    print(f"cache path: {path}")
    if not path.exists():
        # 機械前チェック（バッチが実行可否を exit code で判定する）用に非 0 を返す。
        # このまま signed_in_server() を呼ぶとブラウザ待ちでハングするため。
        print("status: no cached session")
        return 1
    try:
        cache = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as e:
        print(f"status: unreadable ({e})")
        return 1
    server_url = cache.get("server_url")
    site_name = cache.get("site_name")
    access_token = cache.get("access_token")
    print(f"server_url: {server_url}")
    print(f"site_name: {site_name!r}")
    if not (server_url and access_token):
        print("status: malformed cache")
        return 1
    tmp_server = _new_server(server_url)
    session = _probe_session(server_url, tmp_server.version, access_token)
    if session is None:
        print("status: expired or invalid (next signed_in_server() will re-auth)")
        return 1
    user_id = session["session"]["user"]["id"]
    print(f"status: alive (user_id={user_id})")
    return 0


def _main(argv: list[str]) -> int:
    if len(argv) < 2 or argv[1] not in ("logout", "status"):
        print("usage: tableau_auth.py {logout|status}", file=sys.stderr)
        return 2
    if argv[1] == "logout":
        return _cli_logout()
    return _cli_status()


if __name__ == "__main__":
    sys.exit(_main(sys.argv))
