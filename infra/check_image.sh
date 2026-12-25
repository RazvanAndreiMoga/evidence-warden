#!/usr/bin/env bash
# Start the API's image as Lambda would (no root, read-only disk) against the Compose Postgres,
# and check that it answers CloudFront and nobody else. No model is called.
# Usage: infra/check_image.sh <image>   (needs `make up SERVICES=postgres` and `make migrate`)
set -euo pipefail
export MSYS_NO_PATHCONV=1
image=$1
name=ew-api-check
key=only-for-this-check # pragma: allowlist secret
url=${CHECK_DATABASE_URL:-postgresql://warden:warden@postgres:5432/warden} # pragma: allowlist secret

trap 'docker rm -f "$name" >/dev/null 2>&1 || true' EXIT
docker rm -f "$name" >/dev/null 2>&1 || true
docker run -d --name "$name" --network evidence-warden_default --read-only --tmpfs /tmp \
  --user 993:990 --memory 2g -p 127.0.0.1:8089:8080 -e HOST=0.0.0.0 -e ORIGIN_KEY="$key" \
  -e DATABASE_URL="$url" -e ANTHROPIC_API_KEY=unset -e VOYAGE_API_KEY=unset "$image" >/dev/null

base=http://127.0.0.1:8089
for _ in $(seq 120); do
  curl -sf -m 2 "$base/api/health" >/dev/null && break
  sleep 0.5
done

code() { # curl's arguments -> the status. Not `-o /dev/null`, which Git Bash's curl can't open here.
  curl -s -m 30 -w '\n%{http_code}' "$@" | tail -n 1
}
fail() { echo "FAILED: $1" >&2; docker logs "$name" >&2; exit 1; }
status=$(curl -s -m 30 -H "x-origin-key: $key" "$base/api/status") || fail "no answer"
[[ "$status" == *'"ask":"open"'* ]] || fail "status: $status"
got=$(code "$base/api/status")
[[ "$got" == 403 ]] || fail "without the key: $got"
got=$(code -H "x-origin-key: $key" "$base/api/ask?repo=no/such&q=anything")
[[ "$got" == 404 ]] || fail "unknown repository: $got"
echo "ok: $status"
