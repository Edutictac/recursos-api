"""Cerca unificada: índex federat, catàleg viu d'EduHoot i favorits del docent."""

import logging
import os
import re
import sqlite3
from collections.abc import Callable

from fastapi import APIRouter, Request

from . import config
from .db import PUBLIC_RESOURCE_SQL, VISIBLE_RESOURCE_SQL
from .httpclient import get_json_with_headers
from .models import Resource
from .packages import PROVIDER as PACKAGE_PROVIDER
from .providers.eduhoot import EduHootProvider
from .session import Sessions

logger = logging.getLogger("recursos_api")


def _filter_metadata(item: dict) -> None:
    if item["provider"] in (PACKAGE_PROVIDER, "teacher-link"):
        metadata = item.get("metadata_json") or {}
        item["metadata_json"] = {key: metadata[key] for key in ("format", "scorm_version") if key in metadata}


def _norm(s: str) -> str:
    return re.sub(r"[\u0300-\u036f]", "", s or "").lower()


def _eduhoot_resource_matches(resource: Resource, q: str, provider: str, format: str,
                              subject: str, stage: str, language: str, license: str,
                              license_known: bool | None) -> bool:
    if provider and resource.provider != provider:
        return False
    if format and resource.format != format:
        return False
    if subject and resource.subject != subject:
        return False
    if stage and resource.educational_stage != stage:
        return False
    if language and language not in resource.language:
        return False
    if license and resource.license != license:
        return False
    if license_known is not None and resource.license_known != license_known:
        return False
    term = _norm(q).strip()
    if term:
        haystack = _norm(" ".join([
            resource.title, resource.title_ca, resource.description,
            resource.description_ca, resource.author, " ".join(resource.tags),
            resource.external_id,
        ]))
        if term not in haystack:
            return False
    return True


def load_eduhoot_resources(teacher_sub: str) -> list[Resource]:
    if not config.EDUHOOT_RESOURCES_TOKEN:
        return []
    payload = get_json_with_headers(
        f"{config.EDUHOOT_RESOURCES_URL}/api/integrations/recursos/quizzes",
        {
            "Authorization": f"Bearer {config.EDUHOOT_RESOURCES_TOKEN}",
            **({"X-Teacher-Sub": teacher_sub} if teacher_sub else {}),
        },
    )
    if not isinstance(payload, list):
        raise ValueError("catálogo EduHoot no válido")
    provider = EduHootProvider()
    return [provider.normalize(raw) for raw in payload if provider._is_educational(raw)]


class Catalogue:
    def __init__(self, get_conn: Callable[[], sqlite3.Connection], sessions: Sessions, *,
                 image_overrides: Callable[[], dict[str, str]],
                 load_eduhoot: Callable[[str], list[Resource]]):
        self.get_conn = get_conn
        self.sessions = sessions
        self.image_overrides = image_overrides
        self.load_eduhoot = load_eduhoot

    def router(self) -> APIRouter:
        router = APIRouter()
        router.add_api_route("/api/resources", self.list_resources, methods=["GET"])
        router.add_api_route("/api/teacher/favorites", self.list_teacher_favorites, methods=["GET"])
        return router

    def list_resources(self, 
        request: Request,
        q: str = "",
        provider: str = "",
        format: str = "",
        subject: str = "",
        stage: str = "",
        language: str = "",
        license: str = "",
        license_known: bool | None = None,
        limit: int = 48,
        offset: int = 0,
    ) -> dict:
        limit = max(1, min(limit, 200))
        offset = max(0, offset)

        where = ["active = 1"]
        # In a local Commons deployment, EduHoot IDs belong to the local database.
        # The downloaded index carries IDs/URLs from the public server instead.
        if os.environ.get("EDUHOOT_LOCAL_CATALOG") == "1":
            where.append("provider != 'eduhoot'")
        params: list = []
        uid, _ = self.sessions.get_session(request)
        teacher_sub = uid[len("oidc:"):] if uid.startswith("oidc:") else ""
        if teacher_sub:
            where.append(VISIBLE_RESOURCE_SQL)
            params.append(uid)
        else:
            where.append(PUBLIC_RESOURCE_SQL)

        if provider:
            where.append("provider = ?")
            params.append(provider)
        if format:
            where.append("format = ?")
            params.append(format)
        if subject:
            where.append("subject = ?")
            params.append(subject)
        if stage:
            where.append("educational_stage = ?")
            params.append(stage)
        if language:
            where.append("language LIKE ?")
            params.append(f'%"{language}"%')
        if license:
            where.append("license = ?")
            params.append(license)
        if license_known is not None:
            where.append("license_known = ?")
            params.append(1 if license_known else 0)

        term = _norm(q).strip()
        if term:
            where.append(
                "(lower(title) LIKE ? OR lower(COALESCE(title_ca,'')) LIKE ? "
                "OR lower(COALESCE(description,'')) LIKE ? OR lower(COALESCE(description_ca,'')) LIKE ? "
                "OR lower(COALESCE(author,'')) LIKE ? OR lower(tags) LIKE ? OR lower(external_id) LIKE ?)"
            )
            like = f"%{term}%"
            params.extend([like, like, like, like, like, like, like])

        where_sql = " WHERE " + " AND ".join(where)

        with self.get_conn() as conn:
            total = conn.execute(
                f"SELECT COUNT(*) AS n FROM resources{where_sql}", params
            ).fetchone()["n"]
            rows = conn.execute(
                f"SELECT * FROM resources{where_sql} ORDER BY title",
                params,
            ).fetchall()

        indexed = [Resource.from_row(row) for row in rows]
        indexed_ids = {(resource.provider, resource.external_id) for resource in indexed}
        dynamic = []
        if not provider or provider == "eduhoot":
            try:
                dynamic = self.load_eduhoot(teacher_sub)
            except Exception as exc:  # noqa: BLE001
                logger.warning("EduHoot catalog unavailable: %s", exc)
        for resource in dynamic:
            if (resource.provider, resource.external_id) in indexed_ids:
                continue
            if _eduhoot_resource_matches(resource, q, provider, format, subject, stage, language, license, license_known):
                indexed.append(resource)
        indexed.sort(key=lambda resource: resource.title.lower())
        page = indexed[offset:offset + limit]
        items = [resource.to_dict() for resource in page]
        overrides = self.image_overrides()
        for item in items:
            if not item.get("thumbnail_url"):
                item["thumbnail_url"] = overrides.get(f"{item['provider']}:{item['external_id']}", "")
        owned_ids: set[str] = set()
        if teacher_sub:
            try:
                with self.get_conn() as conn:
                    owned_ids = {row["id"] for row in conn.execute(
                        "SELECT id FROM educrea_activities WHERE owner_sub=? AND status='approved'",
                        (teacher_sub,)).fetchall()}
            except sqlite3.Error:
                owned_ids = set()
        for item in items:
            metadata = item.get("metadata_json") or {}
            item["owned"] = bool(teacher_sub) and (
                (item["provider"] == "edutictac-educrea" and item["external_id"] in owned_ids)
                or (item["provider"] in ("teacher-upload", PACKAGE_PROVIDER, "teacher-link") and metadata.get("owner_uid") == uid)
            )
            _filter_metadata(item)
        return {
            "total": len(indexed),
            "offset": offset,
            "limit": limit,
            "items": items,
        }

    def list_teacher_favorites(self, request: Request, limit: int = 200) -> dict:
        """Resolve los favoritos del docente a recursos completos del índice."""
        uid = self.sessions.require_teacher(request)
        limit = max(1, min(limit, 200))
        with self.get_conn() as conn:
            favorite_keys = [row["game_key"] for row in conn.execute(
                "SELECT game_key FROM favorites WHERE user_id = ? ORDER BY created_at DESC LIMIT ?",
                (uid, limit),
            ).fetchall()]
            rows = conn.execute(
                f"""
                SELECT r.*
                FROM favorites f
                JOIN resources r ON (
                    r.external_id = f.game_key
                    OR r.source_url = f.game_key
                    OR r.play_url = f.game_key
                    OR r.reuse_url = f.game_key
                    OR r.download_url = f.game_key
                )
                WHERE f.user_id = ? AND r.active = 1
                  AND {VISIBLE_RESOURCE_SQL}
                ORDER BY f.created_at DESC, r.title
                LIMIT ?
                """,
                (uid, uid, limit),
            ).fetchall()
        resources = [Resource.from_row(row) for row in rows]
        known = {resource.external_id for resource in resources}
        teacher_sub = uid[len("oidc:"):] if uid.startswith("oidc:") else ""
        try:
            dynamic = self.load_eduhoot(teacher_sub)
        except Exception as exc:  # noqa: BLE001
            logger.warning("EduHoot favorites unavailable: %s", exc)
            dynamic = []
        favorite_key_set = set(favorite_keys)
        resources.extend(
            resource for resource in dynamic
            if resource.external_id not in known
            and (resource.external_id in favorite_key_set
                 or resource.source_url in favorite_key_set
                 or resource.play_url in favorite_key_set)
        )
        items = [resource.to_dict() for resource in resources[:limit]]
        for item in items:
            _filter_metadata(item)
        return {"total": len(resources), "items": items}
