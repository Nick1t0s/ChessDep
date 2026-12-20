#!/bin/sh
# Выбор режима: есть сертификаты — HTTPS (443 + редирект с 80), нет — только HTTP.
set -eu
if [ -f /etc/nginx/certs/fullchain.pem ] && [ -f /etc/nginx/certs/privkey.pem ]; then
  tpl=/etc/nginx/chessdep/https.conf.template
  echo "chessdep: HTTPS mode"
else
  tpl=/etc/nginx/chessdep/http.conf.template
  echo "chessdep: HTTP mode (no certs in /etc/nginx/certs)"
fi

HTTPS_PORT="${HTTPS_PORT:-8443}"
case "$HTTPS_PORT" in
  ''|*[!0-9]*)
    echo "chessdep: invalid HTTPS_PORT='$HTTPS_PORT' (must be integer 1..65535)" >&2
    exit 1
    ;;
esac
HTTPS_PORT="$(printf '%s' "$HTTPS_PORT" | sed 's/^0*//')"
[ -n "$HTTPS_PORT" ] || {
  echo "chessdep: invalid HTTPS_PORT (must be integer 1..65535)" >&2
  exit 1
}
if [ "$HTTPS_PORT" -lt 1 ] || [ "$HTTPS_PORT" -gt 65535 ]; then
  echo "chessdep: invalid HTTPS_PORT='$HTTPS_PORT' (must be integer 1..65535)" >&2
  exit 1
fi

SERVER_NAME_TRIMMED="$(printf '%s' "${SERVER_NAME:-}" | sed 's/^[[:space:]]*//; s/[[:space:]]*$//' | tr '[:upper:]' '[:lower:]')"
if [ -n "$SERVER_NAME_TRIMMED" ]; then
  case "$SERVER_NAME_TRIMMED" in
    *://*)
      echo "chessdep: invalid SERVER_NAME='$SERVER_NAME_TRIMMED' (must not include URL scheme; hostname only)" >&2
      exit 1
      ;;
    */*|*\?*|*\#*|*\\*)
      echo "chessdep: invalid SERVER_NAME='$SERVER_NAME_TRIMMED' (must not include path, query, or fragment; hostname only)" >&2
      exit 1
      ;;
    *:*)
      echo "chessdep: invalid SERVER_NAME='$SERVER_NAME_TRIMMED' (must not include port; set HTTPS_PORT separately)" >&2
      exit 1
      ;;
    *[[:space:]]*)
      echo "chessdep: invalid SERVER_NAME='$SERVER_NAME_TRIMMED' (must not contain whitespace)" >&2
      exit 1
      ;;
  esac
  if ! printf '%s\n' "$SERVER_NAME_TRIMMED" | grep -Eq '^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)*$'; then
    echo "chessdep: invalid SERVER_NAME='$SERVER_NAME_TRIMMED' (invalid hostname syntax)" >&2
    exit 1
  fi
  if [ "${#SERVER_NAME_TRIMMED}" -gt 253 ]; then
    echo "chessdep: invalid SERVER_NAME='$SERVER_NAME_TRIMMED' (hostname too long)" >&2
    exit 1
  fi
  if printf '%s\n' "$SERVER_NAME_TRIMMED" | grep -Eq '^[0-9.]+$'; then
    if ! printf '%s\n' "$SERVER_NAME_TRIMMED" | grep -Eq '^((25[0-5]|2[0-4][0-9]|1[0-9]{2}|[1-9]?[0-9])\.){3}(25[0-5]|2[0-4][0-9]|1[0-9]{2}|[1-9]?[0-9])$'; then
      echo "chessdep: invalid SERVER_NAME='$SERVER_NAME_TRIMMED' (invalid IPv4 address)" >&2
      exit 1
    fi
  fi
  HTTP_HOST_CHECK="if (\$host != \"${SERVER_NAME_TRIMMED}\") { return 444; }"
  REDIRECT_HOST="$SERVER_NAME_TRIMMED"
else
  HTTP_HOST_CHECK='if ($host !~* "^(localhost|127\.0\.0\.1|10\.(25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)\.(25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)\.(25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)|192\.168\.(25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)\.(25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)|172\.(1[6-9]|2\d|3[01])\.(25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)\.(25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d))$") { return 444; }'
  REDIRECT_HOST='$host'
fi

if [ "$HTTPS_PORT" = "443" ]; then
  REDIRECT_TARGET="https://${REDIRECT_HOST}\$request_uri"
else
  REDIRECT_TARGET="https://${REDIRECT_HOST}:${HTTPS_PORT}\$request_uri"
fi

export HTTP_HOST_CHECK REDIRECT_TARGET
envsubst '${HTTP_HOST_CHECK} ${REDIRECT_TARGET}' < "$tpl" > /etc/nginx/conf.d/chessdep.conf
