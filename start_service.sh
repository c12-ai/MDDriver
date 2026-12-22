#!/bin/bash
# Start the unified MDDriver service (flow API + Orbbec cameras) on port 8082.
cd "$(dirname "$(readlink -f "$0")")" || exit 1
ROOT=$PWD
# Only manage the user unit belonging to this installation.
if command -v systemctl >/dev/null 2>&1 &&
   [ "$(systemctl --user show mddriver.service -p WorkingDirectory --value 2>/dev/null)" = "$PWD" ]; then
    systemctl --user start mddriver.service || exit 1
    for _ in $(seq 1 30); do
        if systemctl --user is-active --quiet mddriver.service &&
           curl -fsS --max-time 1 -o /dev/null http://127.0.0.1:8082/api/health 2>/dev/null; then
            echo "mddriver active (systemd, port 8082)"
            exit 0
        fi
        sleep 0.5
    done
    echo "mddriver failed health check; check systemctl --user status mddriver.service" >&2
    exit 1
fi

PID_FILE=$ROOT/mddriver.pid
LOG_FILE=$ROOT/mddriver.log
PORT=8082

if [ -f "$PID_FILE" ] && kill -0 "$(cat "$PID_FILE")" 2>/dev/null; then
  "$ROOT/stop_service.sh"
fi

extras=()
for feature in webhook e350; do
  if [[ -f "$ROOT/$feature.local.toml" ]]; then
    extras+=("--$feature-config" "$ROOT/$feature.local.toml")
  fi
done

nohup "$ROOT/.venv/bin/python" -m mddriver \
  --managed-api --listen 0.0.0.0 --port "$PORT" \
  --robot-config "$ROOT/robot.local.toml" \
  --agv-config "$ROOT/agv.local.toml" \
  --cameras-config "$ROOT/cameras.json" \
  "${extras[@]}" </dev/null >"$LOG_FILE" 2>&1 &
echo $! >"$PID_FILE"

for _ in $(seq 1 30); do
  if curl -fsS -o /dev/null "http://127.0.0.1:$PORT/api/health" 2>/dev/null; then
    echo "mddriver started (pid=$(cat "$PID_FILE"), port $PORT)"
    exit 0
  fi
  if ! kill -0 "$(cat "$PID_FILE")" 2>/dev/null; then
    echo "mddriver exited during startup; see $LOG_FILE" >&2
    tail -20 "$LOG_FILE" >&2
    rm -f "$PID_FILE"
    exit 1
  fi
  sleep 0.5
done
echo "mddriver did not answer /api/health within 15s; see $LOG_FILE" >&2
exit 1
