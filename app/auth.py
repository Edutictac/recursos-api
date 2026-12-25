"""Entrada i eixida de docents: OIDC propi (Authentik) o sessió central de Commons."""

import logging
import urllib.parse

from fastapi import APIRouter, HTTPException, Query, Request, Response
from fastapi.responses import RedirectResponse

from . import config, oidc
from .session import AUTH_NEXT_COOKIE, Sessions, auth_next_url

logger = logging.getLogger("recursos_api")


def describe_oidc_error(exc: Exception) -> str:
    parts = [exc.__class__.__name__]
    for attr in ("error", "description"):
        value = getattr(exc, attr, None)
        if value:
            parts.append(f"{attr}={str(value)[:160]}")
    message = str(exc)
    if message and "code=" not in message and "state=" not in message:
        parts.append(f"message={message[:160]}")
    return " ".join(parts)


def _student_payload(uid: str) -> dict:
    if not uid.startswith("student:"):
        return {"student_logged_in": False, "student_code": ""}
    parts = uid.split(":", 2)
    return {
        "student_logged_in": True,
        "student_code": parts[1] if len(parts) > 1 else "",
    }


class Auth:
    def __init__(self, sessions: Sessions, commons_url: str):
        self.sessions = sessions
        self.commons_url = commons_url

    def router(self) -> APIRouter:
        router = APIRouter()
        router.add_api_route("/api/auth/login", self.auth_login, methods=["GET"])
        router.add_api_route("/api/auth/callback", self.auth_callback, methods=["GET"])
        router.add_api_route("/api/auth/logout", self.auth_logout, methods=["GET"])
        router.add_api_route("/api/auth/me", self.auth_me, methods=["GET"])
        return router

    def auth_login(self, next_url: str = Query("", alias="next")) -> RedirectResponse:
        if self.sessions.central:
            # S'entra en Commons i es torna al Banc (o a la pàgina d'edutictac.es que ho demana).
            return_to = auth_next_url(next_url)
            if return_to == "/":
                return_to = f"{config.APP_BASE_URL}/"
            return RedirectResponse(
                f"{self.commons_url}/api/auth/oidc/login?next={urllib.parse.quote(return_to, safe='')}"
            )
        if not oidc.enabled():
            raise HTTPException(status_code=503, detail="oidc not configured")
        url, state_cookie = oidc.build_login_url()
        return_to = auth_next_url(next_url)
        response = RedirectResponse(url)
        response.set_cookie(
            oidc.OIDC_STATE_COOKIE, state_cookie,
            httponly=True, secure=self.sessions.cookie_secure, samesite="lax", path="/api/auth", max_age=600,
        )
        self.sessions.set_auth_next_cookie(response, return_to)
        return response

    def auth_callback(self, request: Request, code: str = "", state: str = "") -> RedirectResponse:
        if not oidc.enabled():
            raise HTTPException(status_code=503, detail="oidc not configured")
        if not code or not state:
            raise HTTPException(status_code=400, detail="missing code or state")
        state_cookie = request.cookies.get(oidc.OIDC_STATE_COOKIE)
        try:
            info = oidc.handle_callback(state, code, state_cookie)
        except Exception as exc:  # noqa: BLE001
            logger.warning("OIDC callback failed: %s", describe_oidc_error(exc))
            raise HTTPException(status_code=401, detail="oauth callback failed") from exc

        uid = f"oidc:{info['sub']}"
        admin = bool(info["admin"])
        return_to = auth_next_url(request.cookies.get(AUTH_NEXT_COOKIE, ""))
        response = RedirectResponse(return_to)
        self.sessions.set_session_cookie(response, self.sessions.make_session(uid, admin=admin), 60 * 60 * 24 * 30)
        response.delete_cookie(
            oidc.OIDC_STATE_COOKIE,
            path="/api/auth",
            secure=self.sessions.cookie_secure,
            samesite="lax",
        )
        self.sessions.delete_auth_next_cookie(response)
        return response

    def auth_logout(self) -> RedirectResponse:
        response = RedirectResponse("/")
        self.sessions.delete_session_cookie(response)
        return response

    def auth_me(self, request: Request, response: Response) -> dict:
        central = self.sessions.adopt_central(request, response)
        uid, admin = central if central else self.sessions.local_session(request)
        logged_in = bool(uid.startswith("oidc:"))
        sub = uid[len("oidc:"):] if logged_in else ""
        return {
            "logged_in": logged_in,
            "admin": admin,
            "sub": sub,
            "admin_sub": sub,
            "central": self.sessions.central,
            "commons_url": self.commons_url if self.sessions.central else "",
            **_student_payload(uid),
        }
