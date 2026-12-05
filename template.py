"""Build an Afterword document `fieldMapping` from a blank fillable PDF template.

Output is keyed by the PDF's own field names; each value is a config object (type, value, format, valueMapper...)
that tells the document engine where to get the data, e.g. "18A INFORMANTS FIRST NAME" -> value "vital.main_nameFirst".
The model makes every decision about what a box means: which Afterword property (and option) fills it, who signs
each signature box, which date boxes are the signing date, whether a row of small boxes holds one split value,
whether the form is a state vital record, and which PDF option stands for each Afterword option. Code only measures
where boxes sit on the page, checks the model's answers against the property list and the PDF's own option values,
and writes each config object in Afterword's fixed format (types, option mappers, yes/no functions, signatures,
auto-stamped dates). No regular expressions.
"""
import asyncio
import difflib
import io
import json
import math
from pathlib import Path

import pdfplumber
import pypdf
import pypdfium2

from formread import PUSH, RADIO, Page

HERE = Path(__file__).parent
BASE_ALIGN = "Left-justified"


# ---------- reading the template ----------
def _qualified(a):
    parts = []
    obj = a
    while obj is not None:
        obj = obj.get_object() if hasattr(obj, "get_object") else obj
        if "/T" in obj:
            parts.append(str(obj["/T"]))
        obj = obj.get("/Parent")
    return ".".join(reversed(parts))


def _inh(a, key):
    obj = a
    while obj is not None:
        obj = obj.get_object() if hasattr(obj, "get_object") else obj
        if key in obj:
            return obj[key]
        obj = obj.get("/Parent")
    return None


def text_above(page, box):
    """The caption printed just above a box ('4. DATE OF DEATH'). Generic boxes ('Text7') often sit right of a
    neighbouring option's text, so the caption above is the better clue; the model weighs both."""
    x0, y0, x1, y1 = box
    best = None
    for sx0, sy0, sx1, sy1, text in page.segments:
        text = text.strip()
        dy = sy0 - y1
        if len(text) >= 4 and -2 <= dy <= 30 and sx0 < x1 + 4 and sx1 > x0 - 4 and (best is None or dy < best[0]):
            best = (dy, text[:70])
    return best[1] if best else ""


def form_heading(data: bytes, chars=400):
    """The first words printed on page 1 (the form's title), for the model to tell what kind of form it is."""
    with pdfplumber.open(io.BytesIO(data)) as pdf:
        text = (pdf.pages[0].extract_text() or "") if pdf.pages else ""
    return " ".join(text.split())[:chars]


def nearby_text(page, box, label, n=3):
    """The few closest printed captions around a field (above, left, right, below): blank templates often use
    generic field names like 'Text7', so what is printed around the box is the only clue."""
    x0, y0, x1, y1 = box
    scored = []
    for sx0, sy0, sx1, sy1, text in page.segments:
        text = text.strip()
        if len(text) < 3 or text == label:
            continue
        dx = max(sx0 - x1, x0 - sx1, 0)
        dy = max(sy0 - y1, y0 - sy1, 0)
        above, below = sy0 >= y1 - 2, sy1 <= y0 + 2
        if dx > (130 if sx1 <= x0 + 2 else 40) and not (above or below):
            continue
        if (above and dy > 26) or (below and dy > 16) or (not above and not below and dx > 130):
            continue
        if (above or below) and not (sx0 < x1 + 10 and sx1 > x0 - 10):
            continue
        scored.append((dx + dy * (1.0 if above else 1.6), text[:45]))
    out = []
    for _, t in sorted(scored):
        if t not in out:
            out.append(t)
    return out[:n]


def read_template(data: bytes, ocr=None):
    """Every fillable field of the PDF, one entry per field name, in reading order."""
    reader = pypdf.PdfReader(io.BytesIO(data))
    plumber = pdfplumber.open(io.BytesIO(data))
    pdfium = pypdfium2.PdfDocument(data)
    pages = {}
    found = {}
    for pno, page in enumerate(reader.pages):
        for ref in page.get("/Annots", []) or []:
            a = ref.get_object()
            if a.get("/Subtype") != "/Widget":
                continue
            ft = _inh(a, "/FT")
            flags = int(_inh(a, "/Ff") or 0)
            if ft not in ("/Tx", "/Btn", "/Ch", "/Sig") or (ft == "/Btn" and flags & PUSH):
                continue
            name = _qualified(a)
            if not name:
                continue
            r = [float(x) for x in a["/Rect"]]
            rect = [min(r[0], r[2]), min(r[1], r[3]), max(r[0], r[2]), max(r[1], r[3])]
            f = found.setdefault(name, {"name": name, "ft": str(ft), "radio": bool(flags & RADIO), "page": pno,
                                        "rects": [], "states": []})
            f["rects"].append(rect)
            if ft == "/Btn":
                for k in ((a.get("/AP") or {}).get("/N") or {}):
                    if str(k) != "/Off":
                        f["states"].append(str(k).lstrip("/"))
                        f.setdefault("opts", []).append({"state": str(k).lstrip("/"), "rect": rect})
    out = []
    for f in found.values():
        if f["page"] not in pages:
            pages[f["page"]] = Page(plumber.pages[f["page"]], pdfium[f["page"]], ocr)
        rect = sorted(f["rects"], key=lambda r: (-r[3], r[0]))[0]
        f["rect"] = rect
        box = [min(r[0] for r in f["rects"]), min(r[1] for r in f["rects"]), max(r[2] for r in f["rects"]), max(r[3] for r in f["rects"])]
        f["label"] = pages[f["page"]].label_for(rect, ocr) if f["ft"] != "/Sig" else ""
        # The captions printed around the box (above, left, right, below): a numbered caption above ("4. DATE OF
        # DEATH"), or the words that say whose signature a box is. The model weighs them with the label.
        f["near"] = nearby_text(pages[f["page"]], box, f["label"], n=4)
        f["above"] = text_above(pages[f["page"]], box) if f["ft"] != "/Sig" else ""
        for o in f.get("opts", []):  # the text printed beside each button can disagree with its export value
            o["label"] = pages[f["page"]].text_right_of(o.pop("rect"))
        seen = []
        for s in f["states"]:
            if s not in seen:
                seen.append(s)
        f["states"] = seen
        if f["ft"] == "/Btn":
            f["kind"] = "radio" if (len(seen) > 1 or f["radio"]) and len(seen) > 1 else "checkbox"
        else:
            f["kind"] = {"/Sig": "signature", "/Ch": "choice"}.get(f["ft"], "text")
        del f["rects"]
        out.append(f)
    out.sort(key=lambda f: (f["page"], -f["rect"][3], f["rect"][0]))
    for n, f in enumerate(out, 1):
        f["id"] = n
    return out




# ---------- the Afterword property list ----------
PREFIX_SECTION = {
    "main": "Main contact (informant / next of kin)", "spouse": "Spouse", "pickup": "Place of death / pickup",
    "birth": "Place of birth", "crematory": "Crematory", "cemetery": "Cemetery", "fathers": "Father", "mothers": "Mother",
    "military": "Military", "addl": "Additional family member", "dressing": "Dressing / cremation instructions",
    "certifying": "Certifier", "service": "Services",
}

# Values that are not vital.* properties but that real templates use. The model may pick these by name.
SOURCES = [
    {"name": "venue.name", "type": "text", "label": "Funeral home / firm name (the business handling the case)",
     "section": "Funeral home", "value": "venue.name"},
    {"name": "cart.urns", "type": "text", "label": "Description / names of the urn or container selected (from the order)",
     "section": "Order", "value": "fn:aggregateNamesFromCartProductTypes|urns"},
]


def _section(name):
    pre = name.split("_")[0] if "_" in name else next((p for p in ("fathers", "mothers", "military") if name.startswith(p)), "")
    return PREFIX_SECTION.get(pre, "Decedent / case")


def load_schema(base, with_extras=True):
    """The Afterword property list.

    Afterword's own vital-field-aliases.schema.json (611 properties, descriptions, boolean/date types) is the backbone.
    'Vital json example.docx' (schema/fields.json) adds sections and dropdown options; schema/extras.json adds the
    properties and options seen in real templates that neither file has. SOURCES adds non-vital values (venue, cart).
    """
    by = {}
    alias = HERE / "schema" / "vital-field-aliases.schema.json"
    if alias.exists():
        for name, v in json.loads(alias.read_text())["properties"].items():
            t = v.get("extend:type") or ("boolean" if "boolean" in (v.get("type") or []) else "text")
            desc = v.get("description", "")
            by[name] = {"name": name, "type": t, "label": ", ".join(desc.split(", ")[:2]), "aliases": desc,
                        "section": _section(name)}
    by = {k: v for k, v in by.items() if "deprecated" not in v["aliases"].lower()}
    for f in base:  # richer labels, sections and option lists where we have them
        cur = by.setdefault(f["name"], {"name": f["name"], "aliases": ""})
        cur["pref"] = True
        keep_type = cur.get("type") in ("boolean", "date")
        cur.update({k: v for k, v in f.items() if k not in ("label_derived",)})
        if keep_type and f.get("type") in ("text", None):
            cur["type"] = by[f["name"]]["type"]
    if with_extras:
        extra = json.loads((HERE / "schema" / "extras.json").read_text())
        for f in extra["add"]:
            cur = by.setdefault(f["name"], dict(f))
            for k, v in f.items():  # York's list has the name but not the dropdown options: keep ours
                if k == "choices" or not cur.get(k):
                    cur[k] = v
            cur["pref"] = True
        for name, patch in extra["patch"].items():
            if name in by:
                by[name].update(patch)
    for s in SOURCES:
        by[s["name"]] = dict(s, pref=True)
    for name in PREFERRED:
        if name in by:
            by[name]["pref"] = True
    return list(by.values())


# Properties the real templates use even though 'Vital json example.docx' lacks them.
PREFERRED = ["fullName", "arrangingDirector", "main_fullName", "main_fullAddress", "main_addressStreetCombined",
             "addressFull", "hasAnyImplants", "implantedDevicesDescription", "dressing_cremationInstructions",
             "timeOfDeathAmPm", "caseNumber"]


def canonical(prop, props):
    """Afterword's list has duplicates (informant_nameFirst vs main_nameFirst); templates use the main_* ones."""
    if prop.startswith("informant_") and "main_" + prop[len("informant_"):] in props:
        return "main_" + prop[len("informant_"):]
    return prop


def value_of(prop, schema_by):
    s = schema_by.get(prop) or {}
    return s.get("value") or f"vital.{prop}"


# ---------- choosing which properties to show the model ----------
STOP = {"the", "of", "and", "or", "for", "to", "a", "an", "in", "on", "by", "if", "is", "at", "as", "with", "this", "that",
        "information", "their", "they", "be", "are", "any", "all", "no", "yes", "text", "field", "group", "check", "box",
        "one", "please", "i", "we", "my", "our", "your"}
SYN = {"dob": ["birth", "date"], "dod": ["death", "date"], "ssn": ["social", "security"], "telephone": ["phone"],
       "tel": ["phone"], "cell": ["phone"], "gender": ["sex"], "deceased": ["decedent"], "husband": ["spouse"],
       "wife": ["spouse"], "informant": ["main"], "authorizing": ["main", "nok"], "relationship": ["relationship"],
       "postal": ["zip"], "residence": ["address"], "street": ["address"], "funeral": ["venue", "firm"],
       "director": ["arranging", "director"], "urn": ["urn", "container"], "container": ["urn"], "implant": ["implant", "device"],
       "pacemaker": ["implant", "device"], "acemaker": ["implant", "device"], "devices": ["implant", "device"]}


def words(s):
    """Words of s, lower case: split at anything not a letter or digit, and inside camelCase (main_nameFirst ->
    main, name, first)."""
    out, cur, prev = [], "", ""
    for ch in s or "":
        if not ch.isalnum():
            if cur:
                out.append(cur)
            cur = ""
        else:
            if cur and ch.isupper() and (prev.islower() or prev.isdigit()):
                out.append(cur)
                cur = ""
            cur += ch
        prev = ch
    if cur:
        out.append(cur)
    return [w.lower() for w in out]


def toks(s):
    out = set()
    for w in words(s):
        if len(w) < 2 or w in STOP or w.isdigit():
            continue
        w = w[:-1] if len(w) > 4 and w.endswith("s") else w
        out.add(w)
        out.update(SYN.get(w, []))
    return out


CORE = ["fullName", "nameFirst", "nameMiddle", "nameLast", "dateOfDeath", "birthDate", "caseNumber", "arrangingDirector",
        "main_fullName", "main_nameFirst", "main_nameLast", "main_relationship", "main_addressStreetCombined",
        "main_fullAddress", "main_addressCity", "main_addressState", "main_addressZip", "main_cellPhone", "main_email",
        "addressFull", "venue.name", "cart.urns"]


class Shortlist:
    """Pick, for a batch of PDF fields, the properties worth showing the model (all 600+ do not fit its context).
    This only narrows the list by shared words; the model decides the match."""

    def __init__(self, schema):
        self.schema = schema
        self.tok = {s["name"]: toks(f"{s['name']} {s.get('label', '')} {s.get('aliases', '')} {' '.join(s.get('choices') or [])}")
                    for s in schema}
        df = {}
        for t in self.tok.values():
            for w in t:
                df[w] = df.get(w, 0) + 1
        n = len(schema)
        self.idf = {w: math.log(n / c) for w, c in df.items()}

    def score(self, f, prop):
        ft = toks(f"{f['name']} {f.get('label', '')} {' '.join(f.get('near', [])[:2])}")
        return sum(self.idf.get(w, 0) for w in ft & self.tok.get(prop, set()))

    def pick(self, fields, per_field=8, cap=160):
        chosen = [c for c in CORE if c in self.tok]
        for f in fields:
            ranked = sorted(self.tok, key=lambda p: -self.score(f, p))[:per_field]
            chosen += [p for p in ranked if self.score(f, p) > 0]
        seen, out = set(), []
        for p in chosen:
            if p not in seen:
                seen.add(p)
                out.append(p)
        by = {s["name"]: s for s in self.schema}
        return [by[p] for p in out[:cap]]


# ---------- where boxes sit (geometry only) ----------
def side_by_side(fields):
    """field id -> (part, [ids of the run, left to right]) for 2-3 small text boxes abutting on one line: one value
    can be split over them (SSN ___-__-____, phone (___) ___-____, date __/__/____). Whether it is, the model says."""
    text = [f for f in fields if f["kind"] == "text"]
    out = {}
    for f in sorted(text, key=lambda f: (f["page"], f["rect"][0])):
        if f["id"] in out:
            continue
        run, cur = [f], f
        while len(run) < 4:
            cy, h = (cur["rect"][1] + cur["rect"][3]) / 2, cur["rect"][3] - cur["rect"][1]
            nxt = [g for g in text if g["page"] == cur["page"] and g["id"] not in out and g not in run
                   and abs((g["rect"][1] + g["rect"][3]) / 2 - cy) < 4 and abs((g["rect"][3] - g["rect"][1]) - h) < 6
                   and 0 <= g["rect"][0] - cur["rect"][2] <= 15]
            if not nxt:
                break
            cur = min(nxt, key=lambda g: g["rect"][0])
            run.append(cur)
        if not 2 <= len(run) <= 3 or any(g["rect"][2] - g["rect"][0] > 70 for g in run[:-1]):
            continue
        for k, g in enumerate(run, 1):
            out[g["id"]] = (k, [x["id"] for x in run])
    return out


def order_signers(fields, sig_roles):
    """Family signature boxes in reading order become nok, nok2, nok3..."""
    fam = sorted((f for f in fields if sig_roles.get(f["id"], {}).get("type") == "signature"
                  and sig_roles[f["id"]].get("role") == "nok"), key=lambda s: (s["page"], -s["rect"][3], s["rect"][0]))
    for n, s in enumerate(fam, 1):
        sig_roles[s["id"]].update(role="nok" if n == 1 else f"nok{n}", signer=n)
    return sig_roles


def signer_blocks(fields, sig_roles):
    """Field id -> signer number (1, 2, 3...) for fields printed under/beside a family signer's signature."""
    signers = [f for f in fields if sig_roles.get(f["id"], {}).get("signer")]
    if len(signers) < 2:
        return {}
    out = {}
    for f in fields:
        if f["kind"] == "signature":
            continue
        best = None
        for s in signers:
            if s["page"] != f["page"]:
                continue
            d = s["rect"][3] - f["rect"][3]  # how far below the signature's top the field starts
            if d < -6 or d > 150:
                continue
            gap = max(f["rect"][0] - s["rect"][2], s["rect"][0] - f["rect"][2], 0)
            sc = d + gap
            if best is None or sc < best[0]:
                best = (sc, sig_roles[s["id"]]["signer"])
        if best:
            out[f["id"]] = best[1]
    return out


def nearest_signature(f, fields, sig_roles):
    """The signature box a signing-date box belongs to: the closest signed box on its page (else any page)."""
    signed = [s for s in fields if s["kind"] == "signature" and sig_roles.get(s["id"], {}).get("type")]

    def dist(s):
        dy = abs((s["rect"][1] + s["rect"][3]) / 2 - (f["rect"][1] + f["rect"][3]) / 2)
        dx = f["rect"][0] - s["rect"][2]
        return (s["page"] != f["page"], abs(s["page"] - f["page"]), dy + abs(dx) / 4)

    return min(signed, key=dist)["name"] if signed else None


# ---------- the model's jobs ----------
SIGNED_DATE = "signedDate"  # not an Afterword property: the model's answer for "the date this form is signed"
# The properties a family signer's block (printed name, address... under the signature) can hold.
BLOCK_CHOICES = ["main_fullName", "main_addressStreetCombined", "main_fullAddress", "main_addressCity", "main_addressState",
                 "main_addressZip", "main_relationship", "main_cellPhone", "main_email", SIGNED_DATE]


def schema_block(fields):
    def line(f):
        opts = f" | options: {' / '.join(f['choices'][:30])}" if f.get("choices") else ""
        star = "*" if f.get("pref") else ""
        return f"{star}{f['name']} | {f['type']} | {f['label']} | {f['section']}{opts}"

    return "\n".join(line(f) for f in fields)


def overview_prompt(fields, strict=False, heading=""):
    """One call about the form as a whole: is it a state vital record, and who signs each signature box."""
    sigs = [f for f in fields if f["kind"] == "signature"]
    sample = [f"{f['name'][:60]} | {(f['label'] or '-')[:50]}" for f in fields if f["kind"] != "signature"][:40]
    def size(f):
        w = round(f["rect"][2] - f["rect"][0])
        return f"small box, {w} pt wide" if w < 60 else f"signature line, {w} pt wide"

    sig_lines = [f"{f['id']} | {f['name'][:60]} | {size(f)} | page {f['page'] + 1} | "
                 f"around: {' / '.join(f.get('near') or []) or '-'}" for f in sigs]
    p = f"""A funeral home's blank fillable PDF form.

TEXT AT THE TOP OF PAGE 1:
{heading or '(none)'}

SOME OF ITS FIELDS (PDF field name | printed label):
{chr(10).join(sample)}

SIGNATURE BOXES (id | PDF field name | size | page | text printed around the box):
{chr(10).join(sig_lines) or '(none)'}

TASK 1: Is this a state vital record: a death certificate, fetal death report or other government registration
form, usually with numbered items ("1A. DECEDENT'S LEGAL NAME", "18A INFORMANT'S NAME") that the funeral home
and a certifying physician complete? A funeral home's own authorization, release or arrangement form is not.
true or false.

TASK 2: Say who signs each signature box:
- "family": the person authorizing, informant, next of kin, purchaser, applicant, agent, legal representative, the
  undersigned or "I/We" (when several family members sign, each has a box: all are "family")
- "initials": a box for the family's initials: the text around it says "initial" or "initials", or the box is
  small (under about 60 pt wide). An initials box is never "family", even when the text around it is about the family
- "staff": funeral home representative or director, embalmer, witness, certifier, licensee, employee
- "notary": a notary public's signature or seal
On a state vital record only the informant signs for the family; every other signature there (certifier,
physician, medical examiner, funeral director, registrar) is "staff".
If nothing printed says whose a box is and no other box on the form is the family's, it is "family": forms like
this one are signed by the family.
For each box first copy the words that tell whose it is as the clue, say whether it is for initials (a small box,
or "initial" printed beside it), then answer. A box for initials is always "initials".

Reply with JSON: {{"state_vital_record": true or false,
 "signers": {{"<id>": {{"clue": "<words>", "for_initials": true or false, "signer": "initials" | "family" | "staff" | "notary"}}, ...}}}}
"""
    if strict:
        p += "\n\nIMPORTANT: your previous reply was not valid JSON. Return valid JSON only, nothing else."
    return p


def read_overview(fields, result):
    """The overview answer -> (state form?, signature roles). A box the model left out is noted, not guessed."""
    result = result if isinstance(result, dict) else {}
    answers = result.get("signers") if isinstance(result.get("signers"), dict) else {}
    roles = {}
    for f in fields:
        if f["kind"] != "signature":
            continue
        who = answers.get(str(f["id"])) or answers.get(f["name"]) or ""
        if isinstance(who, dict):
            who = "initials" if who.get("for_initials") is True else who.get("signer") or ""
        who = str(who).strip().lower()
        if who == "family":
            roles[f["id"]] = {"type": "signature", "role": "nok"}
        elif who == "initials":
            roles[f["id"]] = {"type": "initials", "role": "nok"}
        elif who == "staff":
            roles[f["id"]] = {"type": "signature", "role": "director"}
        elif who == "notary":
            roles[f["id"]] = {"type": "", "role": "", "why": "notary"}
        else:
            roles[f["id"]] = {"type": "", "role": "", "why": "unknown"}
    return result.get("state_vital_record") is True, order_signers(fields, roles)


def build_prompt(fields, schema, strict=False, state=False, retry=False, runs=None, blocks=None, by_id=None):
    runs, blocks, by_id = runs or {}, blocks or {}, by_id or {}
    lines = []
    for f in fields:
        st = f" | states: {' / '.join(f['states'])}" if f["kind"] == "radio" else ""
        if f["kind"] == "checkbox" and f["states"]:
            st = f" | ticked value: {f['states'][0]}"
        around = f" | printed above: {f['above']}" if f.get("above") and f["above"] != f.get("label") else ""
        around += f" | around: {' / '.join(x for x in f['near'] if x != f.get('above'))}" if f.get("near") else ""
        extra = ""
        if f["id"] in runs:
            k, run = runs[f["id"]]
            extra += f" | box {k} of {len(run)} side by side: {', '.join(by_id[i]['name'][:30] for i in run if i in by_id)}"
        if f["id"] in blocks:
            extra += f" | under family signature {blocks[f['id']]}"
        lines.append(f"{f['kind']} | {f['name'][:70]} | label: {(f['label'] or '-')[:60]}{around}{st}{extra}")
    p = f"""AFTERWORD PROPERTIES (name | type | label | who/what it is about [| options]):
{schema_block(schema)}
{SIGNED_DATE} | date | The date this form is signed: a date box on or beside a signature line | Signing

PDF FORM FIELDS (kind | PDF field name | printed label | caption printed above | other text around | options | position):
{chr(10).join(lines)}

The printed label is the nearest text to the box. The caption printed above is the text right above it: on forms
with numbered items it is the box's own caption ("3. U.S. SOCIAL SECURITY NUMBER") and the label beside the box may
be a neighbouring option ("Unknown", "Female"); on forms with "Label: ____" rows it is the row above's label.
Use whichever one describes this box.

TASK: This is a blank form a funeral home uses. For each PDF field decide which ONE Afterword property fills it,
or null when none does. Most forms have many fields with NO property: staff notes, lab/kit/shipping/tracking details,
"collected by", "released by", witness and notary boxes, free-text notes, office-use boxes. Those are null.
Only pick a property whose meaning is the same as the field's, about the same person:
- the decedent: fullName (full legal name in one box), nameFirst/nameLast (split boxes), dateOfDeath, birthDate...
- the person signing / authorizing / informant / next of kin: main_* properties (main_fullName, main_relationship...)
- the funeral home's representative or director's printed name: arrangingDirector; the funeral home's name: venue.name
- a box for a person's whole name (Name of Deceased, Father's Name, Spouse) takes that person's full-name property
  (fullName, main_fullName, fathers_fullName...), not a first or last name part.
- boxes "under family signature N" belong to that signer: their printed name, address, city, state, zip,
  relationship, phone and email take the main_* properties (the app routes them to the right signer):
  {', '.join(BLOCK_CHOICES)}. Other boxes near a signature (the funeral director's name) keep their own property.
  An address box with separate city/state/zip boxes is main_addressStreetCombined; one with none is main_fullAddress.
- boxes side by side that hold ONE value printed in parts (SSN ___-__-____, phone (___) ___-____, date
  __/__/____): give every part the same property. Boxes side by side that hold different things get their own.
- a date box on or beside a signature line, filled in when that person signs: {SIGNED_DATE}.
- a checkbox that stands for one option of a property (Race: White, Disposition: Cremation) takes that property
  (which option it ticks is asked next).
A field you are unsure about: null.
Properties marked * are the ones Afterword's templates normally use: when two properties mean the same, pick the * one.

Reply with JSON listing every PDF field name exactly as given:
{{"matches": {{"<PDF field name>": "<property>" or null, ...}}}}
"""
    if state:
        p += ("\nThis is a state vital record (death certificate): the decedent's details, age units (Years, Months, Days, "
              "Hours, Minutes are separate properties), parents, spouse and informant all have properties. Boxes for the "
              "death facility, place of disposition, funeral director/home, certifier and license numbers are filled by "
              "staff: null.")
    if retry:
        p += ("\n\nThese fields were left unmatched on a first read. Look again: a field about the decedent's occupation, "
              "industry, maiden name, age, birth place, residence, or a family member usually has a matching property.")
    if strict:
        p += "\n\nIMPORTANT: your previous reply was not valid JSON. Return valid JSON only, nothing else."
    return p


def option_prompt(asks, strict=False):
    """Radio groups mapped to a property with options: which PDF option stands for each Afterword option."""
    blocks = []
    for f, prop, choices in asks:
        pdf = "; ".join(f"stored \"{o['state']}\"" + (f" printed \"{o['label']}\"" if o.get("label") else "")
                        for o in f.get("opts", [])) or "; ".join(f"stored \"{s}\"" for s in f["states"])
        blocks.append(f"- {f['name']} (property {prop})\n  Afterword options: {' / '.join(choices)}\n  PDF options: {pdf}")
    p = f"""Radio-button groups on a funeral home's PDF form, each filled from an Afterword property.
{chr(10).join(blocks)}

TASK: For each group, map every Afterword option to the stored value of the PDF option a person would tick for it
(go by the printed wording when there is one), or null when the PDF has no such option.

Reply with JSON: {{"options": {{"<PDF field name>": {{"<Afterword option>": "<stored value>" or null, ...}}, ...}}}}
"""
    if strict:
        p += "\n\nIMPORTANT: your previous reply was not valid JSON. Return valid JSON only, nothing else."
    return p


def answers_schema(key, per_name):
    """JSON schema for {key: {<PDF field name>: one of the allowed answers}}: Ollama holds the reply to it, so the
    model can only answer with what was offered."""
    return {"type": "object", "required": [key], "properties": {key: {
        "type": "object", "required": list(per_name), "additionalProperties": False,
        "properties": {name: {"enum": list(allowed)} for name, allowed in per_name.items()}}}}


def match_schema(chunk, props_, blocks):
    """Each field's answer: a listed property, signedDate or null."""
    every = [p["name"] for p in props_] + [SIGNED_DATE]
    return answers_schema("matches", {f["name"]: every + [None] for f in chunk})


def block_prompt(fields_, blocks, strict=False):
    """Boxes under a family signer's signature: which signer detail each holds."""
    lines = [f"- {f['name'][:60]} | label: {(f['label'] or '-')[:50]} | above: {f.get('above') or '-'} | "
             f"under family signature {blocks[f['id']]}" for f in fields_]
    p = f"""Boxes printed under the family's signatures on a funeral home's form (a signer block: printed name,
address, city, state, zip, relationship, phone, email, date).
{chr(10).join(lines)}

TASK: Say what each box holds:
- main_fullName: the signer's printed name
- main_addressStreetCombined: the street address, when the block has separate city/state/zip boxes
- main_fullAddress: the whole address in one box, when the block has no city/state/zip boxes
- main_addressCity, main_addressState, main_addressZip, main_relationship (to the decedent), main_cellPhone, main_email
- {SIGNED_DATE}: the date the signer signs
- other: something that is not the signer's own detail (the funeral director's name, a witness, a notary)
The label is the nearest text; "above" is the text right above the box (often the row above's label).

Reply with JSON: {{"holds": {{"<PDF field name>": "<one of the above>", ...}}}}
"""
    if strict:
        p += "\n\nIMPORTANT: your previous reply was not valid JSON. Return valid JSON only, nothing else."
    return p


def checkbox_prompt(asks, strict=False):
    """Checkboxes mapped to a property with options: which option ticks each."""
    lines = [f"- {f['name']} | label: {(f['label'] or '-')[:60]} | around: {' / '.join(f.get('near') or []) or '-'}\n"
             f"  property {prop}, options: {' / '.join(choices)}" for f, prop, choices in asks]
    p = f"""Checkboxes on a funeral home's PDF form. Each is ticked when an Afterword property has one particular option.
{chr(10).join(lines)}

TASK: For each checkbox give the option it stands for, exactly as listed, or null if none of them.

Reply with JSON: {{"options": {{"<PDF field name>": "<option>" or null, ...}}}}
"""
    if strict:
        p += "\n\nIMPORTANT: your previous reply was not valid JSON. Return valid JSON only, nothing else."
    return p


def staff_prompt(asks, strict=False):
    """State vital records: which mapped boxes staff complete about themselves."""
    lines = [f"- {f['name'][:70]} | label: {(f['label'] or '-')[:60]} | matched to {prop}" for f, prop in asks]
    p = f"""Boxes on a state vital record (death certificate), each matched to an Afterword property.
{chr(10).join(lines)}

TASK: Some boxes are completed by the funeral director, funeral home, certifier, physician, medical examiner or
registrar about themselves or about the disposition they arrange: their name, title, license number, address,
phone or fax, the place and date of disposition, the method of disposition. Those are "staff". Boxes about the
decedent, the decedent's family and the informant are "family". Answer for each box.

Reply with JSON: {{"filled_by": {{"<PDF field name>": "staff" or "family", ...}}}}
"""
    if strict:
        p += "\n\nIMPORTANT: your previous reply was not valid JSON. Return valid JSON only, nothing else."
    return p


def _key(name):
    return " ".join(name.split()).lower()


# ---------- assembling the config objects ----------
def norm(s):
    """Letters and digits only, lower case: 'Never Married' == 'never-married'."""
    return "".join(ch for ch in (s or "").lower() if ch.isalnum())


def same_option(label, state):
    a, b = norm(label), norm(state)
    return a == b or (a.startswith(b) or b.startswith(a)) and abs(len(a) - len(b)) <= 3


def cfg(type_, value="", fmt="", **extra):
    out = {"type": type_, "value": value, "format": fmt, "alignment": BASE_ALIGN, "defaultValue": ""}
    out.update(extra)
    return out


def is_date(prop, props=None):
    """A date property: typed date in the property list, or named like one (birthDate, dateOfDeath)."""
    t = ((props or {}).get(prop) or {}).get("type")
    if t:
        return t == "date"
    p = prop.lower()
    return ("date" in p or p.endswith("birth")) and not prop.endswith("Id")


def if_then(value, test, yes, no):
    """Afterword's current conditional: fn:ifThenV2|vital.x=Value,valueIfTrue,valueIfFalse (TRUTHY for booleans)."""
    return f"fn:ifThenV2|{value}={test},{yes},{no}"


def yes_test(sch):
    choices = sch.get("choices") or []
    if sch.get("type") in ("boolean", "selectBoolean") or not choices:
        return "TRUTHY"
    return next((c for c in choices if norm(c) == "yes"), "TRUTHY")


# vital.main_* -> the attribute of context.nokN that holds the same thing for an additional signer.
NOK_ATTR = {"main_fullName": "name", "main_nameFull": "name", "main_name": "name", "main_addressStreetCombined": "address",
            "main_addressStreet": "address", "main_fullAddress": "fullAddress", "main_addressCity": "city",
            "main_addressState": "state", "main_addressZip": "zip", "main_relationship": "relationship",
            "main_cellPhone": "cellPhone", "main_phone": "cellPhone", "main_email": "email"}
# Roles.nok holds name, email, phone, address, relationship (alias schema, property "nok"); fullAddress is used in
# Afterword's own example 1. City/state/zip are not on it, so those boxes keep vital.main_*.
ROLE_ATTR = {"main_fullName": "name", "main_nameFull": "name", "main_name": "name", "main_addressStreetCombined": "address",
             "main_addressStreet": "address", "main_fullAddress": "fullAddress", "main_relationship": "relationship",
             "main_cellPhone": "phone", "main_phone": "phone", "main_homePhone": "phone", "main_email": "email"}
SSN_PROPS = ("ssn", "main_ssn", "informant_ssn", "nokSsn")


def split_kind(prop, props, n):
    """The kind of value a run of n side-by-side boxes splits, from the property the model gave them; or None."""
    if prop in SSN_PROPS:
        return "ssn" if n == 3 else None
    if "phone" in prop.lower() and "Parts" not in prop:
        return "phone"
    if is_date(prop, props):
        return "date" if n == 3 else None
    return None


def split_value(kind, prop, part, n):
    """(type, value, format) for box `part` (1-based) of an n-box split value."""
    if kind == "ssn":
        return "string", f"fn:ssnParts|{prop},{part}", ""
    if kind == "phone":
        return "string", f"fn:phoneParts|{prop},{part if n == 3 or part == 1 else 2}", ""
    return "date", f"vital.{prop}", ["mm", "dd", "yyyy"][part - 1]


def split_runs(fields, matches, props):
    """field id -> (kind, property, [run ids]) where the model gave 2+ boxes of a side-by-side run one property."""
    out = {}
    for fid, (k, run) in side_by_side(fields).items():
        if k != 1:
            continue
        picked = [canonical(matches[i][0], props) for i in run if matches.get(i, ("", ""))[0]]
        if len(picked) < 2 or len(set(picked)) != 1:
            continue
        kind = split_kind(picked[0], props, len(run))
        if kind:
            for i in run:
                out[i] = (kind, picked[0], run)
    return out


def radio_mapper(f, prop, sch, answer):
    """{Afterword option: PDF stored value} from the model's answer, keeping only real options on both sides."""
    choices = {norm(c): c for c in sch.get("choices", [])}
    states = {norm(s): s for s in f["states"]}
    mapper = {}
    for a, st in (answer.items() if isinstance(answer, dict) else []):
        c, s = choices.get(norm(str(a))), states.get(norm(str(st or "")))
        if c and s:
            mapper[c] = s
    return mapper


def build_field_mapping(fields, matches, schema, plan):
    """matches: {field id: (property, option or '')}; plan: the model's answers about the form as a whole
    (state, sig_roles, radio). Returns (fieldMapping, review notes)."""
    props = {f["name"]: f for f in schema}
    state, sig_roles, radio = plan["state"], plan["sig_roles"], plan.get("radio", {})
    blocks = signer_blocks(fields, sig_roles)
    mapping, notes, blank = {}, [], []
    nok_signs = not state and any(r.get("role") == "nok" and r.get("type") == "signature" for r in sig_roles.values())
    initials = [f for f in fields if sig_roles.get(f["id"], {}).get("type") == "initials"]
    if len(initials) > 1:
        notes.append({"field": initials[0]["name"], "note": f"{len(initials)} initials boxes, all set to the main signer "
                      "(nok). Check which signer each belongs to, or blank the ones not needed."})
    splits = split_runs(fields, matches, props)
    by_id = {f["id"]: f for f in fields}
    for f in fields:
        name, kind = f["name"], f["kind"]
        prop, opt = matches.get(f["id"], ("", ""))
        if f["id"] in splits:
            sk, sp, run = splits[f["id"]]
            part = run.index(f["id"]) + 1
            t, v, fm = split_value(sk, sp, part, len(run))
            mapping[name] = cfg(t, v, fm)
            if part == 1:
                what = {"ssn": "SSN", "phone": "phone number", "date": "date"}[sk]
                boxes = ", ".join(by_id[i]["name"] for i in run)
                msg = f"{what} split over {len(run)} boxes ({boxes}), filled from {sp} part by part."
                if sk == "phone" and len(run) == 2:
                    msg += " The second box needs the last 7 digits; it is set to part 2 only: check how Afterword joins parts 2 and 3."
                if sk == "date":
                    msg += " Formats mm / dd / yyyy are a guess: check with Afterword."
                notes.append({"field": by_id[run[0]]["name"], "note": msg})
            continue
        prop = canonical(prop, props) if prop else prop
        if prop and prop != SIGNED_DATE and prop not in props:
            notes.append({"field": name, "note": f"Model suggested '{prop}', which is not an Afterword property; left unmapped."})
            prop, opt = "", ""
        if kind == "signature":
            r = sig_roles.get(f["id"], {})
            if not r.get("type"):
                mapping[name] = cfg("string")
                why = "Notary signature: not collected in Afterword, left blank." if r.get("why") == "notary" else \
                    "The model did not say who signs this box: left blank. Set its type and role."
                notes.append({"field": name, "note": why})
            else:
                extra = {"removeIf": f"context.{r['role']}.name=NULL"} if r["role"].startswith("nok") and r["role"] != "nok" else {}
                mapping[name] = cfg(r["type"], role=r["role"], **extra)
            continue
        if prop == SIGNED_DATE:
            sig = nearest_signature(f, fields, sig_roles)
            if sig:
                mapping[name] = cfg("autoStamp", triggers={"onSign": {sig: "date.today"}})
            else:
                mapping[name] = cfg("string")
                notes.append({"field": name, "note": "Read as the signing date, but no signature box on the form is "
                              "signed in Afterword: left blank."})
            continue
        if not prop:
            if not state and kind == "radio" and {"yes", "no"} <= {s.lower() for s in f["states"]}:
                mapping[name] = cfg("userChoice", role="nok")  # the family answers this question when signing
            else:
                mapping[name] = cfg("string")  # Afterword fills unmatched boxes by hand; an empty one is easy to spot
                blank.append(name)
            continue
        sch = props.get(prop, {})
        value = value_of(prop, props)
        signer = blocks.get(f["id"], 1)
        if signer > 1 and prop in NOK_ATTR:
            mapping[name] = cfg("string", f"context.nok{signer}.{NOK_ATTR[prop]}")
            continue
        if signer == 1 and nok_signs and prop in ROLE_ATTR and kind == "text":
            # Afterword prefers the authorized signer's own record (Roles.nok) over the Main Contact (vital.main_*).
            mapping[name] = cfg("string", f"Roles.nok.{ROLE_ATTR[prop]}")
            continue
        extra = {"removeIf": f"context.nok{signer}.name=NULL"} if signer > 1 else {}
        if kind == "radio":
            lower = {s.lower() for s in f["states"]}
            if {"yes", "no"} <= lower:
                yes = next(s for s in f["states"] if s.lower() == "yes")
                no = next(s for s in f["states"] if s.lower() == "no")
                mapping[name] = cfg("string", if_then(value, yes_test(sch), yes, no), **extra)
                continue
            swapped = [o for o in f.get("opts", []) if o.get("label") and not same_option(o["label"], o["state"])]
            mapper = radio_mapper(f, prop, sch, radio.get(name, {}).get(prop))
            if swapped and mapper:
                notes.append({"field": name, "note": "Printed labels differ from the PDF's stored option values (e.g. '"
                              f"{swapped[0]['label']}' is stored as '{swapped[0]['state']}'). Check the valueMapper."})
            if mapper:
                mapping[name] = cfg("string", value, valueMapper=mapper, **extra)
            else:
                mapping[name] = cfg("string", value, **extra)
                why = (f"Afterword's options for {prop} are not in the property list" if not sch.get("choices") else
                       f"no option of {prop} was matched to this group's options")
                notes.append({"field": name, "note": f"{why}, so no valueMapper was built. PDF options: {', '.join(f['states'])}"})
        elif kind == "checkbox":
            on = f["states"][0] if f["states"] else "Yes"
            choices = sch.get("choices", [])
            if opt:
                canon = next((c for c in choices if norm(c) == norm(opt)), None)
                if choices and not canon:
                    notes.append({"field": name, "note": f"'{opt}' is not a known option of {prop}"})
                if sch.get("type") == "multiSelect":
                    mapping[name] = cfg("string", f"fn:ifArrayHasValue|{prop},{canon or opt},{on},Off", **extra)
                else:
                    mapping[name] = cfg("string", if_then(value, canon or opt, on, "Off"), **extra)
            elif sch.get("type") in ("boolean", "selectBoolean") or not choices:
                mapping[name] = cfg("string", if_then(value, yes_test(sch), on, "Off"), **extra)
            else:
                mapping[name] = cfg("string", value, **extra)
                notes.append({"field": name, "note": f"Checkbox mapped to {prop} but no option picked: set which option ticks it."})
        else:
            if sch.get("type") == "date" or (is_date(prop, props) and sch.get("type") not in ("boolean",)):
                mapping[name] = cfg("date", value, "mmddyyyy", **extra)
            else:
                mapping[name] = cfg("string", value, **extra)
    if blank:
        notes.append({"field": blank[0], "note": f"{len(blank)} boxes matched nothing and were left empty for you to fill: "
                      + ", ".join(blank[:12]) + (" ..." if len(blank) > 12 else "")})
    return mapping, notes


# ---------- accuracy against a known-good fieldMapping ----------
def score(mapping, truth):
    """Compare a generated fieldMapping with a real one: per-field agreement on type and value."""
    def sig(v):
        return (v["type"], v["value"])

    rows = []
    for k, t in truth.items():
        g = mapping.get(k)
        rows.append({"field": k, "truth": sig(t), "got": sig(g) if g else None,
                     "type_ok": bool(g) and g["type"] == t["type"], "value_ok": bool(g) and g["value"] == t["value"]})
    n = len(rows)
    return {"fields": n, "type_ok": sum(r["type_ok"] for r in rows), "value_ok": sum(r["value_ok"] for r in rows),
            "both_ok": sum(r["type_ok"] and r["value_ok"] for r in rows),
            "missing": [k for k in truth if k not in mapping], "extra": [k for k in mapping if k not in truth], "rows": rows}


async def map_template(data: bytes, ask, ocr, base_schema, with_extras=True, batch=20, progress=None):
    """Template PDF -> (fields, fieldMapping, review notes, matches, plan). `ask(make_prompt, fmt)` -> (parsed json or
    None, raw). plan holds the model's answers about the whole form, needed to rebuild the fieldMapping after edits."""
    if progress:
        progress("Reading the form's boxes", 0.02)
    fields = await asyncio.to_thread(read_template, data, ocr)
    schema = load_schema(base_schema, with_extras)
    # Progress: the share of model calls made. The total is estimated once the boxes are known and grows if needed.
    calls = {"done": 0, "total": 3 + math.ceil(sum(f["kind"] != "signature" for f in fields) / batch)}
    real_ask = ask

    async def ask(make, fmt="json"):
        try:
            return await real_ask(make, fmt)
        finally:
            calls["done"] += 1

    def say(msg, still=1):
        """Report a step; `still`: model calls this step still has to make."""
        calls["total"] = max(calls["total"], calls["done"] + still + 1)
        if progress:
            progress(msg, min(0.97, 0.05 + 0.92 * calls["done"] / calls["total"]))
    props = {s["name"]: s for s in schema}
    by_id = {f["id"]: f for f in fields}
    say("Reading the form and its signature boxes")
    heading = await asyncio.to_thread(form_heading, data)
    overview, _raw = await ask(lambda strict=False: overview_prompt(fields, strict, heading))
    state, sig_roles = read_overview(fields, overview)
    blocks, runs = signer_blocks(fields, sig_roles), side_by_side(fields)
    shortlist = Shortlist(schema)
    cand = [f for f in fields if f["kind"] != "signature"]
    matches = {}
    lower = {s["name"].lower(): s["name"] for s in schema} | {SIGNED_DATE.lower(): SIGNED_DATE}

    def one(prop):
        """The model's property, as listed: it may copy the star or 'vital.', or answer several at once."""
        cleaned = "".join(" " if ch in ",*|" else ch for ch in str(prop))
        parts = [x[len("vital."):] if x.startswith("vital.") else x for x in cleaned.split()]
        known = [lower[x.lower()] for x in parts if x.lower() in lower]
        return next((x for x in known if "full" in x.lower()), known[0]) if known else (parts[0] if parts else "")

    def take(chunk, result):
        by_name = {_key(x["name"]): x for x in chunk}
        got = (result or {}).get("matches")
        for name, ans in (got.items() if isinstance(got, dict) else []):
            opt = ""
            if isinstance(ans, list):
                ans, opt = (ans + ["", ""])[:2]
                opt = str(opt or "").strip()
            if not isinstance(ans, str) or not ans.strip() or ans.strip().lower() in ("null", "none"):
                continue
            prop = one(ans)
            if not prop:
                continue
            f = by_name.get(_key(name))
            if f is None:
                close = difflib.get_close_matches(_key(name), list(by_name), n=1, cutoff=0.9)
                f = by_name[close[0]] if close else None
            if f is not None:
                matches[f["id"]] = (prop, opt if f["kind"] == "checkbox" else "")

    def make(chunk, props_, retry=False):
        return lambda strict=False: build_prompt(chunk, props_, strict, state, retry, runs, blocks, by_id)

    # Boxes under a family signer's signature first: a short, focused question.
    in_block = [f for f in cand if f["id"] in blocks and f["kind"] == "text"]
    for i in range(0, len(in_block), 20):
        say("Reading the boxes under the signatures", math.ceil((len(in_block) - i) / 20))
        chunk = in_block[i:i + 20]
        schema_ = answers_schema("holds", {f["name"]: BLOCK_CHOICES + ["other"] for f in chunk})
        result, _raw = await ask(lambda strict=False, c=chunk: block_prompt(c, blocks, strict), schema_)
        got = (result or {}).get("holds") if isinstance(result, dict) else None
        for f in chunk:
            ans = got.get(f["name"]) if isinstance(got, dict) else None
            if ans in BLOCK_CHOICES and (ans == SIGNED_DATE or ans in props):
                matches[f["id"]] = (ans, "")
    cand = [f for f in cand if f["id"] not in matches]
    for i in range(0, len(cand), batch):
        chunk = cand[i:i + batch]
        say(f"Matching fields {i + 1}-{i + len(chunk)} of {len(cand)}", math.ceil((len(cand) - i) / batch))
        props_ = shortlist.pick(chunk)
        if any(f["id"] in blocks for f in chunk):
            have = {x["name"] for x in props_}
            props_ += [props[b] for b in BLOCK_CHOICES if b in props and b not in have]
        result, _raw = await ask(make(chunk, props_), match_schema(chunk, props_, blocks))
        take(chunk, result)
    if state:  # long numbered forms: the model skips easy items, so ask again about the ones left over
        left = [f for f in cand if f["id"] not in matches and f["kind"] in ("text", "choice", "radio")]
        for i in range(0, len(left), batch):
            chunk = left[i:i + batch]
            say(f"Second look at {len(chunk)} unmatched fields", math.ceil((len(left) - i) / batch))
            props_ = shortlist.pick(chunk)
            result, _raw = await ask(make(chunk, props_, retry=True), match_schema(chunk, props_, blocks))
            take(chunk, result)
    # A state vital record: the model says which matched boxes staff complete about themselves (left blank).
    if state:
        asks = [(by_id[i], p) for i, (p, _o) in matches.items() if p != SIGNED_DATE]
        for i in range(0, len(asks), 30):
            say("Checking which boxes staff complete", math.ceil((len(asks) - i) / 30))
            chunk = asks[i:i + 30]
            schema_ = answers_schema("filled_by", {f["name"]: ["staff", "family"] for f, _p in chunk})
            result, _raw = await ask(lambda strict=False, c=chunk: staff_prompt(c, strict), schema_)
            got = (result or {}).get("filled_by") if isinstance(result, dict) else None
            for f, _p in chunk:
                if isinstance(got, dict) and got.get(f["name"]) == "staff":
                    matches.pop(f["id"], None)
    # Checkboxes filled from a property with options: the model says which option ticks each.
    asks = []
    for fid, (prop, opt) in matches.items():
        f, sch = by_id[fid], props.get(canonical(prop, props), {})
        if f["kind"] == "checkbox" and sch.get("choices") and sch.get("type") not in ("boolean", "selectBoolean"):
            asks.append((f, sch["name"], sch["choices"]))
    for i in range(0, len(asks), 20):
        say("Matching checkbox options", math.ceil((len(asks) - i) / 20))
        chunk = asks[i:i + 20]
        schema_ = answers_schema("options", {f["name"]: list(c) + [None] for f, _p, c in chunk})
        result, _raw = await ask(lambda strict=False, c=chunk: checkbox_prompt(c, strict), schema_)
        got = (result or {}).get("options") if isinstance(result, dict) else None
        for f, prop, choices in chunk:
            opt = got.get(f["name"]) if isinstance(got, dict) else None
            if opt in choices:
                matches[f["id"]] = (prop, opt)
    # Radio groups filled from a property with options: the model says which PDF option is which.
    asks = []
    for fid, (prop, _o) in matches.items():
        f, sch = by_id[fid], props.get(canonical(prop, props), {})
        if f["kind"] == "radio" and sch.get("choices") and not {"yes", "no"} <= {s.lower() for s in f["states"]}:
            asks.append((f, sch["name"], sch["choices"]))
    radio = {}
    for i in range(0, len(asks), 10):
        say("Matching radio-button options", math.ceil((len(asks) - i) / 10))
        chunk = asks[i:i + 10]
        schema_ = {"type": "object", "required": ["options"], "properties": {"options": {
            "type": "object", "required": [f["name"] for f, _p, _c in chunk], "additionalProperties": False,
            "properties": {f["name"]: {"type": "object", "required": list(c), "additionalProperties": False,
                                       "properties": {x: {"enum": list(f["states"]) + [None]} for x in c}}
                           for f, _p, c in chunk}}}}
        result, _raw = await ask(lambda strict=False, c=chunk: option_prompt(c, strict), schema_)
        got = (result or {}).get("options") if isinstance(result, dict) else None
        for f, prop, _c in chunk:
            if isinstance(got, dict) and isinstance(got.get(f["name"]), dict):
                radio[f["name"]] = {prop: got[f["name"]]}
    if progress:
        progress("Building the fieldMapping", 0.99)
    plan = {"state": state, "sig_roles": sig_roles, "radio": radio}
    mapping, notes = build_field_mapping(fields, matches, schema, plan)
    return fields, mapping, notes, matches, plan
