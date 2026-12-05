#!/usr/bin/env bash
set -uo pipefail

BASE="/home/opc/okx-paper-copy"
DOW="$(date -u +%u)"

echo "[okx_daily_pipeline] Step 1/3: Running rebalance (dow=${DOW})..."
if [ "$DOW" = "7" ]; then
  /usr/bin/python3 "${BASE}/rebalance.py" --weekly || true
else
  /usr/bin/python3 "${BASE}/rebalance.py" || true
fi

echo "[okx_daily_pipeline] Step 2/3: Running leader_rotate..."
/usr/bin/python3 "${BASE}/leader_rotate.py" || true

echo "[okx_daily_pipeline] Step 3/3: Running okx_pool_engine auto-rotate..."
/usr/bin/python3 "${BASE}/okx_pool_engine.py" --run || exit $?

echo "[okx_daily_pipeline] Completed successfully."
