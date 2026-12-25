#!/usr/bin/env bash
# Read-only: the last server tracebacks in QA's CloudWatch logs (/saaradhigo/qa), reduced to the
# exception class and the app's own file:line frames. Exception messages, request data and every
# other log line are dropped, so nothing personal is printed.
#   usage: qa-recent-errors.sh <region> [minutes, 1-720]
set -euo pipefail
REGION="${1:?region}"; MINUTES="${2:-60}"
[[ "$MINUTES" =~ ^[0-9]{1,3}$ ]] && [ "$MINUTES" -ge 1 ] && [ "$MINUTES" -le 720 ] || { echo "minutes must be 1-720"; exit 2; }
START=$(( ($(date +%s) - MINUTES * 60) * 1000 ))
aws logs filter-log-events --region "$REGION" --log-group-name /saaradhigo/qa --start-time "$START" \
  --filter-pattern '?Traceback ?"File \"/App/" ?Error ?Exception' --query 'events[].[logStreamName,message]' \
  --output json > /tmp/errors.json
python3 - <<'PY'
import json, re
events = json.load(open('/tmp/errors.json'))
frame = re.compile(r'File "(/[Aa]pp/[^"]+)", line (\d+), in (\w+)')
exc = re.compile(r'^([A-Za-z_][\w.]*(?:Error|Exception|DoesNotExist|Warning))\b')
blocks, cur = [], None
for _stream, msg in events:
    for line in msg.splitlines():
        line = line.strip()
        if line.startswith('Traceback'):
            cur = []; blocks.append(cur); continue
        if cur is None:
            continue
        m = frame.search(line)
        if m and '/site-packages/' not in m.group(1):
            cur.append(f'  {m.group(1)[5:]}:{m.group(2)} in {m.group(3)}')
            continue
        m = exc.match(line)
        if m:
            cur.append(f'  -> {m.group(1)}'); cur = None
seen = {}
for b in blocks:
    key = '\n'.join(b[-4:])
    seen[key] = seen.get(key, 0) + 1
print(f'{len(blocks)} tracebacks, {len(seen)} distinct (last 4 lines each):')
for key, n in sorted(seen.items(), key=lambda kv: -kv[1])[:10]:
    print(f'x{n}\n{key}')
PY
rm -f /tmp/errors.json
