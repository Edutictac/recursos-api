"""Enllaços que aporten docents i visitants: propostes, publicació directa, edició i baixa."""

import json
import logging
import re
import secrets
import sqlite3
import urllib.parse
from collections.abc import Callable
from datetime import datetime, timezone

import httpx
from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool

from .models import Resource
from .packages import PROVIDER as PACKAGE_PROVIDER
from .session import Sessions

logger = logging.getLogger("recursos_api")

LINK_PROVIDER = "teacher-link"
TEACHER_PROVIDERS = (LINK_PROVIDER, PACKAGE_PROVIDER)
_TEACHER_KEY = re.compile(r"[A-Za-z0-9_-]{6,40}")
_THUMB_PATH = re.compile(r"/api/game-thumb/[a-f0-9]{32}\.png\Z")


class SubmissionIn(BaseModel):
    title: str
    url: str
    notes: str = ""
    area: str = "General"
    language: str = ""
    name: str = ""


class TeacherResourceEditIn(BaseModel):
    title: str
    notes: str = ""
    url: str = ""
    area: str = ""
    language: str = ""


def _is_gemini_share(url: str) -> bool:
    try:
        parsed = urllib.parse.urlsplit(url)
    except ValueError:
        return False
    host, path = (parsed.hostname or "").lower(), parsed.path or ""
    return (host == "share.gemini.google"
            or (host == "gemini.google.com" and path.startswith("/share/"))
            or (host == "g.co" and path.startswith("/gemini/share/")))


def _valid_link(url: str) -> bool:
    try:
        parsed = urllib.parse.urlsplit(url)
        return (parsed.scheme in ("http", "https") and bool(parsed.hostname)
                and not parsed.username and not parsed.password and parsed.port != 0)
    except ValueError:
        return False


class TeacherLinks:
    def __init__(self, get_conn: Callable[[], sqlite3.Connection], sessions: Sessions, *,
                 rate_limited: Callable[[Request], bool], link_check_url: str,
                 delete_package: Callable[[str, bool, str], object]):
        self.get_conn = get_conn
        self.sessions = sessions
        self.rate_limited = rate_limited
        self.link_check_url = link_check_url
        self.delete_package = delete_package

    def router(self) -> APIRouter:
        router = APIRouter()
        resource = "/api/teacher/resources/{provider}/{key}"
        router.add_api_route("/api/submissions", self.list_submissions, methods=["GET"])
        router.add_api_route("/api/submissions", self.add_submission, methods=["POST"], status_code=201)
        router.add_api_route("/api/admin/submissions/{sub_id}", self.admin_submission_decision, methods=["POST"])
        router.add_api_route("/api/teacher/links", self.publish_teacher_link, methods=["POST"], status_code=201)
        router.add_api_route(resource, self.edit_teacher_resource, methods=["PATCH"])
        router.add_api_route(resource, self.delete_teacher_resource, methods=["DELETE"], status_code=204)
        return router

    def list_submissions(self) -> list[dict]:
        with self.get_conn() as conn:
            rows = conn.execute("SELECT * FROM submissions ORDER BY created_at DESC").fetchall()
        return [
            {
                "id": r["id"],
                "title": r["title"],
                # Una proposta encara sense revisar pot portar qualsevol text com a URL.
                "url": r["url"] if _valid_link(r["url"] or "") else "",
                "notes": r["notes"],
                "area": r["area"],
                "language": r["language"],
                "submitted_by": r["submitted_by"],
                "created_at": r["created_at"],
            }
            for r in rows
        ]

    def add_submission(self, payload: SubmissionIn, request: Request, response: Response) -> dict:
        if self.rate_limited(request):
            raise HTTPException(status_code=429, detail="too many requests")
        uid, _ = self.sessions.ensure_uid(request, response)
        title = payload.title.strip()
        url = payload.url.strip()
        if not title or not url:
            raise HTTPException(status_code=400, detail="title and url required")

        sub_id = secrets.token_urlsafe(10)
        created_at = datetime.now(timezone.utc).isoformat()
        with self.get_conn() as conn:
            conn.execute(
                "INSERT INTO submissions (id, title, url, notes, area, language, submitted_by, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (sub_id, title, url, payload.notes, payload.area or "General", payload.language, payload.name, created_at),
            )
        return {
            "id": sub_id,
            "title": title,
            "url": url,
            "notes": payload.notes,
            "area": payload.area or "General",
            "language": payload.language,
            "submitted_by": payload.name,
        }

    async def admin_submission_decision(self, sub_id: str, request: Request) -> dict:
        """Accepta una proposta (passa al catàleg com a recurs) o la rebutja (s'esborra)."""
        await run_in_threadpool(self.sessions.require_admin, request)
        try:
            data = await request.json()
            if not isinstance(data, dict):
                raise ValueError
        except (ValueError, TypeError):
            raise HTTPException(status_code=422, detail="invalid decision") from None
        decision = data.get("decision")
        if decision not in ("approve", "reject"):
            raise HTTPException(status_code=422, detail="invalid decision")
        with self.get_conn() as conn:
            row = conn.execute("SELECT * FROM submissions WHERE id = ?", (sub_id,)).fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="submission not found")
            if decision == "reject":
                conn.execute("DELETE FROM submissions WHERE id = ?", (sub_id,))
                return {"id": sub_id, "decision": "reject"}
            url = (row["url"] or "").strip()
            valid = _valid_link(url)
            title = (row["title"] or "").strip()
            if not valid or not title:
                raise HTTPException(status_code=422, detail="submission has an invalid title or URL")
            now = datetime.now(timezone.utc).isoformat()
            language = (row["language"] or "").strip()
            resource = Resource(
                provider=LINK_PROVIDER, external_id=f"teacher-link:{sub_id}",
                title=title[:200], description=(row["notes"] or "").strip()[:2000],
                author=(row["submitted_by"] or "").strip()[:120],
                subject=(row["area"] or "").strip()[:80] or "General",
                language=[language[:40]] if language else [],
                resource_type="interactive", format="link", source_url=url, play_url=url,
                metadata_json={"submission_id": sub_id},
                created_at_source=row["created_at"] or now, updated_at_source=now,
                indexed_at=now, last_synced_at=now, active=True,
            )
            values = resource.to_row()
            conn.execute(
                f"INSERT OR REPLACE INTO resources ({', '.join(values)}) VALUES ({', '.join(':' + k for k in values)})",
                values,
            )
            conn.execute("DELETE FROM submissions WHERE id = ?", (sub_id,))
        return {"id": sub_id, "decision": "approve", "external_id": resource.external_id}

    def publish_teacher_link(self, payload: SubmissionIn, request: Request) -> dict:
        uid = self.sessions.require_teacher(request)
        title, url = payload.title.strip(), payload.url.strip()
        valid = _valid_link(url)
        if not title or len(title) > 200 or len(url) > 2048 or not valid:
            raise HTTPException(status_code=422, detail="invalid title or URL")
        if self.rate_limited(request):
            raise HTTPException(status_code=429, detail="too many requests")
        key = secrets.token_urlsafe(12)
        thumbnail = self._check_link(url, f"teacher-link:teacher-link:{key}")
        now = datetime.now(timezone.utc).isoformat()
        resource = Resource(provider="teacher-link", external_id=f"teacher-link:{key}", thumbnail_url=thumbnail,
            title=title, description=payload.notes.strip()[:2000], author=payload.name.strip()[:120],
            subject=payload.area.strip()[:80] or "General", language=[payload.language.strip()[:40]] if payload.language.strip() else [],
            resource_type="interactive", format="link", source_url=url, play_url=url,
            metadata_json={"owner_uid": uid}, created_at_source=now, updated_at_source=now,
            indexed_at=now, last_synced_at=now, active=True)
        row = resource.to_row()
        with self.get_conn() as conn:
            conn.execute(f"INSERT INTO resources ({', '.join(row)}) VALUES ({', '.join(':' + k for k in row)})", row)
        return {"id": key}

    def _check_link(self, url: str, thumb_key: str) -> str:
        """Comprova un enllaç compartit de Gemini abans de publicar-lo.

        Una conversa compartida no és un recurs educatiu: es rebutja (422). Si és una
        aplicació, retorna la miniatura ja capturada. Si el servei de comprovació no
        respon, es publica igualment i la captura nocturna la tornarà a revisar.
        """
        if not self.link_check_url or not _is_gemini_share(url):
            return ""
        try:
            response = httpx.post(self.link_check_url, json={"url": url, "key": thumb_key}, timeout=150)
            data = response.json() if response.status_code == 200 else {}
        except (httpx.HTTPError, ValueError) as exc:
            logger.warning("link check unavailable: %s", exc.__class__.__name__)
            return ""
        if data.get("ok") is False and data.get("reason") == "not_resource":
            raise HTTPException(status_code=422, detail="gemini_chat_not_resource")
        thumbnail = str(data.get("thumbnail") or "")
        return thumbnail if data.get("ok") is True and _THUMB_PATH.fullmatch(thumbnail) else ""

    def _teacher_resource(self, request: Request, provider: str, key: str):
        """Recurs d'un docent que la sessió pot modificar: el seu o, per a administració, qualsevol."""
        uid, admin = self.sessions.get_session(request)
        if not admin and not uid.startswith("oidc:"):
            raise HTTPException(status_code=401, detail="teacher authentication required")
        if provider not in TEACHER_PROVIDERS or not _TEACHER_KEY.fullmatch(key):
            raise HTTPException(status_code=404, detail="resource not found")
        with self.get_conn() as conn:
            row = conn.execute("SELECT * FROM resources WHERE provider=? AND external_id=? AND active=1",
                               (provider, f"{provider}:{key}")).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="resource not found")
        metadata = json.loads(row["metadata_json"] or "{}")
        if not admin and metadata.get("owner_uid") != uid:
            raise HTTPException(status_code=403, detail="not the owner")
        return row, uid, admin

    def edit_teacher_resource(self, provider: str, key: str, payload: TeacherResourceEditIn, request: Request) -> dict:
        row, _, _ = self._teacher_resource(request, provider, key)
        title = payload.title.strip()
        if not title or len(title) > 200:
            raise HTTPException(status_code=422, detail="invalid title")
        now = datetime.now(timezone.utc).isoformat()
        fields = {"title": title, "description": payload.notes.strip()[:2000],
                  "updated_at_source": now, "last_synced_at": now}
        if provider == "teacher-link":
            url = payload.url.strip()
            if len(url) > 2048 or not _valid_link(url):
                raise HTTPException(status_code=422, detail="invalid URL")
            language = payload.language.strip()[:40]
            if url != (row["play_url"] or ""):
                # Enllaç nou: es comprova i la miniatura antiga ja no val.
                fields["thumbnail_url"] = self._check_link(url, f"teacher-link:teacher-link:{key}:{secrets.token_hex(4)}")
            fields.update({"source_url": url, "play_url": url,
                           "subject": payload.area.strip()[:80] or "General",
                           "language": json.dumps([language] if language else [], ensure_ascii=False)})
        with self.get_conn() as conn:
            conn.execute(f"UPDATE resources SET {', '.join(k + '=?' for k in fields)} WHERE id=?",
                         (*fields.values(), row["id"]))
        return {"provider": provider, "key": key}

    def delete_teacher_resource(self, provider: str, key: str, request: Request) -> Response:
        row, uid, admin = self._teacher_resource(request, provider, key)
        if provider == PACKAGE_PROVIDER:
            self.delete_package(uid, admin, key)
        else:
            with self.get_conn() as conn:
                conn.execute("UPDATE resources SET active=0, last_synced_at=? WHERE id=?",
                             (datetime.now(timezone.utc).isoformat(), row["id"]))
        return Response(status_code=204)
