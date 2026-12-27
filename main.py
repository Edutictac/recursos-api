"""Recursos API — backend autoalojado que sustituye a Firebase Firestore+Auth.

API REST (FastAPI + SQLite) para la PWA del Banc de recursos: favoritos,
valoraciones (con resumen agregado), avisos de actividad rota, propuestas de
actividades y modo admin por token. Identidad anónima por cookie firmada (sin Google).

Endpoints:
  GET  /api/health
  GET  /api/preferences
  GET  /api/teacher/favorites
  POST /api/favorites/toggle   { game_key }
  POST /api/ratings            { game_key, value }
  POST /api/reports            { game_key }
  GET  /api/submissions
  POST /api/submissions        { title, url, notes, area, language, name? }
  GET  /api/auth/login
  GET  /api/auth/callback
  GET  /api/auth/logout
  GET  /api/auth/me
  POST /api/admin/resources/hide { game_key }
"""

import hmac
import logging
import os
import sqlite3
from pathlib import Path

import httpx  # noqa: F401  (les proves el substituïxen des de `main`)
from edutictac_community.community import Identity, create_community_router
from edutictac_community.db import connect as _db_connect
from edutictac_community.ratelimit import RateLimiter
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from starlette.concurrency import run_in_threadpool

from app import community_schema, config
from app.auth import Auth
from app.books import Publications
from app.catalog_import import import_catalog
from app.catalogue import Catalogue, load_eduhoot_resources as _load_eduhoot_resources
from app.db import init_index_schema
from app.documents import TeacherDocuments, hide_private_keys
from app.educrea import CSP, EduCreaPublications
from app.export import export_catalog
from app.packages import TeacherPackages
from app.play_ingest import PlayIngest
from app.session import Sessions
from app.student_identities import StudentIdentities
from app.teacher_links import TeacherLinks
from app.thumbnails import Thumbnails

DB_PATH = os.environ.get("RECURSOS_DB", "/var/lib/recursos-api/recursos.db")
SESSION_SECRET = os.environ.get("RECURSOS_SECRET", "")
COOKIE_SECURE = os.environ.get("RECURSOS_COOKIE_SECURE", "1").lower() not in {"0", "false", "no"}
EDUTICTAC_ID_API_URL = os.environ.get("EDUTICTAC_ID_API_URL", "").rstrip("/")
EDUTICTAC_ID_TEACHER_TOKEN = os.environ.get("EDUTICTAC_ID_TEACHER_TOKEN", "")
# Sessió central d'EduTicTac (Commons). Amb "1", el Banc reconeix la sessió de Commons,
# entra i ix per Commons i deixa d'acceptar les sessions pròpies de docent o alumne.
# Amb "0" torna el login propi del Banc (vegeu README, vuelta atrás).
CENTRAL_SESSION = os.environ.get("RECURSOS_CENTRAL_SESSION", "0").lower() in {"1", "true", "yes"}
COMMONS_PUBLIC_URL = os.environ.get("RECURSOS_COMMONS_URL", "https://commons.edutictac.es").rstrip("/")
RESOURCES_IMPORT_TOKEN = os.environ.get("RESOURCES_IMPORT_TOKEN", "")
EXPORT_CATALOG_DIR = os.environ.get("RECURSOS_EXPORT_DIR", "").strip()

RATE_WINDOW = 60
RATE_MAX = 60
_rate_limiter = RateLimiter(max_calls=RATE_MAX, window_seconds=RATE_WINDOW)

app = FastAPI(title="Recursos API")
logger = logging.getLogger("recursos_api")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["https://edutictac.es"],
    allow_credentials=True,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["Content-Type", "Accept"],
)


@app.middleware("http")
async def private_response_headers(request: Request, call_next):
    response = await call_next(request)
    # El catàleg també varia segons la sessió. Les descàrregues públiques
    # i les miniatures ja definixen la seua política de memòria cau.
    if request.url.path.startswith("/api/"):
        response.headers.setdefault("Cache-Control", "private, no-store")
    return response


def get_conn() -> sqlite3.Connection:
    return _db_connect(DB_PATH)


def init_db() -> None:
    community_schema.init_db(get_conn, Path(__file__).with_name("seed.json"))


init_db()
init_index_schema()


def rate_limited(ip: str) -> bool:
    return _rate_limiter(ip)


def _client_ip(request: Request) -> str:
    return request.client.host if request.client else "?"


def request_rate_limited(request: Request) -> bool:
    return rate_limited(_client_ip(request))


@app.get("/api/health")
def health() -> dict:
    return {"status": "ok"}


# --- Sessions i comunitat ---

sessions = Sessions(get_conn, SESSION_SECRET, cookie_secure=COOKIE_SECURE,
                    central=CENTRAL_SESSION, api_url=EDUTICTAC_ID_API_URL)
auth = Auth(sessions, COMMONS_PUBLIC_URL)
app.include_router(auth.router())


async def community_identity(request: Request, response: Response) -> Identity:
    # La sessió central es consulta per HTTP: fora del bucle no atura la resta de peticions.
    return await run_in_threadpool(sessions.resolve_community_identity, request, response)


community = create_community_router(
    DB_PATH,
    community_identity,
    rate_limited=rate_limited,
    key_field="game_key",
    db_key_column="game_key",
    admin_hide_path="/admin/resources/hide",
    admin_unhide_path="/admin/resources/unhide",
)
# Els resums de la biblioteca comuna inclouen totes les claus: ací es filtren les privades.
_preferences_route = next(route for route in community.routes if route.path == "/preferences")
community.routes.remove(_preferences_route)
app.include_router(community, prefix="/api")


@app.get("/api/preferences")
async def preferences(request: Request, response: Response) -> dict:
    identity = await community_identity(request, response)
    return hide_private_keys(await _preferences_route.endpoint(identity))


# --- Publicacions i materials docents ---

book_publications = Publications(get_conn,
    os.environ.get("LLIBRES_PUBLIC_BASE_URL", config.APP_BASE_URL),
    config.EDUTICTAC_ID_APP_TOKEN)
app.include_router(book_publications.router())
educrea_publications = EduCreaPublications(
    get_conn,
    os.environ.get("EDUCREA_PUBLIC_BASE_URL", config.APP_BASE_URL),
    os.environ.get("RECURSOS_EDUCREA_INGEST_TOKEN", ""),
    os.environ.get("RECURSOS_EDUCREA_REVIEW_TOKEN", ""),
)
app.include_router(educrea_publications.router())
teacher_packages = TeacherPackages(
    get_conn,
    storage_dir=config.PACKAGES_DIR,
    max_bytes=config.PACKAGES_MAX_BYTES,
    public_base=config.APP_BASE_URL,
    viewer_url=config.VIEWER_URL,
    viewer_origin=config.VIEWER_URL,
    require_teacher=sessions.require_teacher,
    session=sessions.get_session,
)
app.include_router(teacher_packages.router())
teacher_links = TeacherLinks(
    get_conn, sessions,
    rate_limited=request_rate_limited,
    link_check_url=os.environ.get("RECURSOS_LINK_CHECK_URL", "http://127.0.0.1:8768/check"),
    delete_package=teacher_packages.delete,
)
app.include_router(teacher_links.router())
teacher_documents = TeacherDocuments(get_conn, sessions)
app.include_router(teacher_documents.router())


# --- EduTicTac Play, miniatures ---

play_ingest = PlayIngest(get_conn)
app.include_router(play_ingest.router())

_DATA_DIR = Path(DB_PATH).parent
thumbnails = Thumbnails(
    thumb_dir=os.environ.get("RECURSOS_THUMB_DIR", "/var/lib/recursos-api/thumb"),
    game_thumb_dir=os.environ.get("RECURSOS_GAME_THUMB_DIR") or str(_DATA_DIR / "game-images"),
    overrides_path=os.environ.get("RECURSOS_IMAGE_OVERRIDES") or str(_DATA_DIR / "image-overrides.json"),
)
app.include_router(thumbnails.router())


# --- Catàleg ---

catalogue = Catalogue(
    get_conn, sessions,
    image_overrides=thumbnails.image_overrides,
    load_eduhoot=lambda teacher_sub: _load_eduhoot_resources(teacher_sub),
)
app.include_router(catalogue.router())


@app.post("/api/internal/import-catalog")
async def import_catalog_endpoint(request: Request) -> dict:
    """Ingesta del catálogo federado que Commons descarga y verifica por hash."""
    supplied = request.headers.get("Authorization", "")
    expected = f"Bearer {RESOURCES_IMPORT_TOKEN}" if RESOURCES_IMPORT_TOKEN else ""
    if not expected or not hmac.compare_digest(supplied, expected):
        raise HTTPException(status_code=401, detail="invalid import token")
    try:
        body = await request.json()
        result = import_catalog(body.get("catalog"))
    except (ValueError, TypeError, AttributeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return result


@app.post("/api/internal/export-catalog")
async def export_catalog_endpoint(request: Request) -> dict:
    """Endpoint interno para regenerar games.json/games-home.json tras un import."""
    supplied = request.headers.get("Authorization", "")
    expected = f"Bearer {RESOURCES_IMPORT_TOKEN}" if RESOURCES_IMPORT_TOKEN else ""
    if not expected or not hmac.compare_digest(supplied, expected):
        raise HTTPException(status_code=401, detail="invalid import token")
    if not EXPORT_CATALOG_DIR:
        raise HTTPException(status_code=503, detail="export-catalog is not configured")
    return export_catalog(out_dir=EXPORT_CATALOG_DIR)


# --- Alumnat ---

student_access = StudentIdentities(
    EDUTICTAC_ID_API_URL,
    teacher_token=lambda: EDUTICTAC_ID_TEACHER_TOKEN,
    central_session=CENTRAL_SESSION,
    central_headers=sessions.central_headers,
    require_teacher=sessions.require_teacher,
    rate_limited=request_rate_limited,
    start_session=lambda response, uid, max_age: sessions.set_session_cookie(
        response, sessions.make_session(uid), max_age),
    end_session=sessions.delete_session_cookie,
)
app.include_router(student_access.router())


# --- Administració ---

@app.get("/api/admin/sources")
def admin_sources(request: Request) -> dict:
    sessions.require_admin(request)
    with get_conn() as conn:
        counts = {
            r["provider"]: r["n"]
            for r in conn.execute(
                "SELECT provider, COUNT(*) AS n FROM resources WHERE active = 1 GROUP BY provider"
            )
        }
        last = {}
        for r in conn.execute(
            "SELECT * FROM sync_runs WHERE id IN (SELECT MAX(id) FROM sync_runs GROUP BY provider)"
        ):
            last[r["provider"]] = {
                "status": r["status"],
                "fetched": r["fetched"],
                "created": r["created"],
                "updated": r["updated"],
                "unchanged": r["unchanged"],
                "errors": r["errors"],
                "started_at": r["started_at"],
                "finished_at": r["finished_at"],
            }
    return {
        "providers": [
            {
                "provider": p,
                "resources": counts.get(p, 0),
                "last_sync": last.get(p),
            }
            for p in sorted(counts)
        ]
    }


@app.get("/api/admin/educrea/reviews")
def admin_educrea_reviews(request: Request, status: str = "pending") -> dict:
    sessions.require_admin(request)
    return educrea_publications.admin_list(status)


@app.get("/api/admin/educrea/reviews/{key}/preview")
def admin_educrea_preview(key: str, request: Request) -> Response:
    sessions.require_admin(request)
    return Response(educrea_publications.preview(key), media_type="text/html; charset=utf-8", headers={
        "Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "no-referrer", "Content-Security-Policy": CSP,
        "Cross-Origin-Resource-Policy": "same-origin",
    })


@app.post("/api/admin/educrea/reviews/{key}")
async def admin_educrea_decision(key: str, request: Request) -> dict:
    await run_in_threadpool(sessions.require_admin, request)
    try:
        data = await request.json()
        if not isinstance(data, dict):
            raise ValueError
    except (ValueError, TypeError):
        raise HTTPException(status_code=422, detail="invalid review") from None
    return educrea_publications.admin_decide(key, request.headers.get("if-match"),
                                              data.get("decision"), data.get("feedback", ""))


# --- Noms que les proves criden directament sobre `main` ---

from app import oidc  # noqa: E402, F401
from app.play_ingest import PlayResourcePublishIn, _play_url  # noqa: E402, F401
from app.session import AUTH_NEXT_COOKIE, SESSION_COOKIE, auth_next_url  # noqa: E402, F401
from app.student_identities import ActivityAssignmentIn, PinRegenerateIn, StudentBatchIn, StudentLoginIn  # noqa: E402, F401

activity_assignment_results = student_access.activity_assignment_results
activity_assignments = student_access.activity_assignments
auth_callback = auth.auth_callback
create_activity_assignment = student_access.create_activity_assignment
create_student_batch = student_access.create_student_batch
get_play_activity = play_ingest.get_play_activity
list_resources = catalogue.list_resources
list_teacher_favorites = catalogue.list_teacher_favorites
make_session = sessions.make_session
parse_session = sessions.parse_session
publish_play_activity = play_ingest.publish_play_activity
regenerate_student_pin = student_access.regenerate_student_pin
student_identities = student_access.student_identities
student_identity_by_code = student_access.student_identity_by_code
student_login = student_access.student_login
student_summary = student_access.student_summary
unpublish_play_activity = play_ingest.unpublish_play_activity
