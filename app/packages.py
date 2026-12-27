"""Paquetes web del profesorado: HTML suelto, ZIP, SCORM, eXeLearning (.elpx) y H5P.

El docente sube un paquete y queda publicado al momento en el Banc. El servidor
solo valida y guarda el archivo; no lo descomprime ni lo sirve como web. Lo
reproduce el Visor Web-ZIP de EduTicTac (otro subdominio, sin cookies), que lo
descarga desde ``/api/packages/<id>/<hash>.<ext>``.

Cada versión se guarda por su SHA-256, así que su URL cambia al sustituir el
archivo: el visor no comprueba versiones y una URL nueva evita la copia antigua
en la caché del navegador.
"""

from __future__ import annotations

import hashlib
import io
import json
import re
import secrets
import zipfile
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from urllib.parse import quote, unquote

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse
from starlette.concurrency import run_in_threadpool

from .models import Resource
from .providers.scorm import ZipValidationError, detect_scorm_version, find_manifest, parse_imsmanifest, validate_zip
from .taxonomy import AREAS, STAGES, normalize_tag

PROVIDER = "teacher-package"
EXTENSIONS = {".html", ".htm", ".zip", ".elpx", ".h5p"}
LICENSES = {"CC BY", "CC BY-SA", "CC BY-NC", "CC BY-NC-SA", "CC0", "Dominio público"}
ID = re.compile(r"[A-Za-z0-9_-]{16,32}\Z")
FILE = re.compile(r"([a-f0-9]{16})\.(zip|elpx|h5p)\Z")
H5P_LIBRARY_DIR = re.compile(r"([A-Za-z0-9._-]+)-(\d+)\.(\d+)\Z")
_AREA_BY_KEY = {normalize_tag(area): area for area in AREAS}
_STAGE_BY_KEY = {normalize_tag(stage): stage for stage in STAGES}


def fail(code: str, status: int = 422):
    raise HTTPException(status_code=status, detail=code)


def header(request: Request, name: str, limit: int) -> str:
    raw = request.headers.get(name, "")
    try:
        raw = unquote(raw)
    except Exception:  # noqa: BLE001
        raw = ""
    return " ".join(raw.split())[:limit]


def _zip_bytes(files: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in files.items():
            zf.writestr(name, data)
    return buffer.getvalue()


def _web_entries(names: list[str]) -> list[str]:
    return [n for n in names if not n.endswith("/") and n.lower().endswith((".html", ".htm"))
            and not PurePosixPath(n).name.startswith(".") and "__MACOSX/" not in n]


def _check_h5p(zf: zipfile.ZipFile) -> dict:
    """Exige h5p.json y las bibliotecas de la actividad dentro del paquete.

    El visor de EduTicTac no descarga bibliotecas de api.h5p.org, así que un H5P
    exportado sin ellas no se podría abrir.
    """
    try:
        info = json.loads(zf.read("h5p.json").decode("utf-8-sig"))
    except KeyError:
        fail("h5p_without_manifest")
    except (UnicodeDecodeError, ValueError):
        fail("h5p_invalid_manifest")
    if not isinstance(info, dict):
        fail("h5p_invalid_manifest")
    present = set()
    for name in zf.namelist():
        top = name.split("/", 1)[0]
        match = H5P_LIBRARY_DIR.fullmatch(top)
        if match and "/" in name:
            present.add(match.group(1))
    main = str(info.get("mainLibrary") or "")
    needed = {main} if main else set()
    for dependency in info.get("preloadedDependencies") or []:
        if isinstance(dependency, dict) and dependency.get("machineName"):
            needed.add(str(dependency["machineName"]))
    if not main or not needed <= present:
        fail("h5p_missing_libraries")
    return {"title": str(info.get("title") or "")[:200], "main_library": main}


def inspect_package(filename: str, data: bytes) -> tuple[bytes, str, str, dict]:
    """Valida el paquete y devuelve (bytes a guardar, extensión, formato, datos).

    Un HTML suelto se guarda dentro de un ZIP con ``index.html`` para que el
    visor lo trate como cualquier otro paquete.
    """
    extension = Path(filename).suffix.lower()
    if extension not in EXTENSIONS:
        fail("package_extension_not_allowed", 400)
    if extension in {".html", ".htm"}:
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError:
            fail("html_not_utf8")
        if "<" not in text:
            fail("html_invalid")
        match = re.search(r"<title[^>]*>(.*?)</title>", text, re.I | re.S)
        title = " ".join(match.group(1).split())[:200] if match else ""
        return _zip_bytes({"index.html": text.encode("utf-8")}), ".zip", "html", {"title": title}

    if not zipfile.is_zipfile(io.BytesIO(data)):
        fail("package_not_zip")
    try:
        zf = validate_zip(data)
    except (ZipValidationError, zipfile.BadZipFile):
        fail("package_unsafe_zip")
    names = zf.namelist()
    if extension == ".h5p":
        return data, ".h5p", "h5p", _check_h5p(zf)
    if extension == ".elpx":
        return data, ".elpx", "elpx", {}
    try:
        parsed = parse_imsmanifest(find_manifest(zf))
    except ZipValidationError:
        parsed = None
    except Exception:  # noqa: BLE001 - un manifiesto roto no impide abrirlo como web
        parsed = None
    if parsed is not None:
        return data, ".zip", "scorm", {
            "title": parsed.get("title", "")[:200],
            "description": parsed.get("description", "")[:2000],
            "scorm_version": detect_scorm_version(parsed) or "",
        }
    if not _web_entries(names):
        fail("package_without_html")
    return data, ".zip", "html", {}


class TeacherPackages:
    def __init__(self, connect, *, storage_dir: str, max_bytes: int, public_base: str,
                 viewer_url: str, viewer_origin: str, require_teacher, session):
        self.connect = connect
        self.storage_dir = Path(storage_dir)
        self.max_bytes = max_bytes
        self.public_base = public_base.rstrip("/")
        self.viewer_url = viewer_url.rstrip("/")
        self.viewer_origin = viewer_origin.rstrip("/")
        self.require_teacher = require_teacher
        self.session = session

    # --- URLs ---
    def download_url(self, package_id: str, sha: str, extension: str) -> str:
        return f"{self.public_base}/api/packages/{package_id}/{sha[:16]}{extension}"

    def viewer_link(self, download_url: str) -> str:
        return f"{self.viewer_url}/?url={quote(download_url, safe='')}&embed=1"

    # --- Almacenamiento ---
    def store(self, data: bytes, extension: str) -> tuple[str, str]:
        sha = hashlib.sha256(data).hexdigest()
        self.storage_dir.mkdir(parents=True, exist_ok=True)
        name = f"{sha}{extension}"
        path = self.storage_dir / name
        if not path.exists():
            tmp = self.storage_dir / f".{name}.{secrets.token_hex(4)}.tmp"
            tmp.write_bytes(data)
            tmp.replace(path)
        return sha, name

    def row(self, db, package_id: str):
        return db.execute("SELECT * FROM resources WHERE provider=? AND external_id=?",
                          (PROVIDER, f"{PROVIDER}:{package_id}")).fetchone()

    def owned_row(self, db, package_id: str, uid: str, admin: bool):
        if not ID.fullmatch(package_id):
            fail("not_found", 404)
        row = self.row(db, package_id)
        if not row or not row["active"]:
            fail("not_found", 404)
        metadata = json.loads(row["metadata_json"] or "{}")
        if metadata.get("owner_uid") != uid and not admin:
            fail("forbidden", 403)
        return row, metadata

    def _metadata_fields(self, request: Request) -> dict:
        area_key = normalize_tag(header(request, "X-Upload-Subject", 80))
        stage_key = normalize_tag(header(request, "X-Upload-Stage", 40))
        language = header(request, "X-Upload-Language", 12)
        license_value = header(request, "X-Upload-License", 40)
        if license_value and license_value not in LICENSES:
            fail("license_not_allowed")
        return {
            "title": header(request, "X-Upload-Title", 200),
            "description": header(request, "X-Upload-Description", 2000),
            "subject": _AREA_BY_KEY.get(area_key, "Diversas áreas") if area_key else "General",
            "educational_stage": _STAGE_BY_KEY.get(stage_key, ""),
            "language": [language] if re.fullmatch(r"[A-Za-zÀ-ÿ -]{2,12}", language or "") else [],
            "license": license_value,
            "license_known": bool(license_value),
            "author": header(request, "X-Upload-Author", 120),
        }

    async def read_body(self, request: Request) -> bytes:
        length = request.headers.get("content-length")
        if length and length.isdigit() and int(length) > self.max_bytes:
            fail("package_too_large", 413)
        data = bytearray()
        async for chunk in request.stream():
            data.extend(chunk)
            if len(data) > self.max_bytes:
                fail("package_too_large", 413)
        if not data:
            fail("package_empty", 400)
        return bytes(data)

    def create(self, uid: str, filename: str, data: bytes, fields: dict) -> dict:
        stored, extension, fmt, detected = inspect_package(filename, data)
        sha, storage_name = self.store(stored, extension)
        package_id = secrets.token_urlsafe(12)
        download = self.download_url(package_id, sha, extension)
        now = datetime.now(timezone.utc).isoformat()
        title = fields["title"] or detected.get("title") or Path(filename).stem[:200] or "Recurso"
        resource = Resource(
            provider=PROVIDER,
            external_id=f"{PROVIDER}:{package_id}",
            title=title,
            description=fields["description"] or detected.get("description", ""),
            author=fields["author"],
            license=fields["license"],
            license_known=fields["license_known"],
            language=fields["language"],
            resource_type="interactive",
            format=fmt,
            subject=fields["subject"],
            educational_stage=fields["educational_stage"],
            educational_level=[fields["educational_stage"]] if fields["educational_stage"] else [],
            source_url=self.viewer_link(download),
            play_url=self.viewer_link(download),
            download_url=download,
            metadata_json={
                "owner_uid": uid,
                "storage_name": storage_name,
                "sha256": sha,
                "original_name": filename,
                "size": len(stored),
                "format": fmt,
                **({"scorm_version": detected["scorm_version"]} if detected.get("scorm_version") else {}),
                **({"h5p_main_library": detected["main_library"]} if detected.get("main_library") else {}),
            },
            created_at_source=now,
            updated_at_source=now,
            indexed_at=now,
            last_synced_at=now,
            active=True,
        )
        row = resource.to_row()
        columns = ", ".join(row)
        placeholders = ", ".join(f":{key}" for key in row)
        with self.connect() as db:
            db.execute(f"INSERT INTO resources ({columns}) VALUES ({placeholders})", row)
            saved = self.row(db, package_id)
        return self.result(saved)

    def replace(self, uid: str, admin: bool, package_id: str, filename: str, data: bytes) -> dict:
        stored, extension, fmt, detected = inspect_package(filename, data)
        with self.connect() as db:
            row, metadata = self.owned_row(db, package_id, uid, admin)
        sha, storage_name = self.store(stored, extension)
        download = self.download_url(package_id, sha, extension)
        old_name = metadata.get("storage_name", "")
        metadata.update({"storage_name": storage_name, "sha256": sha, "original_name": filename,
                         "size": len(stored), "format": fmt})
        metadata.pop("scorm_version", None)
        metadata.pop("h5p_main_library", None)
        if detected.get("scorm_version"):
            metadata["scorm_version"] = detected["scorm_version"]
        if detected.get("main_library"):
            metadata["h5p_main_library"] = detected["main_library"]
        now = datetime.now(timezone.utc).isoformat()
        with self.connect() as db:
            db.execute(
                "UPDATE resources SET format=?, source_url=?, play_url=?, download_url=?, metadata_json=?, "
                "updated_at_source=?, last_synced_at=? WHERE id=?",
                (fmt, self.viewer_link(download), self.viewer_link(download), download,
                 json.dumps(metadata, ensure_ascii=False), now, now, row["id"]))
            saved = self.row(db, package_id)
            self.remove_if_unused(db, old_name)
        return self.result(saved)

    def delete(self, uid: str, admin: bool, package_id: str) -> None:
        with self.connect() as db:
            row, metadata = self.owned_row(db, package_id, uid, admin)
            db.execute("UPDATE resources SET active=0, last_synced_at=? WHERE id=?",
                       (datetime.now(timezone.utc).isoformat(), row["id"]))
            self.remove_if_unused(db, metadata.get("storage_name", ""))

    def remove_if_unused(self, db, storage_name: str) -> None:
        if not storage_name or "/" in storage_name:
            return
        still_used = db.execute(
            "SELECT 1 FROM resources WHERE provider=? AND active=1 "
            "AND json_extract(metadata_json, '$.storage_name')=? LIMIT 1",
            (PROVIDER, storage_name)).fetchone()
        if not still_used:
            (self.storage_dir / storage_name).unlink(missing_ok=True)

    def result(self, row) -> dict:
        item = Resource.from_row(row).to_dict()
        metadata = item.get("metadata_json") or {}
        item["metadata_json"] = {k: metadata[k] for k in ("original_name", "size", "format", "scorm_version",
                                                          "h5p_main_library") if k in metadata}
        item["package_id"] = item["external_id"].split(":", 1)[1]
        item["owned"] = True
        return item

    def mine(self, uid: str) -> list[dict]:
        with self.connect() as db:
            rows = db.execute(
                "SELECT * FROM resources WHERE provider=? AND active=1 "
                "AND json_extract(metadata_json, '$.owner_uid')=? ORDER BY updated_at_source DESC",
                (PROVIDER, uid)).fetchall()
        return [self.result(row) for row in rows]

    def file(self, package_id: str, filename: str) -> FileResponse:
        match = FILE.fullmatch(filename)
        if not ID.fullmatch(package_id) or not match:
            fail("not_found", 404)
        with self.connect() as db:
            row = self.row(db, package_id)
        if not row or not row["active"]:
            fail("not_found", 404)
        metadata = json.loads(row["metadata_json"] or "{}")
        storage_name = metadata.get("storage_name", "")
        if not storage_name.startswith(match.group(1)) or not storage_name.endswith("." + match.group(2)):
            fail("not_found", 404)
        path = self.storage_dir / storage_name
        if not path.is_file() or path.parent.resolve() != self.storage_dir.resolve():
            fail("not_found", 404)
        return FileResponse(path, media_type="application/zip", filename=filename, headers={
            "Cache-Control": "public, max-age=31536000, immutable",
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "sandbox; default-src 'none'",
            "Access-Control-Allow-Origin": self.viewer_origin,
            "Cross-Origin-Resource-Policy": "cross-origin",
            "Vary": "Origin",
        })

    def router(self) -> APIRouter:
        router = APIRouter()

        @router.get("/api/teacher/packages")
        def mine(request: Request):
            uid = self.require_teacher(request)
            return {"items": self.mine(uid)}

        @router.post("/api/teacher/packages", status_code=201)
        async def create(request: Request):
            uid = await run_in_threadpool(self.require_teacher, request)
            filename = Path(header(request, "X-Upload-Filename", 180)).name or "paquete"
            fields = self._metadata_fields(request)
            data = await self.read_body(request)
            return await run_in_threadpool(self.create, uid, filename, data, fields)

        @router.post("/api/teacher/packages/{package_id}/file")
        async def replace(package_id: str, request: Request):
            uid = await run_in_threadpool(self.require_teacher, request)
            _, admin = await run_in_threadpool(self.session, request)
            filename = Path(header(request, "X-Upload-Filename", 180)).name or "paquete"
            data = await self.read_body(request)
            return await run_in_threadpool(self.replace, uid, admin, package_id, filename, data)

        @router.delete("/api/teacher/packages/{package_id}", status_code=204)
        def delete(package_id: str, request: Request):
            uid = self.require_teacher(request)
            _, admin = self.session(request)
            self.delete(uid, admin, package_id)

        @router.get("/api/packages/{package_id}/{filename}")
        def download(package_id: str, filename: str):
            return self.file(package_id, filename)

        return router
