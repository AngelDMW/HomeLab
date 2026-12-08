"""Minimal HomeLab web service served on port 9998.

The service intentionally uses only the Python standard library so the image
stays tiny and can run on Node 2 (3.8 GiB) without extra dependencies.
"""

from __future__ import annotations

import json
import logging
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

SERVICE_NAME = "homelab-web"

INDEX_HTML = """<!DOCTYPE html>
<html lang="es">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>HomeLab Web</title>
  <style>
    :root { color-scheme: dark; }
    body {
      margin: 0;
      min-height: 100vh;
      display: grid;
      place-items: center;
      font-family: system-ui, -apple-system, "Segoe UI", sans-serif;
      background: radial-gradient(circle at top, #10243a, #05080d 70%);
      color: #e6f1ff;
    }
    main {
      padding: 2.5rem 3rem;
      border: 1px solid rgba(120, 200, 255, 0.25);
      border-radius: 1rem;
      background: rgba(8, 20, 34, 0.85);
      box-shadow: 0 20px 60px rgba(0, 0, 0, 0.45);
    }
    h1 { margin: 0 0 0.5rem; font-size: 1.6rem; }
    p { margin: 0.25rem 0; color: #9fb8d0; }
    code { color: #7ee0b0; }
  </style>
</head>
<body>
  <main>
    <h1>HomeLab Web</h1>
    <p>Servicio web operativo en el puerto <code>9998</code>.</p>
    <p>Healthcheck: <code>/health</code></p>
  </main>
</body>
</html>
"""


class WebHandler(BaseHTTPRequestHandler):
    """Serve the landing page and a JSON health endpoint."""

    server_version = "HomeLabWeb/1.0"

    def _respond(self, status: HTTPStatus, body: str, content_type: str) -> None:
        payload = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self) -> None:  # noqa: N802 - stdlib callback name
        path = self.path.split("?", 1)[0]
        if path == "/":
            self._respond(HTTPStatus.OK, INDEX_HTML, "text/html; charset=utf-8")
        elif path == "/health":
            body = json.dumps({"status": "ok", "service": SERVICE_NAME})
            self._respond(HTTPStatus.OK, body, "application/json")
        else:
            body = json.dumps({"status": "not_found", "service": SERVICE_NAME})
            self._respond(HTTPStatus.NOT_FOUND, body, "application/json")

    def log_message(self, fmt: str, *args: object) -> None:
        logging.getLogger(SERVICE_NAME).info("%s - %s", self.address_string(), fmt % args)


def create_server(host: str = "0.0.0.0", port: int = 9998) -> ThreadingHTTPServer:
    """Build (but do not start) the HTTP server.

    Passing ``port=0`` binds to an ephemeral port, which the tests use to avoid
    clashing with a real deployment.
    """

    return ThreadingHTTPServer((host, port), WebHandler)


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    server = create_server()
    logging.getLogger(SERVICE_NAME).info(
        "listening on http://%s:%s", *server.server_address[:2]
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
