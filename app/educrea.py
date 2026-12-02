"""EduCrea HTML publications: reviewed, self-contained activities.

EduCrea builds one inert HTML file with its styles, scripts, data and images
already inlined. The Banc never accepts arbitrary project files or remote
resources; it stores the exact revision an administrator approves.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import zipfile
from datetime import datetime, timezone
from io import BytesIO
from urllib.parse import urlsplit

from fastapi import APIRouter, HTTPException, Request, Response
from starlette.concurrency import run_in_threadpool

from .models import Resource
from .taxonomy import AREAS, STAGES, normalize_tag

PROVIDER = "edutictac-educrea"
MAX_UPLOAD = 12 * 1024 * 1024
MAX_HTML = 8 * 1024 * 1024
ID = re.compile(r"[a-f0-9]{32}\Z")
ACTIVITY = re.compile(r"[a-zA-Z0-9-]{1,100}\Z")
TOKEN = re.compile(r"[a-zA-Z0-9:_-]{16,100}\Z")
OWNER_SUB = re.compile(r"[a-zA-Z0-9:_-]{1,100}\Z")
LANGUAGE = re.compile(r"[a-zA-Z-]{2,12}\Z")
TEMPLATE = re.compile(r"[a-z_]{1,40}\Z")
CSP = ("sandbox allow-scripts; default-src 'none'; style-src 'unsafe-inline'; "
       "script-src 'unsafe-inline'; img-src data:; media-src data:; font-src data:; "
       "base-uri 'none'; form-action 'none'; frame-ancestors *")
EXTERNAL_TAG = re.compile(r"<(?:script|link|img|audio|video|source|iframe)\b[^>]*(?:src|href)\s*=\s*[\"'](?!data:)[^\"']+", re.I)

_AREA_BY_KEY = {normalize_tag(area): area for area in AREAS}
_STAGE_BY_KEY = {normalize_tag(stage): stage for stage in STAGES}


def canonical_area(value):
    key = normalize_tag(value or "")
    return _AREA_BY_KEY.get(key, "Diversas áreas") if key else "General"


def canonical_stage(value):
    return _STAGE_BY_KEY.get(normalize_tag(value or ""), "")


def fail(code="invalid_publication", status=422):
    raise HTTPException(status, code)


def unpack(raw):
    if not raw or len(raw) > MAX_UPLOAD:
        fail("publication_limit", 413)
    try:
        archive = zipfile.ZipFile(BytesIO(raw))
        infos = archive.infolist()
        if len(infos) > 4:
            fail()
        files = {}
        for entry in infos:
            name = entry.filename
            if name in files or name not in {"banc.json", "index.html"} or entry.file_size > MAX_HTML:
                fail()
            if entry.flag_bits & 1 or entry.compress_type not in (0, 8):
                fail()
            with archive.open(entry) as stream:
                files[name] = stream.read(MAX_HTML + 1)
            if len(files[name]) != entry.file_size:
                fail()
        if set(files) != {"banc.json", "index.html"}:
            fail()
        return files
    except (zipfile.BadZipFile, RuntimeError, OSError, ValueError):
        fail()


def text(metadata, key, limit, required=False):
    value = metadata.get(key, "")
    if (not isinstance(value, str) or len(value) > limit or (required and not value.strip())
            or any(ord(c) < 32 and c not in "\n\t" for c in value)):
        fail()
    return value.strip()


def compile_publication(raw):
    files = unpack(raw)
    try:
        metadata = json.loads(files["banc.json"])
        html = files["index.html"].decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        fail()
    if not isinstance(metadata, dict):
        fail()
    if metadata.get("format") != "educrea-publication" or metadata.get("version") != 1:
        fail()
    title = text(metadata, "title", 200, required=True)
    description = text(metadata, "description", 2000)
    author = text(metadata, "author", 120, required=True)
    license_text = text(metadata, "license", 80, required=True)
    language = text(metadata, "language", 12) or "es"
    template = text(metadata, "template", 40, required=True)
    if not LANGUAGE.fullmatch(language) or not TEMPLATE.fullmatch(template):
        fail()
    if len(html) > MAX_HTML or not html.lstrip().lower().startswith("<!doctype html"):
        fail()
    if EXTERNAL_TAG.search(html):
        fail("external_resources_not_allowed")
    clean = {
        "title": title, "description": description, "author": author,
        "license": license_text, "language": language, "template": template,
        "subject": canonical_area(text(metadata, "subject", 120)),
        "educational_stage": canonical_stage(text(metadata, "educational_stage", 120)),
    }
    return clean, html.encode("utf-8")


class EduCreaPublications:
    def __init__(self, connect, public_base, ingest_token, review_token=""):
        self.connect = connect
        self.ingest_token = ingest_token
        self.review_token = review_token or ingest_token
        parsed = urlsplit(public_base)
        if (parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username
                or parsed.path not in ("", "/") or parsed.query or parsed.fragment):
            raise ValueError("Invalid EduCrea public base URL")
        self.base = public_base.rstrip("/")
        # Teachers publish directly; the administrator can still take a publication down (decision "return").
        self.auto_publish = os.environ.get("RECURSOS_EDUCREA_AUTO_PUBLISH", "1").strip().lower() not in ("0", "false", "no")
        self.global_limit = int(os.environ.get("EDUCREA_PUBLIC_MAX_BYTES", str(2 * 1024 ** 3)))
        with connect() as db:
            db.executescript("""CREATE TABLE IF NOT EXISTS educrea_activities (
              id TEXT PRIMARY KEY, owner TEXT NOT NULL, activity_id TEXT NOT NULL,
              revision INTEGER NOT NULL, status TEXT NOT NULL, digest TEXT NOT NULL,
              metadata TEXT NOT NULL, html BLOB, pending_html BLOB, feedback TEXT NOT NULL,
              updated_at TEXT NOT NULL, reviewed_by TEXT NOT NULL DEFAULT '',
              approved_revision INTEGER NOT NULL DEFAULT 0, UNIQUE(owner, activity_id));
              CREATE INDEX IF NOT EXISTS idx_educrea_status ON educrea_activities(status, updated_at);""")
            columns = {row["name"] for row in db.execute("PRAGMA table_info(educrea_activities)")}
            if "owner_sub" not in columns:
                db.execute("ALTER TABLE educrea_activities ADD COLUMN owner_sub TEXT NOT NULL DEFAULT ''")
                db.execute("CREATE INDEX IF NOT EXISTS idx_educrea_owner_sub ON educrea_activities(owner_sub)")

    def token(self, request, admin=False):
        supplied = request.headers.get("authorization", "")
        expected = self.review_token if admin else self.ingest_token
        if not expected or not secrets.compare_digest(supplied.encode(), ("Bearer " + expected).encode()):
            fail("publication_authentication_required", 401)
        if admin:
            return "review"
        actor = request.headers.get("x-educrea-publisher", "")
        if not TOKEN.fullmatch(actor):
            fail("publication_authentication_required", 401)
        return actor

    def key(self, actor, activity_id):
        if not ACTIVITY.fullmatch(activity_id):
            fail()
        return hashlib.sha256((actor + "\0" + activity_id).encode()).hexdigest()[:32]

    def url(self, key):
        return self.base + "/api/educrea/public/" + key + "/index.html"

    def share_url(self, key):
        # Under /api/ on purpose: the Banc service worker never caches it, so withdrawals and new versions show at once.
        return self.url(key)

    def result(self, row):
        return {"id": row["id"], "revision": row["revision"], "status": row["status"],
                "feedback": row["feedback"], "published": bool(row["html"]),
                "url": self.url(row["id"]) if row["html"] else None,
                "share_url": self.share_url(row["id"]) if row["html"] else None,
                "approved_revision": row["approved_revision"], **json.loads(row["metadata"])}

    def row(self, db, key):
        if not ID.fullmatch(key):
            fail("not_found", 404)
        row = db.execute("SELECT * FROM educrea_activities WHERE id=?", (key,)).fetchone()
        if not row:
            fail("not_found", 404)
        return row

    def submit(self, actor, activity_id, raw, expected, owner_sub=""):
        key, digest = self.key(actor, activity_id), hashlib.sha256(raw).hexdigest()
        metadata, html = compile_publication(raw)
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            old = db.execute("SELECT * FROM educrea_activities WHERE id=?", (key,)).fetchone()
            if old and old["digest"] == digest and old["status"] in ("pending", "approved"):
                return self.result(old)
            if expected != f'"{old["revision"] if old else 0}"':
                fail("publication_conflict", 412)
            size = len(html)
            total = db.execute("SELECT coalesce(sum(length(html)+length(coalesce(pending_html,''))),0) FROM educrea_activities WHERE id!=?", (key,)).fetchone()[0]
            owned = db.execute("SELECT count(*) FROM educrea_activities WHERE owner=? AND status!='cancelled' AND id!=?", (actor, key)).fetchone()[0]
            owner_bytes = db.execute("SELECT coalesce(sum(length(html)+length(coalesce(pending_html,''))),0) FROM educrea_activities WHERE owner=? AND id!=?", (actor, key)).fetchone()[0]
            if total + size > self.global_limit or owner_bytes + size > 200 * 1024 * 1024 or owned >= 50:
                fail("publication_limit", 413)
            revision = old["revision"] + 1 if old else 1
            now = datetime.now(timezone.utc).isoformat()
            db.execute("""INSERT INTO educrea_activities
              (id,owner,owner_sub,activity_id,revision,status,digest,metadata,html,pending_html,feedback,updated_at,
               reviewed_by,approved_revision) VALUES (?,?,?,?,?, 'pending',?,?,?,?, '',?, '',0)
              ON CONFLICT(id) DO UPDATE SET revision=excluded.revision,status='pending',
              digest=excluded.digest,metadata=excluded.metadata,pending_html=excluded.pending_html,
              owner_sub=CASE WHEN excluded.owner_sub='' THEN educrea_activities.owner_sub ELSE excluded.owner_sub END,
              feedback='',updated_at=excluded.updated_at,reviewed_by=''""",
              (key, actor, owner_sub, activity_id, revision, digest, json.dumps(metadata),
               old["html"] if old else None, html, now))
            if self.auto_publish:
                self.publish(db, self.row(db, key))
            return self.result(self.row(db, key))

    def withdraw(self, actor, activity_id, expected):
        key = self.key(actor, activity_id)
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = self.row(db, key)
            if expected != f'"{row["revision"]}"':
                fail("publication_conflict", 412)
            db.execute("""UPDATE educrea_activities SET status='cancelled',revision=revision+1,
              pending_html=NULL,html=NULL,approved_revision=0,updated_at=?,reviewed_by='' WHERE id=?""",
                       (datetime.now(timezone.utc).isoformat(), key))
            db.execute("UPDATE resources SET active=0 WHERE provider=? AND external_id=?", (PROVIDER, key))
            return self.result(self.row(db, key))

    def publish(self, db, row):
        metadata = json.loads(row["metadata"])
        html = row["pending_html"]
        if not html:
            fail()
        now = datetime.now(timezone.utc).isoformat()
        revision = row["revision"]
        stage = metadata.get("educational_stage", "")
        db.execute("""UPDATE educrea_activities SET status='approved',html=?,pending_html=NULL,
          approved_revision=?,updated_at=?,reviewed_by=?,feedback='' WHERE id=?""",
                   (html, revision, now, "admin", row["id"]))
        url = self.url(row["id"])
        resource = Resource(
            provider=PROVIDER, external_id=row["id"], title=metadata["title"],
            description=metadata["description"], author=metadata["author"],
            license=metadata["license"], license_known=True, language=[metadata["language"]],
            resource_type="interactive", format="educrea", subject=metadata.get("subject", "General"),
            educational_stage=stage, educational_level=[stage] if stage else [],
            play_url=url, source_url=url,
            metadata_json={"template": metadata["template"], "revision": revision},
            indexed_at=now, last_synced_at=now,
        ).to_row()
        columns = list(resource)
        db.execute("INSERT INTO resources (" + ",".join(columns) + ") VALUES (" + ",".join("?" for _ in columns) + ") "
                   "ON CONFLICT(provider,external_id) DO UPDATE SET "
                   + ",".join(c + "=excluded." + c for c in columns if c not in ("provider", "external_id", "indexed_at")),
                   tuple(resource.values()))

    def decide(self, key, expected, decision, feedback=""):
        if decision not in ("approve", "return") or not isinstance(feedback, str) or len(feedback) > 1000:
            fail()
        if decision == "return" and not feedback.strip():
            fail("review_feedback_required")
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = self.row(db, key)
            allowed = ("pending", "approved") if decision == "return" else ("pending",)
            if expected != f'"{row["revision"]}"' or row["status"] not in allowed:
                fail("publication_conflict", 412)
            if decision == "approve":
                self.publish(db, row)
            else:
                live = row["status"] == "approved"  # no prior review: returning a live publication takes it down
                db.execute("""UPDATE educrea_activities SET status='returned',pending_html=NULL,
                  html=CASE WHEN ? THEN NULL ELSE html END,approved_revision=CASE WHEN ? THEN 0 ELSE approved_revision END,
                  feedback=?,updated_at=?,reviewed_by='admin' WHERE id=?""",
                           (live, live, feedback.strip(), datetime.now(timezone.utc).isoformat(), key))
                if live:
                    db.execute("UPDATE resources SET active=0 WHERE provider=? AND external_id=?", (PROVIDER, key))
            return self.result(self.row(db, key))

    def admin_list(self, status="pending"):
        if status not in ("pending", "approved", "returned", "cancelled"):
            fail()
        with self.connect() as db:
            rows = db.execute("SELECT * FROM educrea_activities WHERE status=? ORDER BY updated_at DESC,id LIMIT 100", (status,)).fetchall()
        return {"items": [self.result(row) for row in rows]}

    def admin_decide(self, key, expected, decision, feedback=""):
        return self.decide(key, expected, decision, feedback)

    def preview(self, key):
        with self.connect() as db:
            row = self.row(db, key)
            body = row["pending_html"] or row["html"]
        if not body:
            fail("not_found", 404)
        return body

    def router(self):
        router = APIRouter()

        @router.get("/api/integrations/educrea/taxonomy")
        def taxonomy(request: Request):
            self.token(request)
            return {"areas": AREAS, "stages": STAGES}

        @router.get("/api/integrations/educrea/activities/{activity_id}")
        def state(activity_id: str, request: Request):
            key = self.key(self.token(request), activity_id)
            with self.connect() as db:
                row = db.execute("SELECT * FROM educrea_activities WHERE id=?", (key,)).fetchone()
            return self.result(row) if row else {"id": key, "revision": 0, "status": "draft", "published": False}

        @router.post("/api/integrations/educrea/activities/{activity_id}")
        async def submit(activity_id: str, request: Request):
            actor = self.token(request)
            owner_sub = request.headers.get("x-educrea-owner-sub", "")
            if owner_sub and not OWNER_SUB.fullmatch(owner_sub):
                fail()
            raw = bytearray()
            async for chunk in request.stream():
                if len(raw) + len(chunk) > MAX_UPLOAD:
                    fail("publication_limit", 413)
                raw.extend(chunk)
            return await run_in_threadpool(self.submit, actor, activity_id, bytes(raw),
                                           request.headers.get("if-match"), owner_sub)

        @router.delete("/api/integrations/educrea/activities/{activity_id}")
        def withdraw(activity_id: str, request: Request):
            return self.withdraw(self.token(request), activity_id, request.headers.get("if-match"))

        @router.get("/api/internal/educrea/reviews")
        def reviews(request: Request, status: str = "pending"):
            self.token(request, admin=True)
            return self.admin_list(status)

        @router.post("/api/internal/educrea/reviews/{key}")
        async def decision(key: str, request: Request):
            self.token(request, admin=True)
            raw = bytearray()
            async for chunk in request.stream():
                if len(raw) + len(chunk) > 8192:
                    fail("publication_limit", 413)
                raw.extend(chunk)
            try:
                data = json.loads(raw)
                if not isinstance(data, dict):
                    fail()
                decision_value, feedback = data.get("decision"), data.get("feedback", "")
            except (ValueError, UnicodeDecodeError):
                fail()
            return await run_in_threadpool(self.decide, key, request.headers.get("if-match"), decision_value, feedback)

        @router.get("/api/educrea/public/{key}/index.html")
        def public(key: str):
            if not ID.fullmatch(key):
                fail("not_found", 404)
            with self.connect() as db:
                row = db.execute("SELECT html FROM educrea_activities WHERE id=? AND html IS NOT NULL AND status!='cancelled'", (key,)).fetchone()
            if not row:
                fail("not_found", 404)
            return Response(row["html"], media_type="text/html; charset=utf-8", headers={
                "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
                "Referrer-Policy": "no-referrer", "Content-Security-Policy": CSP,
                "Cross-Origin-Resource-Policy": "cross-origin",
            })

        return router
