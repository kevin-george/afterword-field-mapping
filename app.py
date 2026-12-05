"""Afterword doc field-mapping demo: upload a document, local Ollama maps its fields to the schema."""
import asyncio
import base64
import io
import json
import os
import secrets
import time
from pathlib import Path

import httpx
import pricelist
import template
from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response

HERE = Path(__file__).parent
OLLAMA = os.environ.get("OLLAMA_URL", "http://localhost:11434")
DEFAULT_MODEL = os.environ.get("MODEL", "qwen2.5:14b-instruct")  # main model; the other size verifies it
FIELDS = json.loads((HERE / "schema" / "fields.json").read_text())

MAX_UPLOAD = 10 * 1024 * 1024
USER = "afterword"
_pw_file = HERE / ".password"
PASSWORD = os.environ.get("APP_PASSWORD") or (_pw_file.read_text().strip() if _pw_file.exists() else "")
if not PASSWORD:
    raise SystemExit("No password set. Run ./run.sh or ./share.sh (they create app/.password), or set APP_PASSWORD.")
_fails = {}  # client ip -> recent failure timestamps
model_lock = asyncio.Semaphore(1)  # one model job at a time; others queue

app = FastAPI(title="Afterword field mapper", docs_url=None, redoc_url=None, openapi_url=None)


@app.middleware("http")
async def guard(request: Request, call_next):
    # Basic auth on every route, plus a failed-attempt lockout and an upload size cap.
    ip = request.headers.get("cf-connecting-ip") or (request.client.host if request.client else "?")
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


# ---------- text extraction ----------

def ocr_boxes(img):
    from ocrmac import ocrmac

    return ocrmac.OCR(img, recognition_level="accurate").recognize()


def pdf_text(data: bytes):
    import pdfplumber

    with pdfplumber.open(io.BytesIO(data)) as pdf:
        n_pages = len(pdf.pages)
        text = "\n\n".join((p.extract_text() or "") for p in pdf.pages).strip()
    if len(text) >= 100 * n_pages:  # has a real text layer
        return text, "text-layer"
    # Scanned PDF: fall back to Apple Vision OCR if available.
    try:
        import pypdfium2
        from ocrmac import ocrmac  # noqa: F401
    except ImportError:
        raise HTTPException(422, "PDF has no text layer (scanned) and OCR is not installed.")
    doc = pypdfium2.PdfDocument(data)
    pages = []
    for page in doc:
        img = page.render(scale=2).to_pil()
        lines = ocr_boxes(img)
        # ocrmac returns (text, confidence, (x, y, w, h)) with a bottom-left origin. Group boxes whose vertical
        # centres are close into one row, order rows top-to-bottom and boxes left-to-right.
        boxes = sorted(((r[2][1] + r[2][3] / 2, r[2][0], r[0]) for r in lines), key=lambda b: -b[0])
        rows = []
        for yc, x, t in boxes:
            if rows and abs(rows[-1][0] - yc) < 0.006:
                rows[-1][1].append((x, t))
            else:
                rows.append([yc, [(x, t)]])
        pages.append("\n".join(" ".join(t for _, t in sorted(r[1])) for r in rows))
    return "\n\n".join(pages), "ocr"


def read_pdf(data: bytes):
    """Fillable PDFs keep what was typed/ticked in form widgets, invisible to text extraction and OCR. Read it."""
    from formread import read_form

    form = read_form(data, ocr_boxes)
    if form and any(i["value"] for i in form["items"]):  # nothing typed or ticked: the printed text maps better
        return {"text": form["text"], "method": f"form-fields ({form['source']} labels)", "items": form["items"]}
    text, method = pdf_text(data)
    return {"text": text, "method": method, "items": None}


_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_W14 = "{http://schemas.microsoft.com/office/word/2010/wordml}"
_TICKED, _EMPTY = "\u2612\u2611\u2713\u2714", "\u2610\u25a1\u274f"


def _runs_text(el):
    """Text of a paragraph/cell in document order, including content controls, rendering checkboxes as [x] / [ ]."""
    out = []

    def walk(e):
        for c in e:
            tag = c.tag
            if tag == _W + "t":
                out.append((c.text or "").translate({ord(g): "[x]" for g in _TICKED} | {ord(g): "[ ]" for g in _EMPTY}))
            elif tag in (_W + "tab", _W + "br"):
                out.append(" ")
            elif tag == _W + "sdt":
                cb = c.find(f"{_W}sdtPr/{_W14}checkbox")
                if cb is not None:
                    chk = cb.find(_W14 + "checked")
                    out.append("[x]" if chk is not None and chk.get(_W14 + "val") in ("1", "true") else "[ ]")
                else:
                    walk(c)
            elif tag == _W + "checkBox":  # legacy form-field checkbox
                chk = c.find(_W + "checked")
                dflt = c.find(_W + "default")
                node = chk if chk is not None else dflt
                out.append("[x]" if node is not None and node.get(_W + "val", "1") not in ("0", "false") else "[ ]")
            else:
                walk(c)

    walk(el)
    return "".join(out).strip()


def docx_text(data: bytes, keep_repeats=False):
    """Text of a Word file; a table row becomes its cells joined by ' | '. A cell repeating the one before it in a
    row is dropped unless keep_repeats (a price list can print the same price in two columns)."""
    from docx import Document

    doc = Document(io.BytesIO(data))
    parts = []

    def block(el):
        for c in el:
            if c.tag == _W + "p":
                t = _runs_text(c)
                if t:
                    parts.append(t)
            elif c.tag == _W + "tbl":
                for tr in c.iter(_W + "tr"):
                    cells = []
                    for tc in tr.findall(_W + "tc"):
                        t = " ".join(x for x in (_runs_text(p) for p in tc.iter(_W + "p")) if x)
                        if t and (keep_repeats or t not in cells):
                            cells.append(t)
                    if cells:
                        parts.append(" | ".join(cells))
            elif c.tag == _W + "sdt":
                content = c.find(_W + "sdtContent")
                if content is not None:
                    block(content)

    block(doc.element.body)
    return "\n".join(parts), "docx"


# ---------- prompting ----------

def schema_block():
    def line(f):
        opts = f" | options: {' / '.join(f['choices'][:8])}" if f.get("choices") else ""
        return f"{f['name']} | {f['type']} | {f['label']} | section: {f['section']}{opts}"

    return "\n".join(line(f) for f in FIELDS)


SYSTEM = (
    "You map fields on funeral-home documents to a fixed target schema. "
    "Respond with JSON only, no prose."
)


_SCHEMA_INTRO = """TARGET SCHEMA (one field per line: name | type | label | section).
The section tells you WHO the field is about (e.g. 'Decedent's Name' fields are about the deceased,
'Informant / Main contact' fields are about the person arranging the funeral)."""


def build_prompt(doc_text: str, strict: bool = False):
    """Prompt for documents without form widgets (Word files, flat PDFs): the model reads labels and values from text."""
    p = f"""{_SCHEMA_INTRO}

{schema_block()}

DOCUMENT TEXT (a checkbox or radio button is shown as [x] ticked or [ ] empty):
\"\"\"
{doc_text}
\"\"\"

TASK: Find every fillable field in the document (names, dates, addresses, checkboxes, signatures) that
matches a schema field, and copy the value written for it. Use the section to pick the right person
(decedent vs informant vs spouse etc). Skip headings, legal text, prices and anything with no schema match.
If one line holds several blanks (e.g. "Age:__ SSN:__"), emit a separate entry for each. Emit each field once.
Each label maps to ONE schema field. For a full name give ONE entry (to the first-name field) with the whole name
as the value, and for a full address ONE entry (to the street field) with the whole address: the app splits them.
Only use schema names exactly as listed above; never invent one. Every filled-in value for the decedent, family
members, contacts and the case must be reported; skip only what has no schema field.
For checkbox/radio groups the value is the text beside each [x] (e.g. "Pet: [ ] Cat [x] Dog" -> value "Dog");
use "" only if nothing is ticked or the blank is empty.
Copy values exactly as written; never invent a value.

Reply with JSON: {{"m": [["<label>", "<one schema name>", "<value, or empty string>"], ...]}}
Be thorough: list EVERY matching field in the document, in document order.
"""
    if strict:
        p += "\n\nIMPORTANT: your previous reply was not valid JSON. Return valid JSON only, nothing else."
    return p


def build_form_prompt(items, strict: bool = False):
    """Prompt for fillable PDFs: the app has already read every widget's label and value; the model only matches."""
    lines = []
    prev = ""
    for i in items:
        shown = repr(i["value"][:80]) if i["value"] else "(blank)"
        opts = f" | options: {' / '.join(i['options'])}" if i["kind"] in ("radio", "choice") and i["options"] else ""
        if i.get("stored") and [norm(x) for x in i["stored"]] != [norm(x) for x in i["options"]]:
            opts += f" (stored as: {' / '.join(i['stored'])})"  # the PDF's own option values, when they differ
        # A bare "State:" or "County:" is ambiguous: tell the model which label came just before it.
        short = len((i["label"] or "").split()) <= 2 and not i["label"].startswith("(")
        near = f" | follows: {prev[:50]}" if short and prev else ""
        lines.append(f"{i['id']} | {i['kind']} | {(i['label'] or '(unlabeled)')[:70]} | value: {shown}{opts}{near}")
        prev = i["label"] or prev
    p = f"""{_SCHEMA_INTRO}

{schema_block()}

FORM ITEMS (id | kind | label printed beside the item | value filled in):
{chr(10).join(lines)}

TASK: Match each form item to the ONE schema field it fills in. Use the label, the value (a date value belongs in a
date field, a phone number in a phone field) and the section (decedent vs informant vs spouse etc). For radio and
choice items the value is the selected option. Skip items that fit no schema field (crematory details, signatures,
witnesses, legal text). Never match an item to an unrelated field just to have a match. A bare "Date:" or
"Case #" is the form's own date/number, not the decedent's date of death. Go through EVERY item in order: each one
with a value must be either matched or deliberately skipped.
If one item's value holds several schema fields (a full name -> first/middle/last, a full address ->
street/apt/city/state/zip), emit one entry per part with that part of the value as the fourth element.
Otherwise omit the fourth element. Also copy the first 3 words of the item's label exactly as listed (it guards against wrong ids).

Reply with JSON: {{"m": [[<id>, "<first 3 words of label>", "<schema name>"], [<id>, "<first 3 words of label>", "<schema name>", "<part of the value>"], ...]}}
"""
    if strict:
        p += "\n\nIMPORTANT: your previous reply was not valid JSON. Return valid JSON only, nothing else."
    return p


async def call_ollama(model: str, prompt: str, system: str = SYSTEM, num_predict: int = 1200, fmt="json"):
    # Fixed context size keeps Ollama's cached schema prefix valid between requests; only grow for big docs.
    num_ctx = 8192 if len(prompt) < 17000 else 16384
    body = {
        "model": model,
        "stream": False,
        "format": fmt,  # "json", or a JSON schema the output is constrained to
        # num_predict bounds runaway generation on boilerplate-heavy documents.
        "keep_alive": "30m",
        "options": {"temperature": 0, "num_ctx": num_ctx, "num_predict": num_predict, "repeat_penalty": 1.1},
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": prompt}],
    }
    async with httpx.AsyncClient(timeout=httpx.Timeout(900.0)) as client:
        try:
            r = await client.post(f"{OLLAMA}/api/chat", json=body)
        except httpx.ConnectError:
            raise HTTPException(503, "Cannot reach Ollama. Run `ollama serve`.")
    if r.status_code != 200:
        raise HTTPException(502, f"Ollama error: {r.text[:300]}")
    return r.json()["message"]["content"]


def parse_json(raw: str):
    """Parse model output; if it was cut off mid-list, keep the complete entries: rows of a list of lists
    ({"m": [[...], ...]}) or objects of a list of objects ({"items": [{...}, ...]})."""
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        pass
    for end in ("],", "},"):
        cut = raw.rfind(end)
        while cut > 0:
            try:
                out = json.loads(raw[: cut + 1] + "]}")  # keep everything up to the last complete entry
                if isinstance(out, dict):
                    out["truncated"] = True
                    return out
            except json.JSONDecodeError:
                pass
            cut = raw.rfind(end, 0, cut)
    return None


# ---------- routes ----------

@app.get("/schema")
async def schema():
    return FIELDS


@app.get("/template-schema")
async def template_schema():
    """Properties for the template table's dropdown: the familiar ones first (in their usual order, by section),
    then the rest of Afterword's full list A-Z under one group, so the long list does not bury the common picks."""
    schema = template.load_schema(FIELDS)
    order = {f["name"]: i for i, f in enumerate(FIELDS)}
    common = sorted((s for s in schema if s.get("pref")), key=lambda s: order.get(s["name"], len(order)))
    other = sorted((s for s in schema if not s.get("pref")), key=lambda s: s["name"].lower())
    # Properties added from Afterword's list/examples get a rough section; file them under the export's own sections.
    fold = {"Decedent / case": "Decedent's Name", "Place of birth": "Decedent's Name", "Mother": "Parents and Spouse's Details",
            "Father": "Parents and Spouse's Details", "Spouse": "Parents and Spouse's Details",
            "Main contact (informant / next of kin)": "Informant / Main contact",
            "Dressing / cremation instructions": "Case details", "Funeral home": "Case details", "Order": "Case details"}

    def label(s):
        lab = s["label"]
        if (lab or "").startswith("New Field ") and lab[len("New Field "):].isdigit() and s.get("aliases"):
            lab = s["aliases"]  # the export's placeholder label; Afterword's list says what it is
        return lab.split(", ")[0]

    out = [{"name": s["name"], "label": label(s), "group": fold.get(s.get("section"), s.get("section") or "Other")}
           for s in common]
    first_seen = list(dict.fromkeys(o["group"] for o in out))
    out.sort(key=lambda o: first_seen.index(o["group"]))  # stable: keeps the usual order inside each group
    out += [{"name": s["name"], "label": s["label"].split(", ")[0], "group": "Other Afterword properties"} for s in other]
    out.append({"name": template.SIGNED_DATE, "label": "Date signed (stamped when the nearest signature is signed)",
                "group": "Signing"})
    return out


@app.get("/models")
async def models():
    async with httpx.AsyncClient(timeout=5) as client:
        try:
            r = await client.get(f"{OLLAMA}/api/tags")
            names = [m["name"] for m in r.json().get("models", [])]
        except Exception:
            names = []
    return {"models": names, "default": DEFAULT_MODEL}


def norm(s: str) -> str:
    """Lower case, letters and digits only, words separated by one space."""
    return " ".join("".join(ch if ch.isalnum() else " " for ch in (s or "").lower()).split())


NAME_PARTS = ("First", "Middle", "Last")
ADDRESS_PARTS = ("Street2", "Street", "City", "State", "Zip")


def part_of(field: str, extra=()):
    """A schema property that is one part of a person's name or a place's address -> (kind, stem, part):
    'main_nameFirst' -> ('name', 'main_name', 'First'). None for any other property."""
    for kind, parts in (("name", NAME_PARTS), ("address", ADDRESS_PARTS + tuple(extra))):
        for p in parts:
            if field.lower().endswith(p.lower()) and field[:-len(p)].lower().endswith(kind):
                return kind, field[:-len(p)], field[-len(p):]
    return None


def _family(field: str, kind: str):
    """The person or place a name/address part belongs to ('main_' for main_nameFirst), or None."""
    got = part_of(field, extra=("County",))
    return got[1][:-len(kind)].lower() if got and got[0] == kind else None


def keep_family(fields):
    """One label maps to ONE field, except name/address parts that belong to the same person/place."""
    fields = list(dict.fromkeys(fields))
    for kind in ("name", "address"):
        if _family(fields[0], kind) is not None:
            return [f for f in fields if _family(f, kind) == _family(fields[0], kind)]
    return fields[:1]


def clean_value(v: str) -> str:
    """A blank printed as '_____' or '( )' is not a value."""
    v = (v or "").strip()
    return v if any(ch.isalnum() for ch in v) else ""


def clean_mappings(triples):
    """Text path: drop non-field text, merge duplicate labels, one field per label (name/address parts excepted)."""
    groups = {}
    for label, field, value in triples:
        if label.strip():
            g = groups.setdefault(norm(label), {"label": label.strip(), "fields": [], "values": {}})
            g["fields"].append(field)
            g["values"].setdefault(field, clean_value(value))
    out = []
    for g in groups.values():
        for f in keep_family(g["fields"]):
            out.append({"document_field_text": g["label"], "matched_schema_field": f, "value": g["values"].get(f, "").strip()})
    return out


def resolve_item(items, by_id, item_id, label):
    """Models miscount long numbered lists, so trust the echoed label over the number: if the label belongs to a
    different item, use that one (nearest to the given id when several items share a label)."""
    nl = norm(label)
    cands = [i for i in items if nl and norm(i["label"]) == nl] or \
            [i for i in items if nl and norm(i["label"]) and (nl in norm(i["label"]) or norm(i["label"]) in nl)]
    if item_id in by_id and (not cands or by_id[item_id] in cands):
        return by_id[item_id]
    if cands:
        return min(cands, key=lambda i: abs(i["id"] - item_id))
    return by_id.get(item_id)


def mappings_from_items(items, triples):
    """Form path: the model returned (item id, schema field, optional part). Values come from the PDF itself."""
    by_id = {i["id"]: i for i in items}
    per_item = {}
    for item_id, label, field, part in triples:
        it = resolve_item(items, by_id, item_id, label)
        if it:
            per_item.setdefault(it["id"], {}).setdefault(field, part)
    out = []
    for item_id, fields in per_item.items():
        it = by_id[item_id]
        for f in keep_family(list(fields)):
            part = fields[f]
            m = {"item": item_id, "document_field_text": it["label"], "matched_schema_field": f, "value": part or it["value"],
                 "item_value": it["value"], "kind": it["kind"], "in_document": True}
            if it["options"]:
                m["options"] = it["options"]
            if part:
                m["split"] = True  # the model gave this field its own part of the value
                if norm(part) not in norm(it["value"]):
                    m["in_document"] = False  # a "part" that is not in the PDF is invented
            out.append(m)
    return out


SPLIT_SYSTEM = "You split values copied from forms into their parts. Respond with JSON only."


def split_prompt(boxes, strict=False):
    lines = [f"{n} | {kind} | label: {label[:70]} | value: {value!r}" for n, (kind, label, value) in enumerate(boxes, 1)]
    p = f"""Each line is one box of a funeral-home form (number | name or address | printed label | value written in it).

{chr(10).join(lines)}

TASK: Say which parts each box holds, going by its label and value.
- name parts: first, middle, last. A box labelled only "Name" or "Name of ..." holds the whole name; a box labelled
  "First Name" holds only the first name. "Last, First" order is common.
- address parts: street, street2 (apartment, unit, suite, floor), city, state, zip. A box labelled "Address" or
  "Residence" may hold the whole address or only the street.
Copy each part exactly as written in the value; never add, fix or expand anything. Use "" for a part the box holds
that is left blank (a blank form). Leave out parts the box does not hold.

Reply with JSON: {{"boxes": {{"<number>": {{"<part>": "<text>", ...}}, ...}}}}
"""
    if strict:
        p += "\n\nIMPORTANT: your previous reply was not valid JSON. Return valid JSON only, nothing else."
    return p


async def expand_blanks(model, mappings):
    """A single 'Name of Deceased' / 'Last Known Address' box covers several schema fields. The model says which
    parts the box holds and splits its value into first/middle/last or street/apt/city/state/zip; each part must be
    printed in the value. Parts added for fields the mapping did not have are marked inferred=True."""
    known = {f["name"] for f in FIELDS}
    have = {m["matched_schema_field"] for m in mappings}
    groups = {}  # one box (form item, or label) and one person/place -> its mappings
    for m in mappings:
        field = m.get("matched_schema_field")
        got = part_of(field) if field else None
        if not got or (m.get("split") and "item_value" not in m):
            continue  # not a name/address part, or a text-path answer the model already split
        kind, stem, _p = got
        siblings = [stem + p for p in (NAME_PARTS if kind == "name" else ADDRESS_PARTS) if stem + p in known]
        if len(siblings) < 2:
            continue
        key = (m.get("item", m["document_field_text"]), stem)
        groups.setdefault(key, {"kind": kind, "stem": stem, "label": m["document_field_text"],
                                "value": m.get("item_value", m.get("value")) or "", "ms": []})["ms"].append(m)
    if not groups:
        return mappings
    gs = list(groups.values())
    result, _raw = await _ask(model, lambda strict=False: split_prompt([(g["kind"], g["label"], g["value"]) for g in gs], strict),
                              system=SPLIT_SYSTEM)
    answers = (result or {}).get("boxes") if isinstance(result, dict) else None
    answers = answers if isinstance(answers, dict) else {}
    added = []
    for n, g in enumerate(gs, 1):
        ans = answers.get(str(n))
        if not isinstance(ans, dict):
            continue
        parts = {}
        order = NAME_PARTS if g["kind"] == "name" else ADDRESS_PARTS
        for p in order:
            v = ans.get(p.lower())
            if isinstance(v, str):
                parts[p] = v.strip()
        if not parts:
            continue
        for m in g["ms"]:
            own = part_of(m["matched_schema_field"])[2]
            if own in parts:
                m["value"] = parts[own]
            elif g["value"] and not m.get("split"):
                m["value"] = ""  # the model says this box does not hold the part the field wants
            if m["value"] and g["value"] and norm(m["value"]) not in norm(g["value"]):
                m["in_document"] = False  # a part that is not in the box's value is invented
        for p in order:
            cand = g["stem"] + p
            if p in parts and cand in known and cand not in have and (parts[p] or not g["value"]):
                have.add(cand)
                base = {k: v for k, v in g["ms"][0].items() if k not in ("value", "matched_schema_field", "split", "item_value")}
                row = {**base, "matched_schema_field": cand, "value": parts[p], "inferred": True}
                if parts[p] and norm(parts[p]) not in norm(g["value"]):
                    row["in_document"] = False
                added.append(row)
    return mappings + added


async def fill_ticked(model, mappings, text):
    """Models often leave a checkbox group's value empty though a box on its line is ticked ('Veteran: [ ] Yes
    [x] No'). Ask about just those lines; an answer must be printed on its line."""
    lines = text.splitlines()
    asks = []
    for m in mappings:
        label = norm(m.get("document_field_text", ""))
        if m.get("value") or not label or "item" in m:
            continue
        line = next((ln for ln in lines if label in norm(ln) and "[x]" in ln), None)
        if line:
            asks.append((m, line))
    if not asks:
        return
    rows = "\n".join(f"{n} | {m['document_field_text'][:60]} | {line[:300]}" for n, (m, line) in enumerate(asks, 1))
    make = lambda strict=False: f"""Each row is a field of a form and the line of the form it is on (number | field | line).
On the line, [x] marks a ticked box and [ ] an empty one; the option's text follows its box.

{rows}

TASK: For each row give the text of the ticked option or options for that field, exactly as printed, or "" if none
of its boxes is ticked.

Reply with JSON: {{"ticked": {{"<number>": "<option>" or ["<option>", ...], ...}}}}""" + (
        "\n\nIMPORTANT: your previous reply was not valid JSON. Return valid JSON only, nothing else." if strict else "")
    result, _raw = await _ask(model, make)
    got = (result or {}).get("ticked") if isinstance(result, dict) else None
    for n, (m, line) in enumerate(asks, 1):
        ans = got.get(str(n)) if isinstance(got, dict) else None
        opts = [ans] if isinstance(ans, str) else [x for x in ans if isinstance(x, str)] if isinstance(ans, list) else []
        opts = [o.strip() for o in opts if o.strip()]
        if opts and all(norm(o) in norm(line) for o in opts):
            m["value"] = ", ".join(opts)


def canonical_choices(mappings):
    """If the schema field is a dropdown, report the schema's spelling of the chosen option ('never married' -> 'Never married')."""
    choices = {f["name"]: f["choices"] for f in FIELDS if f.get("choices")}
    for m in mappings:
        for c in choices.get(m["matched_schema_field"], []):
            if m.get("value") and norm(c) == norm(m["value"]):
                m["value"] = c


async def _ask(model, make, system=SYSTEM, fmt="json"):
    """One model call -> parsed JSON dict (or None), retrying once with a stricter nudge. fmt: "json", or a JSON
    schema the reply is held to (e.g. each answer one of the listed properties)."""
    raw = await call_ollama(model, make(), system=system, num_predict=2500, fmt=fmt)
    result = parse_json(raw)
    if result is None:
        raw = await call_ollama(model, make(True), system=system, num_predict=2500, fmt=fmt)
        result = parse_json(raw)
    return result, raw


def _triples(rows):
    out = []
    for r in rows:
        try:
            if len(r) >= 3:
                out.append((int(r[0]), str(r[1]).strip(), str(r[2]).strip(), str(r[3]).strip() if len(r) > 3 and r[3] else ""))
        except (ValueError, TypeError):
            continue
    return out


async def run_model(model: str, doc: dict, second_pass: bool = False):
    """Ask one model for mappings. Returns {"mappings": [...]} or an error dict."""
    items = doc.get("items")
    if items and sum(1 for i in items if i["value"]) >= 0.3 * len(items):
        # A mostly filled-in form: blank items add nothing but prompt length and output, so leave them out.
        items = [i for i in items if i["value"]]
    make = (lambda strict=False: build_form_prompt(items, strict)) if items else (lambda strict=False: build_prompt(doc["text"], strict))
    result, raw = await _ask(model, make)
    if result is None:
        return {"error": True, "message": "Model did not return valid JSON", "raw": raw}
    if not isinstance(result, dict):
        return {"error": True, "message": "Unexpected model output", "raw": raw}
    rows = [r for r in result.pop("m", []) if isinstance(r, list) and len(r) >= 2]
    if items:
        mappings = mappings_from_items(items, _triples(rows))
        mapped_ids = {m["item"] for m in mappings}
        left = [it for it in items if it["value"] and it["id"] not in mapped_ids]
        if second_pass and len(left) >= 3:
            # Long lists make models skip easy items. Ask again about only the filled-in items left unmatched.
            again, _ = await _ask(model, lambda strict=False: build_form_prompt(left, strict))
            if isinstance(again, dict):
                extra = mappings_from_items(items, _triples([r for r in again.get("m", []) if isinstance(r, list)]))
                mappings += [m for m in extra if m["item"] not in mapped_ids]
                mapped_ids = {m["item"] for m in mappings}
        # Never silently drop data: filled-in items the model could not place go to "unassigned" for a human.
        for it in items:
            if it["id"] not in mapped_ids and it["value"]:
                mappings.append({"item": it["id"], "document_field_text": it["label"], "matched_schema_field": None,
                                 "value": it["value"], "kind": it["kind"], "in_document": True})
    else:
        mappings = clean_mappings([(str(r[0]).strip(), str(r[1]).strip(), str(r[2]).strip() if len(r) > 2 and r[2] else "") for r in rows])
    result["mappings"] = await expand_blanks(model, mappings)
    if not items:
        await fill_ticked(model, result["mappings"], doc["text"])
    canonical_choices(result["mappings"])
    return result


def check_grounding(mappings, doc_text):
    """Flag anything the model could have invented: field names not in the schema, labels or values not in the document."""
    valid = {f["name"] for f in FIELDS}
    doc = norm(doc_text)
    for m in mappings:
        f = m.get("matched_schema_field")
        if f and f not in valid:
            m["warning"] = "matched_schema_field is not in the schema"
        if "item" in m and m.get("in_document") is not None:
            continue  # form items were read from the PDF itself
        label, value = norm(m.get("document_field_text", "")), norm(m.get("value") or "")
        m["in_document"] = bool(label) and label in doc and (not value or value in doc)


def cross_check(primary, verifier):
    """Compare two models' mappings: by form-item id when available, else by label ('Age' ~ 'Age Years')."""
    def overlap(a, b):
        return bool(a) and bool(b) and (a in b or b in a)

    by_item = {}
    for v in verifier:
        if "item" in v and v.get("matched_schema_field"):
            by_item.setdefault(v["item"], []).append(v["matched_schema_field"])
    ver = [(norm(m.get("document_field_text", "")), m.get("matched_schema_field")) for m in verifier]
    for m in primary:
        field = m.get("matched_schema_field")
        if not field:
            continue
        if "item" in m:
            theirs = by_item.get(m["item"], [])
        else:
            label = norm(m.get("document_field_text", ""))
            theirs = [f for l, f in ver if overlap(label, l)]
        if field in theirs:
            m["verification"] = "agree"
        elif theirs:
            m["verification"] = "disagree"
            m["verifier_field"] = theirs[0]
        else:
            m["verification"] = "not_found_by_verifier"


# ---------- multi-document jobs ----------

MAX_FILES = 10
JOBS = {}
_tasks = set()


def report(job, msg, frac=None):
    """What the job is doing now, and (when known) how much of it is done, for the page's progress bar."""
    job["phase"] = msg
    if frac is not None:
        job["pct"] = max(job.get("pct", 0), min(100, round(frac * 100)))


def waiting(job):
    """Before taking the model: say so if another upload is using it (jobs run one at a time)."""
    if model_lock.locked():
        report(job, "Waiting for another upload to finish (one runs at a time)")
        job["queued"] = True

# Words that show up as *labels* on blank forms; a "name" made only of these is not a real name.
LABEL_WORDS = {"name", "first", "last", "middle", "decedent", "deceased", "of", "the", "date", "birth", "dob",
               "legal", "full", "print", "type", "unknown", "none", "null", "n", "a", "mr", "mrs", "ms"}


async def extract_identity(model: str, text: str):
    """Who is the decedent, *if* the form is filled in? Returns {first,last,dob} with unverifiable values dropped."""
    prompt = f"""Below is the text of a funeral-home document. Report the DECEDENT's full name and date of birth ONLY if
they are actually written in (a real person's name or a real date). Field labels, blanks (____) and
instructions do not count. If the document is blank or the value is not there, use null.

DOCUMENT:
\"\"\"
{text[:6000]}
\"\"\"

Reply with JSON only: {{"full_name": <string|null>, "dob": {{"year": <number>, "month": <number>, "day": <number>}} or null}}"""
    raw = await call_ollama(model, prompt, system="You extract facts from documents. Respond with JSON only.", num_predict=100)
    data = parse_json(raw)
    if not isinstance(data, dict):
        return {}
    doc_words = set(norm(text).split())
    out = {}
    v = data.get("full_name")
    if isinstance(v, str):
        if "," in v:  # "Gonzalez, Maria" -> "Maria Gonzalez"
            last, _, first = v.partition(",")
            v = f"{first} {last}"
        toks = norm(v).split()
        # must be real name-like words that literally appear in the document
        if toks and not set(toks) <= LABEL_WORDS and all(t in doc_words for t in toks):
            out["last"] = toks[-1]
            if len(toks) > 1:
                out["first"] = toks[0]
    dob = data.get("dob")
    if isinstance(dob, dict):
        try:
            nums = [int(dob.get(k)) for k in ("year", "month", "day")]
        except (TypeError, ValueError):
            nums = []
        # each number must be printed in the document (a year may be written with two digits)
        if len(nums) == 3 and all(str(n) in doc_words or f"{n:02d}" in doc_words or f"{n % 100:02d}" in doc_words for n in nums):
            out["dob"] = tuple(sorted(nums))
    return out


def same_person(a, b):
    """None if compatible (or not enough information), else a reason string."""
    if a.get("last") and b.get("last"):
        la, lb = a["last"].split()[-1], b["last"].split()[-1]
        if la != lb:
            return "last names differ"
        if a.get("first") and b.get("first"):
            fa, fb = a["first"].split()[0], b["first"].split()[0]
            if not (fa.startswith(fb) or fb.startswith(fa)):
                return "first names differ"
    if a.get("dob") and b.get("dob") and a["dob"] != b["dob"]:
        return "dates of birth differ"
    return None


def describe(ident):
    name = " ".join(x for x in (ident.get("first"), ident.get("last")) if x).title()
    dob = ident.get("dob")
    return (name or "no name found") + (f" (DOB {'/'.join(map(str, dob))})" if dob else "")


def pick_verifier(model: str, installed):
    names = [m for m in installed if m.startswith("qwen2.5:") and m != model]
    want = "7b" if "14b" in model else "14b"
    return next((m for m in names if want in m), names[0] if names else None)


async def run_job(job, docs, model):
    n = len(docs)
    units = {"ident": 1, "map": 5, "verify": 3}  # rough share of the time each step takes, per document
    total = n * sum(units.values())
    try:
        waiting(job)
        async with model_lock:  # one job at a time; later uploads queue behind it
            job["queued"] = False
            # 1. Same person? Check before spending minutes on mapping.
            idents = []
            for k, d in enumerate(docs):
                report(job, "Checking the documents are for the same person" + (f" ({k + 1} of {n})" if n > 1 else ""),
                       k * units["ident"] / total)
                idents.append(await extract_identity(model, d["text"]))
            job["identities"] = [{"filename": d["filename"], "summary": describe(i)} for d, i in zip(docs, idents)]
            ref = next(((d, i) for d, i in zip(docs, idents) if i.get("last") or i.get("dob")), None)
            if ref:
                for d, i in zip(docs, idents):
                    why = same_person(ref[1], i) if i is not ref[1] else None
                    if why:
                        job["status"] = "error"
                        job["message"] = (
                            f"These documents appear to be for different people ({why}). No fields were filled in.\n"
                            + "\n".join(f"• {x['filename']}: {x['summary']}" for x in job["identities"])
                        )
                        return
            job["warnings"] = [
                f"{d['filename']}: could not confirm whose document this is (no name or date of birth filled in)."
                for d, i in zip(docs, idents) if not (i.get("last") or i.get("dob"))
            ] if len(docs) > 1 else []

            # 2. Map every document with the main model.
            results = []
            for k, d in enumerate(docs):
                report(job, f"Mapping fields — document {k + 1} of {n}" if n > 1 else "Mapping fields",
                       (n * units["ident"] + k * units["map"]) / total)
                res = await run_model(model, d, second_pass=True)
                if res.get("error"):
                    results.append({"filename": d["filename"], "error": True, "message": res["message"], "mappings": []})
                    continue
                check_grounding(res["mappings"], d["text"])
                results.append({"filename": d["filename"], "model": model, "extraction": d["method"], "chars": len(d["text"]), **res})

            # 3. Verify each with the second model (one model swap for the whole batch).
            vmodel = pick_verifier(model, (await models())["models"])
            if vmodel:
                for k, (d, out) in enumerate(zip(docs, results)):
                    if out.get("error"):
                        continue
                    report(job, f"Verifying with a second model — document {k + 1} of {n}" if n > 1 else
                           "Verifying with a second model", (n * (units["ident"] + units["map"]) + k * units["verify"]) / total)
                    vres = await run_model(vmodel, d)
                    if not vres.get("error"):
                        cross_check(out["mappings"], vres["mappings"])
                        out["verifier_model"] = vmodel
                        mapped = {x.get("matched_schema_field") for x in out["mappings"]}
                        out["verifier_only"] = [m for m in vres["mappings"] if m.get("matched_schema_field") and m["matched_schema_field"] not in mapped]
            job["docs"] = results
            report(job, "Done", 1)
            job["status"] = "done"
    except Exception as e:  # surface model/Ollama problems on the portal instead of hanging
        job["status"] = "error"
        job["message"] = str(getattr(e, "detail", None) or e)


@app.post("/map")
async def map_fields(files: list[UploadFile] = File(...)):
    if not files or len(files) > MAX_FILES:
        raise HTTPException(400, f"Upload between 1 and {MAX_FILES} files.")
    model = DEFAULT_MODEL
    if model not in (await models())["models"]:
        raise HTTPException(503, f"Model {model} is not installed in Ollama.")
    docs = []
    for f in files:
        data = await f.read()
        if len(data) > MAX_UPLOAD:
            raise HTTPException(413, f"{f.filename}: file too large (10 MB max).")
        name = (f.filename or "").lower()
        if name.endswith(".pdf"):
            doc = await asyncio.to_thread(read_pdf, data)
        elif name.endswith(".docx"):
            text, method = docx_text(data)
            doc = {"text": text, "method": method, "items": None}
        else:
            raise HTTPException(415, f"{f.filename}: upload .pdf or .docx files only.")
        if not doc["text"].strip():
            raise HTTPException(422, f"{f.filename}: no text could be extracted.")
        docs.append({"filename": f.filename, **doc})

    jid = secrets.token_urlsafe(12)
    job = {"status": "running", "phase": "Starting", "pct": 0, "total": len(docs), "docs": [], "identities": [], "warnings": []}
    JOBS[jid] = job
    for old in list(JOBS)[:-20]:  # keep only the newest 20 jobs
        JOBS.pop(old, None)
    task = asyncio.create_task(run_job(job, docs, model))
    _tasks.add(task)  # hold a reference so the task is not garbage-collected mid-run
    task.add_done_callback(_tasks.discard)
    return {"job_id": jid}


async def run_template_job(job, data, model):
    try:
        waiting(job)
        async with model_lock:
            job["queued"] = False

            def progress(msg, frac=None):
                report(job, msg, frac)

            ask = lambda make, fmt="json": _ask(model, make, fmt=fmt)
            fields, mapping, notes, matches, plan = await template.map_template(data, ask, ocr_boxes, FIELDS, progress=progress)
        job["fields"] = [{k: f[k] for k in ("id", "name", "kind", "label", "states", "page")} for f in fields]
        job["_fields"], job["_plan"] = fields, plan
        job["matches"] = {str(i): {"prop": p, "option": o} for i, (p, o) in matches.items()}
        job["fieldMapping"], job["notes"] = mapping, notes
        report(job, "Done", 1)
        job["status"] = "done"
    except HTTPException as e:
        job["status"], job["message"] = "error", e.detail
    except Exception as e:  # surface the failure on the page instead of hanging the poll loop
        job["status"], job["message"] = "error", f"Unexpected error: {type(e).__name__}: {e}"


@app.post("/template")
async def build_template(file: UploadFile = File(...)):
    """Blank fillable PDF -> a document `fieldMapping` keyed by the PDF's field names."""
    data = await file.read()
    if len(data) > MAX_UPLOAD:
        raise HTTPException(413, "File too large (10 MB max).")
    if not (file.filename or "").lower().endswith(".pdf"):
        raise HTTPException(415, "Upload a fillable .pdf template.")
    model = DEFAULT_MODEL
    if model not in (await models())["models"]:
        raise HTTPException(503, f"Model {model} is not installed in Ollama.")
    try:
        probe = await asyncio.to_thread(template.read_template, data, ocr_boxes)
    except Exception:
        raise HTTPException(422, "Could not read this PDF.")
    if not probe:
        raise HTTPException(422, "This PDF has no fillable form fields, so there are no field names to map.")
    jid = secrets.token_urlsafe(12)
    job = {"status": "running", "phase": "Starting", "pct": 0, "kind": "template", "filename": file.filename}
    JOBS[jid] = job
    for old in list(JOBS)[:-20]:
        JOBS.pop(old, None)
    task = asyncio.create_task(run_template_job(job, data, model))
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
    return {"job_id": jid}


@app.post("/template/{jid}/assemble")
async def assemble_template(jid: str, body: dict):
    """Rebuild the fieldMapping after the user edits which property a PDF field uses."""
    job = JOBS.get(jid)
    if job is None or "_fields" not in job:
        raise HTTPException(404, "Unknown template job.")
    matches = {}
    for k, v in (body.get("matches") or {}).items():
        if isinstance(v, dict) and str(v.get("prop", "")).strip():
            matches[int(k)] = (str(v["prop"]).strip(), str(v.get("option") or ""))
    schema = template.load_schema(FIELDS)
    mapping, notes = template.build_field_mapping(job["_fields"], matches, schema, job["_plan"])
    return {"fieldMapping": mapping, "notes": notes}


async def call_extractor(model, template_, instructions, text=None, images=None):
    """NuExtract-style extraction: the template and instructions go in their own message roles, the document
    (text, or page images) in the user message. Returns parsed JSON or None."""
    user = {"role": "user", "content": text or ""}
    if images:
        user["images"] = images
    body = {"model": model, "stream": False, "think": False, "keep_alive": "30m",
            "options": {"temperature": 0, "num_ctx": 32768, "num_predict": 8000},
            "messages": [{"role": "template", "content": json.dumps(template_, indent=1)},
                         {"role": "instructions", "content": instructions}, user]}
    async with httpx.AsyncClient(timeout=httpx.Timeout(1800.0)) as client:
        try:
            r = await client.post(f"{OLLAMA}/api/chat", json=body)
        except httpx.ConnectError:
            raise HTTPException(503, "Cannot reach Ollama. Run `ollama serve`.")
    if r.status_code != 200:
        raise HTTPException(502, f"Ollama error: {r.text[:300]}")
    return parse_json(r.json()["message"]["content"])


async def run_pricelist_job(job, text, images, page_texts, model):
    try:
        waiting(job)
        async with model_lock:
            job["queued"] = False

            async def extract(template_, instructions, text=None, images=None):
                return await call_extractor(model, template_, instructions, text=text, images=images)

            rows, notes = await pricelist.read_price_list(extract, text=text, images=images, page_texts=page_texts,
                                                          progress=lambda m, frac=None: report(job, m, frac),
                                                          pages_total=len(page_texts) if page_texts else None)
        report(job, "Done", 1)
        job["rows"], job["notes"], job["status"] = rows, notes, "done"
    except HTTPException as e:
        job["status"], job["message"] = "error", e.detail
    except Exception as e:  # surface the failure on the page instead of hanging the poll loop
        job["status"], job["message"] = "error", f"Unexpected error: {type(e).__name__}: {e}"


@app.post("/pricelist")
async def read_pricelist(file: UploadFile = File(...)):
    """A funeral home's General Price List (PDF or Word) -> rows matched to standard items, for review.
    PDF pages go to the document model as images; the PDF's own text (if any) is used to check its answers."""
    data = await file.read()
    if len(data) > MAX_UPLOAD:
        raise HTTPException(413, "File too large (10 MB max).")
    name = (file.filename or "").lower()
    model = pricelist.MODEL
    if model not in (await models())["models"]:
        raise HTTPException(503, f"Model {model} is not installed in Ollama. Run `ollama pull {model}`.")
    images = page_texts = None
    if name.endswith(".pdf"):
        try:
            images = await asyncio.to_thread(pricelist.pdf_page_images, data)
            page_texts = await asyncio.to_thread(pricelist.pdf_page_texts, data)
            text = "\n\n".join(page_texts)
        except Exception:
            raise HTTPException(422, "Could not read this PDF.")
        if not images:
            raise HTTPException(422, "This PDF has no pages.")
    elif name.endswith(".docx"):
        text = docx_text(data, keep_repeats=True)[0]
        if not text.strip():
            raise HTTPException(422, "No text could be read from this file.")
    else:
        raise HTTPException(415, "Upload the price list as a .pdf or .docx file.")
    jid = secrets.token_urlsafe(12)
    job = {"status": "running", "phase": "Starting", "pct": 0, "kind": "pricelist", "filename": file.filename}
    JOBS[jid] = job
    for old in list(JOBS)[:-20]:
        JOBS.pop(old, None)
    task = asyncio.create_task(run_pricelist_job(job, text, images, page_texts, model))
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
    return {"job_id": jid}


@app.get("/pricelist/standard")
async def pricelist_standard():
    return pricelist.standard_list()


@app.post("/pricelist/csv")
async def pricelist_csv(body: dict):
    """Rows as edited on the page -> CSV."""
    rows = [r for r in (body.get("rows") or []) if isinstance(r, dict)]
    return Response(pricelist.to_csv(rows), media_type="text/csv")


@app.get("/jobs/{jid}")
async def job_status(jid: str):
    job = JOBS.get(jid)
    if job is None:
        raise HTTPException(404, "Unknown job.")
    return {k: v for k, v in job.items() if not k.startswith("_")}


@app.post("/preview-docx")
async def preview_docx(file: UploadFile = File(...)):
    import mammoth

    html = mammoth.convert_to_html(io.BytesIO(await file.read())).value
    return {"html": html}


@app.get("/")
async def index():
    return FileResponse(HERE / "static" / "index.html")
