"""The MCP server over Streamable HTTP: POST /mcp with a personal access token.

    Authorization: Bearer pwa_...

The token, made by its owner on their People page, decides who the server acts
as and whether change tools are offered (see pwa/tokens.py).  Signing in on the
web (a cookie, CILogon) counts for nothing here, so a web page cannot be made to
call this endpoint on a visitor's behalf; Apache must pass the Authorization
header through and must not ask for its own sign-in on /mcp (deploy/apache-pwa.conf).

Each POST carries one JSON-RPC message and gets one JSON reply (or 202 for a
notification).  The server keeps no state between requests, so there is no
session id and no event stream; GET is answered 405 as the specification allows.
"""
from urllib.parse import urlsplit

from flask import Blueprint, Response, current_app, g, jsonify, request

from .. import mcp, tokens

bp = Blueprint("mcp_http", __name__)

REALM = 'Bearer realm="pwa-next MCP"'


def _rpc_error(status, code, message, headers=None):
    resp = jsonify({"jsonrpc": "2.0", "id": None, "error": {"code": code, "message": message}})
    resp.status_code = status
    for k, v in (headers or {}).items():
        resp.headers[k] = v
    return resp


def _origin_allowed(origin):
    """Requests from web pages carry Origin; only this site's own pages (or listed ones) may call."""
    if not origin or origin == "null":
        return not origin
    allowed = current_app.config.get("MCP_ORIGINS") or ()
    if origin.rstrip("/") in allowed:
        return True
    return urlsplit(origin).netloc.lower() == request.host.lower()


@bp.route("/mcp", methods=["GET", "POST", "DELETE"])
def endpoint():
    if request.method != "POST":
        return Response("This MCP endpoint takes POST requests only.\n", 405, {"Allow": "POST"},
                        mimetype="text/plain")
    if not _origin_allowed(request.headers.get("Origin")):
        return _rpc_error(403, -32600, "Requests from other web sites are not accepted.")
    scheme, _, text = (request.headers.get("Authorization") or "").partition(" ")
    tok = tokens.verify(g.db, text.strip()) if scheme.lower() == "bearer" else None
    if tok is None:
        challenge = REALM + (', error="invalid_token"' if scheme else "")
        return _rpc_error(401, -32001, "A valid personal access token is needed (Authorization: Bearer pwa_...). "
                                       "Make one on your page under Access in pwa-next.",
                          {"WWW-Authenticate": challenge})
    version = request.headers.get("MCP-Protocol-Version")
    if version and version not in mcp.PROTOCOL_VERSIONS:
        return _rpc_error(400, -32600, "Unsupported MCP-Protocol-Version %s; this server speaks %s." % (
            version, ", ".join(mcp.PROTOCOL_VERSIONS)))
    msg = request.get_json(force=True, silent=True)
    if msg is None:
        return _rpc_error(400, -32700, "Parse error")
    if isinstance(msg, list):
        return _rpc_error(400, -32600, "Batches are not supported")
    server = mcp.Server(current_app.extensions["pwa_session"], dict(current_app.config), user_id=tok.user_id,
                        allow_changes=tok.can_change, via="MCP token “%s”" % tok.name)
    reply = server.handle(msg)
    if reply is None:                       # a notification or a response from the client
        return Response(status=202)
    return jsonify(reply)
