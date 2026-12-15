#!/bin/bash
# Stop the unified MDDriver service.
cd "$(dirname "$(readlink -f "$0")")" || exit 1
# Only manage the user unit belonging to this installation.
if command -v systemctl >/dev/null 2>&1 &&
   [ "$(systemctl --user show mddriver.service -p WorkingDirectory --value 2>/dev/null)" = "$PWD" ]; then
    exec systemctl --user stop mddriver.service
fi

PID_FILE=$PWD/mddriver.pid

if [ ! -f "$PID_FILE" ]; then
  echo "mddriver is not running (no pid file)"
  exit 0
fi
PID=$(cat "$PID_FILE")
if kill -0 "$PID" 2>/dev/null; then
  kill -TERM "$PID"
  for _ in $(seq 1 20); do
    kill -0 "$PID" 2>/dev/null || break
    sleep 0.5
  done
  if kill -0 "$PID" 2>/dev/null; then
    echo "mddriver (pid=$PID) did not exit within 10s" >&2
    exit 1
  fi
  echo "mddriver stopped (pid=$PID)"
else
  echo "mddriver was not running (stale pid=$PID)"
fi
rm -f "$PID_FILE"
