#!/bin/bash
cd /home/opc/okx-paper-copy || exit 1
BOTPAT="python3 /home/opc/okx-paper-copy/[b]ot.py"
for p in $(pgrep -f "$BOTPAT"); do kill "$p"; done
sleep 3
export LEADER_CODE=B74FC756C8EE894B
export LEADER_NAME=0xleek.eth
export FEISHU_WEBHOOK=https://open.larkoffice.com/open-apis/bot/v2/hook/69e7dfab-0a2f-480e-9bcc-42c022209e71
setsid nohup /usr/bin/python3 /home/opc/okx-paper-copy/bot.py >> /home/opc/okx-paper-copy/bot.log 2>&1 < /dev/null &
