"""Alumnat sense compte: entrada amb codi i PIN, i gestió docent de credencials.

El Banc no guarda cap dada de l'alumnat. Tot es demana a l'id-api d'EduTicTac i ací
només es comprova qui ho demana i que la resposta tinga la forma esperada.
"""

import logging
import re
from collections.abc import Callable

import httpx
from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel

logger = logging.getLogger("recursos_api")

STUDENT_SESSION_SECONDS = 60 * 60 * 24 * 180


class StudentLoginIn(BaseModel):
    public_code: str
    pin: str


class StudentBatchIn(BaseModel):
    count: int
    pin_length: int = 4


class PinRegenerateIn(BaseModel):
    pin_length: int = 4


class ActivityAssignmentIn(BaseModel):
    group_id: str
    app_id: str
    activity_id: str
    title: str = ""


def clean_public_code(value) -> str:
    return re.sub(r"[^A-Z0-9]+", "", str(value).upper())[:12]


def student_uid(public_code: str, identity_id) -> str:
    return f"student:{public_code}:{identity_id}"


def _pin_length(value) -> int:
    return 6 if int(value or 4) == 6 else 4


def _expect(data, **fields: type) -> dict:
    """Exigix un objecte JSON amb els camps i tipus indicats."""
    if not isinstance(data, dict) or not all(isinstance(data.get(k), t) for k, t in fields.items()):
        raise HTTPException(status_code=502, detail="invalid student identity response")
    return data


class StudentIdentities:
    # Els mètodes que són endpoints no porten docstring: FastAPI la publicaria en l'OpenAPI.

    def __init__(self, api_url: str, *, teacher_token: Callable[[], str], central_session: bool,
                 central_headers: Callable[[Request], dict[str, str]],
                 require_teacher: Callable[[Request], str], rate_limited: Callable[[Request], bool],
                 start_session: Callable[[Response, str, int], None],
                 end_session: Callable[[Response], None]):
        self.api_url = api_url
        self.teacher_token = teacher_token
        self.central_session = central_session
        self.central_headers = central_headers
        self.require_teacher = require_teacher
        self.rate_limited = rate_limited
        self.start_session = start_session
        self.end_session = end_session

    def router(self) -> APIRouter:
        router = APIRouter()
        for method, path, endpoint, status in (
            ("POST", "/api/student/login", self.student_login, None),
            ("POST", "/api/student/logout", self.student_logout, None),
            ("POST", "/api/teacher/student-batches", self.create_student_batch, None),
            ("GET", "/api/teacher/student-summary", self.student_summary, None),
            ("GET", "/api/teacher/student-identities", self.student_identities, None),
            ("GET", "/api/teacher/student-identities/by-code/{public_code}", self.student_identity_by_code, None),
            ("POST", "/api/teacher/activity-assignments", self.create_activity_assignment, 201),
            ("GET", "/api/teacher/activity-assignments", self.activity_assignments, None),
            ("GET", "/api/teacher/activity-assignments/{assignment_id}/results", self.activity_assignment_results, None),
            ("POST", "/api/teacher/student-identities/{identity_id}/regenerate-pin", self.regenerate_student_pin, None),
        ):
            router.add_api_route(path, endpoint, methods=[method], status_code=status)
        return router

    # --- Crides a l'id-api ---

    def _call(self, method: str, path: str, action: str, *, timeout: int = 10,
              errors: dict[int, str] | None = None, **options):
        """Crida l'id-api i en torna el JSON. `errors`: estats que es passen al client."""
        try:
            response = getattr(httpx, method)(f"{self.api_url}{path}", timeout=timeout, **options)
        except httpx.HTTPError as exc:
            logger.warning("%s id api failed: %s", action, exc.__class__.__name__)
            raise HTTPException(status_code=502, detail="student identity service unavailable") from exc
        if errors and response.status_code in errors:
            raise HTTPException(status_code=response.status_code, detail=errors[response.status_code])
        if response.status_code >= 400:
            raise HTTPException(status_code=502, detail="student identity service rejected request")
        return response.json()

    def _teacher_call(self, request: Request, method: str, path: str, action: str, **options):
        # Amb la sessió central, Commons aplica els permisos d'aula de cada docent.
        # El testimoni de servei és una identitat única, compartida per tot el Banc.
        headers = (self.central_headers(request) if self.central_session
                   else {"Authorization": f"Bearer {self.teacher_token()}"})
        return self._call(method, path, action, headers=headers, **options)

    def _require_configured(self) -> None:
        if not self.api_url or not (self.central_session or self.teacher_token()):
            raise HTTPException(status_code=503, detail="student credential service not configured")

    # --- Alumnat ---

    def student_login(self, payload: StudentLoginIn, request: Request, response: Response) -> dict:
        if self.central_session:
            # Amb la sessió central, l'alumnat entra amb codi i PIN en Commons.
            raise HTTPException(status_code=409, detail="use central login")
        if self.rate_limited(request):
            raise HTTPException(status_code=429, detail="too many requests")
        if not self.api_url:
            raise HTTPException(status_code=503, detail="student login not configured")
        data = self._call(
            "post", "/api/auth/student", "student login",
            json={"public_code": payload.public_code.strip(), "pin": payload.pin.strip()},
            # Commons limita els intents per connexió: sense la IP, tot l'alumnat del Banc en compartiria una.
            headers={"X-Real-IP": request.client.host if request.client else ""},
            errors={401: "invalid student credentials", 429: "too many requests"},
        )
        identity = _expect(data, identity=dict)["identity"]
        if not identity.get("id") or not identity.get("public_code"):
            raise HTTPException(status_code=502, detail="invalid student identity response")
        public_code = clean_public_code(identity["public_code"])
        self.start_session(response, student_uid(public_code, identity["id"]), STUDENT_SESSION_SECONDS)
        return {"ok": True, "student_code": public_code}

    def student_logout(self, response: Response) -> dict:
        self.end_session(response)
        return {"ok": True}

    # --- Docents ---

    def create_student_batch(self, payload: StudentBatchIn, request: Request) -> dict:
        self.require_teacher(request)
        if self.rate_limited(request):
            raise HTTPException(status_code=429, detail="too many requests")
        self._require_configured()
        count = max(1, min(120, int(payload.count or 0)))
        data = _expect(self._teacher_call(
            request, "post", "/api/identities/batch", "student batch", timeout=15,
            json={"count": count, "pin_length": _pin_length(payload.pin_length), "tenant_id": "recursos"},
        ), identities=list)
        return {
            "batch_id": (data.get("group") or {}).get("id", ""),
            "credentials": [
                {"code": str(item.get("public_code", "")), "pin": str(item.get("pin", ""))}
                for item in data["identities"]
                if isinstance(item, dict) and item.get("public_code") and item.get("pin")
            ],
        }

    def student_summary(self, request: Request) -> dict:
        self.require_teacher(request)
        self._require_configured()
        return _expect(self._teacher_call(request, "get", "/api/teacher/summary", "student summary"))

    def student_identities(self, request: Request) -> dict:
        self.require_teacher(request)
        self._require_configured()
        return _expect(self._teacher_call(request, "get", "/api/teacher/identities", "student identities"),
                       identities=list)

    def student_identity_by_code(self, public_code: str, request: Request) -> dict:
        self.require_teacher(request)
        self._require_configured()
        safe_code = clean_public_code(public_code)
        if not safe_code:
            raise HTTPException(status_code=400, detail="invalid student code")
        return _expect(self._teacher_call(
            request, "get", f"/api/teacher/identities/by-code/{safe_code}", "student identity lookup",
            errors={404: "student identity not found"},
        ), identity=dict)

    def create_activity_assignment(self, payload: ActivityAssignmentIn, request: Request) -> dict:
        self.require_teacher(request)
        self._require_configured()
        body = {
            "group_id": str(payload.group_id or "").strip(),
            "app_id": str(payload.app_id or "").strip(),
            "activity_id": str(payload.activity_id or "").strip(),
            "title": str(payload.title or "").strip()[:160],
        }
        if not body["group_id"] or not body["app_id"] or not body["activity_id"]:
            raise HTTPException(status_code=400, detail="group_id, app_id and activity_id are required")
        return _expect(self._teacher_call(
            request, "post", "/api/teacher/activity-assignments", "activity assignment", json=body,
            errors={404: "group not found"},
        ), assignment=dict)

    def activity_assignments(self, request: Request, group_id: str = "", limit: int = 100) -> dict:
        self.require_teacher(request)
        self._require_configured()
        params: dict[str, str | int] = {"limit": max(1, min(500, int(limit or 100)))}
        if group_id:
            params["group_id"] = group_id.strip()
        return _expect(self._teacher_call(
            request, "get", "/api/teacher/activity-assignments", "activity assignments", params=params,
        ), assignments=list)

    def activity_assignment_results(self, assignment_id: str, request: Request) -> dict:
        self.require_teacher(request)
        self._require_configured()
        return _expect(self._teacher_call(
            request, "get", f"/api/teacher/activity-assignments/{assignment_id}/results", "activity assignment results",
            errors={404: "assignment not found"},
        ), assignment=dict, results=list)

    def regenerate_student_pin(self, identity_id: str, payload: PinRegenerateIn, request: Request) -> dict:
        self.require_teacher(request)
        self._require_configured()
        data = _expect(self._teacher_call(
            request, "post", f"/api/identities/{identity_id}/regenerate-pin", "student regenerate pin",
            params={"pin_length": _pin_length(payload.pin_length)},
            errors={404: "student identity not found"},
        ))
        if not data.get("id") or not data.get("pin"):
            raise HTTPException(status_code=502, detail="invalid student identity response")
        return {"id": str(data["id"]), "pin": str(data["pin"])}
