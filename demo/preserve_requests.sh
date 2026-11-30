#!/usr/bin/env bash
# Trial-run the preservation + cleanup APIs against a running stack.
#
# Usage (compose up + seeded, see README):
#   bash demo/preserve_requests.sh
#   API=http://127.0.0.1:8000 BUCKET=videos KEY=evidence-recording.mp4 bash demo/preserve_requests.sh
#
# The takedown step needs S3 access: it runs inside the compose `cleaner`
# container when docker compose is available, otherwise via local python3
# (requires boto3, e.g. the project venv).
set -euo pipefail

API="${API:-http://127.0.0.1:8000}"
BUCKET="${BUCKET:-videos}"
KEY="${KEY:-evidence-recording.mp4}"
CASE="${CASE_NUMBER:-CASE-CURL-0001}"
DEADLINE="${DEADLINE:-$(date -u -d '+24 hours' +%Y-%m-%dT%H:%M:%SZ 2>/dev/null || date -u -v+24H +%Y-%m-%dT%H:%M:%SZ)}"

json_get() { python3 -c "import json,sys; d=json.load(sys.stdin); print($1)"; }

echo "== 1. health =="
curl -s "$API/health"; echo

echo "== 2. list versions of $BUCKET/$KEY =="
LISTING=$(curl -s "$API/buckets/$BUCKET/keys/$KEY/versions")
echo "$LISTING" | python3 -m json.tool
V1=$(echo "$LISTING" | json_get "d['versions'][0]['version_id']")
V2=$(echo "$LISTING" | json_get "d['versions'][1]['version_id']")
echo "preserving versions: $V1 $V2 until $DEADLINE"

echo "== 3. submit preservation for case $CASE =="
curl -s -X POST "$API/preservations" -H 'Content-Type: application/json' \
  -d "{\"case_number\":\"$CASE\",\"bucket\":\"$BUCKET\",\"key\":\"$KEY\",\"version_ids\":[\"$V1\",\"$V2\"],\"deadline\":\"$DEADLINE\"}" \
  | python3 -m json.tool

echo "== 4. re-fetch the issued receipt =="
curl -s "$API/preservations/$CASE" | python3 -m json.tool

echo "== 5. conflicting reuse of the case number (expect 409) =="
curl -s -o /dev/null -w 'HTTP %{http_code}\n' -X POST "$API/preservations" \
  -H 'Content-Type: application/json' \
  -d "{\"case_number\":\"$CASE\",\"bucket\":\"$BUCKET\",\"key\":\"$KEY\",\"version_ids\":[\"$V1\"],\"deadline\":\"$DEADLINE\"}"

echo "== 6. first application with past deadline (expect 400) =="
curl -s -o /dev/null -w 'HTTP %{http_code}\n' -X POST "$API/preservations" \
  -H 'Content-Type: application/json' \
  -d "{\"case_number\":\"$CASE-past\",\"bucket\":\"$BUCKET\",\"key\":\"$KEY\",\"version_ids\":[\"$V1\"],\"deadline\":\"2020-01-01T00:00:00Z\"}"

echo "== 7. takedown the key (delete marker) =="
if docker compose version >/dev/null 2>&1; then
  docker compose exec -T cleaner python -m demo.takedown "$BUCKET" "$KEY"
else
  python3 -m demo.takedown "$BUCKET" "$KEY"
fi

echo "== 8. cleanup: preserved versions + delete marker stay, others go =="
curl -s -X POST "$API/cleanup" -H 'Content-Type: application/json' \
  -d "{\"bucket\":\"$BUCKET\",\"key\":\"$KEY\"}" | python3 -m json.tool

echo "== 9. versions after cleanup =="
curl -s "$API/buckets/$BUCKET/keys/$KEY/versions" | python3 -m json.tool
