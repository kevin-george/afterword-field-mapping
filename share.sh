#!/bin/sh
# Start the app + a Cloudflare quick tunnel, print the public URL and password. Ctrl+C stops both.
cd "$(dirname "$0")"
curl -s -m 2 localhost:11434/api/tags >/dev/null || { echo "Ollama not running: open the Ollama app or run 'ollama serve'"; exit 1; }
[ -f .password ] || { python3 -c "import secrets;print(secrets.token_urlsafe(12))" > .password; chmod 600 .password; }
pkill -f "uvicorn app:app" 2>/dev/null; sleep 1
.venv/bin/uvicorn app:app --host 127.0.0.1 --port 8000 > /tmp/afterword_server.log 2>&1 &
APP=$!
trap 'kill $APP $TUN 2>/dev/null' EXIT INT TERM
sleep 3
cloudflared tunnel --no-autoupdate --url http://localhost:8000 > /tmp/afterword_tunnel.log 2>&1 &
TUN=$!
for i in $(seq 1 30); do
  URL=$(tr ' |' '\n\n' < /tmp/afterword_tunnel.log | grep -F 'https://' | grep -F '.trycloudflare.com' | head -1)
  [ -n "$URL" ] && break; sleep 1
done
echo; echo "URL:      $URL"; echo "Username: afterword"; echo "Password: $(cat .password)"; echo; echo "Ctrl+C to stop sharing."
wait $TUN
