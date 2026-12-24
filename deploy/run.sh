#!/usr/bin/env bash
set -Eeuo pipefail
APP_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
ENV_FILE="$HOME/.config/faceit_bot.env"
STATE_DIR="$HOME/.local/state/faceit_bot"
umask 077
mkdir -p "$STATE_DIR/logs"
chmod 700 "$STATE_DIR" "$STATE_DIR/logs"
exec 9>"$STATE_DIR/deploy.lock"
# A webhook should not be lost just because an edit is in progress.
if [[ $# == 0 ]]; then
    flock -w 60 9 || { echo 'Timed out waiting for the bot lock.' >&2; exit 1; }
else
    flock -n 9 || { echo 'Another run or update is active; skipped.'; exit 0; }
fi
[[ -f "$ENV_FILE" && "$(stat -c %U "$ENV_FILE")" == "$(id -un)" && "$(stat -c %a "$ENV_FILE")" == 600 ]] || { echo 'Protected env file must belong to the current user with mode 600.' >&2; exit 2; }
LOG_FILE="$STATE_DIR/logs/cron.log"
if [[ -f "$LOG_FILE" && "$(stat -c %s "$LOG_FILE")" -ge 500000 ]]; then
    rm -f "$LOG_FILE.5"
    for i in 4 3 2 1; do
        [[ ! -f "$LOG_FILE.$i" ]] || mv "$LOG_FILE.$i" "$LOG_FILE.$((i+1))"
    done
    mv "$LOG_FILE" "$LOG_FILE.1"
fi
exec >>"$LOG_FILE" 2>&1
set -a
source "$ENV_FILE"
set +a
if [ -z "${TELEGRAM_BOT_TOKEN:-}" ]; then
    echo 'Waiting for TELEGRAM_BOT_TOKEN; state and success marker were not changed.'
    exit 0
fi
cd "$APP_DIR"
if [[ "${1:-}" == --replay-plan ]]; then
    [[ $# == 2 ]] || { echo 'Usage: run.sh --replay-plan <audit-snapshot.json>' >&2; exit 2; }
    "$APP_DIR/.venv/bin/python" "$APP_DIR/deploy/replay.py" "$2" </dev/null
else
    "$APP_DIR/.venv/bin/python" "$APP_DIR/bot.py" "$@" </dev/null
fi
if [[ "${1:-}" == --ratings-only ]]; then
    date -Is >"$STATE_DIR/last-ratings-success"
else
    date -Is >"$STATE_DIR/last-success"
fi
