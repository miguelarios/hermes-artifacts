#!/usr/bin/env bash
# Start the published setup in a clean folder, as the README describes, and use it.
#   TAG=ci scripts/smoke.sh      (both images must already exist with that tag)
set -euo pipefail
repo=$(cd "$(dirname "$0")/.." && pwd)
dir=$(mktemp -d)
dc() { docker compose -p ha-smoke --project-directory "$dir" -f "$dir/compose.yaml" "$@"; }
cleanup() { dc logs --tail 40 api 2>/dev/null || true; dc down -v >/dev/null 2>&1 || true; rm -rf "$dir"; }
trap cleanup EXIT
sed 's/container_name: artifacts-/container_name: ha-smoke-/' "$repo/compose.yaml" >"$dir/compose.yaml"
mkdir -p "$dir"/data/{store,flags,secret} "$dir/brand"
cp "$repo/.env.example" "$dir/.env"
cat >>"$dir/.env" <<EOF
TAG=${TAG:?set TAG}
RUN_AS=$(id -u):$(id -g)
APP_LISTEN=127.0.0.1:18090
CONTENT_LISTEN=127.0.0.1:18091
API_LISTEN=127.0.0.1:18092
API_ORIGIN=http://127.0.0.1:18092
EOF
dc up -d --wait app content # links must not need the API, not even at startup
dc up -d --wait
export ARTIFACTS_URL=http://127.0.0.1:18092 ARTIFACTS_TOKEN
ARTIFACTS_TOKEN=$(dc exec -T api hermes-artifacts token add smoke)
artifact() { python3 -I "$repo/src/hermes_artifacts/cli.py" "$@"; }
code() { curl -s -o /dev/null -w '%{http_code}' "$@"; }
expect() { [ "$2" = "$3" ] || { echo "FAIL $1: got $2, want $3"; exit 1; }; echo "ok   $1"; }

printf '# Smoke\n\nhello\n' >"$dir/doc.md"
id=$(artifact new "$dir/doc.md" --title Smoke | awk -F/ '{print $(NF-1)}')
[ -s "$dir/data/store/$id/hermes-export.pdf" ] || { echo "FAIL no PDF export"; exit 1; }
echo "ok   PDF export"
sleep 1 # the browser's helpers may still be on their way out
expect "nothing left of the PDF browser" "$(dc exec -T api sh -c 'grep -ls "^Name:.*chrom" /proc/[0-9]*/status | wc -l')" 0
visitor=(-H 'X-Forwarded-For: 203.0.113.9')
expect "private for visitors" "$(code "${visitor[@]}" "http://127.0.0.1:18090/a/$id/")" 404
expect "open for internal" "$(code -H 'X-Forwarded-For: 100.64.0.7' "http://127.0.0.1:18090/a/$id/")" 200
artifact public "$id" >/dev/null
expect "public for visitors" "$(code "${visitor[@]}" "http://127.0.0.1:18090/a/$id/")" 200
link=$(curl -s "${visitor[@]}" "http://127.0.0.1:18090/a/$id/" | grep -o '/t/[^"?]*' | head -1)
expect "content link" "$(code "http://127.0.0.1:18091$link")" 200
expect "API without a token" "$(code http://127.0.0.1:18092/api/artifacts)" 401
mcp() { # one MCP tool call, printing the tool's own answer
  curl -s http://127.0.0.1:18092/mcp -H "Authorization: Bearer $ARTIFACTS_TOKEN" -H 'Content-Type: application/json' \
    -H 'Accept: application/json, text/event-stream' \
    -d "{\"jsonrpc\":\"2.0\",\"id\":1,\"method\":\"tools/call\",\"params\":{\"name\":\"$1\",\"arguments\":$2}}" |
    python3 -c 'import json, sys; print(json.load(sys.stdin)["result"]["content"][0]["text"])'
}
field() { python3 -c 'import json, sys; print(json.load(sys.stdin)[sys.argv[1]])' "$1"; }
upload=$(mcp request_upload '{"title":"Photo"}' | field url)
sent=$(curl -sS --fail-with-body -F "files=@$repo/web/brand/hermes.png" "$upload" | field kind)
expect "a picture through an upload link" "$sent" image
dc stop api >/dev/null 2>&1
expect "links work while the API is down" "$(code "${visitor[@]}" "http://127.0.0.1:18090/a/$id/")" 200
expect "each container is unprivileged" "$(dc exec -T app id -u)" "$(id -u)"
