"""Afterword doc field-mapping demo: upload a document, local Ollama maps its fields to the schema."""
import asyncio
import base64
import io
import ipaddress
import os
import secrets
import time
from pathlib import Path

import afterword_engine as engine
from fastapi import FastAPI, File, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response

HERE = Path(__file__).parent
FIELDS = engine.configure(HERE / "schema")

MAX_UPLOAD = engine.MAX_UPLOAD
USER = "afterword"
_pw_file = HERE / ".password"
PASSWORD = os.environ.get("APP_PASSWORD") or (_pw_file.read_text().strip() if _pw_file.exists() else "")
if not PASSWORD:
    raise SystemExit("No password set. Run ./run.sh or ./share.sh (they create app/.password), or set APP_PASSWORD.")
_fails = {}  # client ip -> recent failure timestamps

app = FastAPI(title="Afterword field mapper", docs_url=None, redoc_url=None, openapi_url=None)
_allow_file = HERE / "allowed_ips.txt"


def ip_allowed(ip: str) -> bool:
    """With allowed_ips.txt present, only the addresses and ranges listed there (plus this machine) may connect.
    The file is read on every request, so edits apply at once. No file: anyone with the password."""
    if not _allow_file.exists():
        return True
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    if addr.is_loopback:
        return True
    for line in _allow_file.read_text().splitlines():
        entry = line.split("#")[0].strip()
        try:
            if entry and addr in ipaddress.ip_network(entry, strict=False):
                return True
        except ValueError:
            continue
    return False


@app.middleware("http")
async def guard(request: Request, call_next):
    # Address allowlist, then basic auth on every route, a failed-attempt lockout and an upload size cap.
    ip = request.client.host if request.client else "?"
    if not ip_allowed(ip):
        return Response("Forbidden", status_code=403)
    now = time.time()
    recent = [t for t in _fails.get(ip, []) if now - t < 600]
    _fails[ip] = recent
    if len(recent) >= 10:
        return JSONResponse({"detail": "Too many failed attempts. Try again later."}, status_code=429)
    ok = False
    auth = request.headers.get("authorization", "")
    if auth.startswith("Basic "):
        try:
            u, _, p = base64.b64decode(auth[6:]).decode().partition(":")
            ok = secrets.compare_digest(u, USER) & secrets.compare_digest(p, PASSWORD)
        except Exception:
            ok = False
    if not ok:
        if auth:
            _fails[ip].append(now)
            await asyncio.sleep(1)
        return Response(status_code=401, headers={"WWW-Authenticate": 'Basic realm="Afterword demo"'})
    if int(request.headers.get("content-length") or 0) > MAX_UPLOAD + 4096:
        return JSONResponse({"detail": "File too large (10 MB max)."}, status_code=413)
    return await call_next(request)


app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:8000", "http://127.0.0.1:8000", "null"],
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.get("/schema")
async def schema():
    return FIELDS


@app.get("/template-schema")
async def template_schema():
    return engine.template_schema()


@app.get("/models")
async def models():
    return await engine.list_models()


@app.post("/map")
async def map_fields(files: list[UploadFile] = File(...)):
    return await engine.start_map_job(files)


@app.post("/template")
async def build_template(file: UploadFile = File(...)):
    return await engine.start_template_job(file)


@app.post("/template/{jid}/assemble")
async def assemble_template(jid: str, body: dict):
    return engine.assemble_template_job(jid, body)


@app.post("/pricelist")
async def read_pricelist(file: UploadFile = File(...)):
    return await engine.start_pricelist_job(file)


@app.get("/pricelist/standard")
async def pricelist_standard():
    return engine.pricelist_standard()


@app.post("/pricelist/csv")
async def pricelist_csv(body: dict):
    return Response(engine.pricelist_csv(body), media_type="text/csv")


@app.get("/jobs/{jid}")
async def job_status(jid: str):
    return engine.get_job(jid)


@app.post("/preview-docx")
async def preview_docx(file: UploadFile = File(...)):
    import mammoth

    html = mammoth.convert_to_html(io.BytesIO(await file.read())).value
    return {"html": html}


@app.get("/")
async def index():
    return FileResponse(HERE / "static" / "index.html")
