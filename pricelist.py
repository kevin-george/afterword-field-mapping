"""General Price List (GPL) -> editable rows matched to standard items.

A document-extraction model (NuExtract3, run locally in Ollama) does all the reading: it sees the pages (or the
text of a Word file) and fills a template with each item's name and price exactly as printed, the kind of price,
the amounts and the standard item. Code never parses the document. It only checks the model's answers against
the document's text (names and prices must be printed there, amounts must match the price as printed) and
against the FTC's list of items a GPL must show. No regular expressions.
"""
import csv
import io
import json

# Standard items, in the order the FTC Funeral Rule lists them on a GPL (16 CFR 453.2(b)(4)), then common extras.
# `ftc`: the home must list a price for it if it offers it. `multi`: homes often have several lines for it.
STANDARD = [
    # (id, label, group, ftc, multi)
    ("forwarding", "Forwarding of remains to another funeral home", "Required on every GPL", True, False),
    ("receiving", "Receiving remains from another funeral home", "Required on every GPL", True, False),
    ("direct_cremation", "Direct cremation (any option, e.g. with alternative container)", "Required on every GPL", True, True),
    ("immediate_burial", "Immediate burial (any option, e.g. with casket provided by purchaser)", "Required on every GPL", True, True),
    ("basic_services", "Basic services of funeral director and staff", "Required on every GPL", True, False),
    ("transfer", "Transfer of remains to funeral home (first call, removal)", "Required on every GPL", True, True),
    ("embalming", "Embalming", "Required on every GPL", True, False),
    ("other_preparation", "Other preparation of the body (general)", "Required on every GPL", True, True),
    ("facilities_viewing", "Use of facilities and staff for viewing / visitation", "Required on every GPL", True, True),
    ("facilities_funeral", "Use of facilities and staff for funeral ceremony", "Required on every GPL", True, True),
    ("facilities_memorial", "Use of facilities and staff for memorial service", "Required on every GPL", True, True),
    ("graveside", "Use of equipment and staff for graveside service", "Required on every GPL", True, False),
    ("hearse", "Hearse", "Required on every GPL", True, False),
    ("limousine", "Limousine", "Required on every GPL", True, False),
    ("casket_range", "Caskets (price range or 'see casket price list')", "Required on every GPL", True, False),
    ("outer_container_range", "Outer burial containers (price range or 'see price list')", "Required on every GPL", True, False),
    ("dressing_casketing", "Dressing and casketing", "Other preparation", False, False),
    ("cosmetology", "Cosmetology / hairdressing", "Other preparation", False, True),
    ("restoration", "Restoration / reconstruction", "Other preparation", False, False),
    ("refrigeration", "Refrigeration / sheltering of remains", "Other preparation", False, True),
    ("topical_disinfection", "Topical disinfection / washing", "Other preparation", False, False),
    ("autopsy_care", "Care of autopsied or donor remains", "Other preparation", False, False),
    ("tahara", "Tahara / ritual washing", "Other preparation", False, False),
    ("identification_viewing", "Identification viewing / private family viewing", "Facilities and staff", False, True),
    ("staff_other", "Additional staff or services (other)", "Facilities and staff", False, True),
    ("after_hours", "After-hours, weekend or holiday charge", "Facilities and staff", False, True),
    ("flower_vehicle", "Flower vehicle", "Vehicles", False, False),
    ("service_vehicle", "Service / utility / lead vehicle", "Vehicles", False, True),
    ("passenger_car", "Passenger, family or clergy car", "Vehicles", False, True),
    ("mileage", "Mileage beyond service area", "Vehicles", False, True),
    ("alternative_container", "Alternative container (fiberboard, cardboard or unfinished wood, for cremation)", "Merchandise", False, True),
    ("urn_range", "Urns (price range)", "Merchandise", False, False),
    ("cremation_fee", "Crematory fee charged on its own", "Cremation", False, True),
    ("printed_items", "Register book, memorial folders, prayer or acknowledgement cards", "Merchandise", False, True),
    ("other_merchandise", "Other merchandise (burial shroud, temporary marker, keepsakes, jewelry ...)", "Merchandise", False, True),
    ("package", "Package or bundle of services", "Packages", False, True),
    ("cash_advance", "Cash advance item (death certificates, permits, clergy, cemetery, obituary ...)", "Cash advances", False, True),
    ("other", "Other (no standard item)", "Other", False, True),
]
BY_ID = {s[0]: s for s in STANDARD}
BY_LABEL = {s[1]: s[0] for s in STANDARD}

MODEL = "numind/nuextract3:Q6_K"

# The model's price types -> the ones the page and export use.
PRICE_TYPES = ("amount", "range", "from", "included", "na", "ask")
MODEL_TYPES = {"amount": "amount", "range": "range", "starting_at": "from", "included": "included",
               "not_offered": "na", "ask": "ask"}
KINDS = ["item", "total_or_balance", "detail_without_own_price"]

# NuExtract fills this template. verbatim-string fields must be copied from the document; lists are choices.
# The standard-item choices are the full descriptions, not short ids: the model picks better from words.
TEMPLATE = {"items": [{
    "kind": KINDS,
    "section": "verbatim-string",
    "name": "verbatim-string",
    "price_as_written": "verbatim-string",
    "price_type": list(MODEL_TYPES),
    "price": "number",
    "price_max": "number",
    "unit": "string",
    "standard_item": [s[1] for s in STANDARD],
}]}

INSTRUCTIONS = """This is a funeral home's price list. Extract every good or service it lists, in order, including
items marked N/A or not offered, included items, and items with a note where the price would be. Each lettered or
bulleted option is its own item.
kind: item = something the home charges for or lists as not offered, including every lettered option with its own
price; total_or_balance = a total, subtotal, balance, credit or adjustment; detail_without_own_price = a supplier,
model, material, interior or quantity describing the item above it.
price_type: amount = one price (also a price per unit: put the unit in unit); range = low to high (price and
price_max); starting_at = "from" or "and up"; included = no charge; not_offered = N/A, not offered, not available;
ask = varies, call, at cost, set or paid by others, family's choice.
standard_item: options of direct cremation or immediate burial are that item, not the crematory fee. Use the
package choice only for bundles the home calls a package or plan, cash advance for amounts paid to others, and
"Other (no standard item)" when nothing fits."""

TEXT_PER_CALL = 12000


# ---------- checks: plain string comparisons against the document's text ----------

def _norm(s):
    """Lower case, runs of whitespace as one space."""
    return " ".join(str(s or "").lower().split())


def _compact(s):
    return "".join(str(s or "").lower().split())


def _num(v):
    try:
        return None if v is None or v == "" else float(str(v).replace(",", "").replace("$", ""))
    except ValueError:
        return None


def _has_digit(s):
    return any(ch.isdigit() for ch in str(s or ""))


def _forms(v):
    """Ways an amount can be printed: 2195 -> 2,195 / 2195 / 2,195.00 / 2195.00."""
    out = {f"{v:,.2f}", f"{v:.2f}"}
    if v == int(v):
        out |= {f"{int(v):,}", str(int(v))}
    else:
        out |= {f"{v:,.1f}", f"{v:.1f}"}
    return out


def amount_in(v, text):
    """Amount v is printed in text as a whole number (not part of a longer one)."""
    t = _compact(text)
    for f in _forms(v):
        i = t.find(f)
        while i >= 0:
            before = t[i - 1] if i > 0 else ""
            after = t[i + len(f):i + len(f) + 2]
            if not before.isdigit() and before not in (",", ".") and not (
                    after[:1].isdigit() or (after[:1] in (",", ".") and after[1:2].isdigit())):
                return True
            i = t.find(f, i + 1)
    return False


def find_line(lines, name, start=0):
    """Index of the line where name is printed, searching from `start` (document order) and then from the top.
    A name wrapped over two lines is found in the pair. None if it is not in the text."""
    key = _norm(name)
    if not key:
        return None
    norm = [_norm(ln) for ln in lines]
    for rng in (range(start, len(lines)), range(0, min(start, len(lines)))):
        for i in rng:
            if key in norm[i]:
                return i
    for span in (2, 3):  # a name wrapped over two or three lines; its price is on the last
        for i in range(len(lines) - span + 1):
            if key in " ".join(norm[i:i + span]):
                return i + span - 1
    return None


def check_row(it, lines, at):
    """Compare one answer with the document text. Values are never changed; problems become flags."""
    flags, t = [], it["type"]
    if lines:
        if at is None:
            flags.append("Name not found in the document text")
        written = it["price_text"]
        near = " ".join(lines[max(0, at - 1):at + 3]) if at is not None else " ".join(lines)
        if written and _compact(written) not in _compact(near):
            flags.append(f"Price '{written}' not found next to the item in the document text")
    values = [v for v in (it["price"], it["price_max"]) if v is not None]
    if t in ("included", "na", "ask"):
        values = [v for v in values if v]  # a 0 on a no-charge or not-offered line is not an amount
    if any(not amount_in(v, it["price_text"]) for v in values):
        flags.append(f"Amount differs from the price as written ('{it['price_text']}')")
    if (t in ("amount", "from") and it["price"] is None) or (t == "range" and None in (it["price"], it["price_max"])):
        flags.append("Price type needs an amount")
    if t in ("included", "na", "ask") and _has_digit(it["price_text"]) and not values:
        flags.append(f"Marked '{t}', but the price as written has an amount")
    if t in ("included", "na", "ask") and values:
        flags.append(f"Marked '{t}' but has an amount")
    if not t:
        flags.append("No price type")
    if it["standard"] == "package":
        flags.append("Package: check which services it includes")
    line = at + 1 if at is not None else ""
    return {**it, "line": line, "source": lines[at].strip() if at is not None else "", "flags": flags}


# ---------- the pass ----------

def _answers(result):
    if isinstance(result, dict):
        result = result.get("items", [])
    return [r for r in result if isinstance(r, dict)] if isinstance(result, list) else []


def _item(r):
    """One filled template entry -> an item (unchecked)."""
    std = BY_LABEL.get(str(r.get("standard_item") or ""), "other")
    return {"kind": str(r.get("kind") or "item"), "section": str(r.get("section") or "").strip(),
            "name": str(r.get("name") or "").strip(), "price_text": str(r.get("price_as_written") or "").strip(),
            "type": MODEL_TYPES.get(str(r.get("price_type") or ""), ""), "price": _num(r.get("price")),
            "price_max": _num(r.get("price_max")), "unit": str(r.get("unit") or "").strip(), "standard": std}


def _text_parts(text):
    """Split long text at line ends into pieces the model reads in one call."""
    parts, cur = [], []
    for ln in text.split("\n"):
        if cur and sum(len(x) + 1 for x in cur) + len(ln) > TEXT_PER_CALL:
            parts.append("\n".join(cur))
            cur = []
        cur.append(ln)
    if cur:
        parts.append("\n".join(cur))
    return parts


async def read_price_list(extract, text="", images=None, page_texts=None, progress=None, pages_total=None):
    """A price list -> (rows, notes).
    images: page images (base64 PNG) of a PDF, one per page; page_texts: each page's own text ("" for a scan).
    The model reads one page per call, given both the image and the page's text, so it sees the layout and has
    the exact characters to copy. text: the whole document's text, used to check the answers (and the only input
    for a Word file). pages_total: pages in the PDF, when only the first len(images) were turned into images.
    extract(template, instructions, text=None, images=None) -> parsed JSON or None."""
    notes = []
    if images:
        texts = list(page_texts or []) + [""] * len(images)
        calls = [{"images": [img], "text": texts[i]} for i, img in enumerate(images)]
        # Each page's lines, so an item is looked up on the page it was read from.
        pages = [[ln for ln in texts[i].split("\n") if ln.strip()] for i in range(len(images))]
        what = "page"
        if pages_total and pages_total > len(images):
            notes.append({"kind": "unread", "item": f"Pages {len(images) + 1}-{pages_total}", "note": f"Only the first "
                          f"{len(images)} pages were read. Items on later pages are not in the table."})
    else:
        calls = [{"text": t} for t in _text_parts(text)]
        pages = [[ln for ln in text.split("\n") if ln.strip()]] * len(calls)
        what = "part"
    items = []
    for k, call in enumerate(calls, 1):
        if progress:
            progress(f"Reading the price list, {what} {k} of {len(calls)}" if len(calls) > 1 else "Reading the price list",
                     (k - 1) / len(calls))
        result = await extract(TEMPLATE, INSTRUCTIONS, **call)
        got = [_item(r) for r in _answers(result)]
        where = f"{what.capitalize()} {k}" if len(calls) > 1 else "The document"
        if result is None:
            notes.append({"kind": "unread", "item": where, "note": "The model's reply could not be read, so nothing "
                          "from it is in the table. Run it again or enter its items by hand."})
        elif isinstance(result, dict) and result.get("truncated"):
            last = next((g["name"] for g in reversed(got) if g["name"]), "")
            notes.append({"kind": "unread", "item": where, "note": "The model's reply was cut off: items after "
                          f"'{last}' may be missing." if last else "The model's reply was cut off: items may be missing."})
        for g in got:
            g["page"] = k if images else ""
            g["_lines"] = pages[k - 1]
        items += got
    items = [it for it in items if it["name"] or it["price_text"]]

    rows, left, section, cursor, cur_lines = [], [], "", 0, None
    for it in items:
        lines = it.pop("_lines")
        if lines is not cur_lines:
            cur_lines, cursor = lines, 0
        section = it["section"] or section
        it["section"] = section
        at = find_line(lines, it["name"], cursor) if lines else None
        if at is not None:
            cursor = at
        row = check_row(it, lines, at)
        if not lines and text.strip():
            row["flags"].insert(0, "This page has no text layer (a scan): name and price not checked, compare with the page")
        if it["kind"] == "detail_without_own_price" and (it["price"] is not None or it["standard"] != "other"):
            # The model's own answers disagree: a "detail" with its own amount, or matched to a standard item.
            row["flags"].append("Read as a detail of the item above, but it has its own price or standard item: "
                                "check it is a separate item")
            rows.append(row)
        elif it["kind"] in ("total_or_balance", "detail_without_own_price"):
            what_ = "a total or balance" if it["kind"] == "total_or_balance" else "a detail of another item"
            where = f"Line {row['line']} ('{row['source']}')" if row["line"] else f"'{it['name']}'"
            left.append({"kind": "left_out", "item": it["name"], "row": row,
                         "note": f"{where} was read as {what_}, not a charge. Add it back if it is one."})
        else:  # an item, or an answer outside the choices: keep it rather than drop it
            rows.append(row)
    if progress:
        progress("Checking the prices against the document", 0.99)
    for k, r in enumerate(rows, 1):
        r["order"] = k
    notes += review(rows) + left
    if not text.strip():
        notes.insert(0, {"kind": "unchecked", "item": "Whole document", "note": "This file has no text layer (a "
                         "scan), so names and prices could not be checked against it. Compare with the pages."})
    return rows, notes


def review(rows):
    """Notes for the person checking: FTC-required items with no line, and single items matched more than once."""
    notes = []
    have = {r["standard"] for r in rows}
    if any(BY_ID[x][2] == "Other preparation" for x in have):
        have.add("other_preparation")  # an itemised preparation line covers the requirement
    for sid, label, _g, ftc, _multi in STANDARD:
        if ftc and sid not in have:
            notes.append({"kind": "missing", "item": label,
                          "note": "No line found. The FTC requires this on the GPL if the home offers it."})
    seen = {}
    for r in rows:
        if not BY_ID[r["standard"]][4]:
            seen.setdefault(r["standard"], []).append(r["name"])
    for sid, names in seen.items():
        if len(names) > 1:
            notes.append({"kind": "repeat", "item": BY_ID[sid][1],
                          "note": f"Matched by {len(names)} items ({'; '.join(names)}): check which is right."})
    return notes


# ---------- text ----------

def _gutter(page):
    """x of the gap between two text columns, or None for a one-column page."""
    words = page.extract_words()
    if len(words) < 40:
        return None
    w = float(page.width)
    best = None
    for x in range(int(w * 0.3), int(w * 0.7), 2):
        cross = sum(1 for t in words if t["x0"] < x < t["x1"])
        left = sum(1 for t in words if t["x1"] <= x)
        if best is None or cross < best[0] or (cross == best[0] and abs(left - len(words) / 2) < abs(best[2] - len(words) / 2)):
            best = (cross, x, left)
    cross, x, left = best
    if cross <= 0.02 * len(words) and 0.2 < left / len(words) < 0.8:
        return x
    return None


def pdf_columns_text(data):
    """Text of a PDF read column by column (two-column price lists otherwise interleave line by line)."""
    return "\n\n".join(pdf_page_texts(data)).strip()


def pdf_page_texts(data):
    """Each page's text, column by column. "" for a scanned page."""
    import pdfplumber

    pages = []
    with pdfplumber.open(io.BytesIO(data)) as pdf:
        for page in pdf.pages:
            x = _gutter(page)
            if x is None:
                pages.append(page.extract_text() or "")
            else:
                h = float(page.height)
                left = page.crop((0, 0, x, h)).extract_text() or ""
                right = page.crop((x, 0, float(page.width), h)).extract_text() or ""
                pages.append(left + "\n" + right)
    return [p.strip() for p in pages]


PAGE_LIMIT = 20


def pdf_page_images(data, dpi=110, limit=PAGE_LIMIT):
    """The first `limit` pages of a PDF as PNG images (base64), for the model to read."""
    import base64
    import pdfplumber

    out = []
    with pdfplumber.open(io.BytesIO(data)) as pdf:
        for page in pdf.pages[:limit]:
            buf = io.BytesIO()
            page.to_image(resolution=dpi).original.save(buf, "PNG")
            out.append(base64.b64encode(buf.getvalue()).decode())
    return out


# ---------- export ----------

EXPORT_COLUMNS = ["order", "section", "name", "price_type", "price", "price_max", "unit", "standard_item", "standard_item_label",
                  "source_page", "source_line"]


def export_rows(rows):
    """Rows as edited on the page -> clean export rows, in document order."""
    out = []
    for k, r in enumerate(rows, 1):
        sid = r.get("standard") if r.get("standard") in BY_ID else "other"
        out.append({"order": k, "section": r.get("section", ""), "name": r.get("name", ""),
                    "price_type": r.get("type") if r.get("type") in PRICE_TYPES else "",
                    "price": _num(r.get("price")), "price_max": _num(r.get("price_max")), "unit": r.get("unit", ""),
                    "standard_item": sid, "standard_item_label": BY_ID[sid][1], "source_page": r.get("page", ""),
                    "source_line": r.get("line", "")})
    return out


def to_csv(rows):
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=EXPORT_COLUMNS)
    w.writeheader()
    for r in export_rows(rows):
        w.writerow({k: ("" if v is None else (f"{v:.2f}" if isinstance(v, float) else v)) for k, v in r.items()})
    return buf.getvalue()


def standard_list():
    return [{"id": s, "label": label, "group": g, "ftc": ftc} for s, label, g, ftc, _m in STANDARD]
