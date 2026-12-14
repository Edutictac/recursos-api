#!/usr/bin/env python3
"""Loopback service that checks a shared Gemini link before it is published.

POST /check {"url": "...", "key": "<thumbnail key>"} opens the link with
capture-interactive.py (isolated Chromium, proxy to public addresses only) and
answers {"ok": true, "thumbnail": "/api/game-thumb/<name>.png"} for an app, or
{"ok": false, "reason": "not_resource"} for a shared conversation. Only listens
on 127.0.0.1; at most two checks run at the same time.
"""
import hashlib
import importlib.util
import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import subprocess
import sys
import threading
import time

HERE = Path(__file__).resolve().parent
PORT = int(os.environ.get("LINK_CHECK_PORT", "8768"))
PROXY_PORT = int(os.environ.get("LINK_CHECK_PROXY_PORT", "8769"))
IMAGES = Path(os.environ.get("RECURSOS_GAME_THUMB_DIR", "/var/lib/recursos-api/game-images"))
IMAGE = os.environ.get("RECURSOS_CAPTURE_IMAGE", "recursos-capture-offline:local")
TIMEOUT = int(os.environ.get("LINK_CHECK_TIMEOUT", "70"))
SLOTS = threading.BoundedSemaphore(2)

spec = importlib.util.spec_from_file_location("capture_interactive", HERE / "capture-interactive.py")
capture_interactive = importlib.util.module_from_spec(spec)
spec.loader.exec_module(capture_interactive)


def start_proxy() -> subprocess.Popen:
    env = {"PATH": os.environ.get("PATH", ""), "PROXY_ALLOW_ANY_PUBLIC": "1", "PROXY_PORT": str(PROXY_PORT)}
    process = subprocess.Popen([sys.executable, str(HERE / "allowlist-proxy.py")], env=env)
    time.sleep(1)
    if process.poll() is not None:
        raise SystemExit("no s'ha pogut obrir el proxy de comprovació")
    return process


def check(url: str, key: str) -> dict:
    name = hashlib.sha256(key.encode()).hexdigest()[:32] + ".png"
    destination = IMAGES / name
    temporary = IMAGES / f".{name}.{os.getpid()}.{threading.get_ident()}.tmp"
    temporary.unlink(missing_ok=True)
    try:
        capture_interactive.capture(url, temporary, IMAGE, f"127.0.0.1:{PROXY_PORT}", TIMEOUT)
    except LookupError:
        return {"ok": False, "reason": "not_resource"}
    except Exception as exc:  # noqa: BLE001 - es comunica com a «no comprovat»
        temporary.unlink(missing_ok=True)
        return {"ok": None, "reason": "check_failed", "detail": " ".join(str(exc).split())[:200]}
    os.chmod(temporary, 0o644)
    os.replace(temporary, destination)
    return {"ok": True, "thumbnail": f"/api/game-thumb/{name}"}


class Handler(BaseHTTPRequestHandler):
    def do_POST(self):  # noqa: N802
        if self.path != "/check":
            return self.reply(404, {"detail": "not found"})
        try:
            length = int(self.headers.get("content-length") or 0)
            data = json.loads(self.rfile.read(min(length, 8192)) or b"{}")
            url, key = str(data.get("url", "")), str(data.get("key", ""))
        except (ValueError, TypeError):
            return self.reply(422, {"detail": "invalid request"})
        if not url or not key or len(key) > 200:
            return self.reply(422, {"detail": "invalid request"})
        if not SLOTS.acquire(timeout=60):
            return self.reply(503, {"ok": None, "reason": "busy"})
        try:
            result = check(url, key)
        finally:
            SLOTS.release()
        print(json.dumps({"url": url, **result}), flush=True)
        self.reply(200, result)

    def reply(self, status: int, body: dict) -> None:
        raw = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, *_):
        pass


if __name__ == "__main__":
    proxy = start_proxy()
    try:
        with ThreadingHTTPServer(("127.0.0.1", PORT), Handler) as server:
            server.serve_forever()
    finally:
        proxy.terminate()
