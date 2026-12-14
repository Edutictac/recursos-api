#!/usr/bin/env python3
"""HTTP CONNECT proxy that only reaches explicitly allowed public hosts.

Chromium runs with this proxy and no direct name resolution, so a capture page
cannot reach localhost, private ranges or arbitrary internet hosts.
"""
import ipaddress
import os
import select
import socket
import socketserver
import sys
from urllib.parse import urlsplit

ALLOWED = {h.strip().lower() for h in os.environ.get("PROXY_ALLOW_HOSTS", "").split(",") if h.strip()}
# Per als enllaços del professorat (qualsevol web pública): mai adreces privades ni locals.
ANY_PUBLIC = os.environ.get("PROXY_ALLOW_ANY_PUBLIC") == "1"
PORT = int(os.environ.get("PROXY_PORT", "8765"))
MAX_HEADER = 64 * 1024


def safe_address(host: str, port: int) -> tuple[str, int]:
    if not ANY_PUBLIC and host.lower() not in ALLOWED:
        raise ValueError("host not allowed")
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    for family, kind, proto, _, address in infos:
        ip = ipaddress.ip_address(address[0])
        if ip.is_global:
            return address[0], address[1]
    raise ValueError("host has no public address")


def check_port(port: int) -> None:
    if port not in (80, 443):
        raise ValueError("port not allowed")


class Handler(socketserver.StreamRequestHandler):
    timeout = 30

    def handle(self):
        try:
            line = self.rfile.readline(MAX_HEADER)
            if not line or len(line) > MAX_HEADER:
                return
            method, target, _ = line.decode("latin-1").split(" ", 2)
            headers = []
            size = 0
            while True:
                item = self.rfile.readline(MAX_HEADER)
                size += len(item)
                if not item or item in (b"\r\n", b"\n") or size > MAX_HEADER:
                    break
                headers.append(item)
            if method.upper() == "CONNECT":
                host, port = target.rsplit(":", 1)
                port = int(port)
                check_port(port)
                upstream = safe_address(host, port)
                remote = socket.create_connection(upstream, timeout=15)
                self.wfile.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                self._relay(remote)
                return
            host_header = next((h.decode("latin-1").split(":", 1)[1].strip()
                                for h in headers if h.lower().startswith(b"host:")), "")
            if target.startswith("http://") or target.startswith("https://"):
                parts = urlsplit(target)
                host, port = parts.hostname or "", parts.port or (443 if parts.scheme == "https" else 80)
                path = parts.path or "/"
                if parts.query:
                    path += "?" + parts.query
            else:
                host, port, path = host_header, 80, target
            check_port(port)
            upstream = safe_address(host, port)
            remote = socket.create_connection(upstream, timeout=15)
            remote.sendall(f"{method} {path} HTTP/1.1\r\n".encode("latin-1"))
            for header in headers:
                if not header.lower().startswith(b"proxy-"):
                    remote.sendall(header)
            remote.sendall(b"\r\n")
            self._relay(remote)
        except Exception as exc:  # noqa: BLE001 - denied or unreachable
            sys.stderr.write(f"denied: {exc}\n")
            try:
                self.wfile.write(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n")
            except OSError:
                pass

    def _relay(self, remote: socket.socket) -> None:
        sockets = [self.connection, remote]
        try:
            while True:
                readable, _, _ = select.select(sockets, [], [], 30)
                if not readable:
                    break
                for source in readable:
                    data = source.recv(65536)
                    if not data:
                        return
                    (remote if source is self.connection else self.connection).sendall(data)
        finally:
            remote.close()


class Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


if __name__ == "__main__":
    if not ALLOWED and not ANY_PUBLIC:
        raise SystemExit("PROXY_ALLOW_HOSTS is empty")
    with Server(("127.0.0.1", PORT), Handler) as server:
        server.serve_forever()
