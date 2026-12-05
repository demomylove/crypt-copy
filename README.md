# crypt-copy — Multi-Exchange Copy-Trading & MOM Paper Platform

Multi-venue paper copy-trading & performance-weighted MOM management system covering **OKX · Binance · Bybit · Bitget (CEX)** and **Hyperliquid (DEX single / Resonance / Vaults)**.

## Structure
- `engines/` — Copy-trading bots (`bot.py`, `binance_bot.py`, `bybit_bot.py`, `bitget_bot.py`, `hl_paper_bot.py`, `hl_resonance_bot.py`, `hl_vault_monitor.py`), scouts (`multi_channel_scout.py`, `bybit_sync.py`, `hl_leader_scan.py`), pool/HR engines (`okx_pool_engine.py`, `okx_approval.py`, `hl_rebalance.py`).
- `dashboard/` — Real-time web dashboard (`dashboard.py`) with unified top PnL & SVG exposure donut chart, cross-venue performance leaderboard, 4-CEX backup pool, and weekly challenger swap advisor.
- `systemd/` — Sanitized systemd service & timer templates.
- `scripts/sync_push.sh` — Sync production code → repo with built-in secret scanner + `py_compile` + `git push`.
- `scripts/deploy.sh` — Syntax-check (Python + JS) & deploy repo → production (`none | web | hl | all`).

## Security
Runtime ledgers (`state_*.json`, `trades_*.jsonl`, `*.db`, `*.log`) and secrets (`*.env`) live outside Git in `/home/opc/okx-paper-copy` and are blocked by `.gitignore` + automated pre-commit secret scanning.
