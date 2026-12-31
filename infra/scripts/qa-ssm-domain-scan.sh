#!/usr/bin/env bash
# Round 17: find every ".in" domain in SSM parameter values this role can read, and (mode=apply)
# move saaradhigo.in -> saaradhigo.com (QA addresses live on .com; .in is ours but has no mailboxes).
# Prints parameter names and the matched domains only: never a value, never the part before an @.
# Usage: qa-ssm-domain-scan.sh <region> [report|apply] [path ...]
set -euo pipefail
REGION="${1:?region}"
MODE="${2:-report}"
if [ $# -ge 2 ]; then shift 2; else shift $#; fi
PATHS=("$@")
[ ${#PATHS[@]} -eq 0 ] && PATHS=(/saaradhigo/qa/ /saaradhigo/production/ /saaradhigo/production-us/)
case "$MODE" in report|apply) ;; *) echo "mode must be report or apply" >&2; exit 2;; esac

for path in "${PATHS[@]}"; do
  echo "== $REGION $path"
  if ! aws ssm get-parameters-by-path --region "$REGION" --path "$path" --recursive --with-decryption \
       --output json > /tmp/ssm.json 2> /tmp/ssm.err; then
    echo "not readable by this role: $(grep -o 'AccessDenied[A-Za-z]*' /tmp/ssm.err | head -1 || echo error)"
    continue
  fi
  MODE="$MODE" REGION="$REGION" python3 - <<'PY'
import json, os, re, subprocess
DOMAIN = re.compile(r'(?<![A-Za-z0-9.-])(?:[A-Za-z0-9-]+\.)+(?:co\.)?in(?![A-Za-z0-9-])', re.I)
OURS_WRONG = re.compile(r'saaradhigo\.in(?![A-Za-z0-9-])', re.I)
params = json.load(open('/tmp/ssm.json')).get('Parameters', [])
hits = changed = 0
for p in params:
    value = p.get('Value') or ''
    found = sorted({m.group(0).lower() for m in DOMAIN.finditer(value)})
    if not found:
        continue
    hits += 1
    print(f"{p['Name']} ({p['Type']}): {', '.join(found)}")
    if os.environ['MODE'] == 'apply' and OURS_WRONG.search(value):
        new = OURS_WRONG.sub('saaradhigo.com', value)
        subprocess.run(['aws', 'ssm', 'put-parameter', '--region', os.environ['REGION'], '--name', p['Name'],
                        '--type', p['Type'], '--value', new, '--overwrite'],
                       check=True, stdout=subprocess.DEVNULL)
        changed += 1
        print(f"  changed: saaradhigo.in -> saaradhigo.com")
print(f"{len(params)} parameters read, {hits} with a .in domain, {changed} changed")
PY
done
rm -f /tmp/ssm.json /tmp/ssm.err
