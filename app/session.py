"""Qui fa cada petició: sessió central de Commons, sessió pròpia del Banc o anònima.

El Banc no valida les galetes centrals: les reenvia a l'id-api per la xarxa interna,
amb el testimoni d'aplicació, i rep la identitat estable. El `sub` d'Authentik és el
mateix en tots els proveïdors (`hashed_user_id`), així que `oidc:<sub>` coincidix
amb les dades que el Banc ja tenia de cada docent.
"""

import hashlib
import json
import logging
import secrets
import sqlite3
import time
import urllib.parse
from collections.abc import Callable

import httpx
from edutictac_community.community import Identity
from edutictac_community.session import SignedSession
from fastapi import HTTPException, Request, Response

from . import config, oidc
from .student_identities import clean_public_code, student_uid

logger = logging.getLogger("recursos_api")

SESSION_COOKIE = "recursos_session"
AUTH_NEXT_COOKIE = "recursos_auth_next"
ALLOWED_AUTH_NEXT_HOSTS = {"edutictac.es", "recursos.edutictac.es"}
CENTRAL_COOKIES = ("edutictac_oidc", "edutictac_id")
CENTRAL_CACHE_SECONDS = 30


def auth_next_url(raw: str) -> str:
    value = (raw or "").strip()
    if not value:
        return "/"
    try:
        parsed = urllib.parse.urlparse(value)
    except ValueError:
        return "/"
    if parsed.scheme != "https" or parsed.netloc not in ALLOWED_AUTH_NEXT_HOSTS:
        return "/"
    return urllib.parse.urlunparse((parsed.scheme, parsed.netloc, parsed.path or "/", "", parsed.query, ""))


class Sessions:
    def __init__(self, get_conn: Callable[[], sqlite3.Connection], secret: str, *,
                 cookie_secure: bool, central: bool, api_url: str):
        self.get_conn = get_conn
        self.cookie_secure = cookie_secure
        self.central = central
        self.api_url = api_url
        self._signed = SignedSession(secret, SESSION_COOKIE, cookie_secure=cookie_secure)
        self._central_cache: dict[str, tuple[float, tuple[str, bool, str] | None]] = {}

    def make_session(self, uid: str, admin: bool = False) -> str:
        return self._signed.encode({"uid": uid, "admin": bool(admin)})

    def parse_session(self, cookie: str | None) -> dict | None:
        return self._signed.decode(cookie)

    def set_session_cookie(self, response: Response, value: str, max_age: int) -> None:
        response.set_cookie(
            SESSION_COOKIE,
            value,
            httponly=True,
            secure=self.cookie_secure,
            samesite="lax",
            path="/",
            max_age=max_age,
        )

    def set_auth_next_cookie(self, response: Response, value: str) -> None:
        response.set_cookie(
            AUTH_NEXT_COOKIE,
            value,
            httponly=True,
            secure=self.cookie_secure,
            samesite="lax",
            path="/api/auth",
            max_age=600,
        )

    def delete_auth_next_cookie(self, response: Response) -> None:
        response.delete_cookie(
            AUTH_NEXT_COOKIE,
            path="/api/auth",
            secure=self.cookie_secure,
            samesite="lax",
        )

    def delete_session_cookie(self, response: Response) -> None:
        response.delete_cookie(
            SESSION_COOKIE,
            path="/",
            secure=self.cookie_secure,
            samesite="lax",
        )

    def session_admin(self, uid: str, cookie_admin: bool) -> bool:
        if uid.startswith("oidc:") and oidc.is_admin_sub(uid[len("oidc:"):]):
            return True
        return cookie_admin

    def central_identity(self, request: Request) -> tuple[str, bool, str] | None:
        """(uid, admin, nom visible) de la sessió central, o None."""
        if not self.central or not self.api_url or not config.EDUTICTAC_ID_APP_TOKEN:
            return None
        cookies = {name: request.cookies[name] for name in CENTRAL_COOKIES if request.cookies.get(name)}
        if not cookies:
            return None
        key = hashlib.sha256(json.dumps(cookies, sort_keys=True).encode()).hexdigest()
        now = time.monotonic()
        cached = self._central_cache.get(key)
        if cached and cached[0] > now:
            return cached[1]
        try:
            response = httpx.get(
                f"{self.api_url}/api/internal/session/resolve",
                headers={
                    "Authorization": f"Bearer {config.EDUTICTAC_ID_APP_TOKEN}",
                    "Cookie": "; ".join(f"{name}={value}" for name, value in cookies.items()),
                },
                timeout=3,
            )
            data = response.json() if response.status_code == 200 else {}
        except (httpx.HTTPError, ValueError) as exc:
            # Sense id-api, ningú queda identificat per la sessió central (mai a l'inrevés).
            logger.warning("central session unavailable: %s", exc.__class__.__name__)
            return None
        result = None
        if (data.get("kind") == "oidc" and data.get("sub")
                and data.get("role") in ("profesor", "administrador")):
            sub = str(data["sub"])
            admin = data.get("role") == "administrador" or oidc.is_admin_sub(sub)
            result = (f"oidc:{sub}", admin, str(data.get("display_name") or ""))
        elif data.get("kind") == "student" and data.get("id") and data.get("public_code"):
            result = (student_uid(clean_public_code(data["public_code"]), data["id"]), False, "")
        if len(self._central_cache) > 1000:
            self._central_cache.clear()
        self._central_cache[key] = (now + CENTRAL_CACHE_SECONDS, result)
        return result

    def local_session(self, request: Request) -> tuple[str, bool]:
        """Sessió pròpia del Banc. Amb la sessió central només val la identitat anònima."""
        sess = self.parse_session(request.cookies.get(SESSION_COOKIE))
        if not sess or not sess.get("uid"):
            return "", False
        uid = sess["uid"]
        if self.central and (uid.startswith("oidc:") or uid.startswith("student:")):
            return "", False
        return uid, self.session_admin(uid, bool(sess.get("admin")))

    def merge_anonymous(self, anonymous_uid: str, uid: str) -> None:
        """Passa favorits, valoracions i avisos anònims al compte, sense duplicar res.

        Si el compte ja tenia una valoració o un avís del mateix recurs, el seu queda i
        l'anònim es descompta del resum perquè les mitjanes continuen sent correctes.
        """
        with self.get_conn() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO favorites (user_id, game_key, created_at) "
                "SELECT ?, game_key, created_at FROM favorites WHERE user_id = ?",
                (uid, anonymous_uid),
            )
            conn.execute("DELETE FROM favorites WHERE user_id = ?", (anonymous_uid,))
            duplicated = conn.execute(
                "SELECT a.game_key, a.value FROM ratings a JOIN ratings b "
                "ON b.game_key = a.game_key AND b.user_id = ? WHERE a.user_id = ?",
                (uid, anonymous_uid),
            ).fetchall()
            for game_key, value in duplicated:
                conn.execute(
                    "UPDATE rating_summary SET sum = MAX(sum - ?, 0), count = MAX(count - 1, 0), "
                    "avg = CASE WHEN count - 1 > 0 THEN (sum - ?) * 1.0 / (count - 1) ELSE 0 END "
                    "WHERE game_key = ?",
                    (value, value, game_key),
                )
            conn.execute(
                "INSERT OR IGNORE INTO ratings (user_id, game_key, value, updated_at) "
                "SELECT ?, game_key, value, updated_at FROM ratings WHERE user_id = ?",
                (uid, anonymous_uid),
            )
            conn.execute("DELETE FROM ratings WHERE user_id = ?", (anonymous_uid,))
            reported = conn.execute(
                "SELECT a.game_key FROM reports a JOIN reports b "
                "ON b.game_key = a.game_key AND b.user_id = ? WHERE a.user_id = ?",
                (uid, anonymous_uid),
            ).fetchall()
            for (game_key,) in reported:
                conn.execute(
                    "UPDATE broken_reports SET count = MAX(count - 1, 0) WHERE game_key = ?", (game_key,)
                )
            conn.execute(
                "INSERT OR IGNORE INTO reports (user_id, game_key, reported_at) "
                "SELECT ?, game_key, reported_at FROM reports WHERE user_id = ?",
                (uid, anonymous_uid),
            )
            conn.execute("DELETE FROM reports WHERE user_id = ?", (anonymous_uid,))

    def adopt_central(self, request: Request, response: Response | None) -> tuple[str, bool] | None:
        """Identitat central; si el navegador portava un uid anònim, el fusiona i l'oblida."""
        central = self.central_identity(request)
        if not central:
            if response is not None and self.central and request.cookies.get(SESSION_COOKIE) and not self.local_session(request)[0]:
                # Una sessió pròpia antiga de docent o alumne ja no val: s'esborra.
                self.delete_session_cookie(response)
            return None
        uid, admin, _name = central
        local_uid, _local_admin = self.local_session(request)
        if local_uid and not local_uid.startswith(("oidc:", "student:")):
            self.merge_anonymous(local_uid, uid)
            if response is not None:
                self.delete_session_cookie(response)
        elif response is not None and request.cookies.get(SESSION_COOKIE) and not local_uid:
            # Una sessió pròpia antiga de docent o alumne ja no val: s'esborra.
            self.delete_session_cookie(response)
        return uid, admin

    def get_session(self, request: Request) -> tuple[str, bool]:
        """Devuelve (uid, admin): primer la sessió central, després la pròpia del Banc."""
        central = self.central_identity(request)
        if central:
            return central[0], central[1]
        return self.local_session(request)

    def ensure_uid(self, request: Request, response: Response) -> tuple[str, bool]:
        """Garantiza identidad anónima: devuelve (uid, admin) y fija la cookie si faltaba."""
        central = self.adopt_central(request, response)
        if central:
            return central
        local_uid, local_admin = self.local_session(request)
        if local_uid:
            return local_uid, local_admin
        uid = secrets.token_hex(16)
        self.set_session_cookie(response, self.make_session(uid, admin=False), 60 * 60 * 24 * 365)
        return uid, False

    def resolve_community_identity(self, request: Request, response: Response) -> Identity:
        if request.method == "GET" and request.url.path.endswith("/preferences"):
            central = self.adopt_central(request, response)
            uid, admin = central if central else self.local_session(request)
            return Identity(uid=uid, admin=admin)
        uid, admin = self.ensure_uid(request, response)
        return Identity(uid=uid, admin=admin)

    def require_teacher(self, request: Request) -> str:
        uid, _ = self.get_session(request)
        if not uid.startswith("oidc:"):
            raise HTTPException(status_code=401, detail="teacher authentication required")
        return uid

    def require_admin(self, request: Request) -> None:
        _, admin = self.get_session(request)
        if not admin:
            raise HTTPException(status_code=403, detail="admin required")
