import base64
import hmac
import sqlite3
from pathlib import Path

import anyio
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response

from .reports import report

ASSETS = {"/": "index.html", "/dashboard.css": "dashboard.css", "/dashboard.js": "dashboard.js"}
HEADERS = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; object-src 'none'",
}


class Dashboard:
    def __init__(self, app, store, index, password):
        self.app, self.store, self.index = app, store, index
        self.auth = b"Basic " + base64.b64encode(("owner:" + password).encode())

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["path"] not in (*ASSETS, "/api/usage"):
            await self.app(scope, receive, send)
            return
        req = Request(scope)
        if not hmac.compare_digest(dict(scope["headers"]).get(b"authorization", b""), self.auth):
            response = Response(status_code=401, headers={"WWW-Authenticate": 'Basic realm="Knowledge analytics"'})
        elif req.method != "GET":
            response = Response(status_code=405)
        elif scope["path"] in ASSETS:
            response = FileResponse(Path(__file__).parent / "web" / ASSETS[scope["path"]])
        else:
            q = req.query_params
            try:
                response = JSONResponse(
                    await anyio.to_thread.run_sync(
                        report,
                        self.store,
                        self.index,
                        int(q.get("days", "30")),
                        q.get("project", ""),
                        q.get("parent", ""),
                        q.get("memory", "all"),
                    )
                )
            except ValueError:
                response = JSONResponse({"error": "Check the filters and parent note."}, status_code=400)
            except sqlite3.Error:
                response = JSONResponse({"error": "Analytics unavailable."}, status_code=503)
        response.headers.update(HEADERS)
        await response(scope, receive, send)
