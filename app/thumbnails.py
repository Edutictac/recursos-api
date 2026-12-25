"""Miniatures: proxy amb memòria cau per a tercers i captures pròpies del catàleg."""

import hashlib
import json
import logging
import re
import time
import urllib.parse
from pathlib import Path

from fastapi import APIRouter, HTTPException, Response
from fastapi.responses import FileResponse

from . import config
from .httpclient import get_bytes

logger = logging.getLogger("recursos_api")

THUMB_MAX_BYTES = 5 * 1024 * 1024
THUMB_TTL = 7 * 24 * 3600
GAME_THUMB_NAME = re.compile(r"[a-f0-9]{32}\.png\Z")
_CONTENT_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".svg": "image/svg+xml",
}


class Thumbnails:
    def __init__(self, thumb_dir: str, game_thumb_dir: str, overrides_path: str):
        self.thumb_dir = thumb_dir
        self.game_thumb_dir = game_thumb_dir
        self.overrides_path = overrides_path
        self._overrides_cache: tuple[float, dict[str, str]] = (-1.0, {})

    def router(self) -> APIRouter:
        router = APIRouter()
        router.add_api_route("/api/thumb", self.thumb_proxy, methods=["GET"])
        router.add_api_route("/api/game-thumb/{filename}", self.game_thumb, methods=["GET"])
        return router

    def image_overrides(self) -> dict[str, str]:
        """Miniatures capturades (proveïdor:id → /api/game-thumb/...), rellegides si canvia el fitxer."""
        try:
            mtime = Path(self.overrides_path).stat().st_mtime
        except OSError:
            return {}
        if mtime != self._overrides_cache[0]:
            try:
                data = json.loads(Path(self.overrides_path).read_text(encoding="utf-8"))
            except (OSError, ValueError):
                data = {}
            clean = {str(k): str(v) for k, v in data.items()
                     if isinstance(data, dict) and isinstance(v, str) and v.startswith("/api/game-thumb/")} if isinstance(data, dict) else {}
            self._overrides_cache = (mtime, clean)
        return self._overrides_cache[1]

    def _thumb_cache_path(self, url: str) -> Path:
        digest = hashlib.sha256(url.encode()).hexdigest()
        return Path(self.thumb_dir) / digest[:2] / f"{digest}.bin"

    def thumb_proxy(self, url: str = "") -> Response:
        """Sirve una miniatura remota (allowlist) con caché en disco."""
        if not url:
            raise HTTPException(400, "falta url")

        parsed = urllib.parse.urlparse(url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise HTTPException(400, "url inválida")
        if parsed.hostname not in config.THUMB_ALLOWED_HOSTS:
            raise HTTPException(403, "host no permitido")

        cache_path = self._thumb_cache_path(url)
        if cache_path.exists() and (time.time() - cache_path.stat().st_mtime) < THUMB_TTL:
            data = cache_path.read_bytes()
        else:
            try:
                data = get_bytes(url)
            except Exception as exc:  # noqa: BLE001
                logger.warning("thumb fetch failed %s: %s", url, exc)
                raise HTTPException(502, "no se pudo obtener la imagen") from exc

            if len(data) > THUMB_MAX_BYTES:
                raise HTTPException(413, "imagen demasiado grande")

            cache_path.parent.mkdir(parents=True, exist_ok=True)
            cache_path.write_bytes(data)

        ext = Path(parsed.path).suffix.lower()
        media_type = _CONTENT_TYPES.get(ext, "application/octet-stream")
        return Response(
            content=data,
            media_type=media_type,
            headers={"Cache-Control": "public, max-age=86400"},
        )

    def game_thumb(self, filename: str) -> FileResponse:
        """Sirve capturas generadas para el catálogo; nunca rutas arbitrarias."""
        if not GAME_THUMB_NAME.fullmatch(filename):
            raise HTTPException(status_code=404)
        path = Path(self.game_thumb_dir) / filename
        if not path.is_file():
            raise HTTPException(status_code=404)
        return FileResponse(
            path,
            media_type="image/png",
            headers={"Cache-Control": "public, max-age=31536000, immutable"},
        )
