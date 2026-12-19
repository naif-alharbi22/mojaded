#!/usr/bin/env bash
# Post-deploy smoke check. Usage: scripts/smoke.sh https://your-site
# Fails on any non-2xx from /healthz/, /login/, /register/ and requires postgresql.
set -euo pipefail
BASE="${1:?usage: smoke.sh <base-url>}"; BASE="${BASE%/}"
fail=0
for path in /healthz/ /login/ /register/; do
  code=$(curl -s -o /tmp/smoke.out -w "%{http_code}" --max-time 30 -L "$BASE$path" || echo 000)
  if [ "$code" -ge 200 ] && [ "$code" -lt 300 ]; then echo "OK   $path $code"; else echo "FAIL $path $code"; fail=1; fi
  if [ "$path" = /healthz/ ] && [ "$code" = 200 ]; then
    python3 -c 'import json,sys; json.load(open(sys.argv[1]))' /tmp/smoke.out 2>/dev/null \
      || { echo "FAIL /healthz/ response is not JSON (protected or wrong URL?)"; fail=1; continue; }
    grep -q '"vendor": *"postgresql"' /tmp/smoke.out || { echo "FAIL /healthz/ vendor is not postgresql"; fail=1; }
  fi
done
exit $fail
