"""Score the price-list reader against hand-checked answers:
.venv/bin/python eval_pricelist.py price-list.pdf expected.json [--model numind/nuextract3:Q6_K] [--log path]
expected.json: {"items": [{"name", "standard", "price_type", "price", "price_max"}, ...]}"""
import asyncio
import difflib
import json
import sys
import time
from pathlib import Path

import app
import pricelist


async def run(path, model, log=None):
    data = Path(path).read_bytes()
    images = page_texts = None
    if path.lower().endswith(".pdf"):
        images = pricelist.pdf_page_images(data)
        page_texts = pricelist.pdf_page_texts(data)
        text = "\n\n".join(page_texts)
    else:
        text = app.docx_text(data, keep_repeats=True)[0]
    if log:
        open(log, "w").close()  # start a fresh log for this run

    async def extract(template_, instructions, text=None, images=None):
        t = time.time()
        out = await app.call_extractor(model, template_, instructions, text=text, images=images)
        if log:
            with open(log, "a") as fh:
                fh.write(f"===== CALL ({time.time() - t:.0f}s)\n{json.dumps(out, indent=1)}\n")
        return out

    return await pricelist.read_price_list(extract, text=text, images=images, page_texts=page_texts,
                                           progress=lambda m, frac=None: print(m, file=sys.stderr),
                                           pages_total=len(page_texts) if page_texts else None)


def _words(s):
    """Words of 3+ letters, lower case (for pairing rows with expected items; not used on documents)."""
    w = "".join(ch if ch.isalpha() else " " for ch in str(s or "").lower())
    return [x for x in w.split() if len(x) >= 3]


def sim(row_name, want):
    """Share of the expected name's words found in the row's name (rows often keep extra words)."""
    a, b = set(_words(row_name)), set(_words(want))
    return (len(a & b) / len(b) if b else 0) + 0.01 * difflib.SequenceMatcher(None, " ".join(sorted(a)), " ".join(sorted(b))).ratio()


def score(rows, expected):
    """Pair rows with expected items best-first, then check standard item and price of each pair."""
    pairs = sorted(((sim(r["name"], e["name"]), i, j) for i, r in enumerate(rows) for j, e in enumerate(expected)), reverse=True)
    row_of, used = {}, set()
    for s, i, j in pairs:
        if s >= 0.6 and j not in row_of and i not in used:
            row_of[j] = i
            used.add(i)
    full = 0
    for j, e in enumerate(expected):
        if j not in row_of:
            print(f"  MISSING  {e['name']}")
            continue
        r = rows[row_of[j]]
        bad = []
        ok = e["standard"] if isinstance(e["standard"], list) else [e["standard"]]
        if r["standard"] not in ok:
            bad.append(f"standard {r['standard']} (want {e['standard']})")
        got = (r["type"], r["price"], r["price_max"])
        want = (e["price_type"], e["price"], e["price_max"])
        if got != want:
            bad.append(f"price {got} from '{r['price_text']}' (want {want})")
        if bad:
            print(f"  WRONG    {e['name']}: " + "; ".join(bad))
        else:
            full += 1
    for i, r in enumerate(rows):
        if i not in used:
            print(f"  EXTRA    p{r['page']} line {r['line']}: {r['name']} = {r['price_text']} -> {r['standard']}")
    return full


if __name__ == "__main__":
    args = sys.argv[1:]
    model = args[args.index("--model") + 1] if "--model" in args else pricelist.MODEL
    log = args[args.index("--log") + 1] if "--log" in args else None
    rows, notes = asyncio.run(run(args[0], model, log))
    if len(args) > 1 and not args[1].startswith("--"):
        expected = json.loads(Path(args[1]).read_text())["items"]
        full = score(rows, expected)
        print(f"\n{full}/{len(expected)} items fully right ({len(rows)} rows read)")
    else:  # no answers yet: list what was read
        for r in rows:
            print(f"  {r['line']:>3} [{r['section'][:22]:<22}] {r['name'][:45]:<45} {r['price_text'][:18]:<18} {r['type']:<8} {r['standard']}")
    flagged = [r for r in rows if r["flags"]]
    print(f"{len(flagged)} rows flagged:")
    for r in flagged:
        print(f"  line {r['line']} {r['name']}: {'; '.join(r['flags'])}")
    print(f"{len(notes)} review notes:")
    for n in notes:
        print(f"  [{n['kind']}] {n['item']}: {n['note']}")
