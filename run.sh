#!/bin/sh
# Start the field-mapping demo on http://localhost:8000
cd "$(dirname "$0")"
curl -s -m 2 localhost:11434/api/tags >/dev/null || { echo "Ollama not running: start it with 'ollama serve' (or open the Ollama app)"; exit 1; }
[ -f .password ] || { python3 -c "import secrets;print(secrets.token_urlsafe(12))" > .password; chmod 600 .password; }
exec .venv/bin/uvicorn app:app --port 8000
