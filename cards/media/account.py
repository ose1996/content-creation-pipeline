"""Metricool, called by plain code (ADR-0030). The admin signs in once in the browser; the login is renewed here and kept in metricool.json,
readable by this user only. No model is involved, so a call is made exactly as given, or it isn't made and this says so.

NotSent: nothing reached Metricool. Refused: Metricool said no. Unclear: it may have gone through, so it is never made again blindly.
"""
import base64
import fcntl
import hashlib
import http.client
import http.server
import json
import os
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser

from cards.db import server

URL = os.environ.get("CARDS_METRICOOL_API") or "https://ai.metricool.com/mcp"
AUTH = os.environ.get("CARDS_METRICOOL_AUTH") or "https://app.metricool.com/oauth"
VERSION = "2025-06-18"
TRIES = (0, 2, 10)                          # seconds before each try, only while it is certain that nothing was sent
AGAIN = "Metricool needs you to sign in again. On the Mac: cards metricool connect"


class NotSent(ValueError):
    pass


class Refused(ValueError):
    pass


class Unclear(Exception):
    pass


class _Stay(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a):          # the login never follows a redirect to somewhere else
        return None


_open = urllib.request.build_opener(_Stay).open
_session: dict = {}


def path():
    return server.home() / "metricool.json"


def _load() -> dict:
    try:
        return json.loads(path().read_text())
    except FileNotFoundError:
        raise NotSent(AGAIN) from None


def _save(login: dict) -> None:
    part = path().with_suffix(".part")
    fd = os.open(part, os.O_CREAT | os.O_TRUNC | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(login, f)
        f.flush()
        os.fsync(f.fileno())
    part.replace(path())


def _form(where: str, fields: dict) -> dict:
    req = urllib.request.Request(f"{AUTH}/{where}", data=urllib.parse.urlencode(fields).encode(), headers={"Accept": "application/json"})
    with _open(req, timeout=30) as r:
        return json.load(r)


def _keep(client: str, got: dict, before: str | None = None) -> dict:
    login = {"client": client, "access": got["access_token"], "refresh": got.get("refresh_token") or before,
             "until": time.time() + float(got.get("expires_in") or 3600)}
    _save(login)
    return login


def token(refused: str | None = None) -> str:
    """A login that works now. refused: the one the server just turned down. One process renews it at a time, since each renewal may end the last."""
    with open(path().with_suffix(".lock"), "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        login = _load()
        if login["access"] != refused and login["until"] > time.time() + 60:
            return login["access"]
        if not login.get("refresh"):
            raise NotSent(AGAIN)
        try:
            return _keep(login["client"], _form("token", {"grant_type": "refresh_token", "refresh_token": login["refresh"], "client_id": login["client"],
                                                          "resource": URL}), login["refresh"])["access"]
        except urllib.error.HTTPError as e:
            raise NotSent(AGAIN if e.code in (400, 401, 403) else f"Metricool's sign-in is not working right now (HTTP {e.code})") from None
        except (OSError, http.client.HTTPException, ValueError, KeyError) as e:
            raise NotSent(f"Metricool's sign-in could not be reached: {type(e).__name__}") from None


def _post(message: dict, access: str, wait: float):
    headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream", "Authorization": f"Bearer {access}"}
    if _session:
        headers |= {"MCP-Protocol-Version": _session["version"], **({"Mcp-Session-Id": _session["id"]} if _session["id"] else {})}
    return _open(urllib.request.Request(URL, data=json.dumps({"jsonrpc": "2.0", **message}).encode(), headers=headers), timeout=wait)


def _reply(r, number: int) -> dict:
    """The answer to one message: plain JSON, or the event in a stream that carries it."""
    if r.headers.get_content_type() != "text/event-stream":
        return json.load(r)
    data = []
    for raw in r:
        line = raw.decode().rstrip("\r\n")
        if line.startswith("data:"):
            data.append(line[5:].lstrip())
        elif not line and data:
            message, data = json.loads("\n".join(data)), []
            if message.get("id") == number:
                return message
    raise ValueError("the stream ended without an answer")


def ready() -> str:
    """Opens a session and returns the login. Anything wrong here means that nothing was sent."""
    why = ""
    for wait in TRIES:
        time.sleep(wait)
        access = token()
        for again in (False, True):
            if again:
                access = token(refused=access)
            try:
                if _session.get("access") == access:
                    return access
                _session.clear()
                with _post({"id": 1, "method": "initialize", "params": {"protocolVersion": VERSION, "capabilities": {},
                                                                        "clientInfo": {"name": "mcp-client", "version": "1"}}}, access, 30) as r:
                    got = _reply(r, 1)["result"]
                    _session.update(access=access, id=r.headers.get("Mcp-Session-Id"), version=got.get("protocolVersion") or VERSION)
                _post({"method": "notifications/initialized"}, access, 30).close()
                return access
            except urllib.error.HTTPError as e:
                _session.clear()
                why = f"HTTP {e.code}"
                if e.code != 401:
                    break
                if again:
                    raise NotSent(AGAIN) from None
            except (OSError, http.client.HTTPException, ValueError, KeyError) as e:
                _session.clear()
                why = type(e).__name__
                break
    raise NotSent(f"Metricool could not be reached ({why}), so nothing was sent")


def call(tool: str, args: dict, wait: float = 600) -> dict:
    """Makes one call and returns Metricool's answer."""
    for again in (False, True):
        access = ready()
        try:
            with _post({"id": 2, "method": "tools/call", "params": {"name": tool, "arguments": args}}, access, wait) as r:
                got = _reply(r, 2)
            break
        except urllib.error.HTTPError as e:
            _session.clear()
            if e.code in (401, 404) and not again:               # the login or the session had just ended: turned away at the door
                if e.code == 401:
                    token(refused=access)
                continue
            if e.code in (400, 401, 403, 404, 413, 429):
                raise NotSent(f"Metricool turned the call away (HTTP {e.code}), so nothing was made") from None
            raise Unclear(f"Metricool answered HTTP {e.code}") from None
        except (OSError, http.client.HTTPException, ValueError) as e:
            _session.clear()
            raise Unclear(f"Metricool's answer never came ({type(e).__name__})") from None
    if "error" in got:
        raise Refused(f"Metricool refused: {str(got['error'].get('message'))[:300]}")
    result = got.get("result") or {}
    text = "".join(c.get("text", "") for c in result.get("content") or [])
    if result.get("isError"):
        raise Refused(f"Metricool refused: {text[:300]}")
    try:
        return json.loads(text)
    except ValueError:
        raise Unclear(f"Metricool's answer was not understood: {text[:300]}") from None


def connect(browse=webbrowser.open, patience: float = 300) -> None:
    """The admin signs in at Metricool in the browser, which hands a one-time code back to this Mac."""
    got, state, verifier = {}, secrets.token_urlsafe(24), secrets.token_urlsafe(48)

    class Back(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            asked = urllib.parse.urlparse(self.path)
            q = {k: v[0] for k, v in urllib.parse.parse_qs(asked.query).items()}
            ours = asked.path == "/callback" and secrets.compare_digest(q.get("state", ""), state)
            if ours:
                got.update(q)
            self.send_response(200 if ours else 404)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            if ours:
                self.wfile.write(b"You can close this page." if "code" in q else b"Metricool did not allow it. Nothing was changed.")

        def log_message(self, *a):
            pass

    with http.server.HTTPServer(("127.0.0.1", 0), Back) as back:
        here = f"http://127.0.0.1:{back.server_address[1]}/callback"
        req = urllib.request.Request(f"{AUTH}/register", headers={"Content-Type": "application/json"}, data=json.dumps({
            "client_name": "MCP client", "redirect_uris": [here], "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"],
            "token_endpoint_auth_method": "none", "scope": "mcp:read mcp:write"}).encode())
        with _open(req, timeout=30) as r:
            client = json.load(r)["client_id"]
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        browse(f"{AUTH}/authorize?" + urllib.parse.urlencode({
            "response_type": "code", "client_id": client, "redirect_uri": here, "scope": "mcp:read mcp:write", "state": state,
            "code_challenge": challenge, "code_challenge_method": "S256", "resource": URL}))
        until = time.monotonic() + patience
        while not got and time.monotonic() < until:
            back.timeout = max(0.1, until - time.monotonic())
            back.handle_request()
    if "code" not in got:
        raise NotSent("Nobody allowed it in the browser in time" if not got else f"Metricool did not allow it: {got.get('error', 'no reason given')}")
    _keep(client, _form("token", {"grant_type": "authorization_code", "code": got["code"], "redirect_uri": here, "client_id": client,
                                  "code_verifier": verifier, "resource": URL}))
    _session.clear()
    ready()
