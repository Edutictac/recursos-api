#!/usr/bin/env python3
"""Generate thumbnails for indexed activities that have no source image.

It never edits the catalogue: successful captures are recorded in an override
map that the exporter and the API apply. Teacher links (any public web) are
captured through a temporary proxy that only reaches public addresses. Teacher packages are rendered offline from their
stored ZIP; H5P, EduCrea and legacy JClic pages are rendered through a local
allowlist proxy. State and failures are kept for monitoring.
"""
import argparse
import hashlib
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time

HERE = Path(__file__).resolve().parent
DEFAULT_DB = "/srv/recursos-api/recursos.db"
DEFAULT_IMAGES = "/srv/recursos-api/game-images"
DEFAULT_OVERRIDES = "/srv/recursos-api/image-overrides.json"
DEFAULT_STATE = "/srv/recursos-api/capture-state.json"
DEFAULT_PACKAGES = "/srv/recursos-api/packages"
DEFAULT_IMAGE = "recursos-capture-offline:local"
OPEN_PROVIDERS = {"teacher-link"}
GEMINI_SHARE = ("https://share.gemini.google/", "https://gemini.google.com/share/")
NOT_RESOURCE_EXIT = 3


class NotResource(Exception):
    """L'enllaç no porta a un recurs educatiu (p. ex. una conversa de Gemini compartida)."""
REMOTE_HOSTS = {
    "h5p": {"hub-api.h5p.org"},
    "edutictac-educrea": {"recursos.edutictac.es"},
    "legacy": {"jclic.edutictac.es", "clic.xtec.cat"},
}


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def atomic_json(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=".capture-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2)
        os.chmod(temporary, 0o644)
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def load_json(path: Path, default: dict) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return default
    return value if isinstance(value, dict) else default


def candidates(db: Path, providers: set[str], overrides: dict, failures: dict, limit: int) -> tuple[list[dict], int]:
    connection = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    placeholders = ",".join("?" for _ in providers)
    rows = connection.execute(
        "SELECT provider, external_id, play_url, format, metadata_json, indexed_at "
        f"FROM resources WHERE active=1 AND thumbnail_url='' AND provider IN ({placeholders}) "
        "ORDER BY indexed_at DESC, id DESC",
        tuple(sorted(providers)),
    ).fetchall()
    connection.close()
    allowed = []
    for row in rows:
        key = f"{row['provider']}:{row['external_id']}"
        if key in overrides:
            continue
        if row["provider"] in OPEN_PROVIDERS:
            url = row["play_url"] or ""
            if not (url.startswith("https://") or url.startswith("http://")):
                continue
        elif row["provider"] != "teacher-package":
            hosts = REMOTE_HOSTS.get(row["provider"], set())
            url = row["play_url"] or ""
            if not hosts or not any(url.startswith(f"https://{host}/") for host in hosts):
                continue
        failed = failures.get(key) or {}
        if int(failed.get("attempts", 0)) >= 3:
            try:
                recent = datetime.fromisoformat(failed.get("last_at", "")) > datetime.now(timezone.utc) - timedelta(days=14)
            except ValueError:
                recent = False
            if recent:
                continue
        allowed.append(dict(row))
    return allowed[:limit], len(allowed)


class OpenProxy:
    """Proxy temporal cap a qualsevol adreça pública, només mentre dura el lot."""

    def __init__(self, port: int):
        self.port, self.process = port, None

    def address(self) -> str:
        if self.process is None:
            env = {"PATH": os.environ.get("PATH", ""), "PROXY_ALLOW_ANY_PUBLIC": "1", "PROXY_PORT": str(self.port)}
            self.process = subprocess.Popen([sys.executable, str(HERE / "allowlist-proxy.py")], env=env,
                                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            time.sleep(1)
            if self.process.poll() is not None:
                raise RuntimeError("no s'ha pogut obrir el proxy temporal")
        return f"127.0.0.1:{self.port}"

    def close(self) -> None:
        if self.process is not None:
            self.process.terminate()
            try:
                self.process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.process.kill()


def capture_one(item: dict, destination: Path, image: str, packages: Path, proxy: str, timeout: int,
                open_proxy: "OpenProxy | None" = None) -> None:
    provider = item["provider"]
    key = f"{provider}:{item['external_id']}"
    temporary = destination.with_name(f".{destination.name}.{os.getpid()}.tmp")
    temporary.unlink(missing_ok=True)
    try:
        if provider == "teacher-package":
            metadata = json.loads(item.get("metadata_json") or "{}")
            name = str(metadata.get("storage_name", ""))
            if not name or "/" in name:
                raise ValueError("el paquete no tiene archivo local")
            package = packages / name
            if not package.is_file():
                raise ValueError("el archivo del paquete no existe")
            command = [sys.executable, str(HERE / "capture-offline.py"), str(package), str(temporary),
                       "--image", image, "--timeout", str(timeout)]
        elif provider in OPEN_PROVIDERS:
            if open_proxy is None:
                raise ValueError("proxy obert no configurat")
            if item["play_url"].startswith(GEMINI_SHARE):
                # Les aplicacions compartides de Gemini demanen dos clics abans de mostrar-se.
                command = [sys.executable, str(HERE / "capture-interactive.py"), item["play_url"], str(temporary),
                           "--image", image, "--proxy", open_proxy.address(), "--timeout", str(timeout + 20)]
            else:
                command = [sys.executable, str(HERE / "capture-url.py"), item["play_url"], str(temporary),
                           "--image", image, "--proxy", open_proxy.address(), "--timeout", str(timeout), "--any-public"]
        else:
            hosts = REMOTE_HOSTS.get(provider, set())
            if not hosts or not proxy:
                raise ValueError("fuente remota no configurada")
            if not any(item.get("play_url", "").startswith(f"https://{host}/") for host in hosts):
                raise ValueError("URL fuera de los hosts permitidos")
            command = [sys.executable, str(HERE / "capture-url.py"), item["play_url"], str(temporary),
                       "--image", image, "--proxy", proxy, "--timeout", str(timeout)]
            for host in hosts:
                command += ["--allow-host", host]
        try:
            subprocess.run(command, check=True, timeout=timeout + 60,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        except subprocess.CalledProcessError as exc:
            if exc.returncode == NOT_RESOURCE_EXIT:
                lines = (exc.stdout or b"").decode("utf-8", "replace").strip().splitlines()
                raise NotResource(lines[-1].removeprefix("NO_RESOURCE: ") if lines else "no és un recurs") from None
            detail = (exc.stderr or b"").decode("utf-8", "replace").strip().splitlines()
            raise RuntimeError(detail[-1] if detail else f"código {exc.returncode}") from None
        os.replace(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default=os.environ.get("RECURSOS_DB", DEFAULT_DB))
    parser.add_argument("--images", default=os.environ.get("RECURSOS_GAME_THUMB_DIR", DEFAULT_IMAGES))
    parser.add_argument("--overrides", default=os.environ.get("RECURSOS_IMAGE_OVERRIDES", DEFAULT_OVERRIDES))
    parser.add_argument("--state", default=os.environ.get("RECURSOS_CAPTURE_STATE", DEFAULT_STATE))
    parser.add_argument("--packages", default=os.environ.get("RECURSOS_PACKAGES_DIR", DEFAULT_PACKAGES))
    parser.add_argument("--image", default=os.environ.get("RECURSOS_CAPTURE_IMAGE", DEFAULT_IMAGE))
    parser.add_argument("--proxy", default=os.environ.get("RECURSOS_CAPTURE_PROXY", "127.0.0.1:8765"))
    parser.add_argument("--open-proxy-port", type=int, default=int(os.environ.get("RECURSOS_CAPTURE_OPEN_PROXY_PORT", "8766")))
    parser.add_argument("--limit", type=int, default=int(os.environ.get("RECURSOS_CAPTURE_LIMIT", "60")))
    parser.add_argument("--timeout", type=int, default=int(os.environ.get("RECURSOS_CAPTURE_TIMEOUT", "50")))
    parser.add_argument("--provider", action="append", default=[])
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    db, images = Path(args.db), Path(args.images)
    overrides_path, state_path = Path(args.overrides), Path(args.state)
    providers = set(args.provider or REMOTE_HOSTS.keys() | {"teacher-package"} | OPEN_PROVIDERS)
    if not db.is_file():
        print(f"ERROR: no existe la base {db}", file=sys.stderr)
        return 1

    overrides = load_json(overrides_path, {})
    state = load_json(state_path, {})
    failures = state.get("failures") if isinstance(state.get("failures"), dict) else {}
    pending, total = candidates(db, providers, overrides, failures, args.limit)
    started = now()
    started_clock = time.monotonic()
    if args.dry_run:
        for item in pending:
            print(f"{item['provider']}:{item['external_id']} {item['play_url']}")
        print(f"pendientes={total} seleccionados={len(pending)}")
        return 0
    if not pending:
        state.update({"last_run": started, "pending": total, "attempted": 0, "captured": 0,
                      "failed": 0, "skipped": total, "last_result": "empty"})
        atomic_json(state_path, state)
        print(f"Sin capturas pendientes (total={total})")
        return 0

    images.mkdir(parents=True, exist_ok=True)
    captured = failed = 0
    open_proxy = OpenProxy(args.open_proxy_port)
    try:
        for item in pending:
            provider, external_id = item["provider"], item["external_id"]
            key = f"{provider}:{external_id}"
            name = hashlib.sha256(key.encode()).hexdigest()[:32] + ".png"
            destination = images / name
            try:
                capture_one(item, destination, args.image, Path(args.packages), args.proxy, args.timeout, open_proxy)
                overrides[key] = f"/api/game-thumb/{name}"
                atomic_json(overrides_path, overrides)
                failures.pop(key, None)
                captured += 1
                print(f"[capturada] {key}")
            except NotResource as exc:
                # No es torna a intentar: cal que una persona revise l'enllaç.
                failures[key] = {"attempts": 3, "last_at": now(), "not_resource": True,
                                 "url": item.get("play_url", ""), "error": str(exc)[:300]}
                failed += 1
                print(f"[no-recurs] {key}: {exc} {item.get('play_url', '')}")
            except Exception as exc:  # noqa: BLE001 - un recurso roto no detiene el lote
                previous = failures.get(key) or {}
                failures[key] = {"attempts": int(previous.get("attempts", 0)) + 1, "last_at": now(),
                                 "error": " ".join(str(exc).split())[:300]}
                failed += 1
                print(f"[fallo] {key}: {failures[key]['error']}")
            state["failures"] = failures
            state.update({"last_run": now(), "pending": total, "attempted": captured + failed,
                          "captured": captured, "failed": failed, "last_result": "running"})
            atomic_json(state_path, state)

    finally:
        open_proxy.close()

    state.update({"last_run": now(), "pending": max(0, total - captured),
                  "attempted": captured + failed, "captured": captured, "failed": failed,
                  "skipped": max(0, total - len(pending)),
                  "duration_seconds": round(time.monotonic() - started_clock, 1),
                  "last_result": "ok" if captured or not failed else "failed"})
    state["started_at"] = started
    atomic_json(state_path, state)
    print(f"capturadas={captured} fallidas={failed} pendientes={state['pending']}")
    return 0 if captured or not failed else 2


if __name__ == "__main__":
    raise SystemExit(main())
