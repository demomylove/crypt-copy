#!/usr/bin/env bash
set -euo pipefail

REPO="/home/opc/crypt-copy"
TS="$(date +%Y%m%d_%H%M%S)"
RESTART="${1:-none}"   # none | web | hl | all

python3 -m py_compile "$REPO"/engines/*.py "$REPO"/dashboard/*.py
python3 - << 'PYJS'
import re, subprocess, tempfile, os
txt = open("/home/opc/crypt-copy/dashboard/dashboard.py", encoding="utf-8").read()
m = re.search(r"<script>(.*?)</script>", txt, re.S)
assert m, "no <script> block"
fd, tmp = tempfile.mkstemp(suffix=".js")
with os.fdopen(fd, "w", encoding="utf-8") as f: f.write(m.group(1))
try:
    subprocess.run(["node", "--check", tmp], check=True)
finally:
    os.remove(tmp)
PYJS
echo "Syntax checks (Python + JS) PASS"

for f in "$REPO"/engines/*.py "$REPO"/engines/*.sh; do
  [ -f "$f" ] || continue
  cp -a "$f" "/home/opc/okx-paper-copy/$(basename "$f")"
done
for f in "$REPO"/dashboard/*.py; do
  [ -f "$f" ] || continue
  cp -a "$f" "/home/opc/okx-copywatch/$(basename "$f")"
done
echo "Deployed code to /home/opc/okx-paper-copy and /home/opc/okx-copywatch ($TS)"

if [ "$RESTART" = "web" ] || [ "$RESTART" = "all" ]; then
  sudo systemctl restart okx-web.service
  systemctl is-active okx-web.service
fi
if [ "$RESTART" = "hl" ] || [ "$RESTART" = "all" ]; then
  sudo systemctl restart hl-paper-copy.service
  systemctl is-active hl-paper-copy.service
fi
