#!/usr/bin/env bash
set -euo pipefail

REPO="/home/opc/crypt-copy"
MSG="${1:-chore: sync production code from sjc}"
DO_PUSH="${2:-push}"   # pass "no-push" to commit locally only

cd "$REPO"

# 1) Sync clean production code (exclude deprecated/scratch scripts)
EXCLUDE_REGEX='^(sjc_bybit_pull\.py|diag_ver\.py|isk_probe\.py|unmask_v2_proto\.py|restate_inheritance\.py|revert_inheritance_1000\.py)$'
rm -f "$REPO"/engines/*.py "$REPO"/engines/*.sh
for f in /home/opc/okx-paper-copy/*.py /home/opc/okx-paper-copy/*.sh; do
  [ -f "$f" ] || continue
  b="$(basename "$f")"
  if [[ "$b" =~ $EXCLUDE_REGEX ]]; then
    continue
  fi
  cp -a "$f" "$REPO/engines/$b"
done

rm -f "$REPO"/dashboard/*.py
for f in /home/opc/okx-copywatch/*.py; do
  [ -f "$f" ] || continue
  cp -a "$f" "$REPO/dashboard/$(basename "$f")"
done

# 1b) Sync sanitized US Stock 13F/Form4 & IBKR Paper module (strictly whitelist; NEVER copy ibkr.env or *.json)
mkdir -p "$REPO/us-stock-radar"
rm -f "$REPO"/us-stock-radar/*.py "$REPO"/us-stock-radar/docker-compose.yml "$REPO"/us-stock-radar/ibkr.env.example
for f in /home/opc/us-stock-radar/*.py /home/opc/us-stock-radar/docker-compose.yml /home/opc/us-stock-radar/ibkr.env.example; do
  [ -f "$f" ] || continue
  cp -a "$f" "$REPO/us-stock-radar/$(basename "$f")"
done

# 2) Export sanitized systemd templates (timers & core services, stripping any secret/mark values)
rm -f "$REPO"/systemd/user/* "$REPO"/systemd/system/*
for u in okx-multi-scout.service okx-multi-scout.timer okx-bybit-sync.service okx-bybit-sync.timer okx-gate-sync.service okx-gate-sync.timer \
         okx-rebalance-daily.service okx-rebalance-daily.timer okx-rebalance-weekly.service okx-rebalance-weekly.timer \
         okx-rotate-daily.service okx-rotate-daily.timer; do
  src="$HOME/.config/systemd/user/$u"
  [ -f "$src" ] && sed -E 's/(WEBHOOK|TOKEN|SECRET|PASS|KEY)=.*/\1=***REDACTED***/Ig' "$src" > "$REPO/systemd/user/$u"
done
for u in okx-web.service hl-paper-copy.service hl-resonance-copy.service hl-vault-paper.service \
         hl-daily-pipeline.service hl-daily-pipeline.timer \
         us-sec-radar.service us-sec-radar.timer us-ibkr-sync.service us-ibkr-sync.timer \
         us-ibkr-rebalance.service us-ibkr-rebalance.timer; do
  src="/etc/systemd/system/$u"
  [ -f "$src" ] && sed -E 's/(WEBHOOK|TOKEN|SECRET|PASS|KEY)=.*/\1=***REDACTED***/Ig' "$src" > "$REPO/systemd/system/$u"
done

# 3) Built-in secret scanner (hard abort if anything looks like a credential!)
python3 - << 'PYSCAN'
import pathlib, re, sys
repo = pathlib.Path("/home/opc/crypt-copy")
patterns = [
    ("feishu_webhook", re.compile(r"https://open\.(feishu|larksuite)\.cn/open-apis/bot/v2/hook/(?!YOUR_)[A-Za-z0-9\-]{8,}")),
    ("sudo_stdin_pw", re.compile(r"input\s*=\s*[\"'\x27][^\n\"'\x27]+\\n[\"'\x27]")),
    ("hardcoded_pass", re.compile(r"(password|passwd|basic_auth|passphrase)\s*[:=]\s*[\"'\x27](?!\*\*\*REDACTED)[^\"'\x27]{4,}[\"'\x27]", re.I)),
    ("private_key_hex", re.compile(r"0x[0-9a-fA-F]{64}")),
    ("hardcoded_ip", re.compile(r"\b170\.9\.51\.126\b")),
]
bad = []
for p in repo.rglob("*"):
    if ".git" in p.parts or not p.is_file() or p.name == "sync_push.sh":
        continue
    if p.suffix not in (".py", ".sh", ".service", ".timer", ".md", ".example", ".json", ".yml", ".yaml"):
        continue
    for idx, ln in enumerate(p.read_text(errors="ignore").splitlines(), 1):
        for name, rx in patterns:
            if rx.search(ln):
                bad.append((str(p.relative_to(repo)), idx, name))
if bad:
    print("ABORT: Potential secret detected:", bad, file=sys.stderr)
    sys.exit(2)
print("Secret scan PASS (0 leaks)")
PYSCAN

# 4) Syntax check all Python files
python3 -m py_compile "$REPO"/engines/*.py "$REPO"/dashboard/*.py "$REPO"/us-stock-radar/*.py
echo "py_compile PASS"

# 5) Git add / commit / push
git add -A
if git diff --cached --quiet; then
  echo "No changes to commit."
else
  git commit -m "$MSG"
fi

if [ "$DO_PUSH" = "push" ]; then
  git push -u origin main
fi
