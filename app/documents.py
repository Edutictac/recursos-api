"""Documents privats que puja cada docent i descàrrega per enllaç."""

import json
import secrets
import sqlite3
import urllib.parse
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse
from starlette.concurrency import run_in_threadpool

from . import config
from .models import Resource
from .session import Sessions
from .tokens import same_token


def _document_filename(request: Request) -> str:
    raw = request.headers.get("X-Upload-Filename", "documento")
    try:
        raw = urllib.parse.unquote(raw)
    except Exception:  # noqa: BLE001
        raw = "documento"
    return Path(raw).name[:180] or "documento"


def _document_url(document_id: str) -> str:
    return f"{config.APP_BASE_URL}/api/documents/{document_id}/download"


def _valid_document_proxy(request: Request) -> bool:
    expected = config.EDUTICTAC_ID_APP_TOKEN
    authorization = request.headers.get("Authorization", "")
    token = authorization[7:].strip() if authorization.lower().startswith("bearer ") else ""
    return same_token(token, expected)


def hide_private_keys(preferences: dict) -> dict:
    """Lleva dels resums públics les claus de documents privats que no són de qui consulta."""
    own = {*preferences["ratings"], *preferences["reports"]}
    for name in ("rating_summary", "broken_reports"):
        preferences[name] = {
            key: value for key, value in preferences[name].items()
            if key in own or ("teacher-upload:" not in key and "/api/documents/" not in key)
        }
    return preferences


class TeacherDocuments:
    def __init__(self, get_conn: Callable[[], sqlite3.Connection], sessions: Sessions):
        self.get_conn = get_conn
        self.sessions = sessions

    def router(self) -> APIRouter:
        router = APIRouter()
        router.add_api_route("/api/teacher/documents", self.upload_teacher_document, methods=["POST"], status_code=201)
        router.add_api_route("/api/internal/documents/{document_id}", self.teacher_document_owner, methods=["GET"])
        router.add_api_route("/api/documents/{document_id}/download", self.download_teacher_document, methods=["GET"])
        return router

    async def upload_teacher_document(self, request: Request) -> dict:
        """Guarda un documento docente como recurso privado y descargable por enlace."""
        teacher_id = await run_in_threadpool(self.sessions.require_teacher, request)
        filename = _document_filename(request)
        extension = Path(filename).suffix.lower()
        if extension not in config.DOCUMENTS_ALLOWED_EXTENSIONS:
            raise HTTPException(status_code=400, detail="formato de documento no permitido")
        content_length = request.headers.get("content-length")
        if content_length:
            try:
                length = int(content_length)
            except ValueError:
                raise HTTPException(status_code=400, detail="longitud no válida") from None
            if length > config.DOCUMENTS_MAX_BYTES:
                raise HTTPException(status_code=413, detail="documento demasiado grande")
        data = bytearray()
        async for chunk in request.stream():
            if len(data) + len(chunk) > config.DOCUMENTS_MAX_BYTES:
                raise HTTPException(status_code=413, detail="documento demasiado grande")
            data.extend(chunk)
        if not data:
            raise HTTPException(status_code=400, detail="documento vacío")

        document_id = secrets.token_urlsafe(16)
        title = (request.headers.get("X-Upload-Title") or Path(filename).stem).strip()[:200]
        subject = (request.headers.get("X-Upload-Subject") or "Documentos docentes").strip()[:120]
        language = (request.headers.get("X-Upload-Language") or "").strip()[:12]
        storage_dir = Path(config.DOCUMENTS_DIR)
        storage_dir.mkdir(parents=True, exist_ok=True)
        storage_name = f"{document_id}{extension}"
        storage_path = storage_dir / storage_name
        storage_path.write_bytes(data)
        now = datetime.now(timezone.utc).isoformat()
        external_id = f"teacher-upload:{document_id}"
        metadata = {
            "owner_uid": teacher_id,
            "storage_name": storage_name,
            "original_name": filename,
            "size": len(data),
        }
        row = {
            "provider": "teacher-upload",
            "external_id": external_id,
            "title": title or filename,
            "description": "Documento privado del docente",
            "author": teacher_id,
            "language": json.dumps([language] if language else [], ensure_ascii=False),
            "resource_type": "document",
            "format": extension[1:],
            "subject": subject,
            "tags": "[]",
            "source_url": _document_url(document_id),
            "play_url": "",
            "download_url": _document_url(document_id),
            "reuse_url": _document_url(document_id),
            "thumbnail_url": "",
            "metadata_json": json.dumps(metadata, ensure_ascii=False),
            "created_at_source": now,
            "updated_at_source": now,
            "indexed_at": now,
            "last_synced_at": now,
            "active": 1,
        }
        columns = ", ".join(row)
        placeholders = ", ".join(f":{key}" for key in row)
        with self.get_conn() as conn:
            conn.execute(f"INSERT INTO resources ({columns}) VALUES ({placeholders})", row)
            saved = conn.execute(
                "SELECT * FROM resources WHERE provider = ? AND external_id = ?",
                ("teacher-upload", external_id),
            ).fetchone()
        return Resource.from_row(saved).to_dict()

    def teacher_document_owner(self, document_id: str, request: Request) -> dict:
        """Diu a Commons de qui és un document, perquè només el puga assignar qui l'ha pujat."""
        if not _valid_document_proxy(request):
            raise HTTPException(status_code=401, detail="autenticación requerida")
        with self.get_conn() as conn:
            row = conn.execute(
                "SELECT metadata_json FROM resources WHERE provider = 'teacher-upload' AND external_id = ? AND active = 1",
                (f"teacher-upload:{document_id}",),
            ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="documento no encontrado")
        metadata = json.loads(row["metadata_json"] or "{}")
        return {"id": document_id, "owner_uid": metadata.get("owner_uid", "")}

    def download_teacher_document(self, document_id: str, request: Request) -> FileResponse:
        with self.get_conn() as conn:
            row = conn.execute(
                "SELECT * FROM resources WHERE provider = 'teacher-upload' AND external_id = ? AND active = 1",
                (f"teacher-upload:{document_id}",),
            ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="documento no encontrado")
        metadata = json.loads(row["metadata_json"] or "{}")
        owner_uid = metadata.get("owner_uid", "")
        uid, _ = self.sessions.get_session(request)
        if not _valid_document_proxy(request) and uid != owner_uid:
            raise HTTPException(status_code=401, detail="autenticación requerida")
        filename = Path(metadata.get("original_name") or "documento").name
        path = Path(config.DOCUMENTS_DIR) / metadata.get("storage_name", "")
        if not path.is_file() or path.parent.resolve() != Path(config.DOCUMENTS_DIR).resolve():
            raise HTTPException(status_code=404, detail="documento no encontrado")
        return FileResponse(
            path,
            filename=filename,
            content_disposition_type="inline",
            headers={"Cache-Control": "private, no-store"},
        )
