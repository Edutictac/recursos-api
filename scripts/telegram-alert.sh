#!/usr/bin/env bash
# Envia un avís de Telegram del Banc de recursos. Ús: telegram-alert.sh "missatge"
# Les credencials es lligen d'un fitxer privat i el token no apareix mai a la línia d'ordres.
set -uo pipefail
ENV_FILE="${TELEGRAM_ALERT_ENV:-/home/samgua/.config/telegram-alert.env}"
TAG="[VPS edutictac] Banc de recursos"
[[ -r "$ENV_FILE" ]] || { echo "sense $ENV_FILE" >&2; exit 1; }
# shellcheck disable=SC1090
. "$ENV_FILE"
printf 'url = "https://api.telegram.org/bot%s/sendMessage"\n' "$TELEGRAM_TOKEN" | \
  curl -s --max-time 20 -K - --data-urlencode chat_id="$TELEGRAM_CHAT" \
    --data-urlencode text="$TAG: ${1:-avís sense text}" | grep -q '"ok":true' \
  || { echo "avís de Telegram no confirmat" >&2; exit 1; }
