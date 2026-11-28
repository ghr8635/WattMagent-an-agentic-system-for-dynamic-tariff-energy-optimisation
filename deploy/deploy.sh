#!/usr/bin/env bash
# Deploy an image tag with a health check and automatic rollback.
# Usage (on the host, from this folder):  TAG=0.2.0 ./deploy.sh
#
# The logic is tested against a stub `docker` (tests/unit/test_deploy_script.py). It has NOT
# run against a real host: try it on a throw-away machine before trusting it.
# Rollback criterion is liveness (/healthz) only: /readyz can fail for a legitimate
# reason (the price feed), and rolling back would not fix that.
#
# Environment:  TAG (required)  HEALTH_TRIES (default 30)  HEALTH_SLEEP seconds (default 2)
set -euo pipefail
cd "$(dirname "$0")"

STATE=".last_good_tag"
NEW="${TAG:?set TAG to the image tag to deploy}"
TRIES="${HEALTH_TRIES:-30}"
PAUSE="${HEALTH_SLEEP:-2}"
PREVIOUS="$(cat "$STATE" 2>/dev/null || true)"

# A tag goes into a file name and a compose variable: allow only what a tag may hold.
case "$NEW" in
  *[!A-Za-z0-9._-]* | "") echo "refusing TAG '$NEW': use letters, digits, . _ - only" >&2; exit 2 ;;
esac
if [ ! -f ../.env ]; then
  echo "missing ../.env: copy .env.example to .env and set WATTMAGENT_API_KEYS" >&2
  exit 2
fi
# A broken compose file must stop us before anything is stopped or replaced.
if ! TAG="$NEW" docker compose config -q; then
  echo "docker compose config failed: nothing was changed" >&2
  exit 2
fi

healthy() {
  for _ in $(seq 1 "$TRIES"); do
    if docker compose exec -T api python -c \
      "import urllib.request as u; u.urlopen('http://127.0.0.1:8000/healthz', timeout=2)" >/dev/null 2>&1; then
      return 0
    fi
    sleep "$PAUSE"
  done
  return 1
}

export TAG="$NEW"
docker compose pull api
docker compose up -d api caddy

if healthy; then
  echo "$NEW" >"$STATE"
  echo "deployed $NEW"
  exit 0
fi

echo "health check failed for $NEW" >&2
if [ -z "$PREVIOUS" ]; then
  echo "no previous tag recorded: nothing to roll back to" >&2
  exit 1
fi
export TAG="$PREVIOUS"
docker compose up -d api
if healthy; then
  echo "rolled back to $PREVIOUS (healthy)" >&2
else
  echo "rolled back to $PREVIOUS but it is NOT healthy either: look at the logs now" >&2
fi
exit 1
