"""Read the *filled-in values* of fillable PDF forms (text fields, radio buttons, checkboxes, dropdowns).

Form values live in widget annotations, not in the page text, so neither text extraction nor OCR sees them.
Each widget is paired with the label printed next to it, using the page's text layer or, for scanned pages, OCR.
"""
import io

import pdfplumber
import pypdf

RADIO, PUSH = 1 << 15, 1 << 16


def _inherited(obj, key):
    while obj is not None:
        obj = obj.get_object() if hasattr(obj, "get_object") else obj
        if key in obj:
            return obj[key]
        obj = obj.get("/Parent")
    return None


def _text(v):
    if v is None:
        return ""
    if isinstance(v, list):
        return ", ".join(_text(x) for x in v)
    v = str(v)
    return "" if v in ("/Off", "None") else v.lstrip("/")


def _widgets(reader):
    """Every fillable widget as a dict, in page order."""
    out = []
    for pno, page in enumerate(reader.pages):
        for ref in page.get("/Annots", []) or []:
            a = ref.get_object()
            if a.get("/Subtype") != "/Widget":
                continue
            ft = _inherited(a, "/FT")
            if ft not in ("/Tx", "/Btn", "/Ch"):
                continue  # signatures etc. are not data
            parent = a.get("/Parent")
            key = parent.idnum if hasattr(parent, "idnum") else ref.idnum
            rect = [float(x) for x in a["/Rect"]]
            rect = [min(rect[0], rect[2]), min(rect[1], rect[3]), max(rect[0], rect[2]), max(rect[1], rect[3])]
            w = {"page": pno, "ft": str(ft), "key": key, "rect": rect, "value": _inherited(a, "/V"),
                 "flags": int(_inherited(a, "/Ff") or 0), "name": str(_inherited(a, "/T") or "")}
            if ft == "/Btn":
                states = [str(k) for k in ((a.get("/AP") or {}).get("/N") or {}) if str(k) != "/Off"]
                w["state"] = states[0].lstrip("/") if states else ""
                w["on"] = str(a.get("/AS", "/Off")) != "/Off"
            if ft == "/Ch":
                w["options"] = [_text(o[1] if isinstance(o, list) and len(o) > 1 else o) for o in (_inherited(a, "/Opt") or [])]
            out.append(w)
    return out


class Page:
    """Text segments (label candidates) for one page, in PDF points with a bottom-left origin."""

    def __init__(self, plumber_page, pdfium_page, ocr):
        self.W, self.H = float(plumber_page.width), float(plumber_page.height)
        words = plumber_page.extract_words(x_tolerance=2, y_tolerance=2)
        self.img = None
        if len(words) >= 8:
            self.source = "text-layer"
            self.segments = self._from_words(words)
        else:
            self.source = "ocr"
            self.segments = self._from_ocr(pdfium_page, ocr)

    def _from_words(self, words):
        # Blank lines printed as "LABEL:______" would stretch the label over the field. Trim the underscores.
        trimmed = []
        for w in words:
            t = w["text"].rstrip("_")
            if not t.strip("_"):
                continue
            if t != w["text"]:
                w = {**w, "text": t, "x1": w["x0"] + (w["x1"] - w["x0"]) * len(t) / len(w["text"])}
            trimmed.append(w)
        words = trimmed
        lines = []
        for w in sorted(words, key=lambda w: (round((w["top"] + w["bottom"]) / 2 / 3), w["x0"])):
            yc = (w["top"] + w["bottom"]) / 2
            if lines and abs(lines[-1]["yc"] - yc) < 3 and w["x0"] - lines[-1]["x1"] < 9:
                s = lines[-1]
                s["text"] += " " + w["text"]; s["x1"] = w["x1"]; s["top"] = min(s["top"], w["top"]); s["bottom"] = max(s["bottom"], w["bottom"])
            else:
                lines.append({"text": w["text"], "x0": w["x0"], "x1": w["x1"], "top": w["top"], "bottom": w["bottom"], "yc": yc})
        return [(s["x0"], self.H - s["bottom"], s["x1"], self.H - s["top"], s["text"]) for s in lines]

    def _from_ocr(self, pdfium_page, ocr):
        self.img = pdfium_page.render(scale=3).to_pil()  # rendered without form values: labels only
        segs = []
        for text, _conf, (x, y, w, h) in ocr(self.img):
            segs.append((x * self.W, y * self.H, (x + w) * self.W, (y + h) * self.H, text))
        return segs

    def ocr_crop(self, rect, ocr, scales=(4, 8, 6)):
        """OCR a small region (e.g. the single letter beside a radio button) that full-page OCR tends to drop.
        Tiny crops read unreliably, so try a few magnifications and keep the first non-empty result."""
        if self.img is None:
            return ""
        from PIL import ImageOps

        s = self.img.width / self.W
        x0, y0, x1, y1 = rect
        crop = self.img.crop((int(x0 * s), int((self.H - y1) * s), int(x1 * s), int((self.H - y0) * s)))
        for k in scales:
            big = ImageOps.expand(crop.resize((crop.width * k, crop.height * k)), border=30, fill="white")
            text = " ".join(t for t, _c, _b in ocr(big)).strip()
            if text:
                return text
        return ""

    def ocr_option(self, rect, end, ocr):
        """Label of a radio option whose text OCR dropped: read several crop widths/magnifications and vote."""
        from collections import Counter

        votes = Counter()
        for width in sorted({min(end, rect[2] + 40), rect[2] + 11, rect[2] + 16}):
            for k in (4, 6, 8):
                words = self.ocr_crop((rect[2] + 1, rect[1] - 2, max(width, rect[2] + 6), rect[3] + 2), ocr, scales=(k,)).split()
                tok = "".join(ch for ch in words[0] if ch.isalnum() or ch in "_/&'-") if words else ""
                if tok and len(tok) <= 15:
                    votes[tok] += 1
        if not votes:
            return ""
        best = votes.most_common(1)[0][0]
        # Box-edge noise shows up as extra capitals ("FL" for "F"); prefer the clean single-letter reading.
        if len(best) > 1 and best.isupper() and votes.get(best[0]):
            best = best[0]
        return best

    def label_for(self, rect, ocr=None):
        x0, y0, x1, y1 = rect
        h = max(y1 - y0, 6)
        # A printed caption right under the blank, e.g. "(Name of Crematory)", names it best.
        cap = [s for s in self.segments if s[4].startswith("(") and s[3] <= y0 + 3 and y0 - s[3] < 14 and s[0] < x1 and s[2] > x0]
        if cap:
            return max(cap, key=lambda s: s[3])[4].strip()
        left = [s for s in self.segments
                if min(s[3], y1) - max(s[1], y0) > 0.4 * min(h, s[3] - s[1]) and s[2] <= x0 + 6 and x0 - s[2] < 140]
        if left:
            best = max(left, key=lambda s: s[2])
            if ocr and self.img is not None and x0 - best[2] > 35:
                # Big gap: OCR probably dropped a short label (e.g. "Age:") sitting between. Read the strip directly.
                got = self.ocr_crop((max(x0 - 50, best[2]), y0 - 2, x0 - 1, y1 + 2), ocr).split()
                if got and got[-1].endswith(":"):
                    return got[-1]
            return best[4].strip()
        above = [s for s in self.segments if s[1] >= y1 - 3 and s[1] - y1 < 20 and s[0] < x1 and s[2] > x0]
        if above:
            return min(above, key=lambda s: s[1])[4].strip()
        below = [s for s in self.segments if s[3] <= y0 + 3 and y0 - s[3] < 14 and s[0] < x1 and s[2] > x0]
        if below:
            return max(below, key=lambda s: s[3])[4].strip()
        return ""

    def text_right_of(self, rect):
        x0, y0, x1, y1 = rect
        right = [s for s in self.segments if min(s[3], y1) - max(s[1], y0) > 0.3 * (y1 - y0) and -3 <= s[0] - x1 < 30]
        return min(right, key=lambda s: s[0])[4].strip() if right else ""


def read_form(data: bytes, ocr=None):
    """Return {"items": [...], "text": str, "source": ...} for a fillable PDF, or None if it has no data widgets."""
    reader = pypdf.PdfReader(io.BytesIO(data))
    widgets = _widgets(reader)
    if not widgets:
        return None
    import pypdfium2

    pdf = pdfplumber.open(io.BytesIO(data))
    doc = pypdfium2.PdfDocument(data)
    pages = {}
    items = []
    groups = {}
    for w in widgets:
        if w["page"] not in pages:
            pages[w["page"]] = Page(pdf.pages[w["page"]], doc[w["page"]], ocr)
        pg = pages[w["page"]]
        if w["ft"] == "/Btn" and not (w["flags"] & PUSH):
            g = groups.setdefault((w["page"], w["key"]), {"kind": "radio" if w["flags"] & RADIO else "checkbox", "ws": [], "pg": pg})
            g["ws"].append(w)
            continue
        kind = "choice" if w["ft"] == "/Ch" else "text"
        items.append({"kind": kind, "label": pg.label_for(w["rect"], ocr), "value": _text(w["value"]),
                      "options": w.get("options") or None, "page": w["page"] + 1, "rect": w["rect"]})
    for (pno, _), g in groups.items():
        pg, ws = g["pg"], sorted(g["ws"], key=lambda w: w["rect"][0])
        opts = []
        for i, w in enumerate(ws):
            # The text printed beside the button is what a person ticks; the stored value can be anything
            # ("Choice1"). Both go to the model, which does the matching; the printed text is the value shown.
            lab = pg.text_right_of(w["rect"])
            if not lab and ocr:
                end = ws[i + 1]["rect"][0] - 1 if i + 1 < len(ws) else w["rect"][2] + 40
                lab = pg.ocr_option(w["rect"], end, ocr)
            opts.append({"label": (lab or w["state"]).strip(), "state": w["state"], "on": w["on"]})
        if g["kind"] == "radio":
            sel = [o for o in opts if o["on"]]
            items.append({"kind": "radio", "label": pg.label_for(ws[0]["rect"], ocr), "value": ", ".join(o["label"] for o in sel),
                          "options": [o["label"] for o in opts], "stored": [o["state"] for o in opts],
                          "page": pno + 1, "rect": ws[0]["rect"]})
        else:  # standalone checkbox(es): label is the text printed beside the box
            for w, o in zip(ws, opts):
                beside = o["label"] if o["label"] != w["state"] else ""  # the printed text beside the box, if any
                items.append({"kind": "checkbox", "label": beside or pg.label_for(w["rect"], ocr), "value": "checked" if o["on"] else "",
                              "options": None, "page": pno + 1, "rect": w["rect"]})
    items.sort(key=lambda i: (i["page"], -i["rect"][3], i["rect"][0]))
    for n, it in enumerate(items, 1):
        it["id"] = n
    text = "\n".join(f"{i['label'] or '(unlabeled)'}: {i['value']}".rstrip() for i in items)
    return {"items": items, "text": text, "source": next(iter(pages.values())).source}
