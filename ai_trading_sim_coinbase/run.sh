#!/usr/bin/env bash
set -euo pipefail

mkdir -p /data

LOG_LEVEL="${LOG_LEVEL:-info}"

if [ -f /data/options.json ]; then
  PARSED_LEVEL="$(python3 -c '
import json
try:
    with open("/data/options.json", "r", encoding="utf-8") as f:
        data = json.load(f)
    lvl = str(data.get("log_level", "info")).strip().lower()
    if lvl in {"debug", "info", "warning", "error", "critical"}:
        print(lvl)
except Exception:
    pass
' 2>/dev/null || true)"
  if [ -n "${PARSED_LEVEL}" ]; then
    LOG_LEVEL="${PARSED_LEVEL}"
  fi
fi

export DATA_DIR="${DATA_DIR:-/data}"
export TRADING_PROFILE="${TRADING_PROFILE:-coinbase_spot}"

exec uvicorn main:app \
  --host 0.0.0.0 \
  --port 8098 \
  --log-level "${LOG_LEVEL}" \
  --proxy-headers \
  --forwarded-allow-ips="*"
