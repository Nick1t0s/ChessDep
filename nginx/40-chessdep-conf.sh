#!/bin/sh
# Выбор режима: есть сертификаты — HTTPS (443 + редирект с 80), нет — только HTTP.
set -e
if [ -f /etc/nginx/certs/fullchain.pem ] && [ -f /etc/nginx/certs/privkey.pem ]; then
  tpl=/etc/nginx/chessdep/https.conf.template
  echo "chessdep: HTTPS mode"
else
  tpl=/etc/nginx/chessdep/http.conf.template
  echo "chessdep: HTTP mode (no certs in /etc/nginx/certs)"
fi
HTTPS_PORT="${HTTPS_PORT:-8443}"
SERVER_NAME_TRIMMED="$(printf '%s' "${SERVER_NAME:-}" | tr -d ' \t\r\n' | tr '[:upper:]' '[:lower:]')"
if [ -n "$SERVER_NAME_TRIMMED" ]; then
  HTTP_HOST_CHECK="if (\$host != \"${SERVER_NAME_TRIMMED}\") { return 444; }"
  REDIRECT_HOST="$SERVER_NAME_TRIMMED"
else
  HTTP_HOST_CHECK='if ($host !~* "^(localhost|127\.0\.0\.1|10\.\d+\.\d+\.\d+|192\.168\.\d+\.\d+|172\.(1[6-9]|2\d|3[01])\.\d+\.\d+)(:\d+)?$") { return 444; }'
  REDIRECT_HOST='$host'
fi
export HTTPS_PORT HTTP_HOST_CHECK REDIRECT_HOST
envsubst '${HTTPS_PORT} ${HTTP_HOST_CHECK} ${REDIRECT_HOST}' < "$tpl" > /etc/nginx/conf.d/chessdep.conf
