#!/bin/sh
# Start the app and publish it with Tailscale Funnel (same address every time). Ctrl+C stops both.
cd "$(dirname "$0")"
curl -s -m 2 localhost:11434/api/tags >/dev/null || { echo "Ollama not running: open the Ollama app or run 'ollama serve'"; exit 1; }
# The app's own binary, not the /usr/local/bin wrapper: killing the wrapper would leave the funnel running.
TS=/Applications/Tailscale.app/Contents/MacOS/Tailscale
[ -x "$TS" ] || TS=tailscale
"$TS" up || { echo "Tailscale not connected: open the Tailscale app and sign in"; exit 1; }
[ -f .password ] || { python3 -c "import secrets;print(secrets.token_urlsafe(12))" > .password; chmod 600 .password; }
pkill -f "uvicorn app:app" 2>/dev/null; sleep 1
.venv/bin/uvicorn app:app --host 127.0.0.1 --port 8000 >> /tmp/afterword_server.log 2>&1 &
APP=$!
trap 'kill $APP $TUN 2>/dev/null' EXIT INT TERM
sleep 3
# Foreground funnel: sharing ends when this script does, so port 8000 is never left open to the internet.
"$TS" funnel 8000 > /tmp/afterword_tunnel.log 2>&1 &
TUN=$!
sleep 5
kill -0 $TUN 2>/dev/null || { cat /tmp/afterword_tunnel.log; exit 1; }
URL=$("$TS" status --json | python3 -c 'import json,sys;print("https://"+json.load(sys.stdin)["Self"]["DNSName"].rstrip("."))')
echo; echo "URL:      $URL"; echo "Username: afterword"; echo "Password: $(cat .password)"; echo; echo "Ctrl+C to stop sharing."
wait $TUN
