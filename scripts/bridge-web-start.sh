#!/usr/bin/env bash
# Launch the password-protected notebook UI in the background.
set -euo pipefail
umask 077
cd "$(dirname "${BASH_SOURCE[0]}")/.."
if [[ -f .env.local ]]; then
  set -a
  source ./.env.local
  set +a
fi
port=${AGENTCLI_BRIDGE_WEB_PORT:-10518}
[[ $port =~ ^[0-9]{1,5}$ ]] || { echo 'Invalid Web port' >&2; exit 1; }
state="${XDG_RUNTIME_DIR:-/tmp}/agentcli-bridge-web-$(id -u)"
mkdir -p -m 700 "$state"
pidfile="$state/$port.pid"
exec 9>"$pidfile.lock"
flock 9
if [[ -f $pidfile ]]; then
  read -r pid < "$pidfile"
  if [[ $pid =~ ^[0-9]+$ && -r /proc/$pid/cmdline ]] &&
     [[ $(readlink "/proc/$pid/cwd") == "$PWD" ]] &&
     [[ $(tr '\0' ' ' < "/proc/$pid/cmdline") == 'python3 -m bridge web ' ]]; then
    echo "Bridge Web already running (PID $pid, port $port)"
    exit 0
  fi
fi
setsid nohup python3 -m bridge web >"$state/$port.log" 2>&1 </dev/null 9>&- &
pid=$!
for _ in {1..50}; do
  kill -0 "$pid" 2>/dev/null || break
  if curl --noproxy '*' -fsS -o /dev/null "http://127.0.0.1:$port/" 2>/dev/null &&
     grep -Fq 'Local session UI listening' "$state/$port.log"; then
    echo "$pid" > "$pidfile"
    echo "Bridge Web running (PID $pid, port $port, log $state/$port.log)"
    exit 0
  fi
  sleep 0.2
done
echo "Bridge Web failed to start. See $state/$port.log" >&2
exit 1
