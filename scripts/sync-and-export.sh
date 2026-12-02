#!/usr/bin/env bash
# Sincroniza los providers, genera miniaturas pendientes y regenera el catálogo
# que sirve la web activa. Se ejecuta desde el timer systemd recursos-sync.timer.
set -euo pipefail

APP_DIR="/opt/recursos-api"
CATALOG_DIR="/tmp/recursos-catalog"
WWW_DATA="/var/www/recursos-current/data"
LEGACY_GAMES="$APP_DIR/data/games-legacy.json"
DB="/var/lib/recursos-api/recursos.db"
PACKAGES="/var/lib/recursos-api/packages"
IMAGES="/var/lib/recursos-api/game-images"
OVERRIDES="/var/lib/recursos-api/image-overrides.json"
STATE="/var/lib/recursos-api/capture-state.json"

cd "$APP_DIR"
PY="$APP_DIR/.venv/bin/python"

for provider in jclic h5p eduhoot; do
  echo "[sync] $provider"
  "$PY" -m app.cli sync "$provider"
done

echo "[captures]"
"$PY" scripts/capture-pending.py \
  --db "$DB" --packages "$PACKAGES" --images "$IMAGES" \
  --overrides "$OVERRIDES" --state "$STATE" \
  --image recursos-capture-offline:local --proxy 127.0.0.1:8765 \
  --limit 120 || echo "[captures] ha fallado; se continúa con el catálogo actual"

echo "[export-catalog]"
RECURSOS_IMAGE_OVERRIDES="$OVERRIDES" "$PY" -m app.cli export-catalog \
  --games "$LEGACY_GAMES" --out-dir "$CATALOG_DIR"

for name in games.json games-home.json; do
  cp "$CATALOG_DIR/$name" "$WWW_DATA/.$name.new"
  mv -f "$WWW_DATA/.$name.new" "$WWW_DATA/$name"
done

echo "[done] $(date -Is)"
