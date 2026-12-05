#!/usr/bin/env bash
set -uo pipefail

BASE="${HL_PAPER_DIR:-/home/opc/okx-paper-copy}"
SCAN_CMD="${HL_SCAN_CMD:-/usr/bin/python3 ${BASE}/hl_leader_scan.py --top-candidates 100}"
REBAL_CMD="${HL_REBAL_CMD:-/usr/bin/python3 ${BASE}/hl_rebalance.py}"
POOL_CMD="${HL_POOL_CMD:-/usr/bin/python3 ${BASE}/hl_pool_refresh.py}"
FORCE_DOW="${HL_FORCE_DOW:-}"

echo "[hl_daily_pipeline] Step 1/3: Running scan..."
SCAN_RC=0
( eval "$SCAN_CMD" ) || SCAN_RC=$?

if [ "$SCAN_RC" -ne 0 ]; then
  echo "[hl_daily_pipeline] WARN: scan failed (rc=${SCAN_RC}). Still running rebalance in --scan-failed mode; disabling backups & pool refresh."
  REBAL_RC=0
  ( eval "$REBAL_CMD --scan-failed" ) || REBAL_RC=$?
  echo "[hl_daily_pipeline] Rebalance finished (rc=${REBAL_RC}); skipping pool refresh due to scan failure."
  exit "$SCAN_RC"
fi

echo "[hl_daily_pipeline] Step 2/3: Scan succeeded; running rebalance on fresh scan batch..."
( eval "$REBAL_CMD" ) || exit $?

DOW="${FORCE_DOW:-$(date -u +%u)}"
if [ "$DOW" = "7" ]; then
  echo "[hl_daily_pipeline] Step 3/3 (Sunday): Running weekly pool refresh..."
  ( eval "$POOL_CMD" ) || exit $?
else
  echo "[hl_daily_pipeline] Step 3/3: Not Sunday (UTC dow=${DOW}), skipping pool refresh."
fi
echo "[hl_daily_pipeline] Completed successfully."
