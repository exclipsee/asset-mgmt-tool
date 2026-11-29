#!/bin/zsh
# Starts or stops the inventory app in the background. Used by "Inventory MUC.app".
#   ./inventory.sh start | stop | status
cd "$(dirname "$0")" || exit 1
PORT=5050
URL="http://127.0.0.1:$PORT"
PID_FILE=data/app.pid
LOG=data/app.log
mkdir -p data

running() { curl -fs -o /dev/null "$URL/"; }

case "$1" in
  start)
    running && exit 0
    if [[ ! -x .venv/bin/python ]] || [[ requirements.txt -nt .venv/.installed ]]; then
      [[ -x .venv/bin/python ]] || python3 -m venv .venv || { echo "Could not create the Python environment."; exit 1; }
      .venv/bin/pip install --quiet --disable-pip-version-check -r requirements.txt >> "$LOG" 2>&1 \
        || { echo "Installing packages failed, see $LOG"; exit 1; }
      touch .venv/.installed
    fi
    # Keep the log small: start a new one when it passes 1 MB
    [[ -f "$LOG" && $(stat -f%z "$LOG") -gt 1000000 ]] && mv "$LOG" "$LOG.old"
    # This Mac's Tailscale address, so the app accepts requests sent to it
    TS=/usr/local/bin/tailscale
    [[ -x $TS ]] || TS=/Applications/Tailscale.app/Contents/MacOS/Tailscale
    REMOTE_HOST=$("$TS" status --json 2>/dev/null | /usr/bin/python3 -c \
      'import json,sys; print(json.load(sys.stdin)["Self"]["DNSName"].rstrip("."))' 2>/dev/null)
    ASSET_PORT=$PORT ASSET_REMOTE_HOSTS=$REMOTE_HOST nohup .venv/bin/python app.py >> "$LOG" 2>&1 < /dev/null &
    echo $! > "$PID_FILE"
    for i in {1..60}; do running && exit 0; sleep 0.25; done
    echo "The app did not start. Last lines of $LOG:"; tail -5 "$LOG"; exit 1
    ;;
  stop)
    [[ -f "$PID_FILE" ]] && kill "$(cat "$PID_FILE")" 2>/dev/null
    rm -f "$PID_FILE"
    ;;
  status)
    running && echo "running at $URL" || echo "not running"
    ;;
  *)
    echo "usage: $0 start|stop|status"; exit 2
    ;;
esac
