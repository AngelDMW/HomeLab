import json
import sys
import threading
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from webapp.main import create_server  # noqa: E402


def _start_server():
    server = create_server("127.0.0.1", 0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address[:2]
    return server, f"http://{host}:{port}"


def test_health_returns_ok():
    server, base_url = _start_server()
    try:
        with urllib.request.urlopen(f"{base_url}/health", timeout=5) as response:
            assert response.status == 200
            body = json.loads(response.read())
        assert body == {"status": "ok", "service": "homelab-web"}
    finally:
        server.shutdown()
        server.server_close()


def test_index_returns_html():
    server, base_url = _start_server()
    try:
        with urllib.request.urlopen(f"{base_url}/", timeout=5) as response:
            assert response.status == 200
            assert response.headers["Content-Type"].startswith("text/html")
            body = response.read().decode("utf-8")
        assert "<title>HomeLab Web</title>" in body
        assert "9998" in body
    finally:
        server.shutdown()
        server.server_close()


def test_unknown_path_returns_404():
    server, base_url = _start_server()
    try:
        try:
            urllib.request.urlopen(f"{base_url}/missing", timeout=5)
        except urllib.error.HTTPError as error:
            assert error.code == 404
            body = json.loads(error.read())
            assert body["status"] == "not_found"
        else:  # pragma: no cover - defensive
            raise AssertionError("expected HTTP 404 for unknown path")
    finally:
        server.shutdown()
        server.server_close()
