"""Build an Afterword document `fieldMapping` from a blank fillable PDF template.

Output is keyed by the PDF's own field names; each value is a config object (type, value, format, valueMapper...)
that tells the document engine where to get the data, e.g. "18A INFORMANTS FIRST NAME" -> value "vital.main_nameFirst".
The model only picks the Afterword property for each field; everything else (types, option mappers, yes/no
functions, signatures, auto-stamped dates) is assembled by fixed rules so it stays consistent.
"""
import asyncio
import difflib
import io
import json
import re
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


ITEM_NO = re.compile(r"^\d{1,2}[A-Z]?\b")


def numbered_caption(page, box):
    """Closest numbered caption ('3. U.S. SOCIAL SECURITY NUMBER') sitting just above the box or its left edge."""
    x0, y0, x1, y1 = box
    best = None
    for sx0, sy0, sx1, sy1, text in page.segments:
        text = text.strip()
        if not re.match(r"^\d{1,2}[A-Z]?\s*[.)]", text) or len(text) < 6:
            continue
        dy = sy0 - y1
        if -2 <= dy <= 30 and sx0 < x1 + 4 and sx1 > x0 - 4:
            if best is None or dy < best[0]:
                best = (dy, text[:70])
    return best[1] if best else ""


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
        if f["ft"] != "/Sig" and (cap := numbered_caption(pages[f["page"]], box)):
            f["label"] = cap  # "4. DATE OF DEATH" printed right above beats a neighbouring option's text
        if ITEM_NO.match(f["name"]):
            f["label"] = ""  # the field name already carries the form's item number and wording
        # Signatures have no label of their own; the words printed around them say whose signature it is.
        f["near"] = nearby_text(pages[f["page"]], box, f["label"], n=4 if f["ft"] == "/Sig" else 3)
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


def toks(s):
    s = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", s or "")
    out = set()
    for w in re.split(r"[^A-Za-z0-9]+", s.lower()):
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
    """Pick, for a batch of PDF fields, the properties worth showing the model (all 600+ do not fit its context)."""

    def __init__(self, schema):
        self.schema = schema
        self.tok = {s["name"]: toks(f"{s['name']} {s.get('label', '')} {s.get('aliases', '')}") for s in schema}
        df = {}
        for t in self.tok.values():
            for w in t:
                df[w] = df.get(w, 0) + 1
        n = len(schema)
        self.idf = {w: __import__("math").log(n / c) for w, c in df.items()}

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


# ---------- the model's job ----------
def schema_block(fields):
    def line(f):
        opts = f" | options: {' / '.join(f['choices'][:12])}" if f.get("choices") else ""
        star = "*" if f.get("pref") else ""
        return f"{star}{f['name']} | {f['type']} | {f['label']} | {f['section']}{opts}"

    return "\n".join(line(f) for f in fields)


def build_prompt(fields, schema, strict=False, state=False, retry=False):
    lines = []
    for f in fields:
        st = f" | states: {' / '.join(f['states'])}" if f["kind"] == "radio" else ""
        around = f" | around: {' / '.join(f['near'])}" if f.get("near") else ""
        lines.append(f"{f['kind']} | {f['name'][:70]} | label: {(f['label'] or '-')[:60]}{around}{st}")
    p = f"""AFTERWORD PROPERTIES (name | type | label | who/what it is about [| options]):
{schema_block(schema)}

PDF FORM FIELDS (kind | PDF field name | printed label | other text printed around the box | radio states):
{chr(10).join(lines)}

TASK: This is a blank form a funeral home uses. For each PDF field decide which ONE Afterword property fills it,
or null when none does. Most forms have many fields with NO property: staff notes, lab/kit/shipping/tracking details,
"collected by", "released by", witness and notary boxes, free-text notes, office-use boxes. Those are null.
Only pick a property whose meaning is the same as the field's, about the same person:
- the decedent: fullName (full legal name in one box), nameFirst/nameLast (split boxes), dateOfDeath, birthDate...
- the person signing / authorizing / informant / next of kin: main_* properties (main_fullName, main_relationship...)
- the funeral home's representative or director's printed name: arrangingDirector; the funeral home's name: venue.name
A date box next to a signature is stamped when it is signed: null. A field you are unsure about: null.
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


def _key(name):
    return re.sub(r"\s+", " ", name).strip().lower()


# ---------- assembling the config objects ----------
def norm(s):
    return re.sub(r"[^a-z0-9]", "", s.lower())


def match_option(choice, states):
    """The PDF state that stands for an Afterword choice, or None."""
    c = norm(choice)
    by = {norm(s): s for s in states}
    if c in by:
        return by[c]
    contained = [s for n, s in by.items() if n and (c in n or n in c)]
    if len(contained) == 1:
        return contained[0]
    close = difflib.get_close_matches(c, list(by), n=1, cutoff=0.8)
    return by[close[0]] if close else None


def same_option(label, state):
    a, b = norm(label), norm(state)
    return a == b or (a.startswith(b) or b.startswith(a)) and abs(len(a) - len(b)) <= 3


def cfg(type_, value="", fmt="", **extra):
    out = {"type": type_, "value": value, "format": fmt, "alignment": BASE_ALIGN, "defaultValue": ""}
    out.update(extra)
    return out


def is_date(prop):
    return bool(re.search(r"date|birth$", prop, re.I)) and not prop.endswith("Id")


def if_then(value, test, yes, no):
    """Afterword's current conditional: fn:ifThenV2|vital.x=Value,valueIfTrue,valueIfFalse (TRUTHY for booleans)."""
    return f"fn:ifThenV2|{value}={test},{yes},{no}"


def yes_test(sch):
    choices = sch.get("choices") or []
    if sch.get("type") in ("boolean", "selectBoolean") or not choices:
        return "TRUTHY"
    return next((c for c in choices if norm(c) == "yes"), "TRUTHY")


# Parts of a state vital-record form that the funeral home or certifier completes.
STAFF_ONLY = re.compile(r"certifier|funeral director|funeral home|license|responsible party|fax", re.I)


def is_state_form(fields):
    """State vital records number every item ('18A INFORMANTS FIRST NAME'); staff fill what has no property."""
    return sum(bool(ITEM_NO.match(f["name"])) for f in fields) >= 5


def checkbox_choice(f, schema):
    """A checkbox named after one option of a select/multi-select property (Race: 'White') -> (property, option)."""
    for s in schema:
        if s.get("type") in ("multiSelect", "select") and s.get("choices"):
            hit = next((c for c in s["choices"] if norm(c) == norm(f["name"])), None) or \
                  (match_option(f["name"], s["choices"]) if len(f["name"]) > 4 and s["type"] == "multiSelect" else None)
            if hit:
                return s["name"], hit
    return None


# ---------- signatures and who signs where ----------
NOTARY = re.compile(r"notary|notari|commission expires", re.I)
SIGNER = re.compile(r"authoriz|informant|next of kin|family|purchaser|applicant|undersigned|relationship|agent|"
                    r"legal representative|i/we", re.I)
STAFF = re.compile(r"representative|director|witness|funeral home|certif|embalmer|staff|licensee|employee", re.I)
INITIALS = re.compile(r"initial", re.I)


def _base(name):
    return re.sub(r"[ _]?\d+$", "", name)


def classify_signatures(fields):
    """Each signature box -> {'type': 'signature'|'initials'|'', 'role': 'nok'|'nok2'|...|'director'}."""
    sigs = [f for f in fields if f["kind"] == "signature"]
    bases = {}
    for s in sigs:
        bases.setdefault(_base(s["name"]), []).append(s)
    out = {}
    signers, unknown = [], []
    for s in sigs:
        near = " ".join(s.get("near", []))
        width = s["rect"][2] - s["rect"][0]
        if NOTARY.search(s["name"]) or NOTARY.search(near):
            out[s["id"]] = {"type": "", "role": "", "why": "notary"}
        elif INITIALS.search(s["name"]) or INITIALS.search(near) or width < 60:
            out[s["id"]] = {"type": "initials", "role": "nok"}
        elif re.search(r"informant|family|next of kin|nok", s["name"], re.I) or SIGNER.search(near) and not STAFF.search(near[:60]):
            signers.append(s)
        elif STAFF.search(near) or STAFF.search(s["name"]):
            out[s["id"]] = {"type": "signature", "role": "director"}
        elif len(bases.get(_base(s["name"]), [])) > 1:
            signers.append(s)  # Signature, Signature_2, Signature_3: one box per family signer
        else:
            unknown.append(s)
    # An unlabelled signature is the family's when nothing else on the form is (an authorization is signed by them).
    unknown.sort(key=lambda s: (s["page"], -s["rect"][3], s["rect"][0]))
    if unknown and not signers:
        signers.append(unknown.pop(0))
    for s in unknown:
        out[s["id"]] = {"type": "signature", "role": "director"}
    signers.sort(key=lambda s: (s["page"], -s["rect"][3], s["rect"][0]))
    for n, s in enumerate(signers, 1):
        out[s["id"]] = {"type": "signature", "role": "nok" if n == 1 else f"nok{n}", "signer": n}
    return out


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
DATE_BOX = re.compile(r"^\s*date", re.I)
BLOCK_WORDS = [(re.compile(r"relationship", re.I), "main_relationship"), (re.compile(r"phone", re.I), "main_cellPhone"),
               (re.compile(r"e-?mail", re.I), "main_email"), (re.compile(r"\bcity\b", re.I), "main_addressCity"),
               (re.compile(r"\bzip\b", re.I), "main_addressZip"), (re.compile(r"^\W*state\b", re.I), "main_addressState"),
               (re.compile(r"address", re.I), "ADDRESS"), (re.compile(r"printed name|^\W*name\b|full name", re.I), "main_fullName")]


def block_props(fields, sig_roles):
    """Fields of a repeated family-signer block (Printed Name / Address / City / Zip / Relationship under each
    signature) -> main_* property by their printed label. These are the same for every form; no model needed."""
    blocks = signer_blocks(fields, sig_roles)
    if not blocks:
        return {}
    out = {}
    for f in fields:
        n = blocks.get(f["id"])
        if not n or f["kind"] != "text":
            continue
        below = [s for s in fields if sig_roles.get(s["id"], {}).get("signer") == n]
        if below and below[0]["rect"][3] - f["rect"][3] > 110:
            continue  # too far under the signature to belong to it
        for rx, prop in BLOCK_WORDS:
            if rx.search(f.get("label") or "") or (not f.get("label") and rx.search(_base(f["name"]))):
                if prop == "ADDRESS":
                    city = any(blocks.get(g["id"]) == n and re.search(r"city", (g.get("label") or "") + g["name"], re.I)
                               for g in fields)
                    prop = "main_addressStreetCombined" if city else "main_fullAddress"
                out[f["id"]] = prop
                break
    return out


# One value split over side-by-side boxes: SSN ___-__-____, phone (___) ___-____, DOB __/__/____.
SPLIT_KIND = [("ssn", re.compile(r"\bssn\b|social\s*sec", re.I)), ("phone", re.compile(r"phone|tele|\(\s*$", re.I)),
              ("date", re.compile(r"\bdob\b|birth|date|_/_", re.I))]
SSN_PROPS = ("ssn", "main_ssn", "informant_ssn", "nokSsn")


def split_groups(fields):
    """field id -> (kind, [ids of the run, left to right]) for 2-3 abutting text boxes that share one printed label."""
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
        ctx = " ".join(" ".join([g["name"], g.get("label") or ""] + list(g.get("near") or [])) for g in run)
        kind = next((k for k, rx in SPLIT_KIND if rx.search(ctx)), None)
        if kind is None or (kind in ("ssn", "date") and len(run) != 3):
            continue
        for g in run:
            out[g["id"]] = (kind, [x["id"] for x in run])
    return out


def split_value(kind, prop, part, n):
    """(type, value, format) for box `part` (1-based) of an n-box split value."""
    if kind == "ssn":
        return "string", f"fn:ssnParts|{prop},{part}", ""
    if kind == "phone":
        return "string", f"fn:phoneParts|{prop},{part if n == 3 or part == 1 else 2}", ""
    return "date", f"vital.{prop}", ["mm", "dd", "yyyy"][part - 1]


# A box for a whole name ("Father's Name", "Spouse") that the model gave one name part: use that person's full name.
NAME_PART = re.compile(r"^(main_|informant_|spouse_|fathers_?|mothers_?)?_?[Nn]ame(First|Last|Middle|Maiden)$")
FULL_NAME = {"": "fullName", "main": "main_fullName", "informant": "informant_fullName", "spouse": "spouse_fullNameWithMaiden",
             "fathers": "fathers_fullName", "mothers": "mothers_fullNameWithMaiden"}


def full_name_for(f, prop, props):
    m = NAME_PART.match(prop)
    if not m:
        return None
    own = f"{_base(f['name'])} {f.get('label') or ''}"
    if re.search(r"first|last|middle|maiden|surname|given|hebrew|initial", own, re.I):
        return None
    if not re.search(r"\bname\b|^\W*(spouse|father|mother|informant)", own, re.I):
        return None
    full = FULL_NAME.get((m.group(1) or "").rstrip("_"))
    return full if full in props else None


def stamp_for(f, fields, sig_roles):
    """A date box on a signature line is stamped when that signature is signed: the signature's name, or None."""
    if f["kind"] != "text":
        return None
    dated = DATE_BOX.search(f["name"]) or DATE_BOX.search(f.get("label") or "")
    generic = re.fullmatch(r"(text|undefined)\s*_?\d*", f["name"], re.I)
    if not (dated or generic):
        return None
    best = None
    for s in fields:
        if s["kind"] != "signature" or s["page"] != f["page"] or not sig_roles.get(s["id"], {}).get("type"):
            continue
        dy = abs((s["rect"][1] + s["rect"][3]) / 2 - (f["rect"][1] + f["rect"][3]) / 2)
        dx = f["rect"][0] - s["rect"][2]
        beside = dy < 14 and -10 <= dx < 120
        near_date = dated and dy < 45 and -260 < dx < 260
        if beside or near_date:
            sc = dy + abs(dx) / 4
            if best is None or sc < best[0]:
                best = (sc, s["name"])
    return best[1] if best else None


def build_field_mapping(fields, matches, schema):
    """matches: {field id: (property, option or '')}. Returns (fieldMapping, review notes)."""
    props = {f["name"]: f for f in schema}
    state = is_state_form(fields)
    sig_roles = classify_signatures(fields)
    blocks = signer_blocks(fields, sig_roles)
    fixed = block_props(fields, sig_roles)
    mapping, notes, blank = {}, [], []
    nok_signs = not state and any(r.get("role") == "nok" and r.get("type") == "signature" for r in sig_roles.values())
    initials = [f for f in fields if sig_roles.get(f["id"], {}).get("type") == "initials"]
    if len(initials) > 1:
        notes.append({"field": initials[0]["name"], "note": f"{len(initials)} initials boxes, all set to the main signer "
                      "(nok). Check which signer each belongs to, or blank the ones not needed."})
    splits = split_groups(fields)
    by_id = {f["id"]: f for f in fields}
    for f in fields:
        name, kind = f["name"], f["kind"]
        prop, opt = matches.get(f["id"], ("", ""))
        if f["id"] in splits:
            sk, run = splits[f["id"]]
            picked = [canonical(matches.get(i, ("", ""))[0], props) for i in run if matches.get(i, ("", ""))[0]]
            if sk == "ssn":
                sp = next((p for p in picked if p in SSN_PROPS), "ssn")
            elif sk == "phone":
                sp = next((p for p in picked if p in props and re.search(r"phone", p, re.I) and "Parts" not in p), "main_cellPhone")
            else:
                sp = next((p for p in picked if p in props and is_date(p)), "birthDate")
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
        if f["id"] in fixed:
            prop, opt = fixed[f["id"]], ""
        prop = canonical(prop, props) if prop else prop
        if kind == "text" and prop and (full := full_name_for(f, prop, props)):
            prop = full
        if kind == "checkbox" and not prop and (c := checkbox_choice(f, schema)):
            prop, opt = c
        elif state and STAFF_ONLY.search(name):
            prop, opt = "", ""
        if prop and prop not in props:
            notes.append({"field": name, "note": f"Model suggested '{prop}', which is not an Afterword property; left unmapped."})
            prop, opt = "", ""
        if kind == "signature":
            r = sig_roles.get(f["id"], {})
            if not r.get("type"):
                mapping[name] = cfg("string")
                notes.append({"field": name, "note": "Notary signature: not collected in Afterword, left blank."})
            else:
                extra = {"removeIf": f"context.{r['role']}.name=NULL"} if r["role"].startswith("nok") and r["role"] != "nok" else {}
                mapping[name] = cfg(r["type"], role=r["role"], **extra)
            continue
        if (sig := stamp_for(f, fields, sig_roles)) and (not prop or is_date(prop)):
            mapping[name] = cfg("autoStamp", triggers={"onSign": {sig: "date.today"}})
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
            printed = {o["label"]: o["state"] for o in f.get("opts", []) if o.get("label")}
            swapped = [o for o in f.get("opts", []) if o.get("label") and not same_option(o["label"], o["state"])]
            mapper = {}
            for choice in sch.get("choices", []):
                # Prefer the printed wording: that is what a person ticks. The export value is only what the PDF stores.
                lab = match_option(choice, list(printed)) if printed else None
                st = printed[lab] if lab else match_option(choice, f["states"])
                if st:
                    mapper[choice] = st
            if swapped and mapper:
                notes.append({"field": name, "note": "Printed labels differ from the PDF's stored option values (e.g. '"
                              f"{swapped[0]['label']}' is stored as '{swapped[0]['state']}'). valueMapper follows the printed labels."})
            if mapper:
                mapping[name] = cfg("string", value, valueMapper=mapper, **extra)
            else:
                mapping[name] = cfg("string", value, **extra)
                notes.append({"field": name, "note": f"Afterword's options for {prop} are not in the property list, so no "
                              f"valueMapper was built. PDF options: {', '.join(f['states'])}"})
        elif kind == "checkbox":
            on = f["states"][0] if f["states"] else "Yes"
            choices = sch.get("choices", [])
            if not opt and choices and sch.get("type") != "boolean":
                opt = match_option(f["name"], choices) or match_option(f.get("label") or "", choices) or ""
            if opt:
                canon = next((c for c in choices if norm(c) == norm(opt)), None) or (match_option(opt, choices) if choices else None)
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
            if sch.get("type") == "date" or (is_date(prop) and sch.get("type") not in ("boolean",)):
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
    """Template PDF -> (fields, fieldMapping, review notes, matches). `ask(make_prompt)` -> (parsed json or None, raw)."""
    fields = await asyncio.to_thread(read_template, data, ocr)
    schema = load_schema(base_schema, with_extras)
    state = is_state_form(fields)
    sig_roles = classify_signatures(fields)
    shortlist = Shortlist(schema)
    fixed = block_props(fields, sig_roles)
    cand = [f for f in fields if f["kind"] != "signature" and f["id"] not in fixed
            and not (f["kind"] == "checkbox" and checkbox_choice(f, schema))
            and not (state and STAFF_ONLY.search(f["name"]))
            and not (DATE_BOX.search(f["name"]) and stamp_for(f, fields, sig_roles))]
    matches = {}
    lower = {s["name"].lower(): s["name"] for s in schema}

    def take(chunk, result):
        by_name = {_key(x["name"]): x for x in chunk}
        got = (result or {}).get("matches")
        for name, prop in (got.items() if isinstance(got, dict) else []):
            if not isinstance(prop, str) or not prop.strip() or prop.strip().lower() in ("null", "none"):
                continue
            # The prompt stars preferred properties and models copy the star; some answer several properties at once.
            parts = [x[len("vital."):] if x.startswith("vital.") else x for x in re.split(r"[\s,*|]+", prop) if x]
            known = [lower[x.lower()] for x in parts if x.lower() in lower]
            prop = (next((x for x in known if "full" in x.lower()), known[0]) if known else (parts[0] if parts else ""))
            if not prop:
                continue
            f = by_name.get(_key(name))
            if f is None:
                close = difflib.get_close_matches(_key(name), list(by_name), n=1, cutoff=0.9)
                f = by_name[close[0]] if close else None
            if f is not None:
                matches[f["id"]] = (prop, "")
    for i in range(0, len(cand), batch):
        chunk = cand[i:i + batch]
        if progress:
            progress(f"Matching fields {i + 1}-{i + len(chunk)} of {len(cand)}")
        props = shortlist.pick(chunk)
        result, _raw = await ask(lambda strict=False, c=chunk, p=props: build_prompt(c, p, strict, state))
        take(chunk, result)
    if state:  # long numbered forms: the model skips easy items, so ask again about the ones left over
        left = [f for f in cand if f["id"] not in matches and f["kind"] in ("text", "choice", "radio")]
        for i in range(0, len(left), batch):
            chunk = left[i:i + batch]
            if progress:
                progress(f"Second look at {len(chunk)} unmatched fields")
            props = shortlist.pick(chunk)
            result, _raw = await ask(lambda strict=False, c=chunk, p=props: build_prompt(c, p, strict, state, retry=True))
            take(chunk, result)
    for i, prop in fixed.items():
        matches[i] = (prop, "")
    for f in fields:  # make deterministic picks visible to the caller as well
        if f["kind"] == "checkbox" and f["id"] not in matches and (c := checkbox_choice(f, schema)):
            matches[f["id"]] = c
    mapping, notes = build_field_mapping(fields, matches, schema)
    return fields, mapping, notes, matches
